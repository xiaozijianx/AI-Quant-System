# -*- coding: utf-8 -*-
"""P2-4 历史回放：拿第二天的真实走势给这套分析当裁判。

每个「案例」= 一个交易日 + 一只票：用当日收盘视角（as_of=该交易日）重建帧，
跑一次完整两阶段分析（真实模型，无 SSE），再用**之后几天的真实 K 线**结算：

* 决策为交易（限价 / 市价 / 突破）→ 次日能否成交、先到 TP1 还是先到止损、多少 R
* 决策为不下单 / 等待 → 记次日涨跌与之后 N 天的最大有利/不利幅度（看它躲得对不对）

设计要点
--------
* **可断点续跑**：每个案例落 `outputs/pa_replay/cases/<日期>_<代码>.json`，已存在就跳过。
* **不重复花钱**：`--dry-run` 只列网格；`--limit` 只跑前 N 个。
* 保守结算：同一根 K 线里止损与止盈都触及时，按**先止损**处理。
* 限价单未成交 = 没做这笔交易（记 `filled=false`），不算亏损也不算盈利。

用法
----
    python scripts/pa_replay.py --dry-run
    python scripts/pa_replay.py --days 2 --stocks 600519.SH,000001.SZ     # 试点
    python scripts/pa_replay.py                                           # 全量（20 日 × 5 票）
"""
from __future__ import annotations

import argparse
import json
import sys
import time
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

OUT_DIR = ROOT / "outputs" / "pa_replay"
CASES_DIR = OUT_DIR / "cases"

DEFAULT_STOCKS = ["600519.SH", "000001.SZ", "300750.SZ", "601326.SH", "002594.SZ"]
DEFAULT_DAYS = 20
DEFAULT_BARS = 100
DEFAULT_HORIZON = 5          # 成交后最多追几天
FILL_WAIT_DAYS = 3           # 限价/突破单最多等几天成交（日线上回调入场常需 2-3 天）


# ---------------------------------------------------------------- 数据
def _pg_rows(symbol: str, *, after: date, limit: int) -> list[dict[str, Any]]:
    """取 after 之后的日 K（旧→新），用于结算。"""
    from services.pa_analysis.datafeed import _db_config

    import psycopg2
    from psycopg2.extras import RealDictCursor

    sql = """
        SELECT trade_date, open_price, high_price, low_price, close_price
        FROM trade_stock_daily
        WHERE stock_code = %s AND trade_date > %s
        ORDER BY trade_date ASC
        LIMIT %s
    """
    conn = psycopg2.connect(connect_timeout=5, **_db_config())
    try:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute(sql, (symbol, after, int(limit)))
            return [dict(r) for r in cur.fetchall()]
    finally:
        conn.close()


def _recent_trading_days(n: int, *, skip_recent: int = 0, horizon: int = DEFAULT_HORIZON,
                         end: date | None = None) -> list[date]:
    """取 n 个**可结算**的交易日。

    ``skip_recent``：跳过最后几个交易日（它们之后没有足够 K 线结算）。
    默认按 ``horizon + FILL_WAIT_DAYS + 1`` 自动推算。
    ``end``：窗口最后一个交易日（用于样本外回放，例如 ``--end 2026-08-28``）；
    传了就按该日倒推，并校验它之后仍有足够的交易日用于结算。
    """
    from services.pa_analysis.trading_calendar import trading_days

    today = date.today()
    need_after = int(horizon) + FILL_WAIT_DAYS + 1

    if end is not None:
        days = trading_days(end - timedelta(days=int(n * 3) + 40), end)
        after = trading_days(end + timedelta(days=1), today)
        if len(after) < need_after:
            raise SystemExit(
                f"--end {end} 太新：之后只有 {len(after)} 个交易日，"
                f"结算需要 {need_after} 个（horizon {horizon} + 等成交 {FILL_WAIT_DAYS} + 1）"
            )
        return days[-int(n):]

    if skip_recent <= 0:
        skip_recent = need_after
    days = trading_days(today - timedelta(days=int((n + skip_recent) * 3) + 40), today)
    usable = days[:-skip_recent] if len(days) > skip_recent else days
    return usable[-int(n):]


# ---------------------------------------------------------------- 结算
def _num(v: Any) -> float:
    try:
        return float(v)
    except (TypeError, ValueError):
        return 0.0


