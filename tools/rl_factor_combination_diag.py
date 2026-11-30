"""候选因子组合增量诊断

用阶段 5 已产出的候选 (不重训):
  1) 候选两两截面 Rank 相关分布;
  2) 以验证段 IC 选因子, 测试段评估:
     - 单条最好
     - 等权组合 (全部 / 按相关性上限贪心选出的子集)
  3) 贪心选择时用"对已选因子残差化后的增量 IC"判断是否还有新信息。
"""

import glob
import json
import math
import os
import sys

import numpy as np
import pandas as pd
from scipy.stats import spearmanr

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

import torch
from dotenv import load_dotenv

from lib.paths import ENV_FILE

load_dotenv(ENV_FILE)

from lib.backtest_data import load_daily_kline
from lib.factor_engine import evaluate_expression
from lib.factor_rl.backtest import mean_rank_ic
from lib.factor_rl.pipeline import _build_future_returns

START, END = "2023-01-01", "2025-12-31"
PRE_START = "2022-01-01"
TRAIN_RATIO, VAL_RATIO = 0.7, 0.15
REBAL = 5
CORR_CAP = 0.70
MIN_INC_IC = 0.003
MAX_K = 5


def load_candidates():
    exprs = []
    for d in sorted(glob.glob(os.path.join(ROOT, "outputs", "rl_stage5_*"))):
        fs = [p for p in glob.glob(os.path.join(d, "stage5_*.json"))
              if not p.endswith("summary.json")]
        if not fs:
            continue
        data = json.load(open(fs[0], encoding="utf-8"))
        run = data.get("run_id")
        for c in data.get("candidates") or []:
            e = c.get("expr")
            if e and e not in [x[0] for x in exprs]:
                exprs.append((e, run))
    return exprs


def load_panel():
    snap = json.load(open(os.path.join(ROOT, "outputs", "rl_baseline",
                                       "pool_snapshot.json"), encoding="utf-8"))
    codes = snap.get("codes") if isinstance(snap, dict) else snap
    panel = {}
    for c in codes:
        df = load_daily_kline(c, PRE_START, END, prefer="mysql")
        if df is not None and len(df) > 130:
            panel[c] = df
    codes = [c for c in codes if c in panel]
    union = set()
    for c in codes:
        union |= set(panel[c].index)
    dates = sorted(d for d in union if pd.Timestamp(START) <= d <= pd.Timestamp(END))
    return panel, codes, dates


def _zscore(a):
    mu = np.nanmean(a, axis=0, keepdims=True)
    sd = np.nanstd(a, axis=0, keepdims=True)
    sd = np.where(sd < 1e-8, 1.0, sd)
    return np.clip((a - mu) / sd, -3.0, 3.0)


def _ic(factor, fut):
    if factor is None or factor.size == 0:
        return None
    t = torch.tensor(np.nan_to_num(factor, nan=float("nan")), dtype=torch.float32)
    r = mean_rank_ic(t, torch.tensor(fut, dtype=torch.float32), rebal_period=REBAL)
    return float(r["rank_ic_mean"]), float(r["rank_ic_ir"])


def _pair_corr(a, b):
    """逐日截面 Spearman 的中位数"""
    vals = []
    for t in range(a.shape[1]):
        x, y = a[:, t], b[:, t]
        m = np.isfinite(x) & np.isfinite(y)
        if m.sum() >= 10:
            c = spearmanr(x[m], y[m]).correlation
            if np.isfinite(c):
                vals.append(c)
    return float(np.nanmedian(vals)) if vals else float("nan")


