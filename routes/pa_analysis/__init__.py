# -*- coding: utf-8 -*-
# PA 价格行为分析路由 -- REST + SSE (薄路由)
"""
GET  /api/pa-analysis/config              -- 页面初始化（模型、周期、默认值）
GET  /api/pa-analysis/frame               -- 取 K 线快照（图表 + 摘要）
GET  /api/pa-analysis/incremental         -- 增量分析预检（上次记录 + 新增根数）
GET  /api/pa-analysis/stream              -- SSE 跑两阶段分析，边跑边推（mode=full|incremental）
GET  /api/pa-analysis/bar-status          -- 下一根 K 线什么时候收盘（等待收盘面板）
GET  /api/pa-analysis/records             -- 历史分析记录列表
GET  /api/pa-analysis/records/{record_id} -- 单次记录详情
GET  /api/pa-analysis/records/{id}/resume-plan -- 这条记录能否只重跑阶段二（0 token）
POST /api/pa-analysis/records/{id}/resume -- 只重跑阶段二并原地补全记录（SSE）
POST /api/pa-analysis/chat/open           -- 打开追问会话（记录摘要 + 历史轮次）
POST /api/pa-analysis/chat/send           -- 一轮追问（SSE 流式）
GET  /api/pa-analysis/demo/records        -- 演示模式：可回放的记录列表
GET  /api/pa-analysis/demo/open           -- 演示模式：挑一条记录准备回放
GET  /api/pa-analysis/demo/stream         -- 演示模式：按时序回放（SSE，不调用模型）
GET  /api/pa-analysis/notify/config       -- 通知通道配置状态（飞书 / PushPlus）
POST /api/pa-analysis/notify/send         -- 推送某条记录的决策到通知通道
POST /api/pa-analysis/policy              -- 切换执行层规则（区间+无方向→不下单）
GET  /api/pa-analysis/profiles            -- 可用 PA 版本与能力矩阵
POST /api/pa-analysis/compare/frame       -- 取一次帧，创建 6.16/6.24 对比会话
GET  /api/pa-analysis/compare/stream      -- 双 worker SSE（同帧并行）
GET  /api/pa-analysis/compare/{id}        -- 回看一次对比结果
GET  /api/pa-analysis/compare/{id}/report -- 下载 Markdown 差异报告

业务逻辑全部下沉 services/pa_analysis/{web,compare}.py, 本文件只做参数绑定与返回。
"""
from __future__ import annotations

import logging
import threading
from pathlib import Path

from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import JSONResponse, Response, StreamingResponse
from pydantic import BaseModel, Field

from services.pa_analysis import prefs, profiles, trade_log, web
from services.pa_analysis.datafeed import DataFeedError

logger = logging.getLogger(__name__)

router = APIRouter()

_PROFILE_QUERY = Query("624", description="分析版本：624 / 616")


def _profile_guard(profile: str = _PROFILE_QUERY) -> str:
    """审核项 M5：未知 profile 在入口就 422。

    以前 ``profiles.get_profile`` 抛 ValueError 会一路冒到 500，
    ``/stream``、``/records/{id}``、``/chat/open``、``/resume-plan`` 都中招，
    前端只看到一句 Internal Server Error。这里用路由级依赖统一兜住，
    参数声明与各端点保持一致（同为 ``profile: str = Query("624")``）。
    """
    try:
        profiles.get_profile(profile)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return profile

_SSE_HEADERS = {
    "Cache-Control": "no-cache, no-transform",
    "Connection": "keep-alive",
    "X-Accel-Buffering": "no",
}


def _warm_config_payload() -> None:
    """把第一次 /config 的 3~4 秒（惰性导入模型/行情模块）挪到启动后台线程。

    只是预热同一个函数，不改返回值也不缓存：页面拿到的仍是实时配置。
    """
    try:
        web.config_payload()
    except Exception:  # noqa: BLE001 —— 预热失败不影响服务，首次请求照常自己付这笔开销
        logger.debug("预热 /config 失败", exc_info=True)


threading.Thread(target=_warm_config_payload, name="pa-config-warm", daemon=True).start()


