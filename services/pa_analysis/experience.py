# -*- coding: utf-8 -*-
"""P1-1 经验库：把已结案的历史分析变成「档案案例」。

上游 ``ExperienceReader`` 是只读的：它按
``experience/<周期位置>/{success_cases,failure_cases}/<时间戳>_<代码>_<周期>.json``
找案例，按文件名时间戳取最近 5 条，再按「方向一致 +2 / 形态重合 +1」排序取前 N 条，
渲染成 ``## 经验库(最近案例,供参考)`` 塞进阶段二提示词。

它自己不生产案例，本模块负责生产：

* **只用已经结案的记录**：``terminal.outcome == "trade"`` 且有入场/止损/TP1 数值；
* **用之后的真实日 K 结算**（规则与 ``scripts/pa_replay.py`` 完全一致，见下方注释）；
* **赚了 → success_cases，亏了 → failure_cases，没成交/不下单 → 不入库**
  （「不下单」没有可度量结果，硬塞进成功或失败都是编故事）；
* **完全离线，0 token**：只读 ``records/*.json`` + PostgreSQL。

案例 content 里的键名要和上游的打分逻辑对齐：``direction`` 与
``detected_patterns`` 是 ``read_for_stage2`` 排序用的，必须保留这两个键名。
"""
from __future__ import annotations

import json
import logging
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, Iterable

logger = logging.getLogger(__name__)

# 结算规则（与 scripts/pa_replay.py 保持一致，改动请两边同步）
FILL_WAIT_DAYS = 3      # 限价/突破单最多等几天成交
DEFAULT_HORIZON = 5     # 成交后最多追几天
DEFAULT_HORIZON_DAYS_TRIM = 3  # 记录太新（之后不足 horizon 根）时跳过

_REQUIRED_STATES = ("spike", "micro_channel", "tight_channel", "normal_channel",
                    "broad_channel", "trending_tr", "trading_range", "extreme_tr")


# --------------------------------------------------------------------- 记录读取
def _records_dir(records_dir: Path | str | None) -> Path:
    from . import RECORDS_DIR

    return Path(records_dir or RECORDS_DIR)


def _iter_records(records_dir: Path) -> Iterable[tuple[Path, dict[str, Any]]]:
    for path in sorted(records_dir.glob("*.json")):
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except Exception as exc:  # noqa: BLE001 - 单条坏文件不该中断整体构建
            logger.warning("skip unreadable record %s: %s", path.name, exc)
            continue
        if isinstance(raw, dict):
            yield path, raw


def _side_view(raw: dict[str, Any]) -> dict[str, Any]:
    """把记录压成结算需要的几个数字（字段形状同 runner.record_to_view）。"""
    s1 = raw.get("stage1_diagnosis") or {}
    s2 = raw.get("stage2_decision") or {}
    dec = (s2.get("decision") or {}) if isinstance(s2.get("decision"), dict) else {}
    terminal = s2.get("terminal") or {}
    meta = raw.get("meta") or {}

    def num(v: Any) -> float:
        try:
            return float(v)
        except Exception:  # noqa: BLE001
            return 0.0

    return {
        "symbol": meta.get("symbol") or raw.get("symbol") or "",
        "timeframe": meta.get("timeframe") or raw.get("timeframe") or "1d",
        "cycle_position": s1.get("cycle_position") or "",
        "alternative_cycle_position": s1.get("alternative_cycle_position") or "",
        "direction": s1.get("direction") or "",
        "detected_patterns": s1.get("detected_patterns") or [],
        "diagnosis_confidence": num(s1.get("diagnosis_confidence")),
        "order_type": dec.get("order_type") or s2.get("order_type") or "",
        "order_direction": dec.get("order_direction") or s2.get("order_direction") or "",
        "entry": num(dec.get("entry_price") if dec.get("entry_price") is not None else s2.get("entry_price")),
        "stop": num(dec.get("stop_loss_price") if dec.get("stop_loss_price") is not None else s2.get("stop_loss_price")),
        "tp1": num(dec.get("take_profit_price") if dec.get("take_profit_price") is not None else s2.get("take_profit_price")),
        "trade_confidence": num(dec.get("trade_confidence") if dec.get("trade_confidence") is not None else s2.get("trade_confidence")),
        "terminal_outcome": terminal.get("outcome") or "",
        "terminal_label": terminal.get("label") or "",
        "reasoning": str(dec.get("reasoning") or "")[:600],
    }


