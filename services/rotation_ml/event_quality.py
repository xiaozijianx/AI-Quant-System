# -*- coding: utf-8 -*-
"""R4.7 P2 事件质量模型: E1 / E4 / B2 (六档时代的遗留研究链路).

样本单位为事件 episode (概念 + 事件日), 标签为事件后 10 日超额收益 > 0。
事件来源 evt_v5, 特征 f4; 排除该事件的定义字段, 避免循环论证。
输出 event_quality_{type} 概率与分位, 写 rotation_ml_signal_daily。

**2026-11-27 起降级为六档遗留链路**:
- 标签(事件后 10 日超额)在 v5/v6/v7 三版事件上实测都 ≈0(E1 +0.46pp / E4 +0.27 / B2 -0.10),
  说明"事件→收益"这条路上没有可学的东西; 11 档的 Q7 已改用"事件→未来 3 日 burst"。
- 因此 `train()` 在 11 档口径下直接拒绝运行(而不是训出一个没有增量、还要被页面展示的模型),
  `services/rotation_hub/events.py` 也不再加载它的分数。
- 保留模块只是为了六档回滚路径与历史产物复现。
"""
from __future__ import annotations

from typing import Any, Dict, List, Optional, Tuple

import joblib
import numpy as np
import pandas as pd
from psycopg2.extras import execute_values
from sklearn.ensemble import HistGradientBoostingClassifier
from sklearn.linear_model import LogisticRegression
from sklearn.preprocessing import StandardScaler

from services.rotation.rotation_core import execute_query, get_connection
from services.rotation_eval.ebb_pipeline import _metrics
from services.rotation_eval.event_eval import _load_close
from services.rotation_eval.events import load_events

from .calibration import matured_cutoff
from .features import FEATURES, load_features

EVENT_VERSION = "evt_v5"
PARAM_SET = "default"
HORIZON = 10
QUALITY_TYPES = ("E1", "E4", "B2")
MIN_EVENTS = 40
MIN_CLASS = 10

# 事件定义字段 (来自各事件 rule), 建模时必须排除
EXCLUDE_FEATURES: Dict[str, set] = {
    "E1": {"member_count", "new_first_board", "limit_up_count",
           "sentiment_score", "stage_ferment", "unified_score"},
    "E4": {"close_ret5", "close_ret5_xrank"},
    "B2": {"crowding_pct", "crowding_pct_xrank", "sentiment_score",
           "breadth_up_ratio", "breadth_ma20_ratio", "breadth_up_chg",
           "breadth_chg3", "limit_up_count", "new_first_board",
           "stage_ferment", "unified_score"},
}


def feature_list(etype: str) -> List[str]:
    ex = EXCLUDE_FEATURES.get(etype, set())
    return [f for f in FEATURES if f not in ex]


def _excess_labels(start: str, end: str) -> pd.DataFrame:
    """事件后 HORIZON 日超额收益 (相对当日概念等权均值)."""
    close = _load_close(start, end)
    if close.empty:
        return pd.DataFrame()
    ret = close.shift(-HORIZON) / close - 1.0
    excess = ret.sub(ret.mean(axis=1), axis=0)
    flat = excess.stack().rename("excess10").reset_index()
    flat.columns = ["trade_date", "concept_code", "excess10"]
    flat["trade_date"] = flat["trade_date"].astype(str).str[:10]
    flat["concept_code"] = flat["concept_code"].astype(str)
    return flat


def build_dataset(etype: str, start: str, end: str,
                  feats_df: Optional[pd.DataFrame] = None,
                  require_label: bool = True) -> pd.DataFrame:
    """事件行 + f4 特征 + 10 日超额标签.

    require_label=True 时只保留已成熟标签的事件, 用于训练与评估;
    False 时保留全部有特征的事件, 用于给最新事件打分展示。
    """
    events = load_events(EVENT_VERSION, PARAM_SET, start, end)
    if events.empty:
        return pd.DataFrame()
    ev = events[events["event_type"] == etype].copy()
    if ev.empty:
        return pd.DataFrame()
    ev["trade_date"] = ev["trade_date"].astype(str).str[:10]
    ev["concept_code"] = ev["concept_code"].astype(str)
    # 事件表与特征表同名字段会造成 merge 后缀冲突, 这里只保留事件标识
    ev = ev.drop(columns=["stage", "stage_days", "concept_name"], errors="ignore")

    feats = feats_df if feats_df is not None else load_features(start, end)
    if feats.empty:
        return pd.DataFrame()
    feats["trade_date"] = feats["trade_date"].astype(str).str[:10]
    feats["concept_code"] = feats["concept_code"].astype(str)

    labels = _excess_labels(start, end)
    how = "inner" if require_label else "left"
    df = ev.merge(feats, on=["trade_date", "concept_code"], how="inner") \
           .merge(labels, on=["trade_date", "concept_code"], how=how)
    if require_label:
        df = df.dropna(subset=["excess10"]).reset_index(drop=True)
        df["y"] = (df["excess10"] > 0).astype(int)
    else:
        df = df.reset_index(drop=True)
        df["y"] = df["excess10"].apply(lambda v: np.nan if pd.isna(v) else float(v > 0))
    cols = feature_list(etype)
    # 去掉全空或常数列, 避免拟合退化
    cols = [c for c in cols if df[c].notna().sum() >= max(20, int(len(df) * 0.5))
            and df[c].nunique(dropna=True) > 1]
    df.attrs["features"] = cols
    return df


