# -*- coding: utf-8 -*-
"""Q2(11 档状态预测)独立评估: 可复跑, 只读, 不写库.

用法:
    python scripts\\eval_q2_hmm.py                      # 默认 h=1, 2026-08-01 起
    python scripts\\eval_q2_hmm.py --horizon 3
    python scripts\\eval_q2_hmm.py --start 2026-07-01 --end 2026-11-24 --json .tmp\\q2_eval.json

口径:
- 特征/标签复用 services.rotation_ml.state_model 的 prepare_frame/build_dataset,
  与训练完全同源, 不做第二套实现。
- 先验基线只用评估窗口之前的数据估计(因果), 不用窗口内信息。
- 指标: log-loss(主), 先验增益, top1/top2, Brier, ECE, flip AUC(能否识别换档),
  以及阈值扫描与逐档召回。
"""
from __future__ import annotations

import io
import os
import sys
import argparse
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8", errors="replace")

# 本脚本专评 11 档口径: 默认强制 hmm(调用方仍可用环境变量显式覆盖)。
os.environ.setdefault("ROTATION_STATE", "hmm11")

import numpy as np  # noqa: E402
import pandas as pd  # noqa: E402

from services.rotation_ml import state_model as sm  # noqa: E402
from services.rotation_state.hmm_state import SAMPLE_START  # noqa: E402
from services.rotation_state.versions import is_hmm  # noqa: E402

MODEL_ROOT = ROOT / "data" / "models"


def _load_bundle(version: str) -> dict:
    path = MODEL_ROOT / f"{version}.joblib"
    if not path.exists():
        raise SystemExit(f"模型文件不存在: {path}")
    import joblib

    return joblib.load(path)


def _ece(p: np.ndarray, y: np.ndarray, bins: int = 10) -> float:
    """按置信度分箱的期望校准误差(只看每行最大概率那一档)."""
    conf = p.max(axis=1)
    hit = (p.argmax(axis=1) == y).astype(float)
    edges = np.linspace(0.0, 1.0, bins + 1)
    total = 0.0
    for lo, hi in zip(edges[:-1], edges[1:]):
        m = (conf > lo) & (conf <= hi)
        if m.sum() == 0:
            continue
        total += m.mean() * abs(conf[m].mean() - hit[m].mean())
    return float(total)


def _ece_pooled(p: np.ndarray, y: np.ndarray, bins: int = 10) -> float:
    """与 state_model._score 完全同口径的 ECE(所有类别概率一起分箱)."""
    n_class = p.shape[1]
    buckets: list[list[tuple[float, float]]] = [[] for _ in range(bins)]
    for i in range(len(y)):
        for j in range(n_class):
            b = min(bins - 1, int(p[i, j] * bins))
            buckets[b].append((p[i, j], 1.0 if j == y[i] else 0.0))
    total = sum(len(b) for b in buckets)
    ece = 0.0
    for b in buckets:
        if not b:
            continue
        ece += len(b) / total * abs(np.mean([x[0] for x in b]) - np.mean([x[1] for x in b]))
    return float(ece)


def _reliability(p: np.ndarray, y: np.ndarray, bins: int = 10):
    conf = p.max(axis=1)
    hit = (p.argmax(axis=1) == y).astype(float)
    edges = np.linspace(0.0, 1.0, bins + 1)
    out = []
    for lo, hi in zip(edges[:-1], edges[1:]):
        m = (conf > lo) & (conf <= hi)
        if m.sum() == 0:
            continue
        out.append((f"{lo:.1f}-{hi:.1f}", int(m.sum()),
                    float(conf[m].mean()), float(hit[m].mean())))
    return out