@router.get("/symbols/search")
def search_symbols(
    q: str = Query("", description="代码前缀/片段，或股票名称关键字"),
    limit: int = Query(12, ge=1, le=30),
):
    """股票代码/名称联想；数据库不可用时回退为代码标准化。"""
    query = (q or "").strip()
    if not query:
        return {"items": [], "degraded": False}
    try:
        from lib.stock_utils import normalize_code, search_stocks

        items = search_stocks(query, limit)
    except Exception as exc:  # noqa: BLE001 —— 联想失败不应阻断页面
        try:
            from lib.stock_utils import normalize_code

            code = normalize_code(query)
        except Exception:
            code = query.upper()
        return {
            "items": [{"code": code, "name": "", "sector_1": "", "sector_2": ""}],
            "degraded": True,
            "warning": f"股票名称库暂不可用：{exc}",
        }
    return {"items": items, "degraded": False}


@router.get("/config")
def get_config():
    """页面初始化配置：可用周期、当前模型（脱敏）、默认标的、交易倾向档位"""
    return web.config_payload()


class UiConfigBody(BaseModel):
    """Web 设置面板：页面交互参数（不是上游 analysis settings）。"""

    live_refresh_ms: int | None = Field(None, ge=1000, le=10000)
    demo_auto_delay_ms: int | None = Field(None, ge=300, le=5000)
    tree_play_ms: int | None = Field(None, ge=300, le=3000)
    context_warning_pct: int | None = Field(None, ge=50, le=95)
    default_bars: int | None = Field(None, ge=web.MIN_BARS, le=web.MAX_BARS)


@router.get("/ui-config")
def get_ui_config():
    """Web 设置面板当前值。"""
    return {"config": prefs.ui()}


@router.post("/ui-config")
def set_ui_config(body: UiConfigBody):
    """保存 Web 设置；只落页面级参数，不碰 provider / 上游 settings。"""
    data = prefs.save_ui(**body.model_dump(exclude_none=True))
    return {"ok": True, "config": data}


@router.get("/prompts")
def list_prompts(profile: str = Query("624", description="分析版本：624 / 616")):
    """只读列出当前版本的提示词文件。"""
    try:
        spec = profiles.get_profile(profile)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    folder = Path(spec.prompt_dir)
    if not folder.exists():
        return {"profile": spec.id, "dir": str(folder), "items": []}
    items = []
    for path in sorted(folder.glob("*.txt")):
        try:
            stat = path.stat()
        except OSError:
            continue
        items.append({"name": path.name, "size": stat.st_size, "mtime": int(stat.st_mtime)})
    return {"profile": spec.id, "dir": str(folder), "items": items}


@router.get("/prompts/content")
def get_prompt_content(
    name: str = Query(..., description="提示词文件名，例如 二元决策.txt"),
    profile: str = Depends(_profile_guard),
):
    """只读读取一个提示词文件；拒绝路径穿越。"""
    try:
        spec = profiles.get_profile(profile)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    safe = Path(name).name
    if not safe or safe != name or not safe.endswith(".txt"):
        raise HTTPException(status_code=400, detail="非法提示词文件名")
    folder = Path(spec.prompt_dir).resolve()
    path = (folder / safe).resolve()
    if path.parent != folder:
        raise HTTPException(status_code=400, detail="非法提示词路径")
    if not path.exists() or not path.is_file():
        raise HTTPException(status_code=404, detail="提示词文件不存在")
    try:
        content = path.read_text(encoding="utf-8")
    except UnicodeDecodeError as exc:
        raise HTTPException(status_code=422, detail="提示词不是 UTF-8 文本") from exc
    return {"profile": spec.id, "name": safe, "size": path.stat().st_size, "content": content}


class ProviderBody(BaseModel):
    alias: str = Field("", description="模型配置别名；空字符串 = 跟随系统默认")


@router.post("/provider")
def set_provider(body: ProviderBody):
    """切换本页使用的模型（页面级，不与会话绑定；写进 agent_config/pa_analysis.json）"""
    return web.provider_payload(body.alias)


class PolicyBody(BaseModel):
    range_neutral_gate: bool = Field(True, description="交易区间内无方向时强制不下单")