def _record_day(raw: dict[str, Any], view: dict[str, Any]) -> date | None:
    """记录代表的交易日：优先 meta.timestamp_local_ms（含 +8h 的墙钟）。"""
    meta = raw.get("meta") or {}
    ts = meta.get("timestamp_local_ms")
    if isinstance(ts, (int, float)) and ts > 0:
        return datetime.utcfromtimestamp(float(ts) / 1000.0).date()
    klines = raw.get("kline_data") or []
    if klines:
        ts0 = klines[0].get("ts_open")
        if isinstance(ts0, (int, float)) and ts0 > 0:
            return datetime.utcfromtimestamp(float(ts0) / 1000.0).date()
    return None


def _record_id(raw: dict[str, Any], path: Path | None) -> str:
    meta = raw.get("meta") or {}
    rid = str(meta.get("record_id") or "").strip()
    if rid:
        return rid
    return path.stem if path is not None else ""


def _is_historical(raw: dict[str, Any]) -> bool:
    meta = raw.get("meta") or {}
    return bool(meta.get("as_of") or raw.get("as_of") or raw.get("historical"))


# --------------------------------------------------------------------- 未来 K 线
def _pg_rows(symbol: str, *, after: date, limit: int) -> list[dict[str, Any]]:
    import psycopg2

    from .datafeed import _db_config

    cfg = _db_config()
    sql = """
        SELECT trade_date, open_price, high_price, low_price, close_price
        FROM trade_stock_daily
        WHERE stock_code = %s AND trade_date > %s
        ORDER BY trade_date ASC
        LIMIT %s
    """
    with psycopg2.connect(**cfg) as conn, conn.cursor() as cur:
        cur.execute(sql, (symbol, after, limit))
        rows = cur.fetchall()
    out: list[dict[str, Any]] = []
    for r in rows:
        out.append({
            "trade_date": r[0],
            "open": float(r[1] or 0),
            "high": float(r[2] or 0),
            "low": float(r[3] or 0),
            "close": float(r[4] or 0),
        })
    return out


# --------------------------------------------------------------------- 结算
def settle(view: dict[str, Any], *, symbol: str, as_of: date,
           horizon: int = DEFAULT_HORIZON) -> dict[str, Any]:
    """用之后 horizon 根真实日 K 结算一笔已下的单。

    returns dict with: status(filled|not_filled|bad_numbers|no_future),
    result(target|stopped|open), r, days_held, fill_price
    """
    order_type = str(view.get("order_type") or "")
    direction = str(view.get("order_direction") or "")
    entry, stop, tp1 = view.get("entry") or 0.0, view.get("stop") or 0.0, view.get("tp1") or 0.0
    if not (entry > 0 and stop > 0 and tp1 > 0):
        return {"status": "bad_numbers", "result": "", "r": 0.0, "days_held": 0}

    bars = _pg_rows(symbol, after=as_of, limit=max(horizon, FILL_WAIT_DAYS + horizon))
    if not bars:
        return {"status": "no_future", "result": "", "r": 0.0, "days_held": 0,
                "future_bars": 0, "complete": False}

    is_long = "多" in direction or direction.lower() in ("long", "buy", "bullish")
    risk = abs(entry - stop)
    if risk <= 1e-9:
        return {"status": "bad_numbers", "result": "", "r": 0.0, "days_held": 0,
                "future_bars": len(bars), "complete": False}

    fill_idx: int | None = None
    fill_price = entry
    for i, b in enumerate(bars[:FILL_WAIT_DAYS]):
        if "市价" in order_type:
            fill_idx, fill_price = i, b["open"] or entry
            break
        if "限价" in order_type or "突破" in order_type or not order_type:
            if "突破" in order_type:
                touched = (is_long and b["high"] >= entry) or (not is_long and b["low"] <= entry)
            else:
                touched = (is_long and b["low"] <= entry) or (not is_long and b["high"] >= entry)
            if touched:
                fill_idx = i
                break
    if fill_idx is None:
        # 未来根数不足 FILL_WAIT_DAYS 时，不能断言「没成交」，只能算数据不够
        if len(bars) < FILL_WAIT_DAYS:
            return {"status": "no_future", "result": "", "r": 0.0, "days_held": 0,
                    "future_bars": len(bars), "complete": False}
        return {"status": "not_filled", "result": "", "r": 0.0, "days_held": 0,
                "future_bars": len(bars), "complete": True}

    for i in range(fill_idx, min(len(bars), fill_idx + horizon)):
        b = bars[i]
        hit_sl = (b["low"] <= stop) if is_long else (b["high"] >= stop)
        hit_tp = (b["high"] >= tp1) if is_long else (b["low"] <= tp1)
        if hit_sl:   # 同根都触及时按先止损（与回放脚本一致，宁可低估）
            return {"status": "filled", "result": "stopped", "r": -1.0,
                    "days_held": i - fill_idx + 1, "fill_price": fill_price,
                    "future_bars": len(bars), "complete": True}
        if hit_tp:
            r = abs(tp1 - fill_price) / risk
            return {"status": "filled", "result": "target", "r": round(r, 2),
                    "days_held": i - fill_idx + 1, "fill_price": fill_price,
                    "future_bars": len(bars), "complete": True}

    last = bars[min(len(bars), fill_idx + horizon) - 1]
    r = ((last["close"] - fill_price) if is_long else (fill_price - last["close"])) / risk
    complete = len(bars) >= fill_idx + horizon
    return {"status": "filled", "result": "open", "r": round(r, 2),
            "days_held": horizon, "fill_price": fill_price,
            "future_bars": len(bars), "complete": complete}


