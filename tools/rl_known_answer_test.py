"""T2 已知答案端到端测试

正例: 把某个特征构造成未来收益的唯一驱动 -> 系统应挖出包含该特征的公式,
      且在完全留出的测试段上保持高 RankIC。
负例: 未来收益与所有特征独立 -> 不应出现高测试 IC 的公式。
"""

import json
import os
import sys
import tempfile

import numpy as np
import torch

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from lib.factor_rl.backtest import mean_rank_ic
from lib.factor_rl.trainer import AlphaEngine
from lib.factor_rl.vocab import FORMULA_VOCAB

N, T = 30, 300
T_TEST = 60
SIGNAL_IDX = 0  # 词表第 0 个特征作为"种入信号"
N_STEPS_POS = 120
N_STEPS_NEG = 80


def _make_data(positive: bool, seed: int):
    g = torch.Generator().manual_seed(seed)
    feat = torch.randn(N, len(FORMULA_VOCAB.feature_names), T, generator=g)
    signal = feat[:, SIGNAL_IDX, :]
    noise = torch.randn(N, T, generator=g)
    if positive:
        ret = 0.02 * signal + 0.002 * noise
    else:
        ret = 0.02 * noise
    return feat, ret


def _train(feat, ret, steps, seed, tag):
    np.random.seed(seed)
    torch.manual_seed(seed)
    cfg = {
        "batch_size": 48, "train_steps": steps, "max_formula_len": 8,
        "n_folds": 5, "wf_gap": 20, "random_state": seed,
        "device": "cpu", "use_batch_vm": False,
        "reward_ic_weight": 1.0, "reward_ir_weight": 0.3,
        "reward_layered_weight": 0.6, "reward_spread_weight": 0.5,
        "corr_thresh": 0.85, "exposure_penalty": False,
        "max_restarts": 10, "checkpoint_interval": 1000,
    }
    eng = AlphaEngine(cfg)
    ckpt = tempfile.mkdtemp(prefix=f"t2_{tag}_")
    feat_tr = feat[:, :, :T - T_TEST]
    ret_tr = ret[:, :T - T_TEST]

    def prog(step, info):
        if step % 20 == 0 or step == steps - 1:
            print(f"  [{tag}] step {step}/{steps} best={info['best_score']:.3f} "
                  f"ent={info['entropy']:.3f} elite={info['elite_pool_size']}", flush=True)

    result = eng.train(feat_tr, ret_tr, rebal_period=5,
                       progress_cb=prog, checkpoint_dir=ckpt)
    best = result.get("best_formula")
    feat_te = feat[:, :, T - T_TEST:]
    ret_te = ret[:, T - T_TEST:]
    ic = None
    if best:
        f = eng.vm.execute(best, feat_te)
        if f is not None:
            ic = mean_rank_ic(f, ret_te, rebal_period=1)["rank_ic_mean"]
    elite_has_signal = sum(
        1 for _s, _c, fml, _b in eng._elite_pool if SIGNAL_IDX in list(fml))
    return {
        "tag": tag, "steps": steps, "seed": seed,
        "best_formula": list(best) if best else None,
        "best_contains_signal": bool(best and SIGNAL_IDX in list(best)),
        "elite_has_signal": elite_has_signal,
        "elite_size": len(eng._elite_pool),
        "test_ic": ic,
        "best_score": result.get("best_score"),
        "entropy_min": min((h.get("entropy") or 9) for h in result["training_history"]),
    }


def main():
    print(f"信号特征索引={SIGNAL_IDX} "
          f"({FORMULA_VOCAB.feature_names[SIGNAL_IDX]}), "
          f"train T={T - T_TEST}, test T={T_TEST}", flush=True)

    print("正例: 未来收益 = 信号 + 小噪声", flush=True)
    feat, ret = _make_data(True, 20261020)
    pos = _train(feat, ret, N_STEPS_POS, 42, "positive")
    print(json.dumps(pos, ensure_ascii=False, indent=2), flush=True)

    print("负例: 未来收益 = 纯噪声", flush=True)
    feat2, ret2 = _make_data(False, 20261021)
    neg = _train(feat2, ret2, N_STEPS_NEG, 42, "negative")
    print(json.dumps(neg, ensure_ascii=False, indent=2), flush=True)

    checks = []
    checks.append(("正例 test IC >= 0.15",
                   pos["test_ic"] is not None and abs(pos["test_ic"]) >= 0.15))
    checks.append(("正例挖到信号特征或精英池含信号",
                   pos["best_contains_signal"] or pos["elite_has_signal"] > 0))
    checks.append(("负例 |test IC| < 0.10",
                   neg["test_ic"] is not None and abs(neg["test_ic"]) < 0.10))
    checks.append(("正例 test IC 明显高于负例",
                   pos["test_ic"] is not None and neg["test_ic"] is not None
                   and abs(pos["test_ic"]) > abs(neg["test_ic"]) + 0.10))

    print("-" * 70, flush=True)
    n_pass = 0
    for name, ok in checks:
        print(f"[{'PASS' if ok else 'FAIL'}] {name}", flush=True)
        n_pass += int(ok)
    print(f"T2: PASS {n_pass}/{len(checks)}", flush=True)

    out = os.path.join(ROOT, "outputs", "rl_known_answer.json")
    os.makedirs(os.path.dirname(out), exist_ok=True)
    with open(out, "w", encoding="utf-8") as f:
        json.dump({"positive": pos, "negative": neg,
                   "checks": [{"name": n, "pass": bool(o)} for n, o in checks]},
                  f, ensure_ascii=False, indent=2)
    print(f"结果 -> {out}", flush=True)
    return 0 if n_pass == len(checks) else 1


if __name__ == "__main__":
    raise SystemExit(main())
