# -*- coding: utf-8 -*-
"""A / B1 / B2 / B3 全链路变体对比.

与 full_stack_b1 的关系:
- 以 state_model.build_dataset 为基线数据面, baseline 与既有实验同源;
- 变体只替换"当前阶段 / 未来阶段 / 阶段天数"三组字段, 其余特征不变。

覆盖:
- Q1: 变体标签分布
- Q2: n3 多分类重训, 概率加总回 6 个基础阶段后比较
- Q3b: 从新 n3 的基础阶段概率导出启动概率
- Q4b: 变体阶段 + 天数桶的退潮 10 日先验
- Q5c: 变体阶段 one-hot 重训 3 日爆发模型

Q7/Q8/Q4c 主口径不消费阶段, 只输出依赖说明, 不重复训练。
五种变体的测试行取交集, 避免标签稀疏度不同导致样本不可比。
只读生产表, 结果写 data/experiments/full_stack/variants.json。
"""
from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Callable, Dict, List, Optional, Tuple

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import numpy as np
import pandas as pd
from sklearn.cluster import KMeans
from sklearn.ensemble import HistGradientBoostingClassifier
from sklearn.metrics import log_loss, roc_auc_score
from sklearn.preprocessing import StandardScaler

from dual_state_experiment import build_labels, load_panel
from full_stack_b1 import (BASE_IDX, BASE_ORDER, _ece, _jsonable,
                           _stage_features, base_stage, run_days)
from services.rotation_ml import q5c_model as q5c
from services.rotation_ml import state_model as sm

OUT = Path("data/experiments/full_stack")
START = "2026-01-26"
DATA_END = "2026-11-16"
TRAIN_END = "2026-09-01"
OOS_START = "2026-09-07"
Q5C_TRAIN_END = "2026-09-04"
VARIANTS = ("baseline", "b1_hard", "b2", "a_joint", "b3")


def _prefix_base(s: str) -> str:
    return str(s).split("|")[0]


def _b3_train_frame(panel: pd.DataFrame) -> pd.DataFrame:
    """B3: 只用训练期拟合 KMeans, 再给全样本分配簇, 避免全样本拟合把 OOS 信息带进标签."""
    feats = ["s", "trend_score", "strength_pct", "c_breadth_pct",
             "c_heat_pct", "c_leader_pct", "member_count", "stage_days",
             "crowding_pct"]
    use = [c for c in feats if c in panel.columns]
    out = panel.copy()
    x = out[use].apply(pd.to_numeric, errors="coerce")
    x = x.fillna(x.median()).replace([np.inf, -np.inf], np.nan).fillna(0)
    tr = (out["trade_date"] <= TRAIN_END).to_numpy()
    sc = StandardScaler().fit(x[tr])
    km = KMeans(n_clusters=7, random_state=42, n_init=10)
    km.fit(sc.transform(x[tr]))
    out["b3_cluster"] = km.predict(sc.transform(x)).astype(str)
    return out


def _variant_frame(df: pd.DataFrame, col: str,
                   base_fn: Callable[[str], str]) -> pd.DataFrame:
    """在基线数据面上替换阶段字段.

    vlabel 当前变体标签; vbase 折叠后的基础阶段; vdays 变体阶段持续天数;
    vnext / vnext_base 未来 3 个交易日标签; next3 基线未来 3 日阶段。
    """
    d = df.copy()
    d["vlabel"] = d[col].fillna("unknown").astype(str)
    d["vbase"] = d["vlabel"].map(base_fn)
    d = d.sort_values(["concept_code", "trade_date"]).reset_index(drop=True)
    d["vdays"] = run_days(d, "vlabel")
    g = d.groupby("concept_code", sort=False)
    d["vnext"] = g["vlabel"].shift(-3)
    d["vnext_base"] = g["vbase"].shift(-3)
    d["vnext1_base"] = g["vbase"].shift(-1)
    d["next3"] = g["stage"].shift(-3)
    return d


def _to_base_proba(classes: List[str], p: np.ndarray,
                   lab2base: Dict[str, str]) -> np.ndarray:
    """把变体粒度的概率加总回 6 个基础阶段, 用于跨变体可比评估."""
    out = np.zeros((p.shape[0], len(BASE_ORDER)))
    for i, c in enumerate(classes):
        b = lab2base.get(str(c))
        if b in BASE_IDX:
            out[:, BASE_IDX[b]] += p[:, i]
    return out


