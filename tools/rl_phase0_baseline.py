# -*- coding: utf-8 -*-
"""阶段 0 基线: RL 因子挖掘小规模 smoke 基线 (可复现对照基准)

用途
----
第二~五阶段每次改动后回跑本脚本, 与落盘基线 JSON 对比, 判断改动是"真生效"
还是随机波动。RL 训练本身是随机的 (Categorical 采样 / Elite 加权回放 / 重启噪声),
没有固定基线就无法归因。

同时量测三条"待验证的诊断" (来自 docs/RL主线-AlphaMaster忠实度审计与还原路线.md):
  1. advantage std 地板 0.1 是否恒触发 -> 看 batch_std 是否远小于 0.1 (阶段 3A)
  2. 熵是否被压制            -> 看 entropy 与坍塌阈值 0.15*ln(vocab) 的距离 (阶段 3A)
  3. parsimony 是否压制长公式 -> 看 avg_len / best_len 的时间趋势 (阶段 3A)

固定条件 (勿改, 改了与历史基线不可比)
---------------------------------------
  股票池 60 只活跃股 / 2023-01-01~2025-12-31 / seed=42
  batch=32 / steps=50 / n_folds=3 / rebal_period=5
  * 股票池名单自 2026-10-15 起固定为 outputs/rl_baseline/pool_snapshot.json (阶段 4.2)。
    删掉该文件才会重新采样 —— 那意味着对照基准改变, 需在文档里注明。
  * 特征张量自 2026-10-15 起含前置预热 (阶段 4.1, 默认 200 交易日), 修复了
    _norm 特征在前 200 日恒为 0 的问题 → 与本日之前的基线**不可直接比数值**
    (此前的"退化占比 51~52%"是预热期假象, 修复后应大幅下降)。

既有能力边界 (重要)
-------------------
smoke 基线只能抓"粗粒度回退" (熵崩塌 / 候选全同 / 合法率暴跌 / 崩溃),
测不出小幅 IC 提升 —— 那是阶段 5 长跑对照的事。它是安全网, 不是效果评估。

输出
----
  outputs/rl_baseline/phase0_<时间戳>.json

用法
----
  E:\\anaconda\\envs\\Agu-2\\python.exe tools/rl_phase0_baseline.py
"""
from __future__ import annotations

import json
import math
import os
import shutil
import sys
import tempfile
import time
import warnings
from datetime import datetime

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

# 评估过程会在"常数截面 / 自由度不足"的窗口上触发大量 numpy/pandas 告警,
# 属于已知的良性噪声 (退化工况), 会淹没进度输出, 这里统一静默。
warnings.filterwarnings("ignore")

from dotenv import load_dotenv  # noqa: E402
from lib.paths import ENV_FILE  # noqa: E402

load_dotenv(ENV_FILE)

import numpy as np  # noqa: E402

np.seterr(all="ignore")

# ---- 固定基线条件 (勿改) ----
SEED = 42
POOL_N = 60
POOL_MIN_DAYS = 200
START_DATE = "2023-01-01"
END_DATE = "2025-12-31"
BATCH = 32
STEPS = 50
N_FOLDS = 5          # 2026-10-19: 4 -> 5, 与原版一致 (块数; 折数 = 块数-1, 即 4 折)
REBAL = 5
RETURN_CANDIDATES = 3

# 3B-6 对照实验开关: RL_EXPOSURE=1 打开暴露惩罚 (默认关, 与生产默认一致)
EXPOSURE_PENALTY = os.environ.get("RL_EXPOSURE", "0") == "1"
EXPOSURE_THRESH = float(os.environ.get("RL_EXPOSURE_THRESH", "0.5"))

OUT_DIR = os.path.join(ROOT, "outputs", "rl_baseline")
# 阶段 4.2: 股票池快照。落盘后所有回跑一律复用同一名单, "同 seed 同池"才真正成立。
POOL_SNAPSHOT = os.path.join(OUT_DIR, "pool_snapshot.json")