# --------------------------------------------------------------------- 案例内容
def _trim_patterns(patterns: Any, limit: int = 3) -> list[str]:
    if not isinstance(patterns, list):
        return []
    out = [str(p).strip() for p in patterns if str(p).strip()]
    return out[:limit]


def _lesson(view: dict[str, Any], settled: dict[str, Any]) -> str:
    """一句人话，控制在 ~40 字内（经验库每条被截到 400 字符）。"""
    danger = view.get("stop") and view.get("entry")
    stop_pct = 0.0
    if danger:
        stop_pct = abs(float(view["entry"]) - float(view["stop"])) / max(float(view["entry"]), 1e-9) * 100
    result = settled.get("result")
    if result == "target":
        return f"顺势入场后在 {settled.get('days_held')} 根内到 TP1"
    if result == "stopped":
        return f"止损距 {stop_pct:.1f}%，{settled.get('days_held')} 根内被打掉"
    return f"到期未结，浮动 {settled.get('r')}R"


def build_case(*, view: dict[str, Any], settled: dict[str, Any], record_id: str,
               day: date) -> dict[str, Any]:
    """组装一条能被上游渲染/打分的最小案例（键数控制在 ~12 个）。"""
    return {
        "symbol": view.get("symbol") or "",
        "tf": view.get("timeframe") or "1d",
        "date": day.isoformat(),
        "cycle_position": view.get("cycle_position") or "",
        "direction": view.get("direction") or "",
        "detected_patterns": _trim_patterns(view.get("detected_patterns")),
        "order_type": view.get("order_type") or "",
        "order_direction": view.get("order_direction") or "",
        "entry": round(float(view.get("entry") or 0), 2),
        "stop": round(float(view.get("stop") or 0), 2),
        "tp1": round(float(view.get("tp1") or 0), 2),
        "confidence": int(view.get("trade_confidence") or 0),
        "outcome": settled.get("result") or "",
        "r": settled.get("r") or 0.0,
        "days": int(settled.get("days_held") or 0),
        "lesson": _lesson(view, settled),
        "record_id": record_id,
    }


# --------------------------------------------------------------------- 落盘
def _case_dir(cycle_position: str, kind: str) -> Path:
    from . import EXPERIENCE_DIR

    sub = "success_cases" if kind == "success" else "failure_cases"
    path = Path(EXPERIENCE_DIR) / cycle_position / sub
    path.mkdir(parents=True, exist_ok=True)
    return path


def _case_filename(record_id: str, view: dict[str, Any]) -> str:
    """上游用正则 ``YYYY-MM-DD_HH-MM-SS`` 从文件名取时间戳，record_id 正好带这段前缀。"""
    rid = record_id.strip()
    if not rid:
        rid = f"{datetime.now():%Y-%m-%d_%H-%M-%S}_{view.get('symbol')}_{view.get('timeframe')}"
    return f"{rid}.json"