@router.post("/policy")
def set_policy(body: PolicyBody):
    """切换执行层规则（当前一条：区间 + 无方向 → 不下单；关掉即与上游逐字一致）"""
    return web.policy_payload(body.range_neutral_gate)


class ValidationBody(BaseModel):
    coherence_checks: bool = Field(False, description="开启 coherence 三项严格一致性校验")


@router.post("/validation")
def set_validation(body: ValidationBody):
    """切换校验强度（P1-4）：开启后 coherence 三项参与校验，失败走定向重试"""
    return web.validation_payload(body.coherence_checks)


class ExperienceBody(BaseModel):
    enabled: bool | None = Field(None, description="是否把经验库案例注入阶段二提示词；不传 = 只查状态")
    rebuild: bool = Field(False, description="是否先用已有记录重建案例库（完全离线，不调模型）")


@router.get("/experience")
def get_experience():
    """经验库现状（P1-1）：开关 + 每个周期位置各有多少条已结案案例"""
    return web.experience_payload()


@router.post("/experience")
def set_experience(body: ExperienceBody):
    """切换经验库注入 / 重建案例库（重建只读 records + PostgreSQL，0 token）"""
    return web.experience_payload(enabled=body.enabled, rebuild=body.rebuild)


@router.get("/frame")
def get_frame(
    symbol: str = Query(..., description="股票代码，支持 600519 / 600519.SH"),
    timeframe: str = Query("1d", description="周期：1d / 1h / 15m"),
    bars: int = Query(
        web.DEFAULT_BARS,
        ge=web.MIN_BARS,
        le=web.MAX_BARS,
        description="K 线根数（上限 500：根数直接决定阶段二的提示词体积）",
    ),
    refresh: bool = Query(False, description="是否强制重取行情（默认复用缓存快照）"),
    as_of: str = Query(
        "",
        description="历史视角：YYYY-MM-DD，只取该交易日（含）之前的数据；回看记录时用",
    ),
):
    """取 K 线快照：返回图表数据、快照摘要与 snapshot_id（分析时据此冻结复用）"""
    try:
        return web.frame_payload(
            symbol=symbol, timeframe=timeframe, bars=bars, refresh=refresh, as_of=as_of or None
        )
    except DataFeedError as exc:
        # 数据不可用（停牌占比过高 / 可用 K 线不足 / 代码不存在）不是服务器故障，
        # 返回 422 让前端把它当业务提示展示，而不是 500。
        return JSONResponse(status_code=422, content={"detail": str(exc), "kind": "data"})


@router.get("/stream")
async def stream(
    symbol: str = Query(..., description="股票代码"),
    timeframe: str = Query("1d"),
    bars: int = Query(100, ge=web.MIN_BARS, le=web.MAX_BARS),
    stance: str = Query(
        "balanced",
        description="交易倾向：conservative/balanced/aggressive/extreme_aggressive",
    ),
    alias: str = Query("", description="模型别名，留空用页面记住的模型（再留空用系统默认）"),
    snapshot_id: str = Query("", description="图表侧返回的快照指纹，用于冻结同一份 K 线"),
    mode: str = Query(
        "auto",
        description="分析模式：auto 新增≤阈值时自动增量（上游默认）/ force 强制增量 / full 强制全量",
    ),
    inc_threshold: int = Query(
        10, ge=0, le=500, description="自动增量阈值（根），0 = 关闭自动增量"
    ),
    wait_close: bool = Query(
        False, description="是否等最新 K 线收盘后再分析（上游「等待收盘」开关）"
    ),
    profile: str = Depends(_profile_guard),
    alignment: str = Query("system", description="对比口径：native / system / custom"),
    thinking: bool | None = Query(None, description="是否开启思考；留空沿用 provider 配置"),
    reasoning_effort: str | None = Query(None, description="推理强度：low/medium/high/max；仅自定义口径生效"),
):
    """SSE 流式跑两阶段分析：阶段一市场诊断 → 阶段二交易决策"""
    return StreamingResponse(
        web.stream_response(
            symbol=symbol,
            timeframe=timeframe,
            bars=bars,
            stance=stance,
            alias=alias or None,
            snapshot_id=snapshot_id or None,
            mode=mode,
            incremental_threshold=inc_threshold,
            wait_close=wait_close,
            profile=profile,
            alignment=alignment,
            thinking=thinking,
            reasoning_effort=reasoning_effort,
        ),
        media_type="text/event-stream",
        headers=dict(_SSE_HEADERS),
    )