def q2_q3b(df: pd.DataFrame, test_mask: pd.Series) -> Dict:
    known = df["vbase"].isin(BASE_ORDER) & df["stage"].isin(BASE_ORDER)
    lab2base = (df[known].drop_duplicates("vlabel")
                .set_index("vlabel")["vbase"].to_dict())
    d = df[known].copy()
    d = d[d["next3"].isin(sm.STAGES)].copy()
    if d.empty:
        return {}
    base = [f for f in sm._feature_cols(True)
            if f not in ("stage_days", "stage_ferment")
            and not f.startswith("st_")]
    base = [f for f in base if f in d.columns]
    d, stage_feats = _stage_features(d, "vlabel", "v", "vdays_eval")
    feats = base + stage_feats
    feats = [f for f in feats if f in d.columns
             and d[f].notna().sum() >= max(20, int(len(d) * 0.5))
             and d[f].nunique(dropna=True) > 1]
    tr = d[d["trade_date"] <= TRAIN_END]
    te = d[test_mask.loc[d.index].to_numpy() & (d["trade_date"] >= OOS_START)]
    if not len(tr) or not len(te):
        return {}
    model = HistGradientBoostingClassifier(
        max_iter=160, learning_rate=0.08, max_leaf_nodes=31,
        l2_regularization=1.0, random_state=42)
    model.fit(tr[feats], tr["vnext"])
    p = model.predict_proba(te[feats])
    cls = list(model.classes_)
    y_raw = te["vnext"].map({c: i for i, c in enumerate(cls)}).to_numpy()
    raw_ll = float(log_loss(y_raw, p, labels=list(range(len(cls)))))
    raw_top1 = float((p.argmax(axis=1) == y_raw).mean())

    p_base = _to_base_proba(cls, p, lab2base)
    # 评估目标统一用真实 next3, 不用变体折叠后的基阶段;
    # B3 的簇-基阶段是多对一映射, 用它当目标会掩盖压缩损失。
    y_base = te["next3"].map(BASE_IDX).to_numpy()
    base_ll = float(log_loss(y_base, p_base,
                             labels=list(range(len(BASE_ORDER)))))
    base_top1 = float((p_base.argmax(axis=1) == y_base).mean())
    base_ece = _ece(y_base, p_base)

    # Q3b: 当前不在发酵/主升/高潮时, 未来 3 日进入发酵或主升的概率
    mask = ~te["stage"].isin(["ferment", "advance", "climax"]).to_numpy()
    start_idx = [BASE_IDX["ferment"], BASE_IDX["advance"]]
    p_start = p_base[:, start_idx].sum(axis=1)
    y_start = np.isin(y_base, start_idx)
    auc = top = lift = base_rate = None
    if mask.sum() and len(np.unique(y_start[mask])) > 1:
        auc = float(roc_auc_score(y_start[mask], p_start[mask]))
        base_rate = float(y_start[mask].mean())
        thr = float(np.quantile(p_start[mask], 0.9))
        top = float(y_start[mask][p_start[mask] >= thr].mean())
        lift = float(top / base_rate) if base_rate else None
    # Q4b 主口径: n3 的 P(ebb); 当前已在退潮时生产置空, 评估同样排除
    m4 = (~te["stage"].eq("ebb")).to_numpy()
    p_ebb = p_base[:, BASE_IDX["ebb"]]
    y_ebb = y_base == BASE_IDX["ebb"]
    q4b: Dict[str, Optional[float]] = {"n": int(m4.sum())}
    if m4.sum() and len(np.unique(y_ebb[m4])) > 1:
        q4b["auc"] = float(roc_auc_score(y_ebb[m4], p_ebb[m4]))
        q4b["base"] = float(y_ebb[m4].mean())
        thr4 = float(np.quantile(p_ebb[m4], 0.9))
        q4b["top10"] = float(y_ebb[m4][p_ebb[m4] >= thr4].mean())
        q4b["lift"] = (q4b["top10"] / q4b["base"]) if q4b["base"] else None
    return {
        "classes": len(cls), "n_train": len(tr), "n_test": len(te),
        "raw_log_loss": raw_ll, "raw_top1": raw_top1,
        "base_log_loss": base_ll, "base_top1": base_top1,
        "base_ece": base_ece,
        "q3b_auc": auc, "q3b_base": base_rate,
        "q3b_top10": top, "q3b_lift": lift,
        "q4b": q4b,
        "features": len(feats),
    }


