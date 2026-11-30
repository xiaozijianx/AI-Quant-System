"""RL 挖掘系统机制审计（T0/T1）

目的: 验证各机制在当前实现下"可达、方向正确、无静默旁路/泄漏", 不比较参数优劣。
运行: python tools/rl_mechanism_audit.py
输出: PASS/FAIL 列表 + 汇总; 有 FAIL 时退出码 1。
"""

import math
import os
import sys
import tempfile

import numpy as np
import pandas as pd
import torch

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from lib.factor_rl.backtest import (
    RLBacktest, build_walk_forward_folds, layered_quality, mean_rank_ic, oos_gate,
)
from lib.factor_rl.batch_vm import BatchStackVM
from lib.factor_rl.features import FeatureEngine
from lib.factor_rl.pipeline import _build_future_returns
from lib.factor_rl.trainer import AlphaEngine
from lib.factor_rl.vm import StackVM
from lib.factor_rl.vocab import FORMULA_VOCAB

_RESULTS = []


def check(name, fn):
    try:
        detail = fn()
        if detail is False:
            _RESULTS.append((name, "FAIL", "返回 False"))
        else:
            _RESULTS.append((name, "PASS", "" if detail is None else str(detail)))
    except AssertionError as e:
        _RESULTS.append((name, "FAIL", str(e)))
    except Exception as e:
        _RESULTS.append((name, "FAIL", f"{type(e).__name__}: {e}"))


def _mk(n=20, t=40, seed=0):
    g = torch.Generator().manual_seed(seed)
    ret = torch.randn(n, t, generator=g) * 0.03
    return ret.clone(), ret


# ============================================================
# A. 奖励四分量
# ============================================================
def t_rank_ic():
    f, r = _mk()
    pos = mean_rank_ic(f, r, rebal_period=1)
    neg = mean_rank_ic(-f, r, rebal_period=1)
    assert abs(pos["rank_ic_mean"] - 1.0) < 1e-5, pos["rank_ic_mean"]
    assert abs(neg["rank_ic_mean"] + 1.0) < 1e-5, neg["rank_ic_mean"]
    g = torch.Generator().manual_seed(7)
    rnd = torch.randn(*f.shape, generator=g)
    ic = mean_rank_ic(rnd, r, rebal_period=1)["rank_ic_mean"]
    assert abs(ic) < 0.15, f"随机因子 IC={ic}"
    return f"pos=1.000 neg=-1.000 random={ic:.3f}"


def t_icir():
    g = torch.Generator().manual_seed(3)
    n, t = 25, 60
    r = torch.randn(n, t, generator=g)
    f = r + torch.randn(n, t, generator=g) * 0.5
    res = mean_rank_ic(f, r, rebal_period=1)
    vals = np.array([x for x in res["ic_series"] if math.isfinite(x)])
    expect = vals.mean() / vals.std(ddof=1)
    assert abs(expect - res["rank_ic_ir"]) < 1e-6, (expect, res["rank_ic_ir"])
    return f"ICIR={res['rank_ic_ir']:.4f}"


def t_layered():
    f, r = _mk()
    a = layered_quality(f, r, n_layers=5)
    b = layered_quality(-f, r, n_layers=5)
    assert abs(a["monotonicity"] - 1.0) < 1e-6, a
    assert abs(b["monotonicity"] + 1.0) < 1e-6, b
    assert a["spread"] > 0 > b["spread"], (a["spread"], b["spread"])
    return f"mono={a['monotonicity']:.4f} spread={a['spread']:.4f}"


def t_spread_scale_invariance():
    f, r = _mk()
    s1 = layered_quality(f, r, n_layers=5)["spread"]
    s2 = layered_quality(f, r * 7.0, n_layers=5)["spread"]
    assert abs(s1 - s2) < 1e-6, (s1, s2)
    return f"spread={s1:.4f} 与整体缩放无关"


def t_degenerate():
    f, r = _mk()
    f2 = torch.sign(f)  # 两个取值
    q = layered_quality(f2, r, n_layers=5)
    assert q["degenerate"] is True and q["layers_eff"] < 5, q
    bt = RLBacktest()
    out = bt.evaluate(f2, r, 8, rebal_period=1)
    assert out["reward"] == 0.0 and out["degenerate"] is True, out
    return f"layers_eff={q['layers_eff']} reward=0"