def _fit(kind: str, train: pd.DataFrame, feats: List[str]) -> Dict[str, Any]:
    med = train[feats].median()
    x = train[feats].fillna(med)
    y = train["y"].to_numpy()
    if kind == "logit":
        sc = StandardScaler()
        model = LogisticRegression(C=0.5, max_iter=3000, solver="lbfgs")
        model.fit(sc.fit_transform(x), y)
        return {"kind": "logit", "model": model, "median": med, "scaler": sc}
    model = HistGradientBoostingClassifier(
        max_iter=120, learning_rate=0.05, max_leaf_nodes=7,
        min_samples_leaf=10, l2_regularization=1.0, random_state=42)
    model.fit(x, y)
    return {"kind": "hgb", "model": model, "median": med}


def _predict(bundle: Dict[str, Any], df: pd.DataFrame) -> np.ndarray:
    x = df[bundle["features"]].fillna(bundle["median"])
    if bundle["kind"] == "logit":
        x = bundle["scaler"].transform(x)
    return bundle["model"].predict_proba(x)[:, 1]


def _time_cv(train: pd.DataFrame, feats: List[str], kind: str,
             folds: int = 3) -> Dict[str, Any]:
    dates = sorted(train["trade_date"].unique())
    if len(dates) < folds + 2:
        return {"folds": 0}
    chunk = max(1, len(dates) // (folds + 1))
    rows: List[Dict[str, Any]] = []
    for k in range(1, folds + 1):
        tr_cut = matured_cutoff(dates[k * chunk], HORIZON)
        tr = train[train["trade_date"] <= tr_cut]
        va = train[train["trade_date"].isin(set(dates[k * chunk:(k + 1) * chunk]))]
        if tr.empty or va.empty or tr["y"].nunique() < 2 or va["y"].nunique() < 2:
            continue
        b = _fit(kind, tr, feats)
        b["features"] = feats
        rows.append(_metrics(va["y"].to_numpy(), _predict(b, va)))
    if not rows:
        return {"folds": 0}
    return {
        "folds": len(rows),
        "auc": round(float(np.mean([x["roc_auc"] for x in rows])), 4),
        "pr_auc": round(float(np.mean([x["pr_auc"] for x in rows])), 4),
        "prevalence": round(float(np.mean([x["prevalence"] for x in rows])), 4),
    }


def train(etype: str, data: pd.DataFrame, version: str,
          holdout_ratio: float = 0.2) -> Dict[str, Any]:
    """时间切分训练; 模型类型按训练窗内 CV AUC 选择, 留出只评一次."""
    from services.rotation_state.versions import is_hmm
    if is_hmm():
        # 11 档下"事件→未来超额"无增量(见模块 docstring), 拒绝训练而不是产出一个假模型。
        raise SystemExit(
            "event_quality 是六档遗留链路, 11 档口径下不再训练; "
            "Q7 的机会口径改用 evt_v7 事件 → 未来 3 日 burst(见 rotation_eval/three_axis.py)。"
            " 需要复现历史请设 ROTATION_STATE=state_b1。")
    attrs = dict(data.attrs)
    data = data.dropna(subset=["y"]).reset_index(drop=True)
    data.attrs.update(attrs)
    feats: List[str] = data.attrs.get("features") or feature_list(etype)
    n = len(data)
    if n < MIN_EVENTS or data["y"].sum() < MIN_CLASS or (n - data["y"].sum()) < MIN_CLASS:
        return {"ok": False, "event_type": etype, "events": n,
                "positives": int(data["y"].sum()) if n else 0,
                "message": "事件样本或类别不足, 暂不训练"}
    dates = sorted(data["trade_date"].unique())
    cut = max(1, int(len(dates) * (1 - holdout_ratio)))
    if cut >= len(dates):
        return {"ok": False, "event_type": etype, "message": "留出切分失败"}
    hold_dates = dates[cut:]
    train_cut = matured_cutoff(hold_dates[0], HORIZON)
    train = data[data["trade_date"] <= train_cut]
    test = data[data["trade_date"].isin(set(hold_dates))]
    if train["y"].nunique() < 2 or test["y"].nunique() < 2:
        return {"ok": False, "event_type": etype, "message": "训练/留出类别缺失"}

    candidates: Dict[str, Any] = {}
    for kind in ("logit", "hgb"):
        cv = _time_cv(train, feats, kind)
        bundle = _fit(kind, train, feats)
        bundle["features"] = feats
        p = _predict(bundle, test)
        hold = _metrics(test["y"].to_numpy(), p)
        candidates[kind] = {"cv": cv, "bundle": bundle, "holdout": hold, "p": p}

    best_kind = max(candidates, key=lambda k: (candidates[k]["cv"].get("auc") or 0))
    best = candidates[best_kind]
    p_hold = best["p"]
    top_n = max(1, len(test) // 2)
    top_idx = np.argsort(-p_hold)[:top_n]
    overall = float(test["excess10"].mean())
    top_mean = float(test["excess10"].to_numpy()[top_idx].mean())
    prevalence = float(train["y"].mean())
    p_anchor = p_hold * (prevalence / max(float(np.mean(p_hold)), 1e-6))
    hold = dict(best["holdout"])
    hold["mean_p_anchored"] = round(float(np.mean(p_anchor)), 4)
    hold["anchor_base_rate"] = round(prevalence, 4)
    gate_auc = bool(hold.get("roc_auc") and hold["roc_auc"] >= 0.60)
    gate_top = bool(top_mean > overall)
    gate = gate_auc and gate_top

    return {
        "ok": True, "event_type": etype, "version": version,
        "events": n, "positives": int(data["y"].sum()),
        "features": feats, "model": best_kind,
        "train": {"events": int(len(train)), "start": str(train["trade_date"].min()),
                  "end": str(train["trade_date"].max()),
                  "prevalence": round(float(train["y"].mean()), 4)},
        "holdout": {"events": int(len(test)), "start": hold_dates[0],
                    "end": hold_dates[-1], **hold},
        "top_half_excess": round(top_mean * 100, 3),
        "overall_excess": round(overall * 100, 3),
        "gate": bool(gate), "gate_auc": gate_auc, "gate_top_half": gate_top,
        "candidates": {k: {"cv": v["cv"], "holdout": v["holdout"]}
                       for k, v in candidates.items()},
        "bundle": best["bundle"],
    }


def score_dataset(data: pd.DataFrame, result: Dict[str, Any]) -> pd.Series:
    """对全部已成熟事件打分, 概率锚定到训练期正例率 (仅展示用)."""
    bundle = result["bundle"]
    p = _predict(bundle, data)
    base = float(result["train"]["prevalence"])
    return pd.Series(np.clip(p * (base / max(float(np.mean(p)), 1e-6)), 1e-6, 1 - 1e-6),
                     index=data.index)


def write_signals(etype: str, data: pd.DataFrame, score: pd.Series,
                  version: str) -> int:
    signal_type = f"event_{etype}"
    rank = score.rank(pct=True)
    rows = [(str(d), str(c), signal_type, version,
             round(float(s), 6), round(float(r), 6))
            for d, c, s, r in zip(data["trade_date"], data["concept_code"],
                                  score, rank)]
    conn = get_connection()
    try:
        with conn.cursor() as cur:
            execute_values(cur, """
                INSERT INTO rotation_ml_signal_daily
                (trade_date, entity_key, signal_type, model_version, score, rank_pct)
                VALUES %s
                ON CONFLICT (trade_date, entity_key, signal_type, model_version)
                DO UPDATE SET score=EXCLUDED.score, rank_pct=EXCLUDED.rank_pct
            """, rows, page_size=500,
                template="(%s, %s, %s, %s, %s, %s)")
        conn.commit()
    finally:
        conn.close()
    return len(rows)


def load_quality_signals(start: str, end: str) -> Dict[Tuple[str, str, str], Dict[str, Any]]:
    """读取事件质量分, 同一事件取最新模型版本."""
    rows = execute_query(
        """
        SELECT DISTINCT ON (trade_date, entity_key, signal_type)
               trade_date, entity_key, signal_type, score, rank_pct
        FROM rotation_ml_signal_daily
        WHERE signal_type IN ('event_E1', 'event_E4', 'event_B2')
          AND trade_date BETWEEN %s AND %s
        ORDER BY trade_date, entity_key, signal_type, created_at DESC
        """, (start, end))
    out: Dict[Tuple[str, str, str], Dict[str, Any]] = {}
    for r in rows:
        key = (str(r["trade_date"])[:10], str(r["entity_key"]),
               str(r["signal_type"]).replace("event_", ""))
        out[key] = {"score": float(r["score"]) if r["score"] is not None else None,
                    "rank_pct": float(r["rank_pct"]) if r["rank_pct"] is not None else None}
    return out


def save_artifact(etype: str, version: str, result: Dict[str, Any]) -> str:
    from .train import MODEL_ROOT
    MODEL_ROOT.mkdir(parents=True, exist_ok=True)
    path = MODEL_ROOT / f"event_{etype}_{version}.joblib"
    joblib.dump({
        "bundle": result["bundle"], "features": result["features"],
        "event_type": etype, "event_version": EVENT_VERSION,
        "horizon": HORIZON, "model_kind": result["model"],
    }, path)
    return str(path)
