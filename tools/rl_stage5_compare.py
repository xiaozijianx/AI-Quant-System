"""阶段 5 对照重训运行器

固定条件: 同股票池快照 / 同日期段 / 同 fold 结构, 只切换:
  - 奖励权重 (新默认 0.6/0.5 vs 旧默认 0.2/0.2)
  - corr_thresh (0.85 vs 0.80)
  - 暴露惩罚开关 (关/开)

矩阵: A/B/C/D x seeds, 默认 A/B/C/D x [42, 2024] = 8 组。
每组独立输出 JSON, 并增量维护 summary.json。

用法:
  python tools/rl_stage5_compare.py --groups A,B,C,D --seeds 42,2024
  python tools/rl_stage5_compare.py --groups A --steps 3 --batch 32 --out-dir outputs/rl_stage5_smoke
"""

import argparse
import glob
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

# 收尾筛选会在"常数截面 / 自由度不足"的窗口上触发大量 numpy/pandas 告警,
# 属于已知良性噪声 (与阶段 0 基线同样静默)
warnings.filterwarnings("ignore")

from dotenv import load_dotenv

from lib.paths import ENV_FILE

load_dotenv(ENV_FILE)

import numpy as np
import torch

np.seterr(all="ignore")

# 固定线程数, 保证同 seed 的 8 组在相同并行度下运行 (避免线程调度造成轨迹分叉)
# 可用 RL_STAGE5_THREADS 覆盖: 8 组并发时建议 2, 单组顺序跑时可用 4。
_THREADS = int(os.environ.get(
    "RL_STAGE5_THREADS", str(max(1, min(4, os.cpu_count() or 4)))))
torch.set_num_threads(_THREADS)

from lib.factor_rl.pipeline import run_rl_pipeline

POOL_SNAPSHOT = os.path.join(ROOT, "outputs", "rl_baseline", "pool_snapshot.json")

# 阶段 5 对照矩阵
GROUPS = {
    "A": {"name": "new_default_expo_off", "layered": 0.6, "spread": 0.5,
          "corr": 0.85, "exposure": False},
    "B": {"name": "old_weights_expo_off", "layered": 0.2, "spread": 0.2,
          "corr": 0.80, "exposure": False},
    "C": {"name": "new_default_expo_on", "layered": 0.6, "spread": 0.5,
          "corr": 0.85, "exposure": True},
    "D": {"name": "old_weights_expo_on", "layered": 0.2, "spread": 0.2,
          "corr": 0.80, "exposure": True},
}


def _resolve_pool():
    """读取固定股票池快照; 不存在时直接报错, 避免阶段 5 偷偷换池"""
    if not os.path.exists(POOL_SNAPSHOT):
        raise FileNotFoundError(
            f"缺少股票池快照: {POOL_SNAPSHOT}; 请先跑 tools/rl_phase0_baseline.py")
    with open(POOL_SNAPSHOT, "r", encoding="utf-8") as f:
        snap = json.load(f)
    codes = snap.get("codes") if isinstance(snap, dict) else snap
    if not codes:
        raise ValueError(f"股票池快照为空: {POOL_SNAPSHOT}")
    return list(codes), snap.get("created_at") if isinstance(snap, dict) else None


def _finite(vals):
    return [float(v) for v in vals if v is not None and math.isfinite(float(v))]


def _stat(vals):
    vals = _finite(vals)
    if not vals:
        return None
    arr = np.array(vals, dtype=float)
    return {
        "n": int(arr.size),
        "mean": float(arr.mean()),
        "median": float(np.median(arr)),
        "min": float(arr.min()),
        "max": float(arr.max()),
    }