def t_density_gate():
    f, r = _mk()
    f = torch.full_like(f, float("nan"))
    f[0, :] = 0.1
    f[1, :] = 0.2
    bt = RLBacktest()
    out = bt.evaluate(f, r, 8, rebal_period=1)
    assert out["density_gated"] is True and out["reward"] == 0.0, out
    return "稀疏样本 reward=0"


# ============================================================
# B. 门控与惩罚
# ============================================================
def t_corr_penalty():
    f, r = _mk()
    bt = RLBacktest()
    base = bt.evaluate(f, r, 8, rebal_period=1)["reward"]
    hit = bt.evaluate(f, r, 8, rebal_period=1, factor_pool=[f.clone()])
    assert hit["corr_penalty_applied"] is True
    ratio = hit["reward"] / base
    assert abs(ratio - 0.8) < 1e-6, ratio
    g = torch.Generator().manual_seed(9)
    ortho = torch.randn(*f.shape, generator=g)
    no = bt.evaluate(f, r, 8, rebal_period=1, factor_pool=[ortho])
    assert no["corr_penalty_applied"] is False
    return f"命中 ratio={ratio:.4f}, 正交不命中"


def t_exposure_penalty():
    f, r = _mk()
    g = torch.Generator().manual_seed(11)
    proxy = f + torch.randn(*f.shape, generator=g) * 0.01
    bt = RLBacktest()
    base = bt.evaluate(f, r, 8, rebal_period=1)["reward"]
    on = bt.evaluate(f, r, 8, rebal_period=1,
                     exposure_pool=[proxy], exposure_thresh=0.5)
    assert on["exposure_penalty_applied"] is True, on
    ratio = on["reward"] / base
    assert abs(ratio - 0.8) < 1e-6, ratio
    off = bt.evaluate(f, r, 8, rebal_period=1)
    assert off["exposure_penalty_applied"] is False
    return f"开=命中 ratio={ratio:.4f}, 关=不命中"


def t_no_double_discount():
    f, r = _mk()
    bt = RLBacktest()
    base = bt.evaluate(f, r, 8, rebal_period=1)["reward"]
    out = bt.evaluate(f, r, 8, rebal_period=1,
                      factor_pool=[f.clone()], exposure_pool=[f.clone()],
                      exposure_thresh=0.5)
    assert out["corr_penalty_applied"] is True
    assert out["exposure_penalty_applied"] is False
    assert abs(out["reward"] / base - 0.8) < 1e-6, out["reward"] / base
    return "常规池命中时暴露不重复打折"


def t_ic_gate_direction():
    f, r = _mk()
    bt = RLBacktest()
    pos = bt.evaluate(f, r, 8, rebal_period=1)["reward"]
    neg = bt.evaluate(-f, r, 8, rebal_period=1)["reward"]
    assert pos > neg, (pos, neg)
    return f"正 IC={pos:.3f} > 负 IC={neg:.3f}"


def t_repetition_penalty():
    e = AlphaEngine({})
    cases = [([], 0.0), ([1], 0.0), ([1, 1], 0.3), ([1, 1, 1], 0.6),
             ([1, 2, 1], 0.0), ([1, 1, 2, 2], 0.6)]
    for fml, exp in cases:
        got = e._repetition_penalty(fml)
        assert abs(got - exp) < 1e-9, (fml, got, exp)
    return "相邻重复 +0.3 精确"


# ============================================================
# C. 折、OOS、fold 隔离
# ============================================================
def t_folds():
    folds = build_walk_forward_folds(100, n_folds=5, gap=5)
    assert len(folds) == 4, len(folds)
    for tr, va in folds:
        assert not set(tr) & set(va), "train/val 重叠"
        assert va[0] - tr[-1] - 1 == 5, (tr[-1], va[0])
    return f"4 折, gap=5, 无重叠"


