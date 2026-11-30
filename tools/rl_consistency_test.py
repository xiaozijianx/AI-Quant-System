"""T3 一致性与可复现测试

1) 同 seed 两次运行 -> 训练历史应逐位一致;
2) 不同 seed -> 应产生不同轨迹;
3) 断点续训 (4 + 4) -> 总步数 8, 且前 5 步历史与连续 8 步一致。
"""

import os
import shutil
import sys
import tempfile

import numpy as np
import torch

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from lib.factor_rl.trainer import AlphaEngine
from lib.factor_rl.vocab import FORMULA_VOCAB

N, T = 20, 200


def _data(seed):
    g = torch.Generator().manual_seed(seed)
    feat = torch.randn(N, len(FORMULA_VOCAB.feature_names), T, generator=g)
    ret = 0.02 * feat[:, 0, :] + 0.003 * torch.randn(N, T, generator=g)
    return feat, ret


def _run(seed, steps, ckpt_dir=None, resume=False, interval=1000, tag=""):
    np.random.seed(seed)
    torch.manual_seed(seed)
    cfg = {
        "batch_size": 16, "train_steps": steps, "max_formula_len": 8,
        "n_folds": 5, "wf_gap": 20, "random_state": seed,
        "device": "cpu", "use_batch_vm": False,
        "reward_layered_weight": 0.6, "reward_spread_weight": 0.5,
        "max_restarts": 1, "checkpoint_interval": interval,
    }
    eng = AlphaEngine(cfg)
    feat, ret = _data(20261020)
    out = eng.train(feat, ret, rebal_period=5,
                    checkpoint_dir=ckpt_dir, resume=resume)
    return out["training_history"]


def _key(h):
    return (round(float(h["best_score"]), 8),
            round(float(h["entropy"]), 8),
            round(float(h["avg_reward"]), 8))


def main():
    checks = []

    h1 = _run(42, 6, tag="same-1")
    h2 = _run(42, 6, tag="same-2")
    same = len(h1) == len(h2) and all(_key(a) == _key(b) for a, b in zip(h1, h2))
    checks.append(("同 seed 历史逐位一致", same))
    print(f"同 seed: len={len(h1)},{len(h2)} 一致={same}", flush=True)

    h3 = _run(2024, 6, tag="diff")
    diff = len(h1) == len(h3) and any(_key(a) != _key(b) for a, b in zip(h1, h3))
    checks.append(("不同 seed 轨迹分叉", diff))
    print(f"不同 seed: 分叉={diff}", flush=True)

    d = tempfile.mkdtemp(prefix="t3_ckpt_")
    try:
        # 第一阶段跑 5 步, interval=4 -> 会保存 step 0 和 step 4 两个断点
        _run(42, 5, ckpt_dir=d, resume=False, interval=4, tag="part1")
        hr = _run(42, 8, ckpt_dir=d, resume=True, interval=4, tag="resume")
        hc = _run(42, 8, ckpt_dir=None, resume=False, interval=1000, tag="cont")
        len_ok = len(hr) == 8
        full_ok = len(hr) == len(hc) and all(
            _key(a) == _key(b) for a, b in zip(hr, hc))
        checks.append(("断点续训总步数=8", len_ok))
        checks.append(("续训轨迹与连续训练逐位一致", full_ok))
        print(f"续训: len={len(hr)} 全轨迹一致={full_ok}", flush=True)
    finally:
        shutil.rmtree(d, ignore_errors=True)

    print("-" * 70, flush=True)
    n_pass = 0
    for name, ok in checks:
        print(f"[{'PASS' if ok else 'FAIL'}] {name}", flush=True)
        n_pass += int(ok)
    print(f"T3: PASS {n_pass}/{len(checks)}", flush=True)
    return 0 if n_pass == len(checks) else 1


if __name__ == "__main__":
    raise SystemExit(main())