@router.get("/bar-status")
def get_bar_status(
    symbol: str = Query("600519.SH", description="股票代码"),
    timeframe: str = Query("1d"),
    bars: int = Query(100, ge=web.MIN_BARS, le=web.MAX_BARS),
    refresh: bool = Query(False, description="是否强制刷新行情（持续跟踪轮询用）"),
):
    """等待收盘面板：下一根收盘时刻、本地最新一根、数据源与质检告警"""
    return web.bar_status_payload(symbol=symbol, timeframe=timeframe, bars=bars, refresh=refresh)


@router.get("/notify/config")
def get_notify_config():
    """通知通道配置状态（飞书 / PushPlus）"""
    return web.notify_config_payload()


@router.post("/notify/send")
def post_notify_send(body: NotifySendBody):
    """把这条记录的决策推送到指定通道"""
    try:
        return web.notify_send_payload(body.record_id, body.channel)
    except DataFeedError as exc:
        return JSONResponse(status_code=422, content={"detail": str(exc), "kind": "notify"})


@router.get("/trade-log/config")
def get_trade_log_config():
    """交易记录与下单机会自动通知配置。"""
    return {"config": trade_log.load_config(), "notify": web.notify_config_payload()}


class TradeLogConfigBody(BaseModel):
    enabled: bool | None = None
    min_confidence: int | None = None
    notify_enabled: bool | None = None
    notify_channels: list[str] | None = None


@router.post("/trade-log/config")
def post_trade_log_config(body: TradeLogConfigBody):
    """更新交易记录/自动通知配置；默认仍关闭自动外发。"""
    try:
        cfg = trade_log.save_config(
            enabled=body.enabled,
            min_confidence=body.min_confidence,
            notify_enabled=body.notify_enabled,
            notify_channels=body.notify_channels,
        )
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {"ok": True, "config": cfg}


@router.post("/writeback")
def post_writeback(body: "WritebackBody"):
    """把这条记录的结论追加到该股票交易计划的「## 说明」备注（方案 A）"""
    try:
        return web.writeback_payload(body.record_id, body.plan_type)
    except DataFeedError as exc:
        return JSONResponse(status_code=422, content={"detail": str(exc), "kind": "writeback"})


@router.get("/demo/records")
def get_demo_records(
    limit: int = Query(20, ge=1, le=100),
    profile: str = Depends(_profile_guard),
):
    """演示模式：可回放的记录列表（新→旧）"""
    return web.demo_records_payload(limit, profile)


@router.get("/demo/open")
def get_demo_open(
    record_id: str = Query("", description="留空则随机挑一条"),
    profile: str = Depends(_profile_guard),
):
    """演示模式：挑一条记录准备回放"""
    try:
        return web.demo_open_payload(record_id or None, profile)
    except DataFeedError as exc:
        return JSONResponse(status_code=422, content={"detail": str(exc), "kind": "demo"})


@router.get("/demo/stream")
def get_demo_stream(
    record_id: str = Query("", description="留空则随机挑一条"),
    speed: float = Query(1.0, ge=0.1, le=8.0, description="回放倍速"),
    profile: str = Depends(_profile_guard),
):
    """演示模式：按上游时序回放（不调用模型、不写新记录）"""
    return StreamingResponse(
        web.demo_stream_response(record_id or None, speed, profile),
        media_type="text/event-stream",
        headers=dict(_SSE_HEADERS),
    )


