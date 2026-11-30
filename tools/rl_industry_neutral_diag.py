"""行业中性化诊断（不重训）

对阶段 5 的候选:
  - 原始测试段 RankIC
  - 行业去均值后的测试段 RankIC (factor 与 future_ret 都去均值, 仍全池排序)
  - 因子截面方差中被行业解释的比例 (median R²)
用于判断当前家族是"跨行业排序"还是"行业内选股"。
"""

import json
import os
import sys

import numpy as np

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
for p in (ROOT, os.path.join(ROOT, "tools")):
    if p not in sys.path:
        sys.path.insert(0, p)

import rl_factor_combination_diag as combo


def load_groups(codes):
    """按 SW1 行业分组; 单只股票的行业合并为 OTHER 组 (否则 8 只股票无法中性化)"""
    ind = json.load(open(os.path.join(ROOT, "outputs", "cache",
                                      "sw1_industry_map.json"), encoding="utf-8"))
    c2i = ind.get("code_to_ind", {})
    gs = {}
    for i, c in enumerate(codes):
        gs.setdefault(c2i.get(c, "UNKNOWN"), []).append(i)
    groups = [np.array(v) for v in gs.values() if len(v) >= 2]
    other = [i for v in gs.values() if len(v) == 1 for i in v]
    if other:
        groups.append(np.array(other))
    return groups, len(gs)


def neutralize(a, groups):
    out = a.copy()
    for idx in groups:
        out[idx] -= np.nanmean(out[idx], axis=0, keepdims=True)
    return out


def industry_r2(a, groups):
    """逐日: 行业组间方差 / 总方差"""
    vals = []
    for t in range(a.shape[1]):
        x = a[:, t]
        m = np.isfinite(x)
        if m.sum() < 5:
            continue
        xv = x[m]
        tot = np.nanvar(xv)
        if tot < 1e-12:
            continue
        between = 0.0
        for idx in groups:
            mm = m[idx]
            if mm.sum() >= 2:
                g = x[idx][mm]
                between += len(g) * (np.nanmean(g) - np.nanmean(xv)) ** 2
        vals.append(between / (len(xv) * tot))
    return float(np.nanmedian(vals)) if vals else float("nan")


def main():
    panel, codes, dates = combo.load_panel()
    n = len(dates)
    tr_end = int(n * combo.TRAIN_RATIO)
    va_end = int(n * (combo.TRAIN_RATIO + combo.VAL_RATIO))
    fut_val = combo._build_future_returns(panel, codes, dates[:va_end], combo.REBAL)[:, tr_end:va_end]
    # _build_future_returns 返回 torch.Tensor, 中性化需要 numpy
    fut_test = combo._build_future_returns(panel, codes, dates[va_end:], combo.REBAL)
    fut_test = np.asarray(fut_test.detach().cpu().numpy(), dtype=np.float64)
    groups, n_ind = load_groups(codes)
    print(f"股票 {len(codes)} | 行业 {n_ind} | 可中性化组(>=2) {len(groups)} | "
          f"日期 {n}", flush=True)

    rows = []
    for expr, run in combo.load_candidates():
        try:
            fv = combo.evaluate_expression(expr, panel)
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
            zt = z[:, va_end:]
            # 口径 A: 因子与收益都去行业均值 (纯行业内部协方差)
            raw = combo._ic(zt, fut_test)
            neu_f = combo._ic(neutralize(zt, groups), fut_test)
            neu_both = combo._ic(neutralize(zt, groups), neutralize(fut_test, groups))
            rows.append({
                "run": run, "val_ic": val[0], "raw_test_ic": raw[0],
                "neu_factor_ic": neu_f[0], "neutral_test_ic": neu_both[0],
                "drop": raw[0] - neu_both[0],
                "industry_r2": industry_r2(zt, groups), "expr": expr,
            })
        except Exception as e:
            print(f"  [跳过] {type(e).__name__}: {e} | {expr[:60]}", flush=True)
            continue

    if not rows:
        print("无可评估候选")
        return 1
    raw = np.array([r["raw_test_ic"] for r in rows])
    nf = np.array([r["neu_factor_ic"] for r in rows])
    neu = np.array([r["neutral_test_ic"] for r in rows])
    r2 = np.array([r["industry_r2"] for r in rows])
    print(f"\n候选 {len(rows)} 条")
    print(f"原始 testIC        : median={np.median(raw):+.4f} "
          f"mean={raw.mean():+.4f} max={raw.max():+.4f}")
    print(f"仅因子中性 testIC  : median={np.median(nf):+.4f} "
          f"mean={nf.mean():+.4f} max={nf.max():+.4f}")
    print(f"因子+收益中性 testIC: median={np.median(neu):+.4f} "
          f"mean={neu.mean():+.4f} max={neu.max():+.4f}")
    print(f"中位下降(双边)     : {np.median(raw - neu):+.4f}")
    print(f"行业 R²            : median={np.nanmedian(r2):.3f} "
          f"p90={np.nanpercentile(r2, 90):.3f}")
    print(f"中性后仍为正       : 仅因子 {np.mean(nf > 0):.1%} / "
          f"双边 {np.mean(neu > 0):.1%}")

    rows.sort(key=lambda x: -x["raw_test_ic"])
    print("\nTop 10 (按原始 testIC):")
    print(f"{'run':<8} {'raw':>8} {'neuF':>8} {'neuB':>8} {'drop':>8} {'indR2':>7}")
    for r in rows[:10]:
        print(f"{r['run']:<8} {r['raw_test_ic']:>8.4f} "
              f"{r['neu_factor_ic']:>8.4f} {r['neutral_test_ic']:>8.4f} "
              f"{r['drop']:>8.4f} {r['industry_r2']:>7.3f}")

    out = os.path.join(ROOT, "outputs", "rl_industry_neutral.json")
    json.dump(rows, open(out, "w", encoding="utf-8"), ensure_ascii=False, indent=2)
    print(f"\n结果 -> {out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
