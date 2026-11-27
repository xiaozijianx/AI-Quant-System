# -*- coding: utf-8 -*-
"""只读记录相关负载：记录检索 / 成本 / 详情 / 追问入口 / 通知 / 写回 / 演示 / 续跑计划。

这些函数不跑模型，只读磁盘或配置。``web.py`` 保留 SSE 流与帧缓存，
并在这里重新导出，路由层无需改动。
"""
from __future__ import annotations

import threading
from typing import Any

from . import profiles
from .datafeed import DataFeedError
from .record_view import record_to_view
from .runner import PARunner, compute_gate_saving, load_validation_sidecar


def _empty_settings() -> Any:
    try:
        from pa_agent.config.settings import Settings  # type: ignore[import-not-found]

        return Settings()
    except Exception:  # noqa: BLE001
        return None


#: 审核项 P0-4：``_light_runner`` 每次新建 ``Settings()``（实测 30ms/次），
#: 而「记录」页每次切 tab / 翻页 / 改筛选都会调一次。空壳全部只读同一批目录，
#: 按 profile 缓存即可（记录目录在 profiles 里是固定的）。
_LIGHT_RUNNERS: dict[str, PARunner] = {}
_LIGHT_RUNNERS_LOCK = threading.Lock()


def _light_runner(profile: str = "624") -> PARunner:
    """只读记录时不需要装配模型，给一个空 settings 的壳（按 profile 复用）。"""
    spec = profiles.get_profile(profile)
    with _LIGHT_RUNNERS_LOCK:
        cached = _LIGHT_RUNNERS.get(spec.id)
        if cached is not None:
            return cached
    runner = PARunner(
        settings=_empty_settings(),
        records_dir=spec.records_dir,
        prompt_dir=spec.prompt_dir,
        experience_dir=spec.experience_dir,
        profile=spec.id,
    )
    with _LIGHT_RUNNERS_LOCK:
        _LIGHT_RUNNERS[spec.id] = runner
    return runner


def records_payload(
    limit: int = 30,
    *,
    offset: int = 0,
    symbol: str = "",
    timeframe: str = "",
    order_type: str = "",
    direction: str = "",
    cycle_position: str = "",
    date_from: str = "",
    date_to: str = "",
    keyword: str = "",
    include_historical: bool = True,
    profile: str = "624",
) -> dict[str, Any]:
    """记录检索（P2-6）：过滤 + 分页，附带给下拉框用的分面计数。"""
    runner = _light_runner(profile)
    return runner.search_records(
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
    )


def cost_payload(
    days: int = 30, *, include_historical: bool = False, profile: str = "624"
) -> dict[str, Any]:
    """成本账本（P3-3）：按记录聚合 token 用量，零模型调用。"""
    from . import cost

    window = int(days or 0)
    if window < 0:
        window = 0
    return cost.cost_payload(
        days=window,
        include_historical=bool(include_historical),
        records_dir=profiles.get_profile(profile).records_dir,
    )


def record_payload(
    record_id: str, profile: str = "624", *, slim: bool = False
) -> dict[str, Any]:
    """单条记录详情。

    slim=True 时不返回 ``raw``（单条记录 0.7MB+，其中 stage2_messages 就占 400KB）：
    页面打开记录只用 ``view``（结论/决策树/快照），原始 prompt 是「调试」页才读，
    那边会再发一次不带 slim 的请求。这样打开记录从 ~1.4MB 降到 ~80KB。
    """
    runner = _light_runner(profile)
    data = runner.load_record(record_id)
    if data is None:
        return {"found": False, "record_id": record_id}

    view = record_to_view(data)
    # 老记录的文件名带旧格式（分钟位写成月份），按 meta 反推的 id 与 stem 不一致；
    # 这里以「实际文件名」为准，保证页面里的 record_id 一定能点回这条记录。
    view["record_id"] = str(data.get("_record_id") or record_id)
    validation = load_validation_sidecar(runner.records_dir, view["record_id"])
    if validation:
        view["validation"] = validation
    # 历史视角（as_of）记录：结论属于「当时」，不能当现在的判断，也不做增量基线
    view["historical"] = bool((validation or {}).get("as_of")) or bool(
        data.get("_as_of")
    )
    # 回看短路记录时也给出「省了多少」的估算（P1-3）；两阶段都跑过的返回 skipped=False
    policy_info = view.get("policy") or {}
    view["gate_saving"] = compute_gate_saving(
        data,
        runner.records_dir,
        policy_reason=str(policy_info.get("reason") or ""),
    )
    # 分析当时落盘的 K 线旁车快照：有就用它重建图（旧记录没有，前端回落到 as_of 重算）
    try:
        from . import frame_snapshot

        snap = frame_snapshot.load(runner.records_dir, view["record_id"])
    except Exception:  # noqa: BLE001 —— 快照读不到不影响记录本身
        snap = None
    if snap:
        view["frame_snapshot"] = {
            "symbol": snap.get("symbol") or view.get("symbol") or "",
            "timeframe": snap.get("timeframe") or view.get("timeframe") or "",
            "bars": snap.get("bars") or len(snap.get("candles") or []),
            "as_of": snap.get("as_of") or "",
            "snapshot_id": snap.get("snapshot_id") or "",
            "saved_at": snap.get("saved_at") or "",
            "backfilled": bool(snap.get("backfilled")),
            "summary": snap.get("summary") or {},
            "limits": snap.get("limits") or {},
            "candles": snap.get("candles") or [],
        }
    if slim:
        # record_to_view 会把整份 data 再塞一份到 view["raw"]（729KB），slim 模式一并去掉；
        # 前端「调试」页的原始 prompt 走 loadRaw() → 不带 slim 的同一个接口，字段不丢。
        view.pop("raw", None)
    return {
        "found": True,
        "record_id": view["record_id"],
        "view": view,
        "raw": None if slim else data,
    }