def _settle(view: dict[str, Any], symbol: str, as_of: date, horizon: int) -> dict[str, Any]:
    """按之后 horizon 天的真实 K 线结算一次决策。"""
    s2 = view.get("stage2") or {}
    eq = view.get("equation") or {}
    order_type = str(s2.get("order_type") or "")
    outcome = str(s2.get("terminal_outcome") or "")
    direction = str(s2.get("order_direction") or "")

    bars = _pg_rows(symbol, after=as_of, limit=max(horizon, FILL_WAIT_DAYS + horizon))
    base = {
        "order_type": order_type,
        "order_direction": direction,
        "terminal_outcome": outcome,
        "entry": eq.get("entry"),
        "stop": eq.get("stop"),
        "tp1": eq.get("tp1"),
        "rr": eq.get("rr"),
        "next_bars": [
            {"date": str(b["trade_date"]), "o": _num(b["open_price"]), "h": _num(b["high_price"]),
             "l": _num(b["low_price"]), "c": _num(b["close_price"])}
            for b in bars
        ],
    }
    if not bars:
        return {**base, "status": "no_future", "reason": "之后没有交易日数据"}

    nxt = bars[0]
    next_ret = (_num(nxt["close_price"]) / _num(nxt["open_price"]) - 1.0) * 100 if _num(nxt["open_price"]) else 0.0
    base["next_day_return_pct"] = round(next_ret, 2)

    # 不下单：只记录「它躲开/错过了多少」
    if outcome != "trade" or not eq:
        lo = min(_num(b["low_price"]) for b in bars)
        hi = max(_num(b["high_price"]) for b in bars)
        base.update({
            "status": "no_trade",
            "future_min": lo,
            "future_max": hi,
            "future_range_pct": round((hi / lo - 1.0) * 100, 2) if lo else 0.0,
            "settled": True,
        })
        return base

    entry, stop, tp1 = _num(eq.get("entry")), _num(eq.get("stop")), _num(eq.get("tp1"))
    if not (entry > 0 and stop > 0 and tp1 > 0):
        return {**base, "status": "bad_numbers", "reason": "入场/止损/止盈缺失或非正"}
    is_long = "多" in direction or direction.lower() in ("long", "buy", "bullish")
    risk = abs(entry - stop)
    if risk <= 1e-9:
        return {**base, "status": "bad_numbers", "reason": "风险距离为 0"}

    # 1) 成交判定
    fill_idx, fill_price = None, entry
    for i, b in enumerate(bars[:FILL_WAIT_DAYS]):
        o, h, l = _num(b["open_price"]), _num(b["high_price"]), _num(b["low_price"])
        if "市价" in order_type:
            fill_idx, fill_price = i, o
            break
        if "限价" in order_type:
            if (is_long and l <= entry) or (not is_long and h >= entry):
                fill_idx = i
                break
        elif "突破" in order_type:
            if (is_long and h >= entry) or (not is_long and l <= entry):
                fill_idx = i
                break
        else:  # 未知类型按限价处理
            if (is_long and l <= entry) or (not is_long and h >= entry):
                fill_idx = i
                break
    if fill_idx is None:
        return {**base, "status": "not_filled", "settled": True,
                "reason": f"{FILL_WAIT_DAYS} 个交易日内未触及入场价"}

    # 2) 逐日结算（同一根同时触及止损与止盈 → 按先止损，保守）
    for i in range(fill_idx, min(len(bars), fill_idx + horizon)):
        b = bars[i]
        h, l = _num(b["high_price"]), _num(b["low_price"])
        hit_sl = (l <= stop) if is_long else (h >= stop)
        hit_tp = (h >= tp1) if is_long else (l <= tp1)
        if hit_sl:
            return {**base, "status": "stopped", "filled": True, "fill_day": int(i),
                    "fill_price": fill_price, "r": -1.0, "days_held": i - fill_idx + 1,
                    "note": "同根同时触及时按先止损", "settled": True}
        if hit_tp:
            r = abs(tp1 - fill_price) / risk
            return {**base, "status": "target", "filled": True, "fill_day": int(i),
                    "fill_price": fill_price, "r": round(r, 2), "days_held": i - fill_idx + 1,
                    "settled": True}

    # 3) 到了 horizon 仍未结 → 按最后收盘浮动盈亏
    last = bars[min(len(bars), fill_idx + horizon) - 1]
    c = _num(last["close_price"])
    r = ((c - fill_price) if is_long else (fill_price - c)) / risk
    return {**base, "status": "open", "filled": True, "fill_day": fill_idx,
            "fill_price": fill_price, "r": round(r, 2), "days_held": horizon, "settled": True}