def _summarize(result, elapsed_sec):
    """把单组结果压成可横向比较的指标 (best_score 只作量级参考)"""
    hist = result.get("training_history") or []
    cands = result.get("candidates") or []
    n_total = sum(h.get("n_total") or 0 for h in hist)
    n_valid = sum(h.get("n_valid") or 0 for h in hist)
    n_deg = sum(h.get("n_degenerate") or 0 for h in hist)
    n_corr = sum(h.get("n_corr_penalized") or 0 for h in hist)
    n_expo = sum(h.get("n_exposure_penalized") or 0 for h in hist)
    n_champ = sum(h.get("n_champion_dispersion_gated") or 0 for h in hist)

    ent = _finite([h.get("entropy") for h in hist])
    ent_thresh = 0.15 * math.log(result.get("vocab_size") or 135)
    comp = [h.get("comp_std") or {} for h in hist]
    comp_mean = {}
    for key in ("ic", "ir", "layered", "spread", "total"):
        vals = [c.get(key) for c in comp if c.get(key) is not None]
        comp_mean[key] = float(np.mean(vals)) if vals else None

    test_ic = _finite([c.get("test_rank_ic") for c in cands])
    test_t = _finite([c.get("test_t") for c in cands])
    split_ratio = _finite([c.get("split_same_sign_ratio") for c in cands])
    pvals = _finite([c.get("p_value") for c in cands])

    return {
        "best_score": result.get("best_score"),
        "elite_pool_size": result.get("elite_pool_size"),
        "restart_count": result.get("restart_count"),
        "n_steps": len(hist),
        "n_candidates": len(cands),
        "n_oos_ok": sum(1 for c in cands if c.get("oos_ok")),
        "n_significant": sum(1 for c in cands if c.get("significant")),
        "test_rank_ic": _stat(test_ic),
        "test_t": _stat(test_t),
        "split_same_sign_ratio": _stat(split_ratio),
        "p_value": _stat(pvals),
        "entropy": {
            "min": float(np.min(ent)) if ent else None,
            "last10_mean": float(np.mean(ent[-10:])) if ent else None,
            "collapse_thresh": ent_thresh,
            "steps_below_collapse": int(sum(1 for x in ent if x < ent_thresh)),
        },
        "legal_ratio": (n_valid / n_total) if n_total else None,
        "degenerate_ratio": (n_deg / n_total) if n_total else None,
        "corr_hit_ratio": (n_corr / n_total) if n_total else None,
        "exposure_hit_ratio": (n_expo / n_total) if n_total else None,
        "champion_gate_ratio": (n_champ / n_total) if n_total else None,
        "comp_std_mean": comp_mean,
        "label_tradability": result.get("label_tradability"),
        "pool_bias": result.get("pool_bias"),
        "elapsed_sec": round(elapsed_sec, 1),
    }


def _run_one(group, seed, codes, steps, batch, out_dir, batch_vm, force,
             return_candidates, pool_type="", pool_ref="", industry_neutral=False,
             tag="", test_ratio=None, test_days=None):
    cfg = GROUPS[group]
    run_id = f"{tag + '_' if tag else ''}{group}_{seed}"
    out_path = os.path.join(out_dir, f"stage5_{run_id}.json")
    if os.path.exists(out_path) and not force:
        # 只有"成功且带 summary"的结果才跳过; 失败 JSON (error) 必须重跑
        try:
            with open(out_path, "r", encoding="utf-8") as f:
                prev = json.load(f)
        except Exception:
            prev = {}
        if prev.get("summary"):
            print(f"[stage5] 跳过已完成: {run_id} ({out_path})", flush=True)
            return run_id, cfg, None
        print(f"[stage5] 上次失败, 重跑: {run_id} ({prev.get('error')})", flush=True)

    # 每组独立临时目录, 避免 8 组并发时写到同一个默认 checkpoint 目录
    ckpt_tmp = tempfile.mkdtemp(prefix=f"stage5_{run_id}_")
    body = {
        "pool_type": pool_type, "pool_ref": pool_ref,
        "stock_codes": [] if pool_type else codes,
        "start_date": "2023-01-01", "end_date": "2025-12-31",
        "train_ratio": 0.7, "val_ratio": 0.15,
        "rebal_period": 5, "random_state": seed,
        "batch_size": batch, "train_steps": steps,
        "max_formula_len": 8, "n_folds": 5, "wf_gap": 20,
        "n_islands": 1, "use_gpu": False, "use_batch_vm": batch_vm,
        "reward_ic_weight": 1.0, "reward_ir_weight": 0.3,
        "reward_layered_weight": cfg["layered"],
        "reward_spread_weight": cfg["spread"],
        "corr_thresh": cfg["corr"],
        "exposure_penalty": cfg["exposure"],
        "exposure_thresh": 0.5,
        "industry_neutral": industry_neutral,
        "return_candidates": return_candidates,
        "checkpoint_dir": ckpt_tmp,
    }
    if test_days is not None:
        body["test_days"] = int(test_days)
        body.pop("val_ratio", None)
    elif test_ratio is not None:
        body["test_ratio"] = float(test_ratio)
        # 三段必须互补: 指定测试段后, 验证段 = 1 - 训练 - 测试
        body["val_ratio"] = round(1.0 - body["train_ratio"] - float(test_ratio), 6)
    t0 = time.time()
    print(f"[stage5] 开始 {run_id} | {cfg['name']} | steps={steps} batch={batch} "
          f"seed={seed} threads={_THREADS} batch_vm={batch_vm}", flush=True)

    def _progress(step, info):
        # 每 10 步打印一次, 便于长跑时判断进度与速度
        if step % 10 == 0 or step == steps - 1:
            print(f"[stage5] {run_id} step {step}/{steps} "
                  f"t={(time.time() - t0) / 60:.1f}min "
                  f"best={info['best_score']:.4f} ent={info['entropy']:.3f} "
                  f"elite={info['elite_pool_size']} restart={info['restart_count']}",
                  flush=True)

    ok = False
    try:
        result = run_rl_pipeline(body, progress_cb=_progress)
        elapsed = time.time() - t0
        summary = _summarize(result, elapsed)
        payload = {
            "run_id": run_id,
            "group": group,
            "config": cfg,
            "seed": seed,
            "steps": steps,
            "batch": batch,
            "batch_vm": batch_vm,
            "return_candidates": return_candidates,
            "threads": _THREADS,
            "test_ratio": test_ratio,
            "test_days": test_days,
            "created_at": datetime.now().isoformat(timespec="seconds"),
            "summary": summary,
            "industry_neutral_meta": result.get("industry_neutral_meta"),
            "best": result.get("best"),
            "candidates": result.get("candidates"),
            "training_history": result.get("training_history"),
        }
        with open(out_path, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False, indent=2)
        print(f"[stage5] 完成 {run_id} | best={summary['best_score']:.6f} "
              f"| oos_ok={summary['n_oos_ok']}/{summary['n_candidates']} "
              f"| entropy_min={summary['entropy']['min']:.4f} "
              f"| 用时 {elapsed/60:.1f} min", flush=True)
        ok = True
    except Exception as e:
        elapsed = time.time() - t0
        # 失败时尽量从最后一个断点抢救 training_history, 避免只留下错误字符串
        hist, last_step = [], None
        try:
            files = sorted(
                glob.glob(os.path.join(ckpt_tmp, "ckpt_step_*.pt")),
                key=lambda p: int(os.path.basename(p).split("_")[-1].split(".")[0]))
            if files:
                ck = torch.load(files[-1], map_location="cpu")
                hist = ck.get("training_history") or []
                last_step = ck.get("step")
        except Exception:
            pass
        payload = {
            "run_id": run_id, "group": group, "config": cfg, "seed": seed,
            "steps": steps, "batch": batch,
            "created_at": datetime.now().isoformat(timespec="seconds"),
            "error": f"{type(e).__name__}: {e}",
            "elapsed_sec": round(elapsed, 1),
            "last_ckpt_step": last_step,
            "checkpoint_dir": ckpt_tmp,
            "training_history": hist,
        }
        with open(out_path, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False, indent=2)
        print(f"[stage5] 失败 {run_id}: {type(e).__name__}: {e} "
              f"| 已抢救 history {len(hist)} 步 (最后断点 {last_step})", flush=True)
    finally:
        if ok:
            shutil.rmtree(ckpt_tmp, ignore_errors=True)
        else:
            # 失败时保留断点目录, 便于续训或事后分析
            print(f"[stage5] 保留断点目录: {ckpt_tmp}", flush=True)
    return run_id, cfg, summary if "summary" in locals() else None


def _update_summary(out_dir):
    """从各组 JSON 重建 summary, 按 group/seed 排序"""
    rows = []
    for fn in sorted(os.listdir(out_dir)):
        if not fn.startswith("stage5_") or not fn.endswith(".json"):
            continue
        if fn == "summary.json":
            continue
        try:
            with open(os.path.join(out_dir, fn), "r", encoding="utf-8") as f:
                d = json.load(f)
        except Exception:
            continue
        if d.get("summary"):
            rows.append({
                "run_id": d.get("run_id"),
                "group": d.get("group"),
                "config": d.get("config"),
                "seed": d.get("seed"),
                **d["summary"],
            })
    rows.sort(key=lambda r: (str(r.get("group")), int(r.get("seed") or 0)))
    path = os.path.join(out_dir, "summary.json")
    with open(path, "w", encoding="utf-8") as f:
        json.dump(rows, f, ensure_ascii=False, indent=2)
    return path, rows


def main():
    ap = argparse.ArgumentParser(description="阶段 5 对照重训")
    ap.add_argument("--groups", default="A,B,C,D", help="逗号分隔: A,B,C,D")
    ap.add_argument("--seeds", default="42,2024", help="逗号分隔的随机种子")
    ap.add_argument("--steps", type=int, default=800)
    ap.add_argument("--batch", type=int, default=96)
    ap.add_argument("--out-dir", default=os.path.join(ROOT, "outputs", "rl_stage5"))
    ap.add_argument("--batch-vm", action="store_true", help="启用 BatchStackVM (默认关闭)")
    ap.add_argument("--return-candidates", type=int, default=5,
                    help="每组落盘的候选数 (越小收尾筛选越快, 默认 5)")
    ap.add_argument("--force", action="store_true", help="已存在的组也重跑")
    ap.add_argument("--pool-type", default="",
                    help="改用指定股票池 (如 industry2), 空=用池快照")
    ap.add_argument("--pool-ref", default="", help="池子项引用 (如 军工电子)")
    ap.add_argument("--industry-neutral", action="store_true",
                    help="开启申万二级板块中性化 (默认关)")
    ap.add_argument("--tag", default="", help="run_id 前缀, 便于区分不同池的产物")
    ap.add_argument("--test-ratio", type=float, default=None,
                    help="测试段比例 (如 0.03 约 1 个月); 缺省沿用 train/val 推出的 0.15")
    ap.add_argument("--test-days", type=int, default=None,
                    help="测试段交易日数 (如 21 约 1 个月); 其余整段按 n_folds 切折")
    args = ap.parse_args()

    groups = [g.strip().upper() for g in args.groups.split(",") if g.strip()]
    seeds = [int(s.strip()) for s in args.seeds.split(",") if s.strip()]
    for g in groups:
        if g not in GROUPS:
            raise ValueError(f"未知组: {g} (可选 {list(GROUPS)})")
    if args.pool_type:
        if not args.pool_ref:
            raise ValueError("--pool-type 需要同时给 --pool-ref")
        from lib.factor_evaluator import get_pool_stocks
        codes = get_pool_stocks(args.pool_type, args.pool_ref, n=80, min_days=200)
        snapshot_at = f"{args.pool_type}:{args.pool_ref} (实时解析)"
        if not codes:
            raise ValueError(f"股票池为空: {args.pool_type}/{args.pool_ref}")
    else:
        codes, snapshot_at = _resolve_pool()
    os.makedirs(args.out_dir, exist_ok=True)
    print(f"[stage5] 池 {snapshot_at} | {len(codes)} 只 | threads={_THREADS} "
          f"| steps={args.steps} batch={args.batch} batch_vm={args.batch_vm} "
          f"| industry_neutral={args.industry_neutral}", flush=True)

    for g in groups:
        for seed in seeds:
            _run_one(g, seed, codes, args.steps, args.batch,
                     args.out_dir, args.batch_vm, args.force,
                     args.return_candidates,
                     pool_type=args.pool_type, pool_ref=args.pool_ref,
                     industry_neutral=args.industry_neutral, tag=args.tag,
                     test_ratio=args.test_ratio, test_days=args.test_days)
            _update_summary(args.out_dir)

    path, rows = _update_summary(args.out_dir)
    print(f"[stage5] 汇总 -> {path} ({len(rows)} 组)", flush=True)
    for r in rows:
        print(f"  {r['run_id']}: best={r.get('best_score'):.4f} "
              f"oos_ok={r.get('n_oos_ok')}/{r.get('n_candidates')} "
              f"deg={r.get('degenerate_ratio')} ent_min={r.get('entropy', {}).get('min')}",
              flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