def t_oos_gate():
    n, t = 60, 119
    se = 1.0 / math.sqrt(n - 1) / math.sqrt(t)
    cases = [(0.0, 0.5), (2 * se, 1.2), (-1 * se, 0.1),
             (10 * se, 1.2), (-10 * se, 0.1)]
    for ic, exp in cases:
        got = oos_gate(ic, n, t)
        assert abs(got - exp) < 1e-6, (ic, got, exp)
    return "t=0→0.5, +2σ→1.2, -1σ→0.1"


def t_evaluate_fold_corr_train_slice():
    f, r = _mk(n=20, t=120, seed=5)
    bt = RLBacktest()
    tr = list(range(0, 60))
    va = list(range(65, 100))
    base = bt.evaluate_fold(f, r, tr, va, 8, 1)
    # 池的 val 段故意换成噪声: 若只看 train 切片, 仍应命中
    pool = f.clone()
    g = torch.Generator().manual_seed(6)
    pool[:, va] = torch.randn(len(va), 20, generator=g).T
    hit = bt.evaluate_fold(f, r, tr, va, 8, 1, factor_pool=[pool])
    assert hit[4] is True, "corr 未命中"
    assert hit[1] < base[1], (hit[1], base[1])
    return "train 切片命中, val 分同步打折"


# ============================================================
# D. Elite 池
# ============================================================
def t_elite_dedup():
    e = AlphaEngine({})
    fml = [1, 2, 3]
    e._update_elite_pool([fml], [1.0], 0)
    e._update_elite_pool([fml], [2.0], 1)
    assert len(e._elite_pool) == 1, len(e._elite_pool)
    assert e._elite_pool[0][0] == 2.0
    e._update_elite_pool([fml], [1.5], 2)
    assert len(e._elite_pool) == 1 and e._elite_pool[0][0] == 2.0
    return "同公式只保留最高分"


def t_elite_capacity():
    e = AlphaEngine({})
    fmls = [[i, i + 1, i + 2] for i in range(70)]
    e._update_elite_pool(fmls, list(range(70)), 0)
    assert len(e._elite_pool) == 60, len(e._elite_pool)
    assert min(x[0] for x in e._elite_pool) == 10, min(x[0] for x in e._elite_pool)
    return "Top-60 生效"


def t_elite_static_dedup():
    pool = [(1.0, 1, [1, 2], 0), (3.0, 2, [1, 2], 1), (2.0, 3, [3, 4], 2)]
    out = AlphaEngine._dedup_elite_pool(pool)
    assert len(out) == 2
    assert max(x[0] for x in out if x[2] == [1, 2]) == 3.0
    return "断点恢复去重保留最高分"


# ============================================================
# E. Checkpoint / 指纹
# ============================================================
def t_checkpoint_roundtrip():
    e = AlphaEngine({})
    e.best_score = 1.234
    e.best_formula = [1, 2, 3]
    e.training_history = [{"step": 0, "entropy": 3.0}]
    e._update_elite_pool([[1, 2, 3]], [1.2], 0)
    p = os.path.join(tempfile.gettempdir(), "rl_audit_ckpt.pt")
    e.save_checkpoint(5, p)
    e2 = AlphaEngine({})
    e2.load_checkpoint(p)
    assert abs(e2.best_score - 1.234) < 1e-9
    assert list(e2.best_formula) == [1, 2, 3]
    assert len(e2.training_history) == 1
    assert len(e2._elite_pool) == len(e._elite_pool)
    os.remove(p)
    return "best/history/elite 存取一致"


def t_fingerprint():
    a = AlphaEngine({"reward_layered_weight": 0.2})
    b = AlphaEngine({"reward_layered_weight": 0.6})
    pa, pb = a._ref_params(), b._ref_params()
    assert pa["reward_layered_weight"] != pb["reward_layered_weight"]
    assert pa["exposure_penalty"] == pb["exposure_penalty"] is False
    return "奖励权重进入超参指纹"