def chat_open_payload(record_id: str, profile: str = "624") -> dict[str, Any]:
    """打开追问面板：记录摘要 + 已落盘的历史轮次。"""
    from .chat import ChatUnavailable, open_payload

    try:
        spec = profiles.get_profile(profile)
        return open_payload(record_id, _light_runner(profile), spec.records_dir)
    except ChatUnavailable as exc:
        raise DataFeedError(str(exc)) from exc


def notify_config_payload() -> dict[str, Any]:
    """哪些通知通道可用（不返回凭据明文）。"""
    from .notify import config_status

    return config_status()


def notify_send_payload(record_id: str, channel: str = "feishu") -> dict[str, Any]:
    """把一条已落盘记录的决策推送到飞书 / PushPlus。"""
    from .notify import NotifyUnavailable, send

    payload = record_payload(record_id)
    if not payload.get("found"):
        raise DataFeedError(f"找不到记录 {record_id}")
    try:
        return send(payload.get("raw") or {}, channel)
    except NotifyUnavailable as exc:
        raise DataFeedError(str(exc)) from exc


def writeback_payload(record_id: str, plan_type: str = "sim") -> dict[str, Any]:
    """把一条记录的结论追加到该股票交易计划的「## 说明」备注里（方案 A）。"""
    from .writeback import WritebackUnavailable, writeback

    payload = record_payload(record_id)
    if not payload.get("found"):
        raise DataFeedError(f"找不到记录 {record_id}")
    view = payload.get("view") or {}
    if view.get("historical"):
        raise DataFeedError("这条记录是历史视角（as_of 回放），不能写进当前交易计划")
    try:
        return writeback(payload.get("record_id") or record_id, view, plan_type=plan_type)
    except WritebackUnavailable as exc:
        raise DataFeedError(str(exc)) from exc


def demo_records_payload(limit: int = 20, profile: str = "624") -> dict[str, Any]:
    """可回放的记录列表（新→旧）。"""
    from .demo import DemoUnavailable, list_playable

    try:
        return {"items": list_playable(limit, profiles.get_profile(profile).records_dir)}
    except DemoUnavailable as exc:  # 理论上 list 不抛，兜住意外
        raise DataFeedError(str(exc)) from exc


def demo_open_payload(
    record_id: str | None = None, profile: str = "624"
) -> dict[str, Any]:
    """挑一条记录准备回放（不传 record_id 则随机，优先带决策链的）。"""
    from .demo import DemoUnavailable, open_payload

    try:
        return open_payload(record_id, profiles.get_profile(profile).records_dir)
    except DemoUnavailable as exc:
        raise DataFeedError(str(exc)) from exc


def resume_plan_payload(record_id: str, profile: str = "624") -> dict[str, Any]:
    """这条记录能不能续跑（只读、0 token）。"""
    from .resume import ResumeUnavailable, resume_plan

    spec = profiles.get_profile(profile)
    try:
        return {
            "ok": True,
            "plan": resume_plan(spec.records_dir, record_id),
            "profile": spec.id,
        }
    except ResumeUnavailable as exc:
        raise DataFeedError(str(exc)) from exc