def _resolve_pool():
    """取股票池: 优先复用快照, 无快照则新建 (阶段 4.2)

    动因: get_active_stock_pool(60) 返回的名单会随数据变化 —— 实测相邻两版基线
    前 5 名已不同, 导致"固定条件"其实没固定住名单, 跨版本对照只是近似。
    """
    if os.path.exists(POOL_SNAPSHOT):
        with open(POOL_SNAPSHOT, "r", encoding="utf-8") as f:
            snap = json.load(f)
        cached = list(snap.get("codes") or [])
        if len(cached) == POOL_N:
            print(f"[阶段0] 股票池 <- 快照 {os.path.basename(POOL_SNAPSHOT)} "
                  f"(建于 {snap.get('created_at')}) 共 {len(cached)} 只  前 5: {cached[:5]}")
            return cached, snap.get("created_at")
        print(f"[阶段0] 快照只数({len(cached)})与 POOL_N({POOL_N}) 不符 -> 重新采样")

    from lib.factor_evaluator import get_active_stock_pool
    codes = get_active_stock_pool(n=POOL_N, min_days=POOL_MIN_DAYS)
    os.makedirs(OUT_DIR, exist_ok=True)
    snap = {"created_at": time.strftime("%Y-%m-%d %H:%M:%S"),
            "n": len(codes), "min_days": POOL_MIN_DAYS, "codes": codes}
    with open(POOL_SNAPSHOT, "w", encoding="utf-8") as f:
        json.dump(snap, f, ensure_ascii=False, indent=2)
    print(f"[阶段0] 股票池 -> 新建快照 {os.path.basename(POOL_SNAPSHOT)} 共 {len(codes)} 只  "
          f"前 5: {codes[:5]}")
    return codes, snap["created_at"]


def _stat(vals):
    """min/max/mean, 自动剔除 None"""
    v = [x for x in vals if x is not None]
    if not v:
        return {"min": None, "max": None, "mean": None}
    return {"min": min(v), "max": max(v), "mean": sum(v) / len(v)}


