"""批量扫描：股票池 × 周期 → 队列 → 排序表（P2-1）。

设计要点（与 `价格行为分析-全面优化方案.md` P2-1 对应）：

* **串行优先**：默认单 worker，`workers` 最多 2（网关限流，见方案 §4 风险清单）。
* **闸门省钱**：执行层闸门与阶段一闸门都在分析内部短路，未过闸的票只花阶段一。
* **数据预检前置**：取不到 K 线（停牌超阈值、代码错、数据陈旧）直接标 `skip`，
  不送模型，也不占队列时间——这是方案 §3.3 的「预检前置过滤」。
* **可中断**：`cancel_event` 置位后，当前在跑的票跑完就停，已完成的票保留。
* **落盘**：每次扫描写 `outputs/pa_scan/<时间戳>.json`，页面可回看最近一次。
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import json
import logging
import os
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path
from typing import Any, AsyncIterator, Iterable

from .datafeed import (
    TIMEFRAMES,
    DataFeedError,
    build_frame,
    normalize_symbol,
    normalize_timeframe,
)
from . import alignment as alignment_policy
from . import data_paths, profiles, worker_proxy
from .compare import frame_to_payload
from .runner import PARunner, record_to_view

logger = logging.getLogger(__name__)

SCAN_DIR = data_paths.SCAN_OUTPUT_DIR
MAX_SYMBOLS = 120
MAX_WORKERS = 2
DEFAULT_LIMIT = 20
# 单票 worker 墙钟上限：6.16 真实扫描约 8–10 分钟，900s 留出重试余量。
WORKER_TIMEOUT_S = float(os.environ.get("PA_SCAN_WORKER_TIMEOUT_SEC", "900"))

POOLS: dict[str, str] = {
    "manual": "手动代码",
    "active": "最近交易日成交额前 N",
    "limit_up": "最近交易日涨停",
}


# ── 股票池 ────────────────────────────────────────────────────────────────────


def _db_config() -> dict[str, Any]:
    from .datafeed import _db_config as _inner  # 复用同一份连接参数

    return _inner()


def _query(sql: str, params: tuple[Any, ...] = ()) -> list[tuple]:
    try:
        import psycopg2
    except Exception as exc:  # noqa: BLE001
        raise DataFeedError(f"psycopg2 不可用: {exc}") from exc
    try:
        conn = psycopg2.connect(connect_timeout=3, **_db_config())
    except Exception as exc:  # noqa: BLE001
        raise DataFeedError(f"连不上 PostgreSQL: {exc}") from exc
    try:
        with conn.cursor() as cur:
            cur.execute(sql, params)
            return cur.fetchall()
    finally:
        conn.close()


def _latest_trade_date() -> str:
    rows = _query("SELECT max(trade_date) FROM trade_stock_daily")
    if not rows or not rows[0][0]:
        raise DataFeedError("trade_stock_daily 里没有数据")
    return str(rows[0][0])


def pool_symbols(pool: str, limit: int = DEFAULT_LIMIT) -> list[str]:
    """解析股票池 → 代码列表（已归一化为 ``600519.SH`` 形式）。

    只保留 ``trade_stock_status`` 里有名称的**个股**：该表不含指数，
    而 ``trade_stock_daily`` 里成交额最大的恰恰是一堆指数（000985.SH 等），
    不排除会把「全市场指数」当成股票去分析。
    """
    key = (pool or "manual").strip().lower()
    cap = max(1, min(int(limit or DEFAULT_LIMIT), MAX_SYMBOLS))
    if key == "active":
        day = _latest_trade_date()
        rows = _query(
            """
            SELECT d.stock_code FROM trade_stock_daily d
            JOIN trade_stock_status s ON s.stock_code = d.stock_code
            WHERE d.trade_date = %s AND d.close_price > 0 AND s.stock_name IS NOT NULL
            ORDER BY d.amount DESC NULLS LAST
            LIMIT %s
            """,
            (day, cap),
        )
    elif key == "limit_up":
        day = _latest_trade_date()
        # 用「收盘价 = 最高价且涨幅达到本板块限制」粗筛，阈值按板块取：
        # 主板/B 股 10%（留 0.2pp 余量）、创业板/科创板 20%、北交所 30%。
        # 旧实现对全市场固定 9.8%，会把 20%/30% 板块里 +10%~+19.6% 的普通大涨
        # 当成涨停（实测 2026-11-16 多算了创业板 +15.08% 的 300010.SZ）。
        # 精确的 ST / 退市整理 / 一字板判定仍交给 ashare_flags，这里只挑池子。
        rows = _query(
            """
            WITH recent AS (
                SELECT stock_code, trade_date, high_price, close_price, amount,
                       LAG(close_price) OVER (PARTITION BY stock_code ORDER BY trade_date) AS prev_close
                FROM trade_stock_daily
                WHERE trade_date >= (SELECT max(trade_date) FROM trade_stock_daily) - INTERVAL '12 days'
            )
            SELECT r.stock_code FROM recent r
            JOIN trade_stock_status s ON s.stock_code = r.stock_code
            WHERE r.trade_date = %s AND s.stock_name IS NOT NULL
              AND r.prev_close > 0 AND r.high_price = r.close_price
              AND (r.close_price / r.prev_close - 1) >= CASE
                    WHEN left(r.stock_code, 3) IN ('300', '301', '688', '689') THEN 0.196
                    WHEN left(r.stock_code, 1) IN ('8', '4') OR left(r.stock_code, 3) = '920' THEN 0.294
                    ELSE 0.098
                  END
            ORDER BY r.amount DESC NULLS LAST
            LIMIT %s
            """,
            (day, cap),
        )
    else:
        return []
    return [normalize_symbol(str(r[0])) for r in rows]


def parse_symbols(text: str) -> list[str]:
    """把逗号/空白/换行分隔的代码串拆成列表，去重保序。"""
    raw = (text or "").replace("\n", ",").replace("，", ",").replace(" ", ",")
    out: list[str] = []
    for part in raw.split(","):
        code = part.strip()
        if not code:
            continue
        try:
            norm = normalize_symbol(code)
        except Exception:  # noqa: BLE001
            norm = code
        if norm and norm not in out:
            out.append(norm)
    return out[:MAX_SYMBOLS]


# ── 单票执行 ──────────────────────────────────────────────────────────────────


def _row(index: int, symbol: str, *, status: str, **extra: Any) -> dict[str, Any]:
    row: dict[str, Any] = {
        "index": index,
        "symbol": symbol,
        "status": status,
        "cycle_position": "",
        "direction": "",
        "gate_result": "",
        "order_type": "",
        "order_direction": "",
        "entry_price": None,
        "stop_loss_price": None,
        "take_profit_price": None,
        "trade_confidence": None,
        "terminal": "",
        "policy_gate": "",
        "input_tokens": 0,
        "cached_tokens": 0,
        "output_tokens": 0,
        "saved_input": 0,
        "saved_output": 0,
        "elapsed": 0.0,
        "record_id": "",
        "error": "",
    }
    row.update(extra)
    return row


def _row_from_view(index: int, symbol: str, view: dict[str, Any], started: float, profile: str) -> dict[str, Any]:
    s1 = view.get("stage1") or {}
    s2 = view.get("stage2") or {}
    usage = view.get("usage") or {}
    policy = view.get("policy") or {}
    saving = view.get("gate_saving") or {}
    return _row(
        index,
        symbol,
        status="ok",
        profile=profile,
        cycle_position=s1.get("cycle_position", "") or "",
        direction=s1.get("direction", "") or "",
        gate_result=s1.get("gate_result", "") or "",
        order_type=s2.get("order_type", "") or "",
        order_direction=s2.get("order_direction", "") or "",
        entry_price=s2.get("entry_price"),
        stop_loss_price=s2.get("stop_loss_price"),
        take_profit_price=s2.get("take_profit_price"),
        trade_confidence=s2.get("trade_confidence"),
        terminal=s2.get("terminal_outcome", "") or s2.get("terminal_label", "") or "",
        policy_gate=str(policy.get("gate") or ""),
        input_tokens=int(usage.get("input") or 0),
        cached_tokens=int(usage.get("cached_prompt_tokens") or usage.get("cached") or 0),
        output_tokens=int(usage.get("output") or 0),
        saved_input=int(saving.get("est_stage2_input") or 0) if saving.get("skipped") else 0,
        saved_output=int(saving.get("est_stage2_output") or 0) if saving.get("skipped") else 0,
        elapsed=round(time.time() - started, 1),
        record_id=view.get("record_id", "") or "",
    )


def _scan_worker_command(profile: str) -> tuple[list[str], dict[str, str]]:
    """构造单票分析 worker；每次一票，父进程只负责取帧/收结果。"""
    return worker_proxy.worker_command(profile)


def _scan_one_worker(
    symbol: str,
    *,
    frame: Any,
    timeframe: str,
    bars: int,
    stance: str,
    alias: str | None,
    alignment: str,
    profile: str,
    cancel_event: threading.Event | None = None,
) -> dict[str, Any]:
    """6.16 单票走独立子进程；stdout 的最后一条 result 即分析 view。"""
    spec = profiles.get_profile(profile)
    request = {
        "profile": profile,
        "frame": frame_to_payload(frame),
        "records_dir": str(spec.records_dir),
        "options": {
            "action": "analyze",
            "mode": "full",
            "incremental_threshold": 10,
            "log_trade": True,
            "stance": stance,
            "provider_alias": alias,
            "alignment": alignment_policy.normalize_alignment(alignment),
        },
    }
    return worker_proxy.run_worker_sync(
        profile,
        request,
        cancel_event=cancel_event,
        command=_scan_worker_command(profile),
        timeout_s=WORKER_TIMEOUT_S,
    )


def _scan_one(
    index: int,
    symbol: str,
    *,
    timeframe: str,
    bars: int,
    stance: str,
    alias: str | None,
    cancel_token: Any = None,
    cancel_event: threading.Event | None = None,
    profile: str = "624",
    alignment: str = "system",
) -> dict[str, Any]:
    started = time.time()
    try:
        frame = build_frame(symbol, timeframe, bars)
    except DataFeedError as exc:
        return _row(index, symbol, status="skip", error=str(exc), elapsed=time.time() - started)
    except Exception as exc:  # noqa: BLE001
        logger.exception("扫描取数失败 %s", symbol)
        return _row(index, symbol, status="error", error=f"取数失败: {exc}", elapsed=time.time() - started)

    try:
        if profile == "624":
            runner = PARunner(bar_count=bars, stance=stance, provider_alias=alias, alignment=alignment)
            result = runner.analyze(frame, mode="full", cancel_token=cancel_token)
            view = result.view if isinstance(result.view, dict) else {}
        else:
            view = _scan_one_worker(
                symbol,
                frame=frame,
                timeframe=timeframe,
                bars=bars,
                stance=stance,
                alias=alias,
                alignment=alignment,
                profile=profile,
                cancel_event=cancel_event,
            )
    except Exception as exc:  # noqa: BLE001
        if _is_cancelled(exc):
            logger.info("扫描被取消 %s", symbol)
            return _row(index, symbol, status="skip", error="已取消", elapsed=time.time() - started)
        logger.exception("扫描分析失败 %s", symbol)
        return _row(index, symbol, status="error", error=str(exc), elapsed=time.time() - started)

    return _row_from_view(index, symbol, view, started, profile)


# ── 排序与统计 ────────────────────────────────────────────────────────────────


_STATUS_ORDER = {"ok": 0, "skip": 1, "error": 2}
_TERMINAL_ORDER = {"trade": 0, "wait": 1, "reject": 2, "": 3}


def sort_rows(rows: Iterable[dict[str, Any]]) -> list[dict[str, Any]]:
    """有信号的排前面 → 信心度降序 → 代码。"""
    return sorted(
        list(rows),
        key=lambda r: (
            _STATUS_ORDER.get(r.get("status", ""), 9),
            _TERMINAL_ORDER.get(r.get("terminal", ""), 3),
            -(r.get("trade_confidence") or 0),
            r.get("symbol", ""),
        ),
    )


def summarize(rows: list[dict[str, Any]]) -> dict[str, Any]:
    ok = [r for r in rows if r.get("status") == "ok"]
    trades = [r for r in ok if r.get("terminal") == "trade"]
    waits = [r for r in ok if r.get("terminal") == "wait"]
    gated = [r for r in rows if r.get("policy_gate")]
    return {
        "total": len(rows),
        "ok": len(ok),
        "trades": len(trades),
        "waits": len(waits),
        "skipped": len([r for r in rows if r.get("status") == "skip"]),
        "errors": len([r for r in rows if r.get("status") == "error"]),
        "gated": len(gated),
        "input_tokens": sum(int(r.get("input_tokens") or 0) for r in rows),
        "cached_tokens": sum(int(r.get("cached_tokens") or 0) for r in rows),
        "output_tokens": sum(int(r.get("output_tokens") or 0) for r in rows),
        # 闸门短路省下的量是**估算**（同周期历史中位数），单独列，不并入实际用量
        "saved_input": sum(int(r.get("saved_input") or 0) for r in rows),
        "saved_output": sum(int(r.get("saved_output") or 0) for r in rows),
        "elapsed": round(sum(float(r.get("elapsed") or 0) for r in rows), 1),
    }


# ── 落盘 ──────────────────────────────────────────────────────────────────────


def _save(payload: dict[str, Any]) -> Path:
    SCAN_DIR.mkdir(parents=True, exist_ok=True)
    path = SCAN_DIR / f"{payload['scan_id']}.json"
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    return path


def last_scan_payload() -> dict[str, Any]:
    if not SCAN_DIR.exists():
        return {"found": False}
    files = sorted(SCAN_DIR.glob("*.json"), key=lambda p: p.stat().st_mtime, reverse=True)
    if not files:
        return {"found": False}
    try:
        data = json.loads(files[0].read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        return {"found": False}
    data["found"] = True
    return data


# ── SSE 工厂 ──────────────────────────────────────────────────────────────────


def _sse(event: str, payload: Any) -> str:
    return f"event: {event}\ndata: {json.dumps(payload, ensure_ascii=False)}\n\n"


def _is_cancelled(exc: BaseException) -> bool:
    """上游中断信号：在流式循环里抛 ``CancelledError``。"""
    try:
        from pa_agent.ai.deepseek_client import CancelledError  # type: ignore[import-not-found]

        if isinstance(exc, CancelledError):
            return True
    except Exception:  # noqa: BLE001
        pass
    text = str(exc).lower()
    return "cancel" in text or "取消" in text


def _run_codes(
    codes: list[str],
    *,
    timeframe: str,
    bars: int,
    stance: str,
    alias: str | None,
    workers: int = 1,
    cancel_event: threading.Event | None = None,
    on_item: Any = None,
    profile: str = "624",
    alignment: str = "system",
) -> list[dict[str, Any]]:
    """串行/半并发跑一批代码，返回排序后的行；``on_item(row, rows, done, total)`` 用于推流。

    P3-2 起取消是**真的停**：外部 ``cancel_event`` 置位后会同步置上游 ``CancelToken``，
    正在跑的那一票在下一个流式 chunk 就退出（照常落 partial 记录），不再「跑完当前票」；
    尚未提交的票直接不再提交。
    """
    from pa_agent.util.threading import CancelToken  # type: ignore[import-not-found]

    token = CancelToken()
    stop_watch = threading.Event()

    def _watch() -> None:
        while not stop_watch.is_set():
            if cancel_event is not None and cancel_event.is_set():
                token.set()
                return
            stop_watch.wait(0.2)

    watcher = threading.Thread(target=_watch, name="pa-scan-cancel", daemon=True)
    watcher.start()

    rows: list[dict[str, Any]] = []
    done = 0
    pool_size = max(1, min(int(workers or 1), MAX_WORKERS))
    if profile != "624":
        # 6.16 每票一个子进程；并发留在 1，避免 token 流量与进程调度叠加。
        pool_size = 1
    pending_codes = list(enumerate(codes))

    def _submit(executor: ThreadPoolExecutor, futures: dict[Any, str]) -> None:
        while pending_codes and len(futures) < pool_size:
            if cancel_event is not None and cancel_event.is_set():
                return
            i, code = pending_codes.pop(0)
            futures[
                executor.submit(
                    _scan_one, i, code,
                    timeframe=timeframe, bars=bars, stance=stance, alias=alias,
                    cancel_token=token, cancel_event=cancel_event,
                    profile=profile, alignment=alignment,
                )
            ] = code

    try:
        with ThreadPoolExecutor(max_workers=pool_size) as executor:
            futures: dict[Any, str] = {}
            _submit(executor, futures)
            while futures:
                finished, _ = concurrent.futures.wait(
                    list(futures), return_when=concurrent.futures.FIRST_COMPLETED
                )
                for fut in finished:
                    futures.pop(fut, None)
                    if fut.cancelled():
                        continue
                    try:
                        row = fut.result()
                    except Exception as exc:  # noqa: BLE001 —— 兜底，正常在 _scan_one 里就转成行
                        row = _row(-1, "", status="error", error=str(exc))
                    rows.append(row)
                    done += 1
                    if on_item is not None:
                        on_item(row, sort_rows(rows), done, len(codes))
                if cancel_event is not None and cancel_event.is_set():
                    token.set()
                    for pending in list(futures):
                        pending.cancel()
                    continue
                _submit(executor, futures)
    finally:
        stop_watch.set()
        watcher.join(timeout=1.0)
    return sort_rows(rows)


def _payload(
    *,
    scan_id: str,
    pool: str,
    timeframe: str,
    bars: int,
    stance: str,
    alias: str | None,
    rows: list[dict[str, Any]],
    cancelled: bool = False,
    auto: bool = False,
    resume_from: str = "",
    profile: str = "624",
    alignment: str = "system",
) -> dict[str, Any]:
    summary = summarize(rows)
    summary["cancelled"] = cancelled
    return {
        "scan_id": scan_id,
        "pool": pool,
        "timeframe": timeframe,
        "bars": int(bars),
        "stance": stance,
        "alias": alias or "",
        "profile": profile,
        "alignment": alignment,
        "created_at": datetime.now().isoformat(timespec="seconds"),
        "auto": bool(auto),
        "resume_from": resume_from,
        "stats": summary,
        "rows": rows,
    }


def resume_symbols(scan_id: str = "") -> list[str]:
    """从一次历史扫描里挑出「没成功」的票，用于续跑（P3-4）。"""
    payload: dict[str, Any] | None = None
    if scan_id:
        path = SCAN_DIR / f"{scan_id}.json"
        if path.exists():
            try:
                payload = json.loads(path.read_text(encoding="utf-8"))
            except Exception:  # noqa: BLE001
                payload = None
    else:
        last = last_scan_payload()
        payload = last if last.get("found") else None
    if not payload:
        return []
    out: list[str] = []
    for row in payload.get("rows") or []:
        if row.get("status") != "ok" and row.get("symbol"):
            out.append(str(row["symbol"]))
    return out[:MAX_SYMBOLS]


# ── 收盘后自动任务配置（P2-2） ────────────────────────────────────────────────

CONFIG_PATH = data_paths.CONFIG_DIR / "pa_scan.json"

CONFIG_DEFAULTS: dict[str, Any] = {
    "enabled": False,
    "time": "15:25",
    "pool": "active",
    "symbols": "",
    "limit": 20,
    "timeframe": "1d",
    "bars": 100,
    "stance": "balanced",
    "workers": 1,
    "provider_alias": "",
    "profile": "624",
    "alignment": "system",
}


def load_config() -> dict[str, Any]:
    data = dict(CONFIG_DEFAULTS)
    if CONFIG_PATH.exists():
        try:
            raw = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                for k in CONFIG_DEFAULTS:
                    if k in raw and raw[k] is not None:
                        data[k] = raw[k]
        except Exception:  # noqa: BLE001
            logger.warning("pa_scan.json 解析失败，用默认配置")
    data["enabled"] = bool(data.get("enabled"))
    try:
        data["profile"] = profiles.get_profile(str(data.get("profile") or "624")).id
    except ValueError:
        data["profile"] = "624"
    try:
        data["alignment"] = alignment_policy.normalize_alignment(str(data.get("alignment") or "system"))
    except ValueError:
        data["alignment"] = "system"
    if data["profile"] != "624":
        data["workers"] = 1
    return data


def save_config(**updates: Any) -> dict[str, Any]:
    data = load_config()
    for key, value in updates.items():
        if key in CONFIG_DEFAULTS and value is not None:
            data[key] = value
    data["enabled"] = bool(data.get("enabled"))
    try:
        data["profile"] = profiles.get_profile(str(data.get("profile") or "624")).id
    except ValueError:
        data["profile"] = "624"
    try:
        data["alignment"] = alignment_policy.normalize_alignment(str(data.get("alignment") or "system"))
    except ValueError:
        data["alignment"] = "system"
    if data["profile"] != "624":
        data["workers"] = 1
    CONFIG_PATH.parent.mkdir(parents=True, exist_ok=True)
    tmp = CONFIG_PATH.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(CONFIG_PATH)
    return data


def config_payload() -> dict[str, Any]:
    data = load_config()
    return {
        "config": data,
        "pools": [{"value": k, "label": v} for k, v in POOLS.items()],
        "resume_available": last_scan_payload().get("scan_id", ""),
    }


def _default_alias() -> str | None:
    try:
        from . import prefs

        return prefs.provider_alias() or None
    except Exception:  # noqa: BLE001
        return None


def run_scan_sync(
    *,
    pool: str | None = None,
    symbols: str = "",
    limit: int | None = None,
    timeframe: str | None = None,
    bars: int | None = None,
    stance: str | None = None,
    alias: str | None = None,
    workers: int | None = None,
    resume: str = "",
    auto: bool = False,
    profile: str | None = None,
    alignment: str | None = None,
) -> dict[str, Any]:
    """同步跑一次扫描并落盘（供 ``scheduler.py`` 收盘后任务调用）。

    不传的参数从 ``agent_config/pa_scan.json`` 读；``resume`` 传 scan_id 时只跑该次未成功的票。
    """
    cfg = load_config()
    pool = (pool or cfg["pool"]).strip() or "manual"
    tf = normalize_timeframe(timeframe or cfg["timeframe"])
    if tf not in TIMEFRAMES:
        raise DataFeedError(f"不支持的周期: {timeframe or cfg['timeframe']}")
    n_bars = int(bars if bars is not None else cfg["bars"])
    use_stance = stance or str(cfg["stance"])
    use_workers = int(workers if workers is not None else cfg["workers"])
    use_alias = alias if alias is not None else (str(cfg.get("provider_alias") or "") or _default_alias())
    use_profile = profiles.get_profile(str(profile or cfg.get("profile") or "624")).id
    use_alignment = alignment_policy.normalize_alignment(str(alignment or cfg.get("alignment") or "system"))
    if use_profile != "624":
        use_workers = 1

    if resume:
        codes = resume_symbols(resume)
    elif pool == "manual":
        codes = parse_symbols(symbols or str(cfg.get("symbols") or ""))
    else:
        codes = pool_symbols(pool, int(limit if limit is not None else cfg["limit"]))
    if not codes:
        raise DataFeedError("股票池为空：手动模式请填代码（自动任务请点「保存为自动任务」一并存下来），或换一个股票池")

    scan_id = datetime.now().strftime("%Y-%m-%d_%H-%M-%S")
    rows = _run_codes(
        codes,
        timeframe=tf,
        bars=n_bars,
        stance=use_stance,
        alias=use_alias,
        workers=use_workers,
        profile=use_profile,
        alignment=use_alignment,
    )
    payload = _payload(
        scan_id=scan_id,
        pool=pool,
        timeframe=tf,
        bars=n_bars,
        stance=use_stance,
        alias=use_alias,
        rows=rows,
        auto=auto,
        resume_from=resume,
        profile=use_profile,
        alignment=use_alignment,
    )
    _save(payload)
    return payload


# ── SSE 工厂 ──────────────────────────────────────────────────────────────────


def _sse(event: str, payload: Any) -> str:
    return f"event: {event}\ndata: {json.dumps(payload, ensure_ascii=False)}\n\n"


def scan_stream(
    *,
    pool: str = "manual",
    symbols: str = "",
    limit: int = DEFAULT_LIMIT,
    timeframe: str = "1d",
    bars: int = 100,
    stance: str = "balanced",
    alias: str | None = None,
    workers: int = 1,
    resume: str = "",
    profile: str = "624",
    alignment: str = "system",
) -> AsyncIterator[str]:
    """扫描任务 → SSE 异步生成器。

    事件：``start``（含解析后的代码列表）→ 每票 ``item`` → ``progress`` →
    ``summary`` → ``done``；无法启动时先 ``error`` 再 ``done``。
    """
    return _stream_scan(
        pool=pool,
        symbols=symbols,
        limit=limit,
        timeframe=timeframe,
        bars=bars,
        stance=stance,
        alias=alias,
        workers=workers,
        resume=resume,
        profile=profile,
        alignment=alignment,
    )


async def _stream_scan(
    *,
    pool: str,
    symbols: str,
    limit: int,
    timeframe: str,
    bars: int,
    stance: str,
    alias: str | None,
    workers: int,
    resume: str = "",
    profile: str = "624",
    alignment: str = "system",
) -> AsyncIterator[str]:
    loop = asyncio.get_running_loop()
    queue: asyncio.Queue[tuple[str, Any] | None] = asyncio.Queue()
    cancel_event = threading.Event()
    started = time.time()
    profile = profiles.get_profile(profile).id
    alignment = alignment_policy.normalize_alignment(alignment)
    if profile != "624":
        workers = 1

    def push(event: str, payload: Any) -> None:
        loop.call_soon_threadsafe(queue.put_nowait, (event, payload))

    def finish() -> None:
        loop.call_soon_threadsafe(queue.put_nowait, None)

    def work() -> None:
        try:
            tf = normalize_timeframe(timeframe)
            if tf not in TIMEFRAMES:
                push("error", {"message": f"不支持的周期: {timeframe}"})
                return
            if resume:
                codes = resume_symbols(resume)
            elif (pool or "manual") == "manual":
                codes = parse_symbols(symbols)
            else:
                codes = pool_symbols(pool, limit)
            if not codes:
                push("error", {"message": "股票池为空：手动模式下请填代码，或换一个股票池（续跑时可能上次已全部成功）"})
                return

            scan_id = datetime.now().strftime("%Y-%m-%d_%H-%M-%S")
            push(
                "start",
                {
                    "scan_id": scan_id,
                    "pool": pool,
                    "timeframe": tf,
                    "bars": int(bars),
                    "stance": stance,
                    "workers": workers,
                    "profile": profile,
                    "alignment": alignment,
                    "resume_from": resume,
                    "symbols": codes,
                    "total": len(codes),
                },
            )

            def on_item(row: dict[str, Any], ordered: list[dict[str, Any]], done: int, total: int) -> None:
                # 审核项 P2-9：原来每条 item 都把整份 ordered 推一遍（120 票 ≈3.9MB 明文，
                # SSE 不走 gzip）。只推这一条，前端按 symbol 追加；全量在 summary 里给一次。
                push("item", {"row": row, "done": done, "total": total})
                push(
                    "progress",
                    {"done": done, "total": total, "elapsed": round(time.time() - started, 1)},
                )

            rows = _run_codes(
                codes,
                timeframe=tf,
                bars=int(bars),
                stance=stance,
                alias=alias,
                workers=workers,
                cancel_event=cancel_event,
                on_item=on_item,
                profile=profile,
                alignment=alignment,
            )
            payload = _payload(
                scan_id=scan_id,
                pool=pool,
                timeframe=tf,
                bars=int(bars),
                stance=stance,
                alias=alias,
                rows=rows,
                cancelled=cancel_event.is_set(),
                resume_from=resume,
                profile=profile,
                alignment=alignment,
            )
            push("summary", {"rows": rows, "stats": payload["stats"], "profile": profile})
            try:
                _save(payload)
            except Exception:  # noqa: BLE001
                logger.exception("扫描结果落盘失败")
            push("done", {"scan_id": scan_id, "elapsed": round(time.time() - started, 1)})
        except Exception as exc:  # noqa: BLE001
            logger.exception("扫描任务异常")
            push("error", {"message": str(exc)})
            # 审核项 M6：错误分支以前不发 done，前端靠 done 收尾，
            # 于是扫描面板一直停在「运行中」，用户只能刷新页面。
            push(
                "done",
                {
                    "scan_id": scan_id,
                    "elapsed": round(time.time() - started, 1),
                    "failed": True,
                },
            )
        finally:
            finish()

    thread = threading.Thread(target=work, name="pa-scan", daemon=True)
    thread.start()
    try:
        while True:
            item = await queue.get()
            if item is None:
                break
            event, payload = item
            yield _sse(event, payload)
    finally:
        cancel_event.set()