# ---------------------------------------------------------------- 单个案例
def _run_case(symbol: str, day: date, *, bars: int, horizon: int, stance: str,
              provider: str | None = None, records_dir: Path | None = None) -> dict[str, Any]:
    from services.pa_analysis.datafeed import DataFeedError, build_frame, frame_summary
    from services.pa_analysis.runner import PARunner

    started = time.time()
    try:
        frame = build_frame(symbol, "1d", bars, as_of=day)
    except DataFeedError as exc:
        return {"symbol": symbol, "day": str(day), "status": "skipped",
                "reason": str(exc), "elapsed": round(time.time() - started, 1)}
    except Exception as exc:  # noqa: BLE001
        return {"symbol": symbol, "day": str(day), "status": "error",
                "reason": f"{type(exc).__name__}: {exc}", "elapsed": round(time.time() - started, 1)}

    runner = PARunner(bar_count=bars, stance=stance, provider_alias=provider,
                      records_dir=records_dir)
    try:
        res = runner.analyze(frame, mode="full", as_of=str(day))
    except Exception as exc:  # noqa: BLE001
        return {"symbol": symbol, "day": str(day), "status": "error",
                "reason": f"{type(exc).__name__}: {exc}", "elapsed": round(time.time() - started, 1)}

    view = res.view or {}
    usage = view.get("usage") or {}
    case = {
        "symbol": symbol,
        "day": str(day),
        "status": "ok",
        "record_id": view.get("record_id"),
        "snapshot": frame_summary(frame),
        "usage": usage,
        "elapsed": round(time.time() - started, 1),
        "stage1": {
            "cycle_position": (view.get("stage1") or {}).get("cycle_position"),
            "direction": (view.get("stage1") or {}).get("direction"),
            "gate_result": (view.get("stage1") or {}).get("gate_result"),
            "diagnosis_confidence": (view.get("stage1") or {}).get("diagnosis_confidence"),
            "patterns": (view.get("stage1") or {}).get("detected_patterns"),
        },
        "stage2": {
            "order_type": (view.get("stage2") or {}).get("order_type"),
            "order_direction": (view.get("stage2") or {}).get("order_direction"),
            "terminal_outcome": (view.get("stage2") or {}).get("terminal_outcome"),
            "trade_confidence": (view.get("stage2") or {}).get("trade_confidence"),
            "confidence_tag": (view.get("stage2") or {}).get("confidence_tag"),
            "entry": (view.get("equation") or {}).get("entry"),
            "stop": (view.get("equation") or {}).get("stop"),
            "tp1": (view.get("equation") or {}).get("tp1"),
            "rr": (view.get("equation") or {}).get("rr"),
        },
        "exception": view.get("exception"),
        "policy": view.get("policy") or {},
    }
    case["settlement"] = _settle(view, symbol, day, horizon)
    return case