def _residualize(y, xs):
    """逐日截面对已选因子做 OLS, 返回残差 [N,T]"""
    r = y.copy()
    for t in range(y.shape[1]):
        yy = y[:, t]
        cols = [np.ones_like(yy)] + [x[:, t] for x in xs]
        m = np.isfinite(yy)
        for col in cols:
            m &= np.isfinite(col)
        if m.sum() < len(cols) + 5:
            r[:, t] = np.nan
            continue
        A = np.column_stack([col[m] for col in cols])
        beta, *_ = np.linalg.lstsq(A, yy[m], rcond=None)
        rr = np.full_like(yy, np.nan)
        rr[m] = yy[m] - A @ beta
        r[:, t] = rr
    return r


def main():
    cands = load_candidates()
    print(f"候选表达式: {len(cands)} 条（已按表达式去重）", flush=True)
    panel, codes, dates = load_panel()
    n = len(dates)
    tr_end = int(n * TRAIN_RATIO)
    va_end = int(n * (TRAIN_RATIO + VAL_RATIO))
    print(f"股票 {len(codes)} 只 | 日期 {n} 日 | "
          f"train {tr_end} / val {va_end - tr_end} / test {n - va_end}", flush=True)

    fut_val = _build_future_returns(panel, codes, dates[:va_end], REBAL)[:, tr_end:va_end]
    fut_test = _build_future_returns(panel, codes, dates[va_end:], REBAL)

    factors, names, run_ids = [], [], []
    for expr, run in cands:
        try:
            fv = evaluate_expression(expr, panel)
            arr = fv.reindex(index=dates, columns=codes).values.T.astype(np.float64)
            if not np.isfinite(arr).any():
                continue
            z = _zscore(arr)
            val = _ic(z[:, tr_end:va_end], fut_val)
            if val is None or not math.isfinite(val[0]):
                continue
            if val[0] < 0:
                z = -z
                val = (-val[0], val[1])
            factors.append(z)
            names.append(expr)
            run_ids.append(run)
            print(f"  [{run}] valIC={val[0]:+.4f} | {expr[:90]}", flush=True)
        except Exception as e:
            print(f"  [跳过] {type(e).__name__}: {expr[:70]}", flush=True)

    m0 = len(factors)
    print(f"\n可评估候选: {m0}", flush=True)
    if m0 == 0:
        return 1

    val_ics = np.array([_ic(f[:, tr_end:va_end], fut_val)[0] for f in factors])
    test_ics = np.array([_ic(f[:, va_end:], fut_test)[0] for f in factors])

    # 先去掉"因子值近重复"的候选 (截面相关 >= 0.95), 保留 val IC 更高的那条。
    # 只按表达式去重不够: 同一公式交换操作数顺序、或同家族不同写法, 会重复计数。
    order0 = list(np.argsort(-np.abs(val_ics)))
    keep = []
    for i in order0:
        if not keep:
            keep.append(i)
            continue
        mc = max(abs(_pair_corr(factors[i][:, tr_end:va_end],
                                factors[j][:, tr_end:va_end])) for j in keep)
        if not np.isfinite(mc):
            mc = 1.0
        if mc < 0.95:
            keep.append(i)
    print(f"近重复剔除: {m0} -> {len(keep)}", flush=True)
    factors = [factors[i] for i in keep]
    names = [names[i] for i in keep]
    run_ids = [run_ids[i] for i in keep]
    val_ics = val_ics[keep]
    test_ics = test_ics[keep]
    m = len(factors)

    # 两两相关
    corrs = []
    for i in range(m):
        for j in range(i + 1, m):
            corrs.append(_pair_corr(factors[i][:, tr_end:va_end],
                                    factors[j][:, tr_end:va_end]))
    corrs = np.array(corrs)
    corrs_f = corrs[np.isfinite(corrs)]
    print(f"\n候选两两截面相关: mean={corrs_f.mean():.3f} "
          f"median={np.median(corrs_f):.3f} p90={np.percentile(corrs_f, 90):.3f} "
          f"min={corrs_f.min():.3f} max={corrs_f.max():.3f} "
          f"未定义={len(corrs) - len(corrs_f)}", flush=True)

    best = int(np.argmax(val_ics))
    print(f"\n单条最好(按 val): valIC={val_ics[best]:+.4f} "
          f"testIC={test_ics[best]:+.4f}", flush=True)

    # 全部等权
    combo_all = np.nanmean(np.stack(factors, axis=0), axis=0)
    print(f"全部等权: valIC={_ic(combo_all[:, tr_end:va_end], fut_val)[0]:+.4f} "
          f"testIC={_ic(combo_all[:, va_end:], fut_test)[0]:+.4f}", flush=True)

    # 贪心: val IC 排序 + 相关性上限 + 增量 IC
    order = list(np.argsort(-np.abs(val_ics)))
    selected = [order[0]]
    for idx in order[1:]:
        if len(selected) >= MAX_K:
            break
        max_corr = max(abs(_pair_corr(factors[idx][:, tr_end:va_end],
                                      factors[s][:, tr_end:va_end]))
                       for s in selected)
        if not np.isfinite(max_corr):
            max_corr = 1.0
        if max_corr >= CORR_CAP:
            continue
        res = _residualize(factors[idx][:, tr_end:va_end],
                           [factors[s][:, tr_end:va_end] for s in selected])
        inc = _ic(res, fut_val)
        inc_ic = inc[0] if inc else float("nan")
        if not math.isfinite(inc_ic) or inc_ic < MIN_INC_IC:
            continue
        selected.append(idx)
        print(f"  入选 [{run_ids[idx]}] valIC={val_ics[idx]:+.4f} "
              f"maxCorr={max_corr:.3f} incIC={inc_ic:+.4f} | {names[idx][:80]}",
              flush=True)

    combo_sel = np.nanmean(np.stack([factors[i] for i in selected], axis=0), axis=0)
    print(f"\n贪心组合({len(selected)} 条): "
          f"valIC={_ic(combo_sel[:, tr_end:va_end], fut_val)[0]:+.4f} "
          f"testIC={_ic(combo_sel[:, va_end:], fut_test)[0]:+.4f}", flush=True)

    # 对照: 只按 val 取前 5, 不加相关性约束
    top5 = order[:min(5, m)]
    combo_top5 = np.nanmean(np.stack([factors[i] for i in top5], axis=0), axis=0)
    print(f"仅按 val 前5等权: "
          f"testIC={_ic(combo_top5[:, va_end:], fut_test)[0]:+.4f}", flush=True)

    out = {
        "n_candidates": m, "n_dates": n,
        "split": {"train": [0, tr_end], "val": [tr_end, va_end],
                  "test": [va_end, n]},
        "pair_corr": {"mean": float(corrs_f.mean()),
                      "median": float(np.median(corrs_f)),
                      "p90": float(np.percentile(corrs_f, 90)),
                      "min": float(corrs_f.min()), "max": float(corrs_f.max()),
                      "undefined": int(len(corrs) - len(corrs_f))},
        "best_single": {"idx": best, "run": run_ids[best], "expr": names[best],
                        "val_ic": float(val_ics[best]),
                        "test_ic": float(test_ics[best]),
                        "test_ir": float(_ic(factors[best][:, va_end:], fut_test)[1])},
        "combo_all": {"test_ic": float(_ic(combo_all[:, va_end:], fut_test)[0]),
                      "test_ir": float(_ic(combo_all[:, va_end:], fut_test)[1])},
        "greedy": {"selected": [{"idx": int(i), "run": run_ids[i],
                                 "expr": names[i], "val_ic": float(val_ics[i]),
                                 "test_ic": float(test_ics[i])} for i in selected],
                   "test_ic": float(_ic(combo_sel[:, va_end:], fut_test)[0]),
                   "test_ir": float(_ic(combo_sel[:, va_end:], fut_test)[1])},
    }
    p = os.path.join(ROOT, "outputs", "rl_factor_combination.json")
    json.dump(out, open(p, "w", encoding="utf-8"), ensure_ascii=False, indent=2)
    print(f"\n结果 -> {p}", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
