"""精英池多样性与 Token 使用分布诊断

在真实数据上跑一段训练, 每 N 步抓取精英池快照, 统计:
  - 特征/算子 token 使用频次与集中度 (Shannon 熵、主导特征占比)
  - 公式特征集合的聚类规模 (完全相同的特征集合占比)
  - 两两特征集合 Jaccard / token 集合 Jaccard
  - 特定家族 (ret_entropy) 占比及随步数变化
  - 重启前后是否换家族
"""

import json
import math
import os
import shutil
import sys
import tempfile
from collections import Counter

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from dotenv import load_dotenv

from lib.paths import ENV_FILE

load_dotenv(ENV_FILE)

from lib.factor_rl.pipeline import _decode_formula, run_rl_pipeline
from lib.factor_rl.vocab import FORMULA_VOCAB

STEPS = 160
BATCH = 96
SEED = 42
DIAG_INTERVAL = 20


def _pct(vals, q):
    if not vals:
        return None
    s = sorted(vals)
    k = min(len(s) - 1, max(0, int(round(q * (len(s) - 1)))))
    return s[k]


def _snapshot(step, pool, best_formula, best_score, ent, restart):
    formulas = [list(x[2]) for x in pool]
    scores = [float(x[0]) for x in pool]
    n = len(formulas)
    off = FORMULA_VOCAB.operator_offset
    feat_names = FORMULA_VOCAB.feature_names
    op_names = FORMULA_VOCAB.operator_names
    feat_cnt, op_cnt = Counter(), Counter()
    fsets = []
    for f in formulas:
        fs = frozenset(t for t in f if t < off)
        fsets.append(fs)
        for t in f:
            if t < off:
                feat_cnt[feat_names[t]] += 1
            else:
                op_cnt[op_names[t - off]] += 1

    total_f = sum(feat_cnt.values()) or 1
    probs = [c / total_f for c in feat_cnt.values()]
    h = -sum(p * math.log(p) for p in probs if p > 0)
    h_norm = h / math.log(len(feat_cnt)) if len(feat_cnt) > 1 else 0.0
    top_feat = feat_cnt.most_common(1)[0] if feat_cnt else ("-", 0)
    top_op = op_cnt.most_common(1)[0] if op_cnt else ("-", 0)

    fset_cnt = Counter(fsets)
    largest = fset_cnt.most_common(1)[0][1] if fset_cnt else 0

    feat_j, tok_j = [], []
    for i in range(n):
        for j in range(i + 1, n):
            a, b = fsets[i], fsets[j]
            u = len(a | b)
            feat_j.append(len(a & b) / u if u else 0.0)
            ta, tb = frozenset(formulas[i]), frozenset(formulas[j])
            u2 = len(ta | tb)
            tok_j.append(len(ta & tb) / u2 if u2 else 0.0)

    re_share = (sum(
        1 for fs in fsets
        if any(feat_names[t].lower().startswith("ret_entropy") for t in fs)
    ) / n) if n else 0.0
    top_feat_formula_share = (sum(
        1 for fs in fsets
        if any(feat_names[t] == top_feat[0] for t in fs)
    ) / n) if n else 0.0
    mean_feats = float(sum(len(fs) for fs in fsets) / n) if n else 0.0
    lengths = Counter(len(f) for f in formulas)
    top_fsets = []
    for fs, c in fset_cnt.most_common(3):
        top_fsets.append({
            "count": int(c), "share": float(c / n) if n else 0.0,
            "features": sorted(feat_names[t] for t in fs),
        })

    tops = []
    order = sorted(range(n), key=lambda i: scores[i], reverse=True)[:5]
    for i in order:
        try:
            expr = _decode_formula(formulas[i])
        except Exception:
            expr = None
        tops.append({"score": scores[i], "tokens": formulas[i], "expr": expr})

    return {
        "step": int(step), "entropy": float(ent), "best_score": float(best_score),
        "restart": int(restart), "elite_size": n,
        "distinct_features": len(feat_cnt),
        "feature_entropy": float(h), "feature_entropy_norm": float(h_norm),
        "dominant_feature": top_feat[0],
        "dominant_feature_share": float(top_feat[1] / total_f),
        "top_feature_formula_share": float(top_feat_formula_share),
        "mean_features_per_formula": float(mean_feats),
        "top_features": [[k, int(v)] for k, v in feat_cnt.most_common(12)],
        "top_operators": [[k, int(v)] for k, v in op_cnt.most_common(10)],
        "distinct_feature_sets": len(fset_cnt),
        "largest_feature_set_share": float(largest / n) if n else 0.0,
        "feat_jaccard": {
            "mean": float(sum(feat_j) / len(feat_j)) if feat_j else None,
            "median": _pct(feat_j, 0.5), "p90": _pct(feat_j, 0.9),
        },
        "token_jaccard": {
            "mean": float(sum(tok_j) / len(tok_j)) if tok_j else None,
            "median": _pct(tok_j, 0.5), "p90": _pct(tok_j, 0.9),
        },
        "ret_entropy_share": float(re_share),
        "ret_entropy_formula_share": float(re_share),
        "top_feature_sets": top_fsets,
        "length_dist": {str(k): int(v) for k, v in sorted(lengths.items())},
        "top_formulas": tops,
    }