@router.get("/incremental")
def get_incremental(
    symbol: str = Query(..., description="股票代码"),
    timeframe: str = Query("1d"),
    bars: int = Query(100, ge=web.MIN_BARS, le=web.MAX_BARS),
    snapshot_id: str = Query("", description="图表侧返回的快照指纹"),
    inc_threshold: int = Query(10, ge=0, le=500, description="自动增量阈值（根）"),
    profile: str = Depends(_profile_guard),
):
    """增量分析预检：上次记录信息 + 本次新增根数（不调用模型）"""
    try:
        return web.incremental_payload(
            symbol=symbol,
            timeframe=timeframe,
            bars=bars,
            snapshot_id=snapshot_id or None,
            threshold=inc_threshold,
            profile=profile,
        )
    except DataFeedError as exc:
        return JSONResponse(status_code=422, content={"detail": str(exc), "kind": "data"})


@router.get("/cost")
def get_cost(
    days: int = Query(30, ge=0, le=3650),
    include_historical: bool = Query(False),
    profile: str = Depends(_profile_guard),
):
    """成本账本（P3-3）：按记录聚合 token 用量，零模型调用。

    ``days=0`` 表示全部历史；默认排除「历史视角」(as_of) 记录。
    """
    return web.cost_payload(
        days=days, include_historical=include_historical, profile=profile
    )


@router.get("/records")
def get_records(
    limit: int = Query(30, ge=1, le=200),
    offset: int = Query(0, ge=0),
    symbol: str = Query(""),
    timeframe: str = Query(""),
    order_type: str = Query(""),
    direction: str = Query(""),
    cycle_position: str = Query(""),
    date_from: str = Query(""),
    date_to: str = Query(""),
    keyword: str = Query(""),
    include_historical: bool = Query(True),
    profile: str = Depends(_profile_guard),
):
    """历史分析记录（过滤 + 分页，仅摘要；P2-6）"""
    return web.records_payload(
        limit=limit,
        offset=offset,
        symbol=symbol,
        timeframe=timeframe,
        order_type=order_type,
        direction=direction,
        cycle_position=cycle_position,
        date_from=date_from,
        date_to=date_to,
        keyword=keyword,
        include_historical=include_historical,
        profile=profile,
    )


@router.get("/records/{record_id}")
def get_record(
    record_id: str,
    profile: str = Depends(_profile_guard),
    slim: bool = Query(
        False,
        description="只回结论视图、不带 raw（raw 单条 0.7MB+，调试页再单独取）",
    ),
):
    """单次分析记录详情（诊断 / 决策 / 决策树 / 用量）"""
    return web.record_payload(record_id, profile, slim=slim)


# ── 断点续跑（P3-4） ──────────────────────────────────────────────────────────


@router.get("/records/{record_id}/resume-plan")
def get_resume_plan(
    record_id: str, profile: str = Depends(_profile_guard)
):
    """这条记录能不能只重跑阶段二（只读，0 token）"""
    return web.resume_plan_payload(record_id, profile)


@router.post("/records/{record_id}/resume")
def post_resume(
    record_id: str, profile: str = Depends(_profile_guard)
):
    """只重跑阶段二并原地补全记录（SSE，事件同 /stream）"""
    return StreamingResponse(
        web.resume_stream_response(record_id, profile),
        media_type="text/event-stream",
        headers=dict(_SSE_HEADERS),
    )


# ── 分析后自由追问（C7） ──────────────────────────────────────────────────────


class ChatOpenBody(BaseModel):
    record_id: str = Field(..., description="分析记录 ID（records 列表里的 record_id）")
    profile: str = Field("624", description="分析版本：624 / 616")


class NotifySendBody(BaseModel):
    record_id: str = Field(..., description="分析记录 ID")
    channel: str = Field("feishu", description="通知通道：feishu / pushplus")


class WritebackBody(BaseModel):
    record_id: str = Field(..., description="分析记录 ID")
    plan_type: str = Field("sim", description="写进哪类交易计划：sim（模拟盘）/ live（实盘）")


class ChatSendBody(BaseModel):
    record_id: str = Field(..., description="分析记录 ID")
    message: str = Field(..., description="追问内容")
    profile: str = Field("624", description="分析版本：624 / 616")