def q5c_variant(base: pd.DataFrame, df: pd.DataFrame) -> Dict:
    d = base.merge(
        df[["trade_date", "concept_code", "vlabel", "vbase", "vdays_eval"]],
        on=["trade_date", "concept_code"], how="left")
    d = d[d["stage"].isin(BASE_ORDER) & d["vbase"].isin(BASE_ORDER)].copy()
    d["label"] = pd.to_numeric(d["label"], errors="coerce")
    d = d.dropna(subset=["label"]).copy()
    if d.empty:
        return {}
    d, stage_feats = _stage_features(d, "vlabel", "v", "vdays_eval")
    tier = pd.get_dummies(d["tier"].fillna("na"), prefix="tier", dtype=float)
    d = pd.concat([d, tier], axis=1)
    feats = list(stage_feats) + list(tier.columns) + list(q5c.MICRO)
    feats = [f for f in feats if f in d.columns]
    tr = d[d["trade_date"] <= Q5C_TRAIN_END]
    te = d[d["trade_date"] >= OOS_START]
    if not len(tr) or not len(te):
        return {}
    model = HistGradientBoostingClassifier(
        max_iter=160, learning_rate=0.08, max_leaf_nodes=31,
        l2_regularization=1.0, random_state=42)
    model.fit(tr[feats], tr["label"])
    p = model.predict_proba(te[feats])[:, 1]
    y = te["label"].to_numpy()
    auc = float(roc_auc_score(y, p)) if len(np.unique(y)) > 1 else None
    base_rate = float(y.mean())
    thr = float(np.quantile(p, 0.9))
    top = float(y[p >= thr].mean())
    return {
        "n_train": len(tr), "n_test": len(te),
        "auc": auc, "base": base_rate, "top10": top,
        "lift": float(top / base_rate) if base_rate else None,
        "features": len(feats),
    }


def q4b_prior10(df: pd.DataFrame, test_mask: pd.Series) -> Dict:
    """旧 Q4b 对照: 变体阶段 + 天数桶的退潮 10 日先验.

    生产主口径已改为 n3 的 P(ebb), 本函数只保留历史先验作对照。
    """
    d = df.sort_values(["concept_code", "trade_date"]).copy()
    g = d.groupby("concept_code", sort=False)
    d["next_ebb"] = (g["vbase"].shift(-1) == "ebb").astype(float)
    d["ebb10"] = (d.groupby("concept_code", sort=False)["next_ebb"]
                  .transform(lambda s: s.rolling(10, min_periods=1).sum()) > 0)
    d = d[d["vbase"].isin(BASE_ORDER) & d["vnext1_base"].isin(BASE_ORDER)]
    d["bucket"] = d["vdays_eval"].map(lambda x: "0-2" if x <= 2 else
                                 "3-5" if x <= 5 else
                                 "6-10" if x <= 10 else "11+")
    tr = d[d["trade_date"] <= TRAIN_END]
    te = d[test_mask.loc[d.index].to_numpy() & (d["trade_date"] >= OOS_START)]
    if tr.empty or te.empty:
        return {}
    global_rate = float(tr["ebb10"].mean())
    stage_rate = tr.groupby("vlabel")["ebb10"].mean().to_dict()
    bucket_rate = tr.groupby(["vlabel", "bucket"])["ebb10"].mean().to_dict()
    p = te.apply(
        lambda r: bucket_rate.get((r["vlabel"], r["bucket"]),
                                  stage_rate.get(r["vlabel"], global_rate)),
        axis=1)
    y = te["ebb10"].astype(int).to_numpy()
    auc = float(roc_auc_score(y, p)) if len(np.unique(y)) > 1 else None
    base_rate = float(y.mean())
    thr = float(np.quantile(p, 0.9))
    top = float(y[p >= thr].mean())
    return {
        "n_train": len(tr), "n_test": len(te),
        "auc": auc, "base": base_rate, "top10": top,
        "lift": float(top / base_rate) if base_rate else None,
    }


