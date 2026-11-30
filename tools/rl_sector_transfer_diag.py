"""板块迁移诊断（不重训）

把阶段 5 的候选表达式放到几个单板块池上重算:
  - 测试段 IC 是否还能保持;
  - 板块内候选之间的相关性是否下降;
  - 板块内截面收益离散度与混合池的差异。
用于判断"股票差异太大导致单因子难表达"是否成立, 并为后续板块 RL 训练选池。
"""

import json
import os
import sys

import numpy as np
import torch

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TOOLS = os.path.join(ROOT, "tools")
for p in (ROOT, TOOLS):
    if p not in sys.path:
        sys.path.insert(0, p)

import rl_factor_combination_diag as combo
from lib.backtest_data import load_daily_kline
from lib.factor_engine import evaluate_expression
from lib.factor_rl.pipeline import _build_future_returns

START, END, PRE = "2023-01-01", "2025-12-31", "2022-01-01"
TR, VR = 0.7, 0.15
SECTORS = ["石油石化", "钢铁", "银行", "电子", "医药生物"]
TOP_N = 50


def ref_dates():
    df = load_daily_kline("600000.SH", START, END, prefer="mysql")
    if df is None or len(df) < 150:
        raise RuntimeError("无法获取参考交易日历")
    return [d for d in df.index if str(d)[:10] >= START]


def build_pool(codes, dates, top_n=TOP_N):
    panel = {}
    for c in codes:
        try:
            df = load_daily_kline(c, PRE, END, prefer="mysql")
        except Exception:
            continue
        if df is not None and len(df) > 130:
            # 研究区间覆盖不足的剔除 (至少 650/727 日)
            n_study = sum(1 for d in df.index if str(d)[:10] >= START)
            if n_study >= 650:
                panel[c] = df
    if len(panel) > top_n:
        scored = []
        for c, df in panel.items():
            tail = df["amount"].tail(60).mean() if "amount" in df else 0.0
            scored.append((float(tail), c))
        keep = [c for _, c in sorted(scored, reverse=True)[:top_n]]
        panel = {c: panel[c] for c in keep}
    return panel, sorted(panel.keys())


def eval_pool(name, panel, codes, dates, cands):
    n = len(dates)
    tr_end, va_end = int(n * TR), int(n * (TR + VR))
    fut_val = _build_future_returns(panel, codes, dates[:va_end], 5)[:, tr_end:va_end]
    fut_test = _build_future_returns(panel, codes, dates[va_end:], 5)
    disp = np.nanmedian(np.nanstd(fut_test, axis=0))

    factors, test_ics, val_ics = [], [], []
    for expr, _run in cands:
        try:
            fv = evaluate_expression(expr, panel)
            arr = fv.reindex(index=dates, columns=codes).values.T.astype(np.float64)
            if not np.isfinite(arr).any():
                continue
            z = combo._zscore(arr)
            val = combo._ic(z[:, tr_end:va_end], fut_val)
            if val is None or not np.isfinite(val[0]):
                continue
            if val[0] < 0:
                z = -z
                val = (-val[0], val[1])
            factors.append(z)
            val_ics.append(val[0])
            test_ics.append(combo._ic(z[:, va_end:], fut_test)[0])
        except Exception:
            continue

    test_ics = np.array(test_ics)
    corrs = []
    for i in range(len(factors)):
        for j in range(i + 1, len(factors)):
            c = combo._pair_corr(factors[i][:, tr_end:va_end],
                                 factors[j][:, tr_end:va_end])
            if np.isfinite(c):
                corrs.append(c)
    corrs = np.array(corrs)
    return {
        "pool": name, "n_codes": len(codes), "n_candidates": len(test_ics),
        "test_ic_max": float(np.nanmax(test_ics)),
        "test_ic_median": float(np.nanmedian(test_ics)),
        "positive_ratio": float(np.mean(test_ics > 0)),
        "val_test_decay": float(np.nanmedian(val_ics) - np.nanmedian(test_ics)),
        "pair_corr_median": float(np.nanmedian(corrs)) if len(corrs) else None,
        "cs_dispersion": float(disp),
    }


def main():
    cands = combo.load_candidates()
    dates = ref_dates()
    print(f"参考日历 {len(dates)} 日 | 候选 {len(cands)} 条", flush=True)

    ind = json.load(open(os.path.join(ROOT, "outputs", "cache",
                                      "sw1_industry_map.json"), encoding="utf-8"))
    ind_to_codes = ind.get("ind_to_codes", {})

    rows = []
    # 混合池基线
    snap = json.load(open(os.path.join(ROOT, "outputs", "rl_baseline",
                                       "pool_snapshot.json"), encoding="utf-8"))
    mixed_codes = snap.get("codes") if isinstance(snap, dict) else snap
    panel, codes = build_pool(mixed_codes, dates, top_n=60)
    rows.append(eval_pool("混合池(60)", panel, codes, dates, cands))
    print("混合池完成", flush=True)

    for sec in SECTORS:
        raw = ind_to_codes.get(sec, [])
        if not raw:
            print(f"{sec}: 行业字典为空", flush=True)
            continue
        panel, codes = build_pool(raw, dates)
        if len(codes) < 20:
            print(f"{sec}: 有效股票不足 ({len(codes)})", flush=True)
            continue
        r = eval_pool(sec, panel, codes, dates, cands)
        rows.append(r)
        print(f"{sec} 完成: {len(codes)} 只", flush=True)

    print("\n" + "=" * 96)
    print(f"{'池':<12} {'股票':>4} {'候选':>4} {'testIC_max':>10} "
          f"{'testIC_中位':>10} {'正IC占比':>8} {'val-test':>9} "
          f"{'候选相关':>8} {'截面离散':>8}")
    for r in rows:
        print(f"{r['pool']:<12} {r['n_codes']:>4} {r['n_candidates']:>4} "
              f"{r['test_ic_max']:>10.4f} {r['test_ic_median']:>10.4f} "
              f"{r['positive_ratio']:>8.1%} {r['val_test_decay']:>9.4f} "
              f"{(r['pair_corr_median'] or 0):>8.3f} {r['cs_dispersion']:>8.4f}")

    out = os.path.join(ROOT, "outputs", "rl_sector_transfer.json")
    json.dump(rows, open(out, "w", encoding="utf-8"), ensure_ascii=False, indent=2)
    print(f"\n结果 -> {out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