# ============================================================
# F. 熵重启（四条分支）
# ============================================================
def t_entropy_restart():
    import copy
    cases = []
    e = AlphaEngine({"entropy_collapse_steps": 1, "max_restarts": 10})
    e._best_snapshot = copy.deepcopy(e.model.state_dict())
    e.restart_count = 1
    cases.append(e._check_entropy_collapse(0.50)["restart"])
    e2 = AlphaEngine({"entropy_collapse_steps": 1, "max_restarts": 10})
    e2._best_snapshot = None
    cases.append(e2._check_entropy_collapse(0.50)["restart"])
    e3 = AlphaEngine({"entropy_collapse_steps": 1, "max_restarts": 1})
    e3._best_snapshot = copy.deepcopy(e3.model.state_dict())
    e3.restart_count = 1
    cases.append(e3._check_entropy_collapse(0.50)["restart"])
    e4 = AlphaEngine({"entropy_collapse_steps": 1, "max_restarts": 10})
    e4._best_snapshot = copy.deepcopy(e4.model.state_dict())
    cases.append(e4._check_entropy_collapse(0.10)["restart"])
    assert all(cases), cases
    return "部分层/全参数/强扰动/完全重置均可达"


# ============================================================
# G. 标签与因果性
# ============================================================
def t_future_return_alignment():
    dates = pd.bdate_range("2023-01-02", periods=6)
    df = pd.DataFrame({"close": [1.0, 2.0, 4.0, 8.0, 16.0, 32.0]}, index=dates)
    fut = _build_future_returns({"A": df}, ["A"], list(dates), rebal_period=2)
    assert abs(float(fut[0, 0]) - 3.0) < 1e-6, fut[0, 0]
    assert abs(float(fut[0, 3]) - 3.0) < 1e-6, fut[0, 3]
    return "close[t+2]/close[t]-1 对齐正确"


def _mk_panel(n=5, t=320, seed=0):
    g = np.random.default_rng(seed)
    dates = pd.bdate_range("2023-01-02", periods=t)
    panel = {}
    for i in range(n):
        ret = g.normal(0, 0.02, t)
        close = 10 * np.exp(np.cumsum(ret))
        open_ = close * (1 + g.normal(0, 0.005, t))
        high = np.maximum(open_, close) * (1 + np.abs(g.normal(0, 0.005, t)))
        low = np.minimum(open_, close) * (1 - np.abs(g.normal(0, 0.005, t)))
        vol = np.abs(g.normal(1e6, 2e5, t)) + 1
        panel[f"S{i}"] = pd.DataFrame({
            "open": open_, "high": high, "low": low, "close": close,
            "volume": vol, "amount": vol * close, "turnover_rate": g.uniform(0.5, 5, t),
        }, index=dates)
    return panel, [f"S{i}" for i in range(n)], list(dates)


def t_feature_causality():
    panel, codes, dates = _mk_panel()
    t0 = 280
    fe = FeatureEngine()
    f1 = fe.compute(panel, codes, dates)
    panel2 = {c: df.copy() for c, df in panel.items()}
    for c in codes:
        df = panel2[c]
        df.iloc[t0 + 1:, df.columns.get_indexer(["open", "high", "low", "close"])] *= 2.0
        df.iloc[t0 + 1:, df.columns.get_indexer(["amount"])] *= 2.0
    f2 = fe.compute(panel2, codes, dates)
    diff = (f1[:, :, :t0 + 1] - f2[:, :, :t0 + 1]).abs()
    per_feat = diff.amax(dim=(0, 2))
    bad = [(fe.feature_names[i], float(per_feat[i]))
           for i in range(len(fe.feature_names)) if float(per_feat[i]) > 1e-4]
    assert not bad, f"疑似未来函数: {bad[:8]}"
    return f"{len(fe.feature_names)} 个特征在 t<={t0} 均不受未来价格影响"


# ============================================================
# H. VM / 批量一致性
# ============================================================
def t_vm_invalid():
    vm = StackVM()
    feat = torch.randn(8, len(FORMULA_VOCAB.feature_names), 20)
    op0 = FORMULA_VOCAB.operator_offset
    # 找一个二元算子, 只给 1 个输入 -> 栈不足
    bin_op = None
    for i in range(len(FORMULA_VOCAB.operator_names)):
        if vm.arity_map.get(op0 + i) == 2:
            bin_op = op0 + i
            break
    assert bin_op is not None
    assert vm.execute([bin_op], feat) is None
    assert vm.execute([999999], feat) is None
    return "栈不足/越界 token 返回 None"