def _per_state(p: np.ndarray, y: np.ndarray, stages: list[str]):
    pred = p.argmax(axis=1)
    rows = []
    for i, s in enumerate(stages):
        actual = y == i
        called = pred == i
        if actual.sum() == 0:
            rows.append((s, 0, 0.0, 0.0, int(called.sum())))
            continue
        recall = float((actual & called).sum() / actual.sum())
        precision = float((actual & called).sum() / called.sum()) if called.sum() else 0.0
        rows.append((s, int(actual.sum()), recall, precision, int(called.sum())))
    return rows


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--start", default="2026-08-01")
    ap.add_argument("--end", default="2026-11-24")
    ap.add_argument("--horizon", type=int, default=1, choices=[1, 3])
    ap.add_argument("--json", default="")
    ap.add_argument("--quiet", action="store_true")
    args = ap.parse_args()

    if not is_hmm():
        # 模型是 11 档训练的, 用六阶段字母表评估没有意义(类别对不上)。
        print("[FAIL] 当前 ROTATION_STATE 不是 hmm11, 本脚本只评 11 档模型")
        return 2

    stages = list(sm.STAGES)
    version = sm._model_version(args.horizon)
    label = f"next{args.horizon}"
    bundle = _load_bundle(version)
    print(f"模型 {version} | 标签 {label} | 类别 {len(stages)} | 特征 {len(bundle['features'])}")
    print(f"评估窗口 {args.start} ~ {args.end}")

    full = sm.build_dataset(SAMPLE_START, args.end)
    if full.empty:
        print("[FAIL] 特征为空")
        return 1
    full["trade_date"] = full["trade_date"].astype(str)

    prior_train = full[full["trade_date"] < args.start].dropna(subset=[label])
    test = full[(full["trade_date"] >= args.start)
                & (full["trade_date"] <= args.end)].dropna(subset=[label])
    test = test[test[label].isin(stages)]
    if test.empty:
        print("[FAIL] 评估窗口内没有可用标签")
        return 1
    print(f"先验估计段 {len(prior_train):,} 行 | 评估段 {len(test):,} 行 | "
          f"概念 {test['concept_code'].nunique()}")

    tables = sm._prior_tables(prior_train)
    y = test[label].map({s: i for i, s in enumerate(stages)}).to_numpy()

    p = sm._predict_proba(bundle["bundle"], test)
    p = sm._temperature(p, float(bundle.get("temperature") or 1.0))
    p_prior = sm._baseline_prior_generic(test, tables, args.horizon)
    p_persist = sm._persistence(test)

    # 当前档 / 是否换档(阈值扫描用), 与 _flip_auc 同口径
    cur_idx = np.array([stages.index(str(s)) if str(s) in stages else -1
                        for s in test["stage"]])
    nxt_idx = np.array([stages.index(str(s)) if str(s) in stages else -1
                        for s in test[label]])
    usable = (cur_idx >= 0) & (nxt_idx >= 0)
    flip_true = (nxt_idx != cur_idx)
    flip_score = np.full(len(y), np.nan)
    flip_score[usable] = 1.0 - p[np.arange(len(y))[usable], cur_idx[usable]]

    def ll(q):
        q = np.clip(q, 1e-9, 1.0)
        q = q / q.sum(axis=1, keepdims=True)
        return float(-np.mean(np.log(q[np.arange(len(y)), y])))

    ll_m, ll_p, ll_s = ll(p), ll(p_prior), ll(p_persist)
    top1 = float(np.mean(p.argmax(axis=1) == y))
    top2 = float(np.mean([y[i] in np.argsort(-p[i])[:2] for i in range(len(y))]))
    top1_prior = float(np.mean(p_prior.argmax(axis=1) == y))
    top1_persist = float(np.mean(p_persist.argmax(axis=1) == y))
    onehot = np.zeros_like(p)
    onehot[np.arange(len(y)), y] = 1.0
    brier = float(np.mean(np.sum((p - onehot) ** 2, axis=1)))
    ece = _ece(p, y)
    ece_pooled = _ece_pooled(p, y)
    flip = sm._flip_auc(p, test, label)

    print("\n--- 主指标 ---")
    print(f"log-loss     模型 {ll_m:.4f} | 先验 {ll_p:.4f} | 猜不变 {ll_s:.4f} "
          f"| 相对先验增益 {(ll_p - ll_m) / ll_p * 100:.1f}%")
    print(f"top1         模型 {top1:.4f} | 先验 {top1_prior:.4f} | 猜不变 {top1_persist:.4f}")
    print(f"top2         {top2:.4f} | Brier {brier:.4f} | "
          f"ECE {ece:.4f}(最大概率分箱) / {ece_pooled:.4f}(全类别分箱, 与训练同口径)")
    if flip:
        print(f"flip AUC     {flip.get('flip_auc')} (切换率 {flip.get('flip_rate')}, "
              f"n={flip.get('n')})")

    if not args.quiet:
        print("\n--- 校准曲线(按最大概率分箱) ---")
        print(f"{'区间':12}{'样本':>8}{'预测':>10}{'实际':>10}")
        for band, n, c, h in _reliability(p, y):
            print(f"{band:12}{n:>8}{c:>10.4f}{h:>10.4f}")

        print("\n--- 逐档表现 ---")
        print(f"{'阶段':12}{'实际':>8}{'召回':>8}{'精确':>8}{'预测':>8}")
        for s, n, rec, prec, called in _per_state(p, y, stages):
            print(f"{s:12}{n:>8}{rec:>8.3f}{prec:>8.3f}{called:>8}")

        if usable.sum():
            print("\n--- 换档预警扫描(score = 1 - P(留档)) ---")
            print(f"{'阈值':>6}{'报警率':>9}{'命中率':>9}{'召回':>9}{'相对基线':>10}")
            s_ = flip_score[usable]
            f_ = flip_true[usable]
            base = float(f_.mean())
            for th in (0.2, 0.3, 0.4, 0.5, 0.6):
                alarm = s_ >= th
                if alarm.sum() == 0:
                    continue
                hit = float(f_[alarm].mean())
                cover = float((alarm & f_).sum() / max(1, f_.sum()))
                print(f"{th:>6.1f}{alarm.mean():>9.3f}{hit:>9.3f}"
                      f"{cover:>9.3f}{hit / base - 1:>9.0%}")

    payload = {
        "model_version": version, "horizon": args.horizon,
        "start": args.start, "end": args.end,
        "rows": int(len(test)), "concepts": int(test["concept_code"].nunique()),
        "log_loss": round(ll_m, 4), "prior_log_loss": round(ll_p, 4),
        "persist_log_loss": round(ll_s, 4),
        "gain_vs_prior": round((ll_p - ll_m) / ll_p, 4),
        "top1": round(top1, 4), "top1_prior": round(top1_prior, 4),
        "top1_persist": round(top1_persist, 4), "top2": round(top2, 4),
        "brier": round(brier, 4), "ece": round(ece, 4),
        "flip_auc": flip.get("flip_auc") if flip else None,
        "flip_rate": flip.get("flip_rate") if flip else None,
        "gain_vs_persist": round((ll_s - ll_m) / ll_s, 4),
        "per_state": [
            {"stage": s, "actual": n, "recall": round(r, 4),
             "precision": round(pr, 4), "predicted": c}
            for s, n, r, pr, c in _per_state(p, y, stages)
        ],
    }
    if args.json:
        import json

        Path(args.json).write_text(json.dumps(payload, ensure_ascii=False, indent=2),
                                   encoding="utf-8")
        print(f"\n已写出 {args.json}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