def build(*, records_dir: Path | str | None = None, horizon: int = DEFAULT_HORIZON,
          dry_run: bool = False, limit: int = 0) -> dict[str, Any]:
    """扫描记录 → 结算 → 写案例。返回统计。

    完全不调用大模型：只读 records/*.json 与 PostgreSQL 日 K。
    """
    base = _records_dir(records_dir)
    stats = {"scanned": 0, "trades": 0, "success": 0, "failure": 0, "skipped": 0,
             "not_filled": 0, "bad_numbers": 0, "no_future": 0, "written": 0,
             "by_state": {}, "dry_run": bool(dry_run)}
    written = 0
    for path, raw in _iter_records(base):
        stats["scanned"] += 1
        if limit and stats["scanned"] > limit:
            break
        if _is_historical(raw):
            continue
        view = _side_view(raw)
        if str(view.get("terminal_outcome") or "") != "trade":
            continue
        stats["trades"] += 1
        day = _record_day(raw, view)
        if day is None:
            stats["skipped"] += 1
            continue
        settled = settle(view, symbol=str(view["symbol"]), as_of=day, horizon=horizon)
        status = settled.get("status")
        if status == "not_filled":
            stats["not_filled"] += 1
            continue
        if status == "bad_numbers":
            stats["bad_numbers"] += 1
            continue
        if status == "no_future":
            stats["no_future"] += 1
            continue
        if not settled.get("complete") and settled.get("result") != "open":
            stats["skipped"] += 1
            continue
        r = float(settled.get("r") or 0.0)
        if status != "filled" or abs(r) < 1e-9:
            stats["skipped"] += 1
            continue
        kind = "success" if r > 0 else "failure"
        stats[kind] += 1
        state = str(view.get("cycle_position") or "unknown") or "unknown"
        bucket = stats["by_state"].setdefault(state, {"success": 0, "failure": 0})
        bucket[kind] += 1
        if dry_run:
            continue
        rid = _record_id(raw, path)
        payload = build_case(view=view, settled=settled, record_id=rid, day=day)
        target = _case_dir(state, kind) / _case_filename(rid, view)
        try:
            target.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
                              encoding="utf-8")
            written += 1
        except OSError as exc:
            logger.warning("write case failed %s: %s", target, exc)
    stats["written"] = written
    return stats


def clear() -> int:
    """清空经验库（保留目录结构与 .gitkeep）。"""
    from . import EXPERIENCE_DIR

    removed = 0
    for path in Path(EXPERIENCE_DIR).rglob("*.json"):
        try:
            path.unlink()
            removed += 1
        except OSError:
            pass
    return removed


# --------------------------------------------------------------------- 状态
def status() -> dict[str, Any]:
    """经验库现状：每个周期位置各有多少条，够不够开注入。"""
    from . import EXPERIENCE_DIR

    root = Path(EXPERIENCE_DIR)
    by_state: dict[str, dict[str, int]] = {}
    for state_dir in sorted(p for p in root.iterdir() if p.is_dir()):
        succ = len(list((state_dir / "success_cases").glob("*.json"))) if (state_dir / "success_cases").is_dir() else 0
        fail = len(list((state_dir / "failure_cases").glob("*.json"))) if (state_dir / "failure_cases").is_dir() else 0
        if succ or fail:
            by_state[state_dir.name] = {"success": succ, "failure": fail, "total": succ + fail}
    total = sum(v["total"] for v in by_state.values())
    ready_states = [k for k, v in by_state.items() if v["total"] >= MIN_CASES_PER_STATE]
    return {
        "root": str(root),
        "total": total,
        "by_state": by_state,
        "min_cases_per_state": MIN_CASES_PER_STATE,
        "ready_states": ready_states,
        "ready": bool(ready_states),
        "states": list(_REQUIRED_STATES),
    }


MIN_CASES_PER_STATE = 5   # 同一周期位置至少 5 条才认为「有统计意义」，才允许注入


class GatedExperienceReader:
    """在只读的 ``ExperienceReader`` 外面加一道「样本够不够」的闸。

    为什么不改上游：``ExperienceReader`` 是只读组件，``read_for_stage2`` 只要库里
    有 1 条就会返回 1 条。3 条案例的「经验」不是经验，是噪声——样本量不足时
    宁可一条都不给，也不要让模型拿着两条特例去改判断。
    """

    def __init__(self, base: Any, *, min_cases: int = MIN_CASES_PER_STATE) -> None:
        self._base = base
        self._min = int(min_cases)

    # -- 计数 ---------------------------------------------------------
    @staticmethod
    def _count(cycle_position: str) -> int:
        from . import EXPERIENCE_DIR

        root = Path(EXPERIENCE_DIR) / str(cycle_position or "")
        n = 0
        for sub in ("success_cases", "failure_cases"):
            d = root / sub
            if d.is_dir():
                n += len(list(d.glob("*.json")))
        return n

    def count(self, cycle_position: str) -> int:
        return self._count(cycle_position)

    def read_top5(self, cycle_position: str) -> list[Any]:
        if self._count(cycle_position) < self._min:
            return []
        return self._base.read_top5(cycle_position)

    def read_for_stage2(self, cycle_position: str, **kwargs: Any) -> list[Any]:
        if self._count(cycle_position) < self._min:
            logger.info("experience: %s 只有 %d 条案例（<%d），本次不注入",
                        cycle_position, self._count(cycle_position), self._min)
            return []
        return self._base.read_for_stage2(cycle_position, **kwargs)


def enabled_states() -> list[str]:
    st = status()
    return list(st["ready_states"])


__all__ = [
    "FILL_WAIT_DAYS", "DEFAULT_HORIZON", "MIN_CASES_PER_STATE",
    "settle", "build_case", "build", "clear", "status", "enabled_states",
    "GatedExperienceReader",
]