def t_batch_vm_consistency():
    vm = StackVM()
    bvm = BatchStackVM()
    N, F, T = 8, len(FORMULA_VOCAB.feature_names), 20
    feat = torch.randn(N, F, T)
    op0 = FORMULA_VOCAB.operator_offset
    bin_op, uni_op = None, None
    for i in range(len(FORMULA_VOCAB.operator_names)):
        if vm.arity_map.get(op0 + i) == 2 and bin_op is None:
            bin_op = op0 + i
        if vm.arity_map.get(op0 + i) == 1 and uni_op is None:
            uni_op = op0 + i
    fmls = [[0, 1, bin_op], [2, 3, bin_op], [4, uni_op]]
    outs = [vm.execute(f, feat) for f in fmls]
    bout, valid = bvm.execute(fmls, feat)
    assert bool(valid.all()), valid
    for i, o in enumerate(outs):
        assert o is not None
        d = float((o - bout[i]).abs().max())
        assert d < 1e-5, (i, d)
    return "3 条公式批量/逐条最大差 < 1e-5"


def t_output_norm():
    vm = StackVM()
    g = torch.Generator().manual_seed(1)
    x = torch.randn(20, 50, generator=g)
    z = vm._normalize_output(x)
    assert float(z.max()) <= 3.0 + 1e-6 and float(z.min()) >= -3.0 - 1e-6
    # zscore 之后还有 clip ±3: 截尾会轻微扰动样本均值/标准差,
    # 因此容差按"N=20 时截尾影响"设定 (实测 max|mean|≈5e-4、std≈1)。
    m = z.mean(dim=0).abs().max()
    s = z.std(dim=0, unbiased=False).mean()
    assert float(m) < 0.01, float(m)
    assert abs(float(s) - 1.0) < 0.05, float(s)
    return f"mean_max={float(m):.5f} std={float(s):.4f} clip≤3"


def main():
    checks = [
        ("A1 RankIC 定义", t_rank_ic),
        ("A2 ICIR 定义", t_icir),
        ("A3 分层单调性", t_layered),
        ("A4 价差缩放不变", t_spread_scale_invariance),
        ("A5 退化拦截", t_degenerate),
        ("A6 密度门槛", t_density_gate),
        ("B1 相关性惩罚", t_corr_penalty),
        ("B2 暴露惩罚", t_exposure_penalty),
        ("B3 不重复打折", t_no_double_discount),
        ("B4 IC 门控方向", t_ic_gate_direction),
        ("B5 重复惩罚", t_repetition_penalty),
        ("C1 折构造", t_folds),
        ("C2 OOS 门控", t_oos_gate),
        ("C3 fold 切片隔离", t_evaluate_fold_corr_train_slice),
        ("D1 Elite 去重", t_elite_dedup),
        ("D2 Elite 容量", t_elite_capacity),
        ("D3 断点去重", t_elite_static_dedup),
        ("E1 checkpoint 往返", t_checkpoint_roundtrip),
        ("E2 超参指纹", t_fingerprint),
        ("F1 熵重启四分支", t_entropy_restart),
        ("G1 未来收益对齐", t_future_return_alignment),
        ("G2 特征因果性", t_feature_causality),
        ("H1 VM 非法输入", t_vm_invalid),
        ("H2 批量/逐条一致", t_batch_vm_consistency),
        ("H3 输出标准化", t_output_norm),
    ]
    for name, fn in checks:
        check(name, fn)
        r = _RESULTS[-1]
        print(f"[{r[1]}] {name}" + (f" | {r[2]}" if r[2] else ""), flush=True)

    n_pass = sum(1 for _, s, _ in _RESULTS if s == "PASS")
    n_fail = len(_RESULTS) - n_pass
    print("-" * 70)
    print(f"总计 {len(_RESULTS)} 项: PASS {n_pass} / FAIL {n_fail}")
    if n_fail:
        print("失败项:")
        for name, s, d in _RESULTS:
            if s == "FAIL":
                print(f"  - {name}: {d}")
    return 0 if n_fail == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