class ScanConfigBody(BaseModel):
    """收盘后自动扫描配置（与 agent_config/pa_scan.json 一一对应）。"""

    enabled: bool = Field(False, description="是否在收盘后自动跑一次")
    time: str = Field("15:25", description="触发时间 HH:MM（交易日内）")
    pool: str = Field("active", description="股票池：manual / active / limit_up")
    symbols: str = Field("", description="manual 池使用的代码列表（逗号/空格分隔）")
    limit: int = Field(20, ge=1, le=120, description="股票池取前 N 只")
    timeframe: str = Field("1d")
    bars: int = Field(100, ge=web.MIN_BARS, le=web.MAX_BARS)
    stance: str = Field("balanced")
    workers: int = Field(1, ge=1, le=2)
    provider_alias: str = Field("", description="模型别名，留空跟随页面记忆的模型")
    profile: str = Field("624", description="分析版本：624 / 616；616 并发固定为 1")
    alignment: str = Field("system", description="对比口径：native / system / custom")


@router.post("/chat/open")
def post_chat_open(body: ChatOpenBody):
    """打开某条记录上的追问会话：返回记录摘要 + 已落盘的历史轮次"""
    try:
        return web.chat_open_payload(body.record_id, body.profile)
    except DataFeedError as exc:
        return JSONResponse(status_code=422, content={"detail": str(exc), "kind": "chat"})


@router.post("/chat/send")
def post_chat_send(body: ChatSendBody):
    """一轮追问（SSE 流式：frame / reasoning / content / reply / done）"""
    return StreamingResponse(
        web.chat_stream_response(body.record_id, body.message, body.profile),
        media_type="text/event-stream",
        headers=dict(_SSE_HEADERS),
    )


# ── 批量扫描（P2-1） ──────────────────────────────────────────────────────────


@router.get("/scan/pools")
def get_scan_pools():
    """可选股票池（手动 / 成交额前 N / 涨停）"""
    from services.pa_analysis import scan

    return {
        "pools": [{"value": k, "label": v} for k, v in scan.POOLS.items()],
        "max_symbols": scan.MAX_SYMBOLS,
        "default_limit": scan.DEFAULT_LIMIT,
        "timeframes": {"1d": "日线", "1h": "60 分钟", "15m": "15 分钟"},
    }


@router.get("/scan/stream")
def get_scan_stream(
    pool: str = Query("manual", description="股票池：manual / active / limit_up"),
    symbols: str = Query("", description="手动模式的代码，逗号或空格分隔"),
    limit: int = Query(20, ge=1, le=120, description="股票池取前 N 只"),
    timeframe: str = Query("1d"),
    bars: int = Query(100, ge=web.MIN_BARS, le=web.MAX_BARS),
    stance: str = Query("balanced"),
    alias: str = Query("", description="模型别名，留空用页面记住的模型"),
    workers: int = Query(1, ge=1, le=2, description="并发数（网关限流，上限 2）"),
    resume: str = Query("", description="续跑：填上一次的 scan_id，只跑当时没成功的票"),
    profile: str = Depends(_profile_guard),
    alignment: str = Query("system", description="对比口径：native / system / custom"),
):
    """批量扫描（SSE）：start → 每票 item/progress → summary → done"""
    from services.pa_analysis import prefs
    from services.pa_analysis import scan

    return StreamingResponse(
        scan.scan_stream(
            pool=pool,
            symbols=symbols,
            limit=limit,
            timeframe=timeframe,
            bars=bars,
            stance=stance,
            alias=(alias or "").strip() or (prefs.provider_alias() or None),
            workers=workers,
            resume=(resume or "").strip(),
            profile=profile,
            alignment=alignment,
        ),
        media_type="text/event-stream",
        headers=dict(_SSE_HEADERS),
    )


@router.get("/scan/last")
def get_scan_last():
    """最近一次批量扫描的结果（页面刷新后可直接回看）"""
    from services.pa_analysis import scan

    return scan.last_scan_payload()


@router.get("/scan/config")
def get_scan_config():
    """收盘后自动扫描的配置（agent_config/pa_scan.json）"""
    from services.pa_analysis import scan

    return scan.config_payload()


@router.post("/scan/config")
def post_scan_config(body: ScanConfigBody):
    """保存自动扫描配置；enabled=True 时 scheduler 会在配置的时间点跑一次"""
    from services.pa_analysis import scan

    data = scan.save_config(
        enabled=body.enabled,
        time=body.time,
        pool=body.pool,
        symbols=body.symbols,
        limit=body.limit,
        timeframe=body.timeframe,
        bars=body.bars,
        stance=body.stance,
        workers=body.workers,
        provider_alias=body.provider_alias,
        profile=body.profile,
        alignment=body.alignment,
    )
    return {"ok": True, "config": data}