# ---------------------------------------------------------------- 汇总
def _aggregate(cases: list[dict[str, Any]]) -> dict[str, Any]:
    ok = [c for c in cases if c.get("status") == "ok"]
    trades = [c for c in ok if (c.get("settlement") or {}).get("filled")]
    stops = [c for c in trades if (c["settlement"] or {}).get("status") == "stopped"]
    targets = [c for c in trades if (c["settlement"] or {}).get("status") == "target"]
    not_filled = [c for c in ok if (c.get("settlement") or {}).get("status") == "not_filled"]
    waits = [c for c in ok if (c.get("settlement") or {}).get("status") == "no_trade"]
    rs = [c["settlement"].get("r", 0.0) for c in trades]
    total_r = round(sum(rs), 2) if rs else 0.0
    avg_r = round(total_r / len(rs), 2) if rs else 0.0

    def _gate(n: int) -> str:
        return "trade" if n else "wait"

    by_day: dict[str, dict[str, int]] = {}
    for c in ok:
        d = by_day.setdefault(c["day"], {"trade": 0, "wait": 0})
        d[_gate(1 if (c.get("stage2") or {}).get("terminal_outcome") == "trade" else 0)] += 1

    return {
        "cases": len(cases),
        "ok": len(ok),
        "skipped": len([c for c in cases if c.get("status") == "skipped"]),
        "errors": len([c for c in cases if c.get("status") == "error"]),
        "signals": len([c for c in ok if (c.get("stage2") or {}).get("terminal_outcome") == "trade"]),
        "waits": len(waits),
        "filled": len(trades),
        "not_filled": len(not_filled),
        "stopped": len(stops),
        "target": len(targets),
        "win_rate_pct": round(100.0 * len(targets) / len(trades), 1) if trades else 0.0,
        "total_r": total_r,
        "avg_r": avg_r,
        "avg_wait_next_ret_pct": round(
            sum(float((c.get("settlement") or {}).get("next_day_return_pct") or 0) for c in waits) / len(waits), 2
        ) if waits else 0.0,
        "avg_signal_next_ret_pct": round(
            sum(float((c.get("settlement") or {}).get("next_day_return_pct") or 0) for c in trades) / len(trades), 2
        ) if trades else 0.0,
        "input_tokens": sum(int((c.get("usage") or {}).get("input") or 0) for c in ok),
        "cached_tokens": sum(int((c.get("usage") or {}).get("cached") or 0) for c in ok),
        "output_tokens": sum(int((c.get("usage") or {}).get("output") or 0) for c in ok),
        "elapsed_sum": round(sum(float(c.get("elapsed") or 0) for c in cases), 1),
        "by_day": by_day,
    }