def main() -> None:
    OUT.mkdir(parents=True, exist_ok=True)
    print("loading labels...", flush=True)
    panel = build_labels(load_panel())
    print("fitting B3 clusters on train...", flush=True)
    panel = _b3_train_frame(panel)

    b3_map: Dict[str, str] = {}
    tr = panel[panel["trade_date"] <= TRAIN_END].copy()
    tr["base"] = tr["stage"].map(base_stage)
    for c, g in tr.groupby("b3_cluster"):
        b3_map[str(c)] = g["base"].mode().iloc[0]
    print("b3 base map", b3_map, flush=True)

    print("building baseline dataset...", flush=True)
    data = sm.build_dataset(START, DATA_END)
    data = data.merge(
        panel[["trade_date", "concept_code", "b1_hard", "b2_m",
               "joint_m", "b3_cluster"]],
        on=["trade_date", "concept_code"], how="left")
    data = data.sort_values(["concept_code", "trade_date"]).reset_index(drop=True)
    data["stage_days"] = pd.to_numeric(data["stage_days"], errors="coerce")

    specs = {
        "baseline": ("stage", base_stage, "stage_days"),
        "b1_hard": ("b1_hard", base_stage, "vdays"),
        "b2": ("b2_m", _prefix_base, "vdays"),
        "a_joint": ("joint_m", _prefix_base, "vdays"),
        "b3": ("b3_cluster",
               lambda s: b3_map.get(str(s).replace(".0", ""), "unknown"),
               "vdays"),
    }

    frames: Dict[str, pd.DataFrame] = {}
    for name in VARIANTS:
        col, fn, days_col = specs[name]
        f = _variant_frame(data, col, fn)
        f["vdays_eval"] = f[days_col] if days_col in f.columns else f["vdays"]
        frames[name] = f

    # 共同测试集: 五套变体的当前/未来阶段都有效, 且未来标签在各自训练期出现过
    base_mask = pd.Series(True, index=data.index)
    q2_mask = pd.Series(True, index=data.index)
    for name in VARIANTS:
        f = frames[name]
        classes = set(f.loc[f["trade_date"] <= TRAIN_END, "vnext"].dropna())
        base_mask &= f["vbase"].isin(BASE_ORDER)
        q2_mask &= (f["stage"].isin(BASE_ORDER)
                    & f["vbase"].isin(BASE_ORDER)
                    & f["vnext_base"].isin(BASE_ORDER)
                    & f["vnext"].isin(classes)
                    & f["next3"].isin(sm.STAGES))
    q4b_mask = base_mask & pd.concat(
        [frames[n]["vnext1_base"].isin(BASE_ORDER) for n in VARIANTS],
        axis=1).all(axis=1)
    print("common test rows q2", int(q2_mask.sum()),
          "q4b", int(q4b_mask.sum()), flush=True)

    # Q5c 数据集只构建一次, 各变体共用同一批样本
    print("building q5c dataset...", flush=True)
    q5c_data = q5c.build_dataset(q5c.TRAIN_START, q5c.END)

    out: Dict[str, Dict] = {}
    for name in VARIANTS:
        print("variant", name, flush=True)
        f = frames[name]
        out[name] = {
            "label_dist": _jsonable(
                f["vlabel"].value_counts().head(20).to_dict()),
            "n_labels": int(f["vlabel"].nunique()),
            "q2": q2_q3b(f, q2_mask),
            "q5c": q5c_variant(q5c_data, f),
            "q4b_prior10": q4b_prior10(f, q4b_mask),
        }
    out["dependency_notes"] = {
        "q1": "变体标签本身",
        "q2_q3b_q4b_q5c": "依赖阶段, 本次重训/重算",
        "q7": "事件门控(E1/T1T2), 不消费阶段, 变体下不变",
        "q8": "s_pct + o_pct + r_pct + o_status/o_src + q5b_tier, 不消费阶段, 变体下不变",
        "q4c": "主口径是波动+拥挤 20 桶校准概率, 不消费阶段, 变体下不变",
        "q5a_q5b_q6": "不消费阶段, 变体下不变",
    }
    out["sample"] = {
        "rows": int(len(data)),
        "train_rows": int((data["trade_date"] <= TRAIN_END).sum()),
        "q2_test_rows": int(out["baseline"]["q2"].get("n_test", 0)),
        "q4b_test_rows": int(out["baseline"]["q2"].get("q4b", {}).get("n", 0)),
        "q5c_rows": int(len(q5c_data)),
    }
    with open(OUT / "variants.json", "w", encoding="utf-8") as fh:
        json.dump(_jsonable(out), fh, ensure_ascii=False, indent=1)
    print(json.dumps(_jsonable(out), ensure_ascii=False, indent=1)[:12000])


if __name__ == "__main__":
    main()