def main() -> int:
    from lib.factor_rl.pipeline import run_rl_pipeline
    from lib.factor_rl.vocab import FORMULA_VOCAB, VOCAB_VERSION

    t0 = time.time()
    codes, pool_snapshot_at = _resolve_pool()

    # 断点写到临时目录, 避免污染 data/factor_rl_checkpoints
    ckpt_tmp = tempfile.mkdtemp(prefix="rl_phase0_ckpt_")

    body = {
        "stock_codes": codes,
        "start_date": START_DATE,
        "end_date": END_DATE,
        "rebal_period": REBAL,
        "train_ratio": 0.7,
        "val_ratio": 0.15,
        "random_state": SEED,
        "batch_size": BATCH,
        "train_steps": STEPS,
        "max_formula_len": 8,
        "n_folds": N_FOLDS,
        "return_candidates": RETURN_CANDIDATES,
        "perm_n": 0,
        "use_gpu": False,
        "use_batch_vm": False,
        "n_islands": 1,
        "resume": False,
        "checkpoint_dir": ckpt_tmp,
        "corr_thresh": 0.85,  # 2026-10-19: 0.8 -> 0.85, 3C 回标定对齐原版 CORR_THRESHOLD
                              # (此后基线与旧版 corr 命中率不可直接比, 见缺陷记录 9.16)
        "exposure_penalty": EXPOSURE_PENALTY,  # 3B-6 对照开关
        "exposure_thresh": EXPOSURE_THRESH,
    }

    def progress_cb(step, info):
        if step % 10 == 0 or step == STEPS - 1:
            print(f"    step {step:>3}/{STEPS}  t={time.time() - t0:6.1f}s  "
                  f"best={info['best_score']:.6f} avg_reward={info['avg_reward']:.6f} "
                  f"entropy={info['entropy']:.4f} elite={info['elite_pool_size']} "
                  f"restart={info['restart_count']}", flush=True)

    print(f"[阶段0] smoke 训练: batch={BATCH} steps={STEPS} seed={SEED} n_folds={N_FOLDS}", flush=True)
    try:
        result = run_rl_pipeline(body, progress_cb=progress_cb)
    finally:
        shutil.rmtree(ckpt_tmp, ignore_errors=True)
    elapsed = time.time() - t0

    hist = result.get("training_history") or []
    candidates = result.get("candidates") or []
    # 阶段 4.3a: 停牌/一字板/涨跌停只读诊断 (不参与训练, 与 best_score 无关)
    label_tradability = result.get("label_tradability") or {}

    # ---- 症状量测 ----
    ent_thresh = 0.15 * math.log(FORMULA_VOCAB.size)
    bs = [h.get("batch_std") for h in hist]
    ent = [h.get("entropy") for h in hist]
    n_valid = [h.get("n_valid") for h in hist if h.get("n_valid") is not None]
    n_deg = [h.get("n_degenerate") for h in hist if h.get("n_degenerate") is not None]
    n_total = [h.get("n_total") for h in hist if h.get("n_total") is not None]
    n_corr = [h.get("n_corr_penalized") for h in hist if h.get("n_corr_penalized") is not None]
    avgl = [h.get("avg_len") for h in hist if h.get("avg_len") is not None]

    bs_clean = [x for x in bs if x is not None]
    floor_hit = (sum(1 for x in bs_clean if x < 0.1) / len(bs_clean)) if bs_clean else None
    ent_clean = [x for x in ent if x is not None]
    below = sum(1 for x in ent_clean if x < ent_thresh)
    legal_ratio = (sum(n_valid) / sum(n_total)) if n_total and sum(n_total) > 0 else None
    degenerate_ratio = (sum(n_deg) / sum(n_total)) if n_total and sum(n_total) > 0 else None
    corr_penalized_ratio = (sum(n_corr) / sum(n_total)) if n_total and sum(n_total) > 0 else None
    n_expo = [h.get("n_exposure_penalized") for h in hist
              if h.get("n_exposure_penalized") is not None]
    exposure_penalized_ratio = (sum(n_expo) / sum(n_total)) if n_total and sum(n_total) > 0 else None
    n_disp_gate = [h.get("n_champion_dispersion_gated") for h in hist
                   if h.get("n_champion_dispersion_gated") is not None]
    champion_disp_gate_ratio = (sum(n_disp_gate) / sum(n_total)) \
        if n_total and sum(n_total) > 0 else None
    head_len = sum(avgl[:min(10, len(avgl))]) / max(1, min(10, len(avgl))) if avgl else None
    tail_len = sum(avgl[-min(10, len(avgl)):]) / max(1, min(10, len(avgl))) if avgl else None

    ent_s = _stat(ent_clean)
    ent_s["steps_below_thresh"] = below
    ent_s["n_steps"] = len(ent_clean)
    bs_s = _stat(bs_clean)
    bs_s["floor_threshold"] = 0.1
    bs_s["floor_hit_ratio"] = floor_hit

    symptoms = {
        "entropy_collapse_thresh": ent_thresh,
        "entropy": ent_s,
        "batch_std": bs_s,
        "legal_formula_ratio": legal_ratio,
        "degenerate_ratio": degenerate_ratio,
        # 相关性惩罚命中率 (修复切片前恒为 0 -> 说明该机制从未生效)
        "corr_penalized_ratio": corr_penalized_ratio,
        "exposure_penalized_ratio": exposure_penalized_ratio,
        "champion_dispersion_gated_ratio": champion_disp_gate_ratio,
        "avg_len": {"head10": head_len, "tail10": tail_len, "all": _stat(avgl)},
        "best_len_final": hist[-1].get("best_len") if hist else None,
        # 阶段 4.3a: 只读诊断, 不参与训练
        "label_tradability": label_tradability or None,
    }

    # 3A 轻量复核量测 (2026-10-19): 原版常数 0.3 / -5 / -2 / gate 0.01 的实际命中率
    def _agg(key, total_key="n_total"):
        vals = [h.get(key) for h in hist if h.get(key) is not None]
        tots = [h.get(total_key) for h in hist if h.get(total_key) is not None]
        if not vals or not tots or sum(tots) == 0:
            return None
        return sum(vals) / sum(tots)

    rep_ratio = _agg("n_rep_penalized")
    rep_total = sum(h.get("rep_pen_total") or 0 for h in hist)
    repmean_total = sum(h.get("avg_reward", 0) or 0 for h in hist)
    illegal_ratio = _agg("n_illegal")
    const_ratio = _agg("n_const")
    # 弱 IC (|rank_ic| <= 门控阈值 0.01) 相对全部合法公式
    weak_ic_ratio = _agg("n_weak_ic", "n_valid")
    symptoms["rep_penalized_ratio"] = rep_ratio
    symptoms["rep_pen_total_vs_reward"] = (rep_total / abs(repmean_total)) if repmean_total else None
    symptoms["illegal_ratio"] = illegal_ratio
    symptoms["const_ratio"] = const_ratio
    symptoms["weak_ic_ratio"] = weak_ic_ratio

    # 3C 权重再定标量测 (2026-10-19): 四个加权分量 std 的均值形状 (合法公式)
    comp = [h.get("comp_std") for h in hist if h.get("comp_std")]
    comp_mean = {
        k: (sum(c.get(k, 0.0) for c in comp) / len(comp)) if comp else None
        for k in ("ic", "ir", "layered", "spread", "total")
    }
    symptoms["comp_std_mean"] = comp_mean

    # 3B-1 覆盖率复核 (2026-10-19): 分布退化那一支是否已被 spread 分量自然压低
    disp_rows = [h.get("disp_stat") for h in hist if h.get("disp_stat")]
    disp_mean = {}
    if disp_rows:
        for k in ("uniq_med", "kurt_med", "n_low_uniq", "n_high_uniq",
                  "spread_low_uniq", "spread_high_uniq"):
            vals = [d.get(k) for d in disp_rows if d.get(k) is not None]
            disp_mean[k] = (sum(vals) / len(vals)) if vals else None
    symptoms["disp_stat_mean"] = disp_mean or None

    # ---- 落盘 ----
    os.makedirs(OUT_DIR, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    out_path = os.path.join(OUT_DIR, f"phase0_{stamp}.json")
    payload = {
        "meta": {
            "stage": 0,
            "created_at": datetime.now().isoformat(timespec="seconds"),
            "elapsed_sec": round(elapsed, 1),
            "vocab_version": VOCAB_VERSION,
            "vocab_size": FORMULA_VOCAB.size,
            "config": {
                "seed": SEED, "pool_n": POOL_N, "pool_min_days": POOL_MIN_DAYS,
                "start_date": START_DATE, "end_date": END_DATE,
                "batch_size": BATCH, "train_steps": STEPS,
                "n_folds": N_FOLDS, "rebal_period": REBAL,
                "max_formula_len": 8, "use_batch_vm": False, "use_gpu": False,
                "exposure_penalty": EXPOSURE_PENALTY,
            },
            "n_stocks": result.get("n_stocks"),
            "n_dates": result.get("n_dates"),
            # 阶段 4.2: 记录池快照来源与完整名单, 使跨版本对照可追溯到"是否同池"
            "pool_snapshot_at": pool_snapshot_at,
            "codes": codes,
            # 阶段 4.3b: 股票池选样口径与偏差说明 (只报告, 不改行为)
            # 基线是"显式传名单"给 pipeline 的, pipeline 看不到名单来源;
            # 这里按真实来源(活跃股快照)记录, 避免被误读成"无筛选名单"。
            "pool_bias": {
                "selection": "active_recent_volume_snapshot",
                "snapshot_at": pool_snapshot_at,
                "note": ("快照来源于'当前时点近 30 日成交额活跃股'：含幸存者偏差"
                         "（退市/长期停牌股被排除）与前视偏差（用今天的流动性选历史区间）；"
                         "快照只保证跨版本同池，不消除偏差"),
            },
            "pipeline_pool_bias": result.get("pool_bias"),
        },
        "best": result.get("best"),
        "best_score": result.get("best_score"),
        "elite_pool_size": result.get("elite_pool_size"),
        "restart_count": result.get("restart_count"),
        "n_candidates": len(candidates),
        "candidates": [
            {
                "expr": c.get("expr"),
                "rank_ic": c.get("rank_ic"),
                "rank_ic_ir": c.get("rank_ic_ir"),
                "direction": c.get("direction"),
                "test_rank_ic": c.get("test_rank_ic"),
                "test_t": c.get("test_t"),
                "oos_ok": c.get("oos_ok"),
                "split_fold_ics": c.get("split_fold_ics"),
                "split_mean_ic": c.get("split_mean_ic"),
                "split_same_sign_ratio": c.get("split_same_sign_ratio"),
                "split_n_windows": c.get("split_n_windows"),
                "split_window_days": c.get("split_window_days"),
                "p_value": c.get("p_value"),
            }
            for c in candidates
        ],
        "symptoms": symptoms,
        "training_history": hist,
    }
    with open(out_path, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, indent=2)

    # ---- 控制台摘要 ----
    print()
    print("=" * 74)
    print(f"阶段 0 基线完成  用时 {elapsed:.1f}s   词表 {VOCAB_VERSION} (size={FORMULA_VOCAB.size})")
    print(f"  股票池 {result.get('n_stocks')} 只 x {result.get('n_dates')} 交易日")
    print(f"  best_score = {result.get('best_score')}")
    print(f"  best       = {(result.get('best') or {}).get('formula', '')}")
    print(f"  候选数 = {len(candidates)}   elite_pool = {result.get('elite_pool_size')}   "
          f"restart = {result.get('restart_count')}")
    print("-" * 74)
    print("症状量测 (用于验证阶段 3A 的三条诊断):")
    if bs_clean:
        print(f"  [1] batch_std   min={symptoms['batch_std']['min']:.6f} "
              f"mean={symptoms['batch_std']['mean']:.6f} max={symptoms['batch_std']['max']:.6f}")
        print(f"      地板 0.1 触发率 = {floor_hit:.2%}  "
              f"-> {'诊断成立: 地板恒触发, 白化失效' if floor_hit > 0.9 else '需进一步观察'}")
    if ent_clean:
        print(f"  [2] entropy     min={symptoms['entropy']['min']:.4f} "
              f"mean={symptoms['entropy']['mean']:.4f} max={symptoms['entropy']['max']:.4f}")
        print(f"      坍塌阈值 = {ent_thresh:.4f}  低于阈值的步数 = {below}/{len(ent_clean)}  "
              f"-> {'无坍塌, 探索压力尚可' if below == 0 else '出现坍塌'}")
    if legal_ratio is not None:
        print(f"  [3] 合法公式占比 = {legal_ratio:.4f}")
    if degenerate_ratio is not None:
        print(f"  [4] 退化(分不出完整 {5} 层)公式占比 = {degenerate_ratio:.4f}")
    if corr_penalized_ratio is not None:
        print(f"  [5] 相关性惩罚命中率 = {corr_penalized_ratio:.4f}  "
              f"-> {'机制已生效' if corr_penalized_ratio > 0 else '恒为 0: 该机制仍未生效'}")
    if exposure_penalized_ratio is not None:
        print(f"  [5b] 暴露惩罚命中率 = {exposure_penalized_ratio:.4f} "
              f"(开关={'开' if EXPOSURE_PENALTY else '关'})  -> "
              f"{'暴露押注已被惩罚' if exposure_penalized_ratio > 0 else ('开关已开但 0 命中' if EXPOSURE_PENALTY else '未启用')}")
    if rep_ratio is not None:
        rep_frac_std = rep_total / max(1, len(ent_clean)) / (bs_s["mean"] or 1.0)
        print(f"  [6] 重复惩罚(+0.3)命中率 = {rep_ratio:.4f}  "
              f"每step总量级 = {rep_total / max(1, len(ent_clean)):.3f} "
              f"(≈ {rep_frac_std:.4f} x batch_std_mean)")
    if head_len is not None:
        print(f"      平均公式长度: 前10步={head_len:.2f} 末10步={tail_len:.2f} "
              f"-> {'长度被压制' if tail_len < head_len - 0.5 else '长度基本稳定'}")
    if illegal_ratio is not None or const_ratio is not None:
        print(f"  [7] 非法(-5)/常数(-2)命中率 = "
              f"{(illegal_ratio or 0):.4f} / {(const_ratio or 0):.4f}  "
              f"-> {'非法压力过强' if (illegal_ratio or 0) + (const_ratio or 0) > 0.1 else '压力轻微, 拦截为主'}")
    if weak_ic_ratio is not None:
        print(f"  [8] 弱IC(|ic|<=0.01)占合法公式比 = {weak_ic_ratio:.4f}  "
              f"-> {'门控几乎只剩看方向' if weak_ic_ratio < 0.15 else '门控在打折弱因子'}")
    if comp_mean.get("total"):
        t = comp_mean["total"]
        shares = {k: (v * v / (t * t)) for k, v in comp_mean.items()
                  if k != "total" and (t * t) > 0}
        print(f"  [9] 分量std均值  ic={comp_mean['ic']:.3f} ir={comp_mean['ir']:.3f} "
              f"layered={comp_mean['layered']:.3f} spread={comp_mean['spread']:.3f} "
              f"total={t:.3f}")
        print(f"      方差占比(独立近似) = "
              + "  ".join(f"{k}={v:.2%}" for k, v in shares.items()))
    ds = symptoms.get("disp_stat_mean") or {}
    if ds.get("uniq_med") is not None:
        print(f"  [10] 离散度诊断  uniq_med={ds['uniq_med']:.4f} "
              f"kurt_med={ds['kurt_med']:.3f}  "
              f"|spread| 低唯一率组={ds.get('spread_low_uniq') or 0:.4f} vs "
              f"其余组={ds.get('spread_high_uniq') or 0:.4f} "
              f"(n={ds['n_low_uniq']:.1f}/{ds['n_high_uniq']:.1f})")
    if champion_disp_gate_ratio is not None:
        print(f"  [11] 冠军离散度闸门命中率 = {champion_disp_gate_ratio:.4f}  "
              f"-> {'闸门未误伤' if champion_disp_gate_ratio == 0 else '已拦截验证段不可用的候选'}")
    if label_tradability:
        print(f"  [12] 停牌/一字板(只读)  停牌行={label_tradability.get('suspend_row_ratio', 0):.2%} "
              f"一字板={label_tradability.get('flat_row_ratio', 0):.2%} "
              f"涨跌停(近似)={label_tradability.get('limit_row_ratio', 0):.2%}  "
              f"标签入场/出场涉及停牌={label_tradability.get('entry_suspend_ratio', 0):.2%}/"
              f"{label_tradability.get('exit_suspend_ratio', 0):.2%}  "
              f"一字板={label_tradability.get('entry_flat_ratio', 0):.2%}/"
              f"{label_tradability.get('exit_flat_ratio', 0):.2%}  -> 只报告, 不进训练")
    print("-" * 74)
    print(f"已落盘: {out_path}")
    print("=" * 74)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