def _write_summary(cases: list[dict[str, Any]], out: Path, meta: dict[str, Any] | None = None) -> dict[str, Any]:
    agg = _aggregate(cases)
    meta = meta or {}
    (out / "summary.json").write_text(
        json.dumps({"meta": meta, "aggregate": agg, "cases": cases}, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    lines = [
        "# PA 历史回放汇总",
        "",
        f"- 批次：`{meta.get('tag', '-')}`  窗口 {meta.get('window', '-')}  "
        f"{meta.get('days', 0)} 天 × {meta.get('stocks', 0)} 票",
        f"- 参数：{meta.get('bars', '-')} 根 / 追 {meta.get('horizon', '-')} 天 / "
        f"倾向 {meta.get('stance', '-')} / 模型 {meta.get('provider', '系统默认')} / "
        f"**执行层闸门 {'开' if meta.get('gate') else '关'}**",
        "",
        f"- 案例 {agg['cases']}，成功 {agg['ok']}，跳过 {agg['skipped']}，出错 {agg['errors']}",
        f"- 给出交易信号 {agg['signals']} 次，其中成交 {agg['filled']}（未触及入场 {agg['not_filled']}）",
        f"- 成交后：止盈 {agg['target']} / 止损 {agg['stopped']} → 胜率 {agg['win_rate_pct']}%",
        f"- 总 R {agg['total_r']}，平均 {agg['avg_r']} R",
        f"- 不下单 {agg['waits']} 次，次日平均涨跌 {agg['avg_wait_next_ret_pct']}%",
        f"- 信号组次日平均涨跌 {agg['avg_signal_next_ret_pct']}%",
        f"- 输入 token 合计 {agg['input_tokens']:,}（缓存 {agg['cached_tokens']:,}），"
        f"输出 {agg['output_tokens']:,}，模型耗时合计 {agg['elapsed_sum']}s",
    ]
    (out / "summary.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
    return agg


# ---------------------------------------------------------------- main
def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="PA 历史回放（P2-4）")
    ap.add_argument("--days", type=int, default=DEFAULT_DAYS, help="回放多少个交易日")
    ap.add_argument("--stocks", default=",".join(DEFAULT_STOCKS), help="股票代码，逗号分隔")
    ap.add_argument("--bars", type=int, default=DEFAULT_BARS, help="每次分析用多少根 K 线")
    ap.add_argument("--horizon", type=int, default=DEFAULT_HORIZON, help="成交后最多追几个交易日")
    ap.add_argument("--stance", default="balanced", help="交易倾向")
    ap.add_argument("--provider", default="", help="模型配置别名（留空 = 页面记住的模型，再留空 = 系统默认）")
    ap.add_argument("--limit", type=int, default=0, help="只跑前 N 个案例（0 = 全部）")
    ap.add_argument("--force", action="store_true", help="已有结果也重跑")
    ap.add_argument("--dry-run", action="store_true", help="只列网格，不调模型")
    ap.add_argument("--no-gate", action="store_true",
                    help="关闭执行层闸门（区间+无方向→不下单），用于对照；默认按 agent_config 里的开关")
    ap.add_argument("--end", default="",
                    help="窗口最后一个交易日 YYYY-MM-DD（样本外回放用，例如 2026-08-28）；留空 = 最近 N 天")
    ap.add_argument("--tag", default="",
                    help="批次名，结果写到 outputs/pa_replay/<tag>/，便于多批对照")
    args = ap.parse_args(argv)

    gate_on = not args.no_gate
    if args.no_gate:
        # 仅本次进程内生效，不改写 agent_config/pa_analysis.json
        from services.pa_analysis import policy

        policy.enabled = lambda: False
        print("执行层闸门：本次运行已关闭（--no-gate）")
    else:
        from services.pa_analysis import policy

        gate_on = policy.enabled()
        print(f"执行层闸门：{'开启' if gate_on else '关闭'}（改 agent_config/pa_analysis.json 可持久切换）")

    end_day = date.fromisoformat(args.end) if args.end else None
    stocks = [s.strip().upper() for s in args.stocks.split(",") if s.strip()]
    days = _recent_trading_days(args.days, horizon=args.horizon, end=end_day)
    grid = [(d, s) for d in days for s in stocks]
    if args.limit > 0:
        grid = grid[: args.limit]

    tag = args.tag.strip()
    out_dir = OUT_DIR / tag if tag else OUT_DIR
    cases_dir = out_dir / "cases"
    records_dir = out_dir / "records"   # 回放记录单独存，不污染页面记录列表与增量基线
    out_dir.mkdir(parents=True, exist_ok=True)
    cases_dir.mkdir(parents=True, exist_ok=True)
    records_dir.mkdir(parents=True, exist_ok=True)

    meta = {
        "tag": tag or "default",
        "window": f"{days[0]} → {days[-1]}",
        "days": len(days),
        "stocks": len(stocks),
        "bars": args.bars,
        "horizon": args.horizon,
        "stance": args.stance,
        "provider": args.provider or "系统默认",
        "gate": gate_on,
    }

    print(f"网格：{len(days)} 个交易日 × {len(stocks)} 只票 = {len(grid)} 个案例")
    print(f"区间：{days[0]} → {days[-1]}；每案 {args.bars} 根、追 {args.horizon} 天、倾向 {args.stance}")
    print(f"输出：{cases_dir}")
    if args.dry_run:
        for d, s in grid:
            print(f"  {d}  {s}")
        return 0

    cases: list[dict[str, Any]] = []
    for i, (day, symbol) in enumerate(grid, 1):
        path = cases_dir / f"{day}_{symbol}.json"
        if path.exists() and not args.force:
            try:
                cases.append(json.loads(path.read_text(encoding="utf-8")))
                print(f"[{i}/{len(grid)}] {day} {symbol} 已有结果，跳过")
                continue
            except Exception:  # noqa: BLE001
                pass
        print(f"[{i}/{len(grid)}] {day} {symbol} 分析中…", flush=True)
        case = _run_case(symbol, day, bars=args.bars, horizon=args.horizon, stance=args.stance,
                         provider=args.provider or None, records_dir=records_dir)
        path.write_text(json.dumps(case, ensure_ascii=False, indent=2), encoding="utf-8")
        cases.append(case)
        st = case.get("status")
        extra = ""
        if st == "ok":
            s2 = case.get("stage2") or {}
            stl = case.get("settlement") or {}
            extra = (f"{s2.get('order_type')}/{s2.get('order_direction')}"
                     f" → {stl.get('status')} r={stl.get('r')}")
        else:
            extra = str(case.get("reason"))[:90]
        print(f"    {st} {extra} ({case.get('elapsed')}s)", flush=True)
        # 每跑完一个就刷新汇总，便于随时看进度
        _write_summary(cases, out_dir, meta)

    agg = _write_summary(cases, out_dir, meta)
    print(json.dumps(agg, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