@router.get("/profiles")
def get_profiles():
    """可用 PA 版本（P0 双轨骨架）：路径、能力和默认 profile。

    前端只读这里决定 pane 数量与字段显隐；不要在模板里硬编码版本判断。
    """
    from services.pa_analysis import profiles

    return {
        "profiles": profiles.describe_profiles(),
        "default": "624",
        "available": list(profiles.available_profiles()),
    }


class CompareFrameBody(BaseModel):
    symbol: str = Field(..., description="标的代码，如 000001.SZ")
    timeframe: str = Field("1d", description="1d / 1h / 15m")
    bars: int = Field(100, ge=web.MIN_BARS, le=web.MAX_BARS, description="K 线根数")
    stance: str = Field("balanced", description="交易倾向档位")
    provider_alias: str = Field("", description="模型配置别名；空 = 跟随系统默认")
    as_of: str = Field("", description="历史视角：YYYY-MM-DD 或带时间的 ISO 串；空 = 最新")
    profiles: list[str] = Field(default_factory=lambda: ["616", "624"], description="对比版本；只传一个即单版本模式")
    alignment: str = Field("system", description="对比口径：native / system / custom")


@router.post("/compare/frame")
def create_compare_frame(body: CompareFrameBody):
    """取一次 K 线帧，创建对比会话（只取帧，不调模型）。

    前端拿到 compare_id 后连 `/compare/stream` 跑两侧 worker。帧和 meta 立即
    落到 `records/compare/<compare_id>/`，同一 compare_id 可回看。
    """
    from services.pa_analysis import compare

    try:
        session = compare.create_session(
            body.symbol,
            body.timeframe,
            bars=body.bars,
            stance=body.stance,
            provider_alias=body.provider_alias,
            profile_ids=body.profiles,
            as_of=body.as_of,
            alignment=body.alignment,
        )
    except DataFeedError as exc:
        return JSONResponse(
            status_code=422,
            content={"ok": False, "kind": "data", "error": str(exc)},
        )
    except ValueError as exc:
        return JSONResponse(
            status_code=400,
            content={"ok": False, "kind": "profile", "error": str(exc)},
        )
    return {"ok": True, **compare.payload(session)}


@router.get("/compare/stream")
def compare_stream(compare_id: str = Query(..., description="POST /compare/frame 返回的 compare_id")):
    """双 worker SSE：两个版本同帧并行分析，事件按 profile 标注。"""
    from services.pa_analysis import compare

    try:
        session = compare.get_session(compare_id)
    except KeyError:
        raise HTTPException(status_code=404, detail=f"compare_id 不存在：{compare_id}")

    return StreamingResponse(
        compare.stream(session),
        media_type="text/event-stream",
        headers=dict(_SSE_HEADERS),
    )


@router.get("/compare/{compare_id}")
def get_compare(compare_id: str):
    """回看一次对比：帧、两侧结果、错误与差异摘要（done 后可用）。"""
    from services.pa_analysis import compare

    try:
        session = compare.get_session(compare_id)
    except KeyError:
        raise HTTPException(status_code=404, detail=f"compare_id 不存在：{compare_id}")

    data = compare.payload(session)
    done_path = session.dir / "done.json"
    if done_path.is_file():
        import json

        try:
            data["done"] = json.loads(done_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            pass
    return {"ok": True, **data}


@router.get("/compare/{compare_id}/report")
def compare_report(compare_id: str):
    """把一次对比导出为 Markdown；未跑完也可导出当前已落盘的结果。"""
    from services.pa_analysis import compare

    try:
        session = compare.get_session(compare_id)
    except KeyError:
        raise HTTPException(status_code=404, detail=f"compare_id 不存在：{compare_id}")

    body = compare.render_report(session)
    filename = f"{compare_id}.md"
    return Response(
        content=body.encode("utf-8"),
        media_type="text/markdown; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )

