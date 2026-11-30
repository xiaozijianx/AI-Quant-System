"""滚动重挖评估 (模拟真实生产: 训练到 T, 测试 T+1 个月, 逐月往后滚)

每个窗口都是**独立训练**: 用 [测试月 - train_months, 测试月前一个月末] 训练,
最后 test_days 个交易日作为测试段 (不参与训练/选择), 然后记录该月的样本外 IC。

用法:
  python tools/rl_rolling_eval.py --test-start 2024-01-01 --test-end 2024-12-31 \
      --train-months 24 --steps 300 --batch 64 --seed 42
  python tools/rl_rolling_eval.py ... --limit 2 --steps 20   # 冒烟

产物: outputs/rl_rolling/<tag>/window_YYYY-MM.json + summary.json
"""

import argparse
import glob
import hashlib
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

warnings.filterwarnings("ignore")

from dotenv import load_dotenv

from lib.paths import ENV_FILE

load_dotenv(ENV_FILE)

import numpy as np
import pandas as pd
import torch

np.seterr(all="ignore")


def _month_starts(start: str, end: str):
    """返回 [start, end] 之间每个月的第一天"""
    s = pd.Timestamp(start).replace(day=1)
    e = pd.Timestamp(end).replace(day=1)
    out = []
    cur = s
    while cur <= e:
        out.append(cur)
        cur = cur + pd.offsets.MonthBegin(1)
    return out


def _ref_calendar(start: str, end: str):
    """参考交易日历 (用 600000.SH)"""
    from lib.backtest_data import load_daily_kline
    df = load_daily_kline("600000.SH", start, end, prefer="mysql")
    if df is None or len(df) < 50:
        raise RuntimeError("无法获取参考交易日历")
    return sorted(df.index)


def _summarize_window(res, elapsed, window=""):
    cands = res.get("candidates") or []
    hist = res.get("training_history") or []
    tic = [c.get("test_rank_ic") for c in cands if c.get("test_rank_ic") is not None]
    tval = [c.get("test_t") for c in cands if c.get("test_t") is not None]
    ent = [h.get("entropy") for h in hist if h.get("entropy") is not None]
    tps = [c.get("test_components") for c in cands if c.get("test_components")]
    # 生产视角: 交付的是"训练分最高的那条" (candidates 已按 |train IC| 排序)
    top = cands[0] if cands else {}
    top_tp = top.get("test_components") or {}

    def _med(key):
        vals = [t.get(key) for t in tps if t.get(key) is not None]
        return float(np.median(vals)) if vals else None

    return {
        "window": window,
        "n_candidates": len(cands),
        # 本轮因子池前 N 条的平均截面相关 (多样性机制的直接作用对象, 与收尾去重无关)
        "pool_div": res.get("pool_div"),
        "n_oos_evaluable": sum(1 for c in cands if c.get("oos_evaluable")),
        "n_oos_ok": sum(1 for c in cands if c.get("oos_ok")),
        "delivered_test_ic": top.get("test_rank_ic"),
        "delivered_test_ir": top.get("test_rank_ic_ir"),
        "delivered_test_t": top.get("test_t"),
        "delivered_positive_ratio": top.get("test_ic_positive_ratio"),
        "delivered_direction": top.get("direction"),
        # 测试段四分量 (与训练同一套定义)
        "delivered_layered": top_tp.get("layered"),
        "delivered_spread": top_tp.get("spread"),
        # 多头腿 (顶层 - 全池均值): A 股只能做多, 判据用它而不是多空价差
        "delivered_long_excess": top_tp.get("long_excess"),
        "delivered_layers_eff": top_tp.get("layers_eff"),
        "delivered_degenerate": top_tp.get("degenerate"),
        "cand_layered_median": _med("layered"),
        "cand_spread_median": _med("spread"),
        "cand_icir_median": _med("rank_ic_ir"),
        "delivered_expr": top.get("expr"),
        "delivered_train_ic": top.get("rank_ic"),
        "cand_test_ic_median": float(np.median(tic)) if tic else None,
        "cand_test_ic_mean": float(np.mean(tic)) if tic else None,
        "cand_test_t_max": float(np.max(tval)) if tval else None,
        "best_score": res.get("best_score"),
        "restart_count": res.get("restart_count"),
        "entropy_min": float(np.min(ent)) if ent else None,
        "n_flat_candidates": res.get("n_flat_candidates"),
        "split": res.get("split"),
        "elapsed_sec": round(elapsed, 1),
    }


def _run_window(month, args, ref_idx, train_start_str, study_end_str, test_days,
                codes=None):
    from lib.factor_rl.pipeline import run_rl_pipeline

    tag = month.strftime("%Y-%m")
    out_path = os.path.join(args.out_dir, f"window_{tag}.json")
    if os.path.exists(out_path) and not args.force:
        try:
            prev = json.load(open(out_path, encoding="utf-8"))
            if prev.get("summary"):
                print(f"[roll] 跳过已完成 {tag}", flush=True)
                return prev
        except Exception:
            pass

    ckpt = tempfile.mkdtemp(prefix=f"roll_{tag}_")
    body = {
        "start_date": train_start_str,
        "end_date": study_end_str,
        "test_days": int(test_days),
        "batch_size": args.batch,
        "train_steps": args.steps,
        "max_formula_len": 8,
        "n_folds": args.n_folds,
        "wf_gap": int(args.wf_gap),
        "wf_val_days": int(args.val_days),
        # 天级时间衰减 (交易日半衰期, 0=关闭): 训练段逐日加权, 验证段不加权
        "sample_halflife_days": float(args.sample_halflife_days),
        "n_islands": 1,
        "use_gpu": False,
        "use_batch_vm": args.batch_vm,
        "reward_ic_weight": 1.0,
        "reward_ir_weight": 0.3,
        "reward_layered_weight": 0.6,
        "reward_spread_weight": 0.5,
        "corr_thresh": 0.85,
        "exposure_penalty": False,
        "exposure_thresh": 0.5,
        "industry_neutral": args.industry_neutral,
        "extra_full_fold": bool(args.extra_full_fold),
        "extra_fold_mode": args.extra_fold_mode,
        "return_candidates": args.return_candidates,
        "random_state": args.seed,
        "rebal_period": args.rebal_period,
        # 近期加权: 月 -> 交易日 (按 21 日/月换算); 0 表示关闭
        "reward_recency_halflife": (float(args.recency_halflife_months) * 21.0
                                    if args.recency_halflife_months > 0 else 0.0),
        "checkpoint_dir": ckpt,
        # 多样性惩罚: tau/lambda 控制强度, pool_top 控制"本轮因子池"并入库的条数
        # (0 = 只用跨子挖掘库, 即此前 E2/E2b 的口径)
        "diversity_tau": float(args.div_tau),
        "diversity_lambda": float(args.div_lambda),
        "diversity_pool_top": int(args.div_pool_top),
        "diversity_refresh_steps": int(args.div_refresh_steps),
        # 正交残差: 第二次起子挖掘的目标换成"扣掉库能解释部分后的收益" (库为空时自动退化)
        "residual_target": bool(args.residual_target),
        # 外部残差库 (表达式) 与 Barra 价量风格库: 非空时第 1 轮就做残差目标
        "library_exprs": [x.strip() for x in str(args.library_exprs).split(",") if x.strip()],
        "residual_style_lib": bool(args.residual_style_lib),
        # 多头口径: 第 4 分量由"多空价差"换成"多头超额" (不奖励空头腿)
        "reward_long_only": bool(args.reward_long_only),
    }
    # 固定池: 所有窗口用同一份代码名单 (不随窗口变化)
    if codes:
        body["stock_codes"] = list(codes)
    elif args.pool_type and args.pool_ref:
        body["pool_type"] = args.pool_type
        body["pool_ref"] = args.pool_ref
    else:
        snap = json.load(open(os.path.join(ROOT, "outputs", "rl_baseline",
                                           "pool_snapshot.json"), encoding="utf-8"))
        body["stock_codes"] = snap.get("codes") if isinstance(snap, dict) else snap

    t0 = time.time()
    print(f"[roll] 开始 {tag} | 训练 {train_start_str} ~ {study_end_str} | "
          f"测试 {test_days} 日 | 步数 {args.steps} batch {args.batch}", flush=True)

    # 大挖掘 = 同窗口内 K 次子挖掘顺序执行, 共享"本窗口临时因子库"。
    # 月之间仍然并行 (分片互不通信), 库只在本窗口内累积, 不跨窗口、不跨分片。
    _K = max(1, int(getattr(args, "subruns", 1) or 1))
    if _K > 1:
        _per = int(getattr(args, "div_steps", 0) or 0) or max(20, int(args.steps) // _K)
        _tau = float(getattr(args, "div_tau", 0.0) or 0.0)
        _lam = float(getattr(args, "div_lambda", 0.0) or 0.0)
        _cap = int(getattr(args, "library_max", 6) or 6)
        # 种子库: 接在"已有若干次子挖掘"后面继续跑, 而不是从头重跑。
        # 只读取上一个运行的 library 与 subruns, 不依赖它的断点 (断点跑完即删)。
        library = []
        _seed_subs = []
        _lib_dir = str(getattr(args, "seed_library_from", "") or "")
        if _lib_dir:
            _prev_path = os.path.join(_lib_dir, f"window_{tag}.json")
            if not os.path.exists(_prev_path):
                print(f"[roll] 种子库缺失 {_prev_path}, 本窗口按空库跑", flush=True)
            else:
                _prev = json.load(open(_prev_path, encoding="utf-8"))
                library = list(_prev.get("library") or [])[:_cap]
                _seed_subs = list(_prev.get("subruns") or [])
                print(f"[roll] {tag} 种子库 {len(library)} 条 (接在 "
                      f"{len(_seed_subs)} 次子挖掘之后)", flush=True)
        _off = len(_seed_subs)
        subs = []
        print(f"[roll] {tag} 大挖掘: 新增 {_K} 次子挖掘 × {_per} 步 (累计 {_off + _K}) | "
              f"库上限 {_cap} | tau={_tau:g} lambda={_lam:g}", flush=True)
        try:
            for i in range(_K):
                body_i = dict(body)
                body_i["train_steps"] = _per
                # 每次子挖掘用独立的随机轨迹 (否则第二次只是重复同一条路径)
                body_i["random_state"] = int(args.seed) + 1000 * (i + _off)
                body_i["library_exprs"] = [x["expr"] for x in library]
                body_i["diversity_tau"] = _tau
                body_i["diversity_lambda"] = _lam
                # 一次性挖掘内的多样性: 把本轮因子池前 K 条并入 R² 库
                body_i["diversity_pool_top"] = int(getattr(args, "div_pool_top", 0) or 0)
                body_i["diversity_refresh_steps"] = int(
                    getattr(args, "div_refresh_steps", 25) or 25)
                t_i = time.time()
                _idx = i + _off

                def _prog(step, info, _i=_idx, _t=t_i):
                    if step % 25 == 0 or step == _per - 1:
                        print(f"[roll] {tag} 子挖掘{_i + 1} step {step}/{_per} "
                              f"t={(time.time() - _t) / 60:.1f}min "
                              f"best={info['best_score']:.3f} ent={info['entropy']:.2f}",
                              flush=True)

                res_i = run_rl_pipeline(body_i, progress_cb=_prog)
                s_i = _summarize_window(res_i, time.time() - t_i, tag)
                e_i = s_i.get("delivered_expr")
                subs.append({"subrun": _idx + 1, "steps": _per,
                             "seed": body_i["random_state"],
                             "library_size": len(library),
                             "expr": e_i, "summary": s_i})
                print(f"[roll] {tag} 子挖掘{_idx + 1} 完成 | testIC={s_i['delivered_test_ic']} "
                      f"| trainIC={s_i.get('delivered_train_ic')}", flush=True)
                # 无条件入册 (只按 |train IC| 排序 + 上限淘汰), 不做质量门槛:
                # 入册只作为"去重参考", 质量筛在离线合成阶段再做, 避免训练算力浪费。
                if e_i:
                    library.append({"expr": e_i,
                                    "train_ic": float(s_i.get("delivered_train_ic") or 0.0)})
                    library.sort(key=lambda x: -abs(x["train_ic"]))
                    library = library[:_cap]
            subs = _seed_subs + subs
            payload = {
                "window": tag, "train_start": train_start_str, "study_end": study_end_str,
                "test_days": int(test_days), "seed": args.seed, "steps": args.steps,
                "batch": args.batch,
                "pool": f"{args.pool_type}:{args.pool_ref}" if args.pool_type else "snapshot",
                "recency_halflife_months": float(args.recency_halflife_months or 0.0),
                "train_months": int(args.train_months),
                "config_hash": getattr(args, "config_hash", None),
                "config": getattr(args, "config", None),
                "created_at": datetime.now().isoformat(timespec="seconds"),
                # 顶层 summary 取最后一次子挖掘 (便于脚本兼容); 完整结果在 subruns 里
                "summary": subs[-1]["summary"],
                "subruns": subs,
                "library": library,
                "candidates": None,
                "best": None,
            }
            json.dump(payload, open(out_path, "w", encoding="utf-8"),
                      ensure_ascii=False, indent=2)
            print(f"[roll] 完成 {tag} | {_K} 次子挖掘 | 库 {len(library)} 条 "
                  f"| 用时 {(time.time() - t0) / 60:.1f} min", flush=True)
            return payload
        except Exception as e:
            print(f"[roll] 失败 {tag}: {type(e).__name__}: {e}", flush=True)
            return {"window": tag, "error": f"{type(e).__name__}: {e}"}
        finally:
            shutil.rmtree(ckpt, ignore_errors=True)

    def _progress(step, info):
        if step % 25 == 0 or step == args.steps - 1:
            print(f"[roll] {tag} step {step}/{args.steps} "
                  f"t={(time.time() - t0) / 60:.1f}min best={info['best_score']:.3f} "
                  f"ent={info['entropy']:.2f}", flush=True)

    ok = False
    try:
        res = run_rl_pipeline(body, progress_cb=_progress)
        elapsed = time.time() - t0
        stage2 = None
        # 两阶段(续行): 阶段1 与 val40 实验完全相同; 跑完先把断点落到独立目录,
        # 再在"4 折 + 全量折(覆盖 99%)"上从该断点继续训练 stage2_steps 步。
        # 阶段1 的结果照常写入 summary, 因此可直接当作 val40 实验的另一次 seed。
        if getattr(args, "two_stage", False):
            try:
                _ckpts = [f for f in os.listdir(ckpt) if f.endswith(".pt")]
                if not _ckpts:
                    raise RuntimeError("阶段1 未产生断点文件")
                _latest = os.path.join(ckpt, max(
                    _ckpts, key=lambda f: int(f.rsplit("ckpt_step_", 1)[-1].split(".pt")[0])))
                _s2_dir = os.path.join(ckpt, "stage2")
                os.makedirs(_s2_dir, exist_ok=True)
                shutil.copy2(_latest, os.path.join(_s2_dir, os.path.basename(_latest)))
                print(f"[roll] {tag} 阶段1 完成, 断点 -> {_latest} "
                      f"(testIC={(_summarize_window(res, elapsed, tag))['delivered_test_ic']})",
                      flush=True)
                body2 = dict(body)
                body2.update({
                    "train_steps": int(args.steps) + int(args.stage2_steps),
                    "extra_full_fold": True,
                    "extra_fold_mode": "full",
                    "checkpoint_dir": _s2_dir,
                    "resume": True,
                    # 阶段2 的衰减可以与阶段1 不同: 用于"只有全量续训段加衰减"的实验。
                    # 0 表示沿用阶段1 的取值 (默认, 两阶段一致)。
                    "sample_halflife_days": float(
                        args.stage2_halflife_days
                        if args.stage2_halflife_days > 0 else args.sample_halflife_days),
                })
                t2 = time.time()

                def _progress2(step, info, _t2=t2):
                    if (step - int(args.steps)) % 25 == 0 or step == body2["train_steps"] - 1:
                        print(f"[roll] {tag} stage2 step {step}/{body2['train_steps']} "
                              f"t={(time.time() - _t2) / 60:.1f}min "
                              f"best={info['best_score']:.3f} ent={info['entropy']:.2f}",
                              flush=True)

                res2 = run_rl_pipeline(body2, progress_cb=_progress2)
                s1, s2 = _summarize_window(res, elapsed, tag), \
                    _summarize_window(res2, time.time() - t2, tag)
                _e1, _e2 = s1.get("delivered_expr"), s2.get("delivered_expr")
                _t1 = set(str(_e1).replace("(", " ").replace(")", " ").replace(",", " ").split())
                _t2s = set(str(_e2).replace("(", " ").replace(")", " ").replace(",", " ").split())
                _jac = (len(_t1 & _t2s) / len(_t1 | _t2s)) if (_t1 | _t2s) else 0.0
                stage2 = {
                    "summary": s2,
                    "candidates": res2.get("candidates"),
                    "best": res2.get("best"),
                    "elapsed_sec": round(time.time() - t2, 1),
                    "formula_changed": bool(_e1 != _e2),
                    "token_jaccard": round(_jac, 4),
                }
                print(f"[roll] {tag} 阶段2 完成 | testIC(交付)={s2['delivered_test_ic']} "
                      f"| 公式是否改变={stage2['formula_changed']} "
                      f"| token jaccard={_jac:.3f}", flush=True)
            except Exception as e:
                print(f"[roll] {tag} 阶段2 失败: {type(e).__name__}: {e}", flush=True)
                stage2 = {"error": f"{type(e).__name__}: {e}"}
        payload = {
            "window": tag,
            "train_start": train_start_str,
            "study_end": study_end_str,
            "test_days": int(test_days),
            "seed": args.seed,
            "steps": args.steps,
            "batch": args.batch,
            "pool": f"{args.pool_type}:{args.pool_ref}" if args.pool_type else "snapshot",
            "recency_halflife_months": float(args.recency_halflife_months or 0.0),
            "train_months": int(args.train_months),
            "config_hash": getattr(args, "config_hash", None),
            "config": getattr(args, "config", None),
            "created_at": datetime.now().isoformat(timespec="seconds"),
            "summary": _summarize_window(res, elapsed, tag),
            "candidates": res.get("candidates"),
            "best": res.get("best"),
        }
        if stage2 is not None:
            payload["stage2"] = stage2
            payload["summary_stage2"] = stage2.get("summary")
        json.dump(payload, open(out_path, "w", encoding="utf-8"),
                  ensure_ascii=False, indent=2)
        s = payload["summary"]
        print(f"[roll] 完成 {tag} | testIC(交付)={s['delivered_test_ic']} "
              f"| 中位={s['cand_test_ic_median']} | 候选 {s['n_candidates']} "
              f"| 用时 {elapsed / 60:.1f} min", flush=True)
        ok = True
        return payload
    except Exception as e:
        print(f"[roll] 失败 {tag}: {type(e).__name__}: {e}", flush=True)
        return {"window": tag, "error": f"{type(e).__name__}: {e}"}
    finally:
        if ok:
            shutil.rmtree(ckpt, ignore_errors=True)
        else:
            print(f"[roll] 保留断点目录 {ckpt}", flush=True)


def _aggregate(out_dir):
    """从目录下的 window_*.json 重建汇总 (支持断点续跑与并行分片)"""
    payloads = []
    for p in sorted(glob.glob(os.path.join(out_dir, "window_*.json"))):
        try:
            payloads.append(json.load(open(p, encoding="utf-8")))
        except Exception:
            continue
    rows = [w.get("summary") for w in payloads
            if w.get("summary") and w["summary"].get("delivered_test_ic") is not None]
    if not rows:
        return None
    ic = np.array([r["delivered_test_ic"] for r in rows], dtype=float)
    med = np.array([r["cand_test_ic_median"] for r in rows
                    if r.get("cand_test_ic_median") is not None], dtype=float)

    def _col(key):
        v = [r.get(key) for r in rows if r.get(key) is not None]
        return np.array(v, dtype=float) if v else np.array([])

    icir = _col("delivered_test_ir")
    lay = _col("delivered_layered")
    spd = _col("delivered_spread")
    lex = _col("delivered_long_excess")
    k = len(ic)
    mean, std = float(ic.mean()), float(ic.std(ddof=1)) if k > 1 else 0.0
    agg = {
        "n_windows": k,
        "delivered_ic_mean": mean,
        "delivered_ic_std": std,
        "delivered_ic_t": float(mean / (std / math.sqrt(k))) if std > 0 and k > 1 else None,
        "positive_month_ratio": float((ic > 0).mean()),
        "cum_ic": float(ic.sum()),
        "monthly_ic": {r["window"]: r["delivered_test_ic"] for r in rows},
        "cand_median_ic_mean": float(med.mean()) if len(med) else None,
        "delivered_icir_mean": float(icir.mean()) if len(icir) else None,
        "delivered_layered_mean": float(lay.mean()) if len(lay) else None,
        "delivered_spread_mean": float(spd.mean()) if len(spd) else None,
        "delivered_long_excess_mean": float(lex.mean()) if len(lex) else None,
        "n_windows_with_candidates": int(sum(1 for r in rows if r["n_candidates"] > 0)),
        "n_oos_ok_total": int(sum(r.get("n_oos_ok") or 0 for r in rows)),
    }
    json.dump(agg, open(os.path.join(out_dir, "summary.json"), "w", encoding="utf-8"),
              ensure_ascii=False, indent=2)
    print("\n" + "=" * 96, flush=True)
    print(f"窗口数 {k} | 交付因子月均 IC {mean:+.4f} | 标准差 {std:.4f} "
          f"| t={agg['delivered_ic_t'] if agg['delivered_ic_t'] is None else round(agg['delivered_ic_t'], 2)} "
          f"| 正月份 {agg['positive_month_ratio']:.1%} | 累计 IC {agg['cum_ic']:+.3f}", flush=True)
    print(f"四分量均值: ICIR {agg['delivered_icir_mean'] if agg['delivered_icir_mean'] is None else round(agg['delivered_icir_mean'], 3)} "
          f"| 分层单调性 {agg['delivered_layered_mean'] if agg['delivered_layered_mean'] is None else round(agg['delivered_layered_mean'], 3)} "
          f"| 多空价差 {agg['delivered_spread_mean'] if agg['delivered_spread_mean'] is None else round(agg['delivered_spread_mean'], 3)} "
          f"| 多头腿 {agg['delivered_long_excess_mean'] if agg['delivered_long_excess_mean'] is None else round(agg['delivered_long_excess_mean'], 3)}",
          flush=True)
    print(f"{'月份':<9}{'testIC':>9}{'ICIR':>8}{'分层':>8}{'价差':>8}{'多头腿':>9}"
          f"{'候选中位':>9}{'候选数':>6}{'best':>7}", flush=True)
    for r in rows:
        def f(key, w=8, d=3):
            v = r.get(key)
            return f"{'-':>{w}}" if v is None else f"{v:>{w}.{d}f}"
        print(f"{r['window']:<9}{f('delivered_test_ic', 9, 4)}"
              f"{f('delivered_test_ir', 8, 2)}{f('delivered_layered', 8, 2)}"
              f"{f('delivered_spread', 8, 3)}{f('delivered_long_excess', 9, 3)}"
              f"{f('cand_test_ic_median', 9, 4)}"
              f"{r['n_candidates']:>6}{r['best_score']:>7.2f}", flush=True)
    return agg


def _cfg_from_dir(out_dir):
    """从窗口 json 反推实验配置 (旧目录没有 meta.json 时用于登记)"""
    wpaths = sorted(glob.glob(os.path.join(out_dir, "window_*.json")))
    if not wpaths:
        return {}
    w = json.load(open(wpaths[0], encoding="utf-8"))
    tm = w.get("train_months")
    if tm is None and w.get("train_start") and w.get("window"):
        s = pd.Timestamp(w["train_start"])
        e = pd.Timestamp(w["window"] + "-01")
        tm = (e.year - s.year) * 12 + (e.month - s.month)
    cfg = {k: w.get(k) for k in ("pool", "steps", "batch", "seed", "test_days")}
    cfg["train_months"] = tm
    cfg["recency_halflife_months"] = w.get("recency_halflife_months", 0.0)
    # 末折全量进梯度: 旧目录没有该键, 从窗口配置里取 (默认 False)
    cfg["extra_full_fold"] = bool((w.get("config") or {}).get("extra_full_fold", False))
    cfg["extra_fold_mode"] = (w.get("config") or {}).get("extra_fold_mode", "full")
    cfg["wf_gap"] = (w.get("config") or {}).get("wf_gap", 20)
    cfg["wf_val_days"] = (w.get("config") or {}).get("wf_val_days", 0)
    return cfg


def _update_registry(tag, out_dir):
    """把所有实验的配置与关键指标汇总到 outputs/rl_rolling/registry.json"""
    agg_path = os.path.join(out_dir, "summary.json")
    if not os.path.exists(agg_path):
        print(f"[registry] 跳过 {tag} (还没有 summary.json)", flush=True)
        return
    agg = json.load(open(agg_path, encoding="utf-8"))
    cfg = _cfg_from_dir(out_dir)
    months = sorted((agg.get("monthly_ic") or {}).keys())
    if months:
        cfg["first_window"] = months[0]
        cfg["last_window"] = months[-1]
    reg_p = os.path.join(ROOT, "outputs", "rl_rolling", "registry.json")
    reg = {}
    if os.path.exists(reg_p):
        try:
            reg = json.load(open(reg_p, encoding="utf-8"))
        except Exception:
            reg = {}
    h = hashlib.sha1(json.dumps(cfg, sort_keys=True, ensure_ascii=False)
                     .encode("utf-8")).hexdigest()[:12]
    reg[tag] = {
        "tag": tag,
        "dir": os.path.relpath(out_dir, ROOT).replace("\\", "/"),
        "config": cfg,
        "config_hash": h,
        "n_windows": agg.get("n_windows"),
        "ic_mean": agg.get("delivered_ic_mean"),
        "ic_std": agg.get("delivered_ic_std"),
        "ic_t": agg.get("delivered_ic_t"),
        "positive_month_ratio": agg.get("positive_month_ratio"),
        "cum_ic": agg.get("cum_ic"),
        "icir_mean": agg.get("delivered_icir_mean"),
        "layered_mean": agg.get("delivered_layered_mean"),
        "spread_mean": agg.get("delivered_spread_mean"),
        "long_excess_mean": agg.get("delivered_long_excess_mean"),
        "updated_at": datetime.now().isoformat(timespec="seconds"),
    }
    json.dump(reg, open(reg_p, "w", encoding="utf-8"),
              ensure_ascii=False, indent=2)


def main():
    ap = argparse.ArgumentParser(description="滚动重挖评估")
    ap.add_argument("--test-start", default="2024-01-01")
    ap.add_argument("--test-end", default="2024-12-31")
    ap.add_argument("--train-months", type=int, default=24)
    ap.add_argument("--steps", type=int, default=300)
    ap.add_argument("--batch", type=int, default=64)
    ap.add_argument("--seed", type=int, default=42)
    ap.add_argument("--n-folds", type=int, default=5)
    ap.add_argument("--val-days", type=int, default=0,
                    help="训练内验证段长度(交易日); 0=原版口径(验证段=训练块长度)")
    ap.add_argument("--wf-gap", type=int, default=20,
                    help="训练段与验证段之间的清洗间隔(交易日), 原版 20")
    ap.add_argument("--two-stage", action="store_true",
                    help="两阶段(续行): 阶段1 与常规实验完全一致, 阶段2 从阶段1 断点"
                         "在'4折+全量折'上再训 --stage2-steps 步")
    ap.add_argument("--stage2-steps", type=int, default=100,
                    help="两阶段中阶段2 的续训步数(绝对步数 = steps + 该值)")
    ap.add_argument("--sample-halflife-days", type=float, default=0.0,
                    help="天级时间衰减半衰期(交易日); 0=关闭。训练段逐日按 0.5^(age/hl) 加权")
    ap.add_argument("--stage2-halflife-days", type=float, default=0.0,
                    help="两阶段中阶段2 的天级衰减半衰期(交易日); 0=沿用 --sample-halflife-days")
    ap.add_argument("--months", default="",
                    help="指定月份列表(逗号分隔, 如 2024-01,2024-03), 覆盖 --test-start/--test-end")
    ap.add_argument("--test-days", type=int, default=0,
                    help="测试段交易日数; 0=当月交易日数。长持仓期(10/20日)需放大测试窗才有足够标签")
    ap.add_argument("--subruns", type=int, default=1,
                    help="大挖掘内的子挖掘次数(顺序执行, 共享本窗口临时因子库); 1=普通单次挖掘")
    ap.add_argument("--div-steps", type=int, default=0, help="每次子挖掘步数; 0=steps//subruns")
    ap.add_argument("--div-tau", type=float, default=0.0, help="多样性惩罚阈值 tau (R²)")
    ap.add_argument("--div-lambda", type=float, default=0.0, help="多样性惩罚系数 lambda")
    ap.add_argument("--div-pool-top", type=int, default=0,
                    help="本轮因子池并入库的条数 (0=只用跨子挖掘库)")
    ap.add_argument("--div-refresh-steps", type=int, default=25,
                    help="多样性库刷新周期 (步)")
    ap.add_argument("--residual-target", action="store_true",
                    help="正交残差: 第二次起子挖掘改在'扣掉库能解释部分后的收益'上挖掘")
    ap.add_argument("--library-exprs", default="",
                    help="外部残差库表达式(逗号分隔); 非空时第 1 轮即在'扣掉这些因子'的残差上挖")
    ap.add_argument("--residual-style-lib", action="store_true",
                    help="残差库并入 5 条 Barra 价量风格 (SIZE/BETA/RESVOL/NONLINEAR_MV/LIQUIDITY)")
    ap.add_argument("--reward-long-only", action="store_true",
                    help="多头口径: 第 4 分量由 多空价差 换成 多头超额(顶层-全池均值)")
    ap.add_argument("--seed-library-from", default="",
                    help="从指定输出目录的 window json 读取 library/subruns, 接在其后继续子挖掘")
    ap.add_argument("--library-max", type=int, default=6, help="临时因子库上限条数")
    ap.add_argument("--rebal-period", type=int, default=5)
    ap.add_argument("--return-candidates", type=int, default=5)
    ap.add_argument("--pool-type", default="")
    ap.add_argument("--pool-ref", default="")
    ap.add_argument("--pool-n", type=int, default=120,
                    help="固定池最多取多少只 (按成交额排序); 所有窗口共用同一名单")
    ap.add_argument("--recency-halflife-months", type=float, default=0.0,
                    help="近期加权半衰期(月), 0=关闭(各折等权)")
    ap.add_argument("--industry-neutral", action="store_true")
    ap.add_argument("--extra-full-fold", action="store_true",
                    help="末折全量进梯度: 追加一折 train 覆盖到标签末端、val=[]，"
                         "只进奖励不进验证，让最近约 5 个月数据参与拟合")
    ap.add_argument("--extra-fold-mode", default="full", choices=("full", "tail", "extend"),
                    help="附加折口径: full=全历史 / tail=只覆盖原验证段 / extend=延长原末折")
    ap.add_argument("--batch-vm", action="store_true")
    ap.add_argument("--threads", type=int, default=4)
    ap.add_argument("--limit", type=int, default=0, help="只跑前 N 个窗口 (冒烟)")
    ap.add_argument("--force", action="store_true")
    ap.add_argument("--tag", default="")
    ap.add_argument("--rebuild-registry", action="store_true",
                    help="扫描 outputs/rl_rolling/*/summary.json, 重建 registry.json 后退出")
    args = ap.parse_args()

    if args.rebuild_registry:
        base = os.path.join(ROOT, "outputs", "rl_rolling")
        for d in sorted(os.listdir(base)):
            p = os.path.join(base, d)
            if os.path.isdir(p) and os.path.exists(os.path.join(p, "summary.json")):
                _update_registry(d, p)
        print(f"[registry] -> {os.path.join(base, 'registry.json')}", flush=True)
        return 0

    torch.set_num_threads(max(1, args.threads))
    # 实验标签: 未显式指定时按配置自动生成, 避免不同配置写进同一目录
    if not args.tag:
        pool = f"{args.pool_type}-{args.pool_ref}" if args.pool_type else "snap"
        pool = pool.replace(" ", "")
        args.tag = (f"{pool}_{args.train_months}m_hl{args.recency_halflife_months:g}"
                    f"_s{args.steps}_b{args.batch}_seed{args.seed}"
                    f"_{args.test_start[:7]}_{args.test_end[:7]}")
    tag = args.tag
    args.out_dir = os.path.join(ROOT, "outputs", "rl_rolling", tag)
    os.makedirs(args.out_dir, exist_ok=True)

    cfg = {
        "pool_type": args.pool_type, "pool_ref": args.pool_ref, "pool_n": args.pool_n,
        "train_months": args.train_months,
        "recency_halflife_months": args.recency_halflife_months,
        "steps": args.steps, "batch": args.batch, "seed": args.seed,
        "n_folds": args.n_folds, "rebal_period": args.rebal_period,
        "test_days_override": int(args.test_days),
        "wf_gap": int(args.wf_gap), "wf_val_days": int(args.val_days),
        "two_stage": bool(args.two_stage), "stage2_steps": int(args.stage2_steps),
        "sample_halflife_days": float(args.sample_halflife_days),
        "stage2_halflife_days": float(args.stage2_halflife_days),
        "subruns": int(args.subruns), "div_steps": int(args.div_steps),
        "div_tau": float(args.div_tau), "div_lambda": float(args.div_lambda),
        "div_pool_top": int(args.div_pool_top),
        "div_refresh_steps": int(args.div_refresh_steps),
        "residual_target": bool(args.residual_target),
        "library_exprs": str(args.library_exprs),
        "residual_style_lib": bool(args.residual_style_lib),
        "reward_long_only": bool(args.reward_long_only),
        "seed_library_from": str(args.seed_library_from or ""),
        "library_max": int(args.library_max),
        "return_candidates": args.return_candidates,
        "industry_neutral": args.industry_neutral,
        "extra_full_fold": bool(args.extra_full_fold),
        "extra_fold_mode": args.extra_fold_mode,
        "test_start": args.test_start, "test_end": args.test_end,
        "threads": args.threads,
    }
    args.config_hash = hashlib.sha1(
        json.dumps(cfg, sort_keys=True, ensure_ascii=False).encode("utf-8")
    ).hexdigest()[:12]
    args.config = cfg
    json.dump({"tag": tag, "config": cfg, "config_hash": args.config_hash,
               "created_at": datetime.now().isoformat(timespec="seconds")},
              open(os.path.join(args.out_dir, "meta.json"), "w", encoding="utf-8"),
              ensure_ascii=False, indent=2)

    months = _month_starts(args.test_start, args.test_end)
    if args.months:
        months = [pd.Timestamp(x.strip() + "-01")
                  for x in args.months.split(",") if x.strip()]
    if args.limit:
        months = months[:args.limit]
    # 指定月份列表时, 日历要覆盖到最后一个月的月末
    _cal_end = args.test_end
    if months:
        _cal_end = max(_cal_end, str((months[-1] + pd.offsets.MonthBegin(1)).date()))
    ref = _ref_calendar("2021-01-01", _cal_end)
    # 固定池: 只解析一次, 所有窗口复用 (成员不随窗口变化)
    codes = None
    if args.pool_type and args.pool_ref:
        from lib.factor_evaluator import get_pool_stocks
        codes = get_pool_stocks(args.pool_type, args.pool_ref,
                                n=args.pool_n, min_days=200)
        print(f"[roll] 固定池 {args.pool_type}:{args.pool_ref} | {len(codes)} 只 "
              f"(所有窗口同一名单)", flush=True)
    print(f"[roll] 窗口 {len(months)} 个 | 训练窗 {args.train_months} 个月 | "
          f"步数 {args.steps} batch {args.batch} seed {args.seed} threads {args.threads}"
          f" | 近期加权半衰期 {args.recency_halflife_months or 0:g} 月", flush=True)

    windows = []
    for m in months:
        nxt = (m + pd.offsets.MonthBegin(1))
        month_days = [d for d in ref if m <= d < nxt]
        if not month_days:
            continue
        study_end = month_days[-1]
        train_start = m - pd.DateOffset(months=args.train_months)
        # 测试段长度: 默认取当月交易日数; 长持仓期 (10/20 日) 需要更长的测试窗才有足够标签日
        _td = int(getattr(args, "test_days", 0) or 0)
        test_days = _td if _td > 0 else len(month_days)
        windows.append(_run_window(
            m, args, ref, str(train_start.date()), str(study_end.date()),
            test_days, codes=codes))

    _aggregate(args.out_dir)
    _update_registry(tag, args.out_dir)
    print(f"\n[roll] 结果 -> {args.out_dir}", flush=True)
    print(f"[roll] 实验登记 -> {os.path.join(ROOT, 'outputs', 'rl_rolling', 'registry.json')}",
          flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