def main():
    with open(os.path.join(ROOT, "outputs", "rl_baseline", "pool_snapshot.json"),
              "r", encoding="utf-8") as f:
        snap = json.load(f)
    codes = snap.get("codes") if isinstance(snap, dict) else snap
    if not codes:
        raise ValueError("股票池快照为空")

    body = {
        "pool_type": "", "pool_ref": "", "stock_codes": list(codes),
        "start_date": "2023-01-01", "end_date": "2025-12-31",
        "train_ratio": 0.7, "val_ratio": 0.15,
        "rebal_period": 5, "random_state": SEED,
        "batch_size": BATCH, "train_steps": STEPS,
        "max_formula_len": 8, "n_folds": 5, "wf_gap": 20,
        "n_islands": 1, "use_gpu": False, "use_batch_vm": False,
        "reward_ic_weight": 1.0, "reward_ir_weight": 0.3,
        "reward_layered_weight": 0.6, "reward_spread_weight": 0.5,
        "corr_thresh": 0.85, "exposure_penalty": False, "exposure_thresh": 0.5,
        "return_candidates": 1,
    }
    ckpt = tempfile.mkdtemp(prefix="diag_elite_")
    body["checkpoint_dir"] = ckpt
    snapshots = []

    def diag_cb(step, pool, best_formula, best_score, ent, restart):
        try:
            s = _snapshot(step, pool, best_formula, best_score, ent, restart)
            snapshots.append(s)
            print(f"[diag] step={step:>3} ent={s['entropy']:.3f} "
                  f"restart={s['restart']} elite={s['elite_size']} "
                  f"feat={s['distinct_features']} Hn={s['feature_entropy_norm']:.3f} "
                  f"dom={s['dominant_feature']} "
                  f"{s['dominant_feature_share']:.1%}tok/"
                  f"{s['top_feature_formula_share']:.1%}f "
                  f"fsets={s['distinct_feature_sets']} "
                  f"largest={s['largest_feature_set_share']:.1%} "
                  f"fJ={s['feat_jaccard']['mean']:.3f} "
                  f"retE={s['ret_entropy_formula_share']:.1%}", flush=True)
        except Exception as e:
            print(f"[diag] snapshot 失败 step={step}: {type(e).__name__}: {e}", flush=True)

    def prog(step, info):
        if step % 20 == 0 or step == STEPS - 1:
            print(f"[train] step {step}/{STEPS} best={info['best_score']:.3f} "
                  f"ent={info['entropy']:.3f} elite={info['elite_pool_size']} "
                  f"restart={info['restart_count']}", flush=True)

    try:
        result = run_rl_pipeline(body, progress_cb=prog,
                                 diag_cb=diag_cb, diag_interval=DIAG_INTERVAL)
    finally:
        shutil.rmtree(ckpt, ignore_errors=True)

    out = os.path.join(ROOT, "outputs", "rl_elite_diversity.json")
    with open(out, "w", encoding="utf-8") as f:
        json.dump({"config": {"steps": STEPS, "batch": BATCH, "seed": SEED,
                              "diag_interval": DIAG_INTERVAL},
                   "snapshots": snapshots,
                   "best": result.get("best")}, f, ensure_ascii=False, indent=2)

    print("-" * 78)
    print("趋势: step | ent | Hn | dom_share | fsets | largest | fJ_mean | retE")
    for s in snapshots:
        print(f"      {s['step']:>3} | {s['entropy']:.3f} | "
              f"{s['feature_entropy_norm']:.3f} | {s['dominant_feature_share']:.1%} | "
              f"{s['distinct_feature_sets']:>2} | {s['largest_feature_set_share']:.1%} | "
              f"{s['feat_jaccard']['mean']:.3f} | {s['ret_entropy_share']:.1%}")
    print(f"结果 -> {out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
