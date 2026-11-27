# -*- coding: utf-8 -*-
"""R4.7 P3 启动确认模型: T1/T2 点火观察的延续概率.

样本: E_core 事件 (核心票 >=2 只首板, 10 日冷却), 核心票成分按最老快照前推;
分档沿用 R3.9: 事件日核心票过去 5 日收益 >=8% 为 T1, <0 为 T2。
标签: 事件后 10 日超额收益 > 0 (延续), 5 日 >=8% 作为强延续描述指标。
特征: f4 + 点火字段 (first_n / board_n / core_ret5 / is_backfilled)。
输出: ignition 延续概率与分位, 写 rotation_ml_signal_daily, 只读附着在 T1/T2。
"""
from __future__ import annotations

import bisect
from typing import Any, Dict, List, Optional, Tuple

import joblib
import numpy as np
import pandas as pd
from psycopg2.extras import execute_values
from sklearn.ensemble import HistGradientBoostingClassifier
from sklearn.linear_model import LogisticRegression
from sklearn.preprocessing import StandardScaler

from services.rotation.rotation_core import execute_query, get_connection
from services.rotation_eval.core_ignition import (
    _core_index,
    _flag,
    _load_core,
    _load_limits,
)
from services.rotation_eval.ebb_pipeline import _metrics
from services.rotation_eval.event_eval import _load_close
from services.rotation_eval.ignition_tiers import T1_MIN_RET5, T2_MAX_RET5

from .calibration import matured_cutoff
from .features import FEATURES, load_features

HORIZON = 10
STRONG_HORIZON = 5
STRONG_MIN_RET = 0.08
SIGNAL_TYPE = "ignition"
EVENT_VERSION = "m3_v1_backfill"
QUALITY_TIERS = ("T1", "T2")
MIN_EVENTS = 40
MIN_CLASS = 10


def _events_backfill(nodes: List[str],
                     by_stock: Dict[str, Dict[str, List[str]]],
                     lu: pd.DataFrame) -> pd.DataFrame:
    """核心票首板按概念累计; 早于首个周节点的日期使用首个节点成分."""
    recs: Dict[Tuple[str, str], Dict[str, int]] = {}
    for r in lu.itertuples():
        i = bisect.bisect_right(nodes, r.trade_date)
        node = nodes[i - 1] if i else nodes[0]
        for c in by_stock.get(node, {}).get(r.stock_code, []):
            cur = recs.setdefault((r.trade_date, c), {"first_n": 0, "board_n": 0})
            if int(r.board) == 1:
                cur["first_n"] += 1
            else:
                cur["board_n"] += 1
    if not recs:
        return pd.DataFrame(columns=["trade_date", "concept_code", "first_n", "board_n"])
    return pd.DataFrame([{"trade_date": k[0], "concept_code": k[1], **v}
                         for k, v in recs.items()])


def _label_returns(start: str, end: str) -> pd.DataFrame:
    close = _load_close(start, end)
    if close.empty:
        return pd.DataFrame()
    out = None
    for h, name in ((STRONG_HORIZON, "fwd5"), (HORIZON, "fwd10")):
        ret = close.shift(-h) / close - 1.0
        excess = ret.sub(ret.mean(axis=1), axis=0)
        flat = excess.stack().rename(name).reset_index()
        flat.columns = ["trade_date", "concept_code", name]
        flat["trade_date"] = flat["trade_date"].astype(str).str[:10]
        flat["concept_code"] = flat["concept_code"].astype(str)
        out = flat if out is None else out.merge(
            flat, on=["trade_date", "concept_code"], how="outer")
    return out


def build_dataset(start: str, end: str,
                  feats_df: Optional[pd.DataFrame] = None,
                  require_label: bool = True) -> pd.DataFrame:
    """点火事件 + f4 + 点火字段 + 5/10 日超额标签; 只保留 T1/T2."""
    close = _load_close(start, end)
    if close.empty:
        return pd.DataFrame()
    nodes, by_stock, _, by_concept = _load_core()
    core_idx = _core_index(nodes, by_concept, list(close.index),
                           backfill_first_node=True)
    pos = {d: i for i, d in enumerate(close.index)}
    raw = _events_backfill(nodes, by_stock, _load_limits(start, end))
    ev = _flag(raw, "E_core", pos)
    if ev.empty:
        return pd.DataFrame()

    r5 = (core_idx / core_idx.shift(STRONG_HORIZON) - 1.0).stack() \
        .rename("core_ret5").reset_index()
    r5.columns = ["trade_date", "concept_code", "core_ret5"]
    ev = ev.merge(r5, on=["trade_date", "concept_code"], how="left")
    ev["tier"] = np.where(ev["core_ret5"] >= T1_MIN_RET5, "T1",
                          np.where(ev["core_ret5"] < T2_MAX_RET5, "T2", "T3"))
    ev = ev[ev["tier"].isin(QUALITY_TIERS)].copy()

    feats = feats_df if feats_df is not None else load_features(start, end)
    if feats.empty:
        return pd.DataFrame()
    feats["trade_date"] = feats["trade_date"].astype(str).str[:10]
    feats["concept_code"] = feats["concept_code"].astype(str)
    labels = _label_returns(start, end)

    df = ev.merge(feats, on=["trade_date", "concept_code"], how="inner")
    if require_label:
        df = df.merge(labels, on=["trade_date", "concept_code"], how="inner")
        df = df.dropna(subset=["fwd10"]).reset_index(drop=True)
        df["y"] = (df["fwd10"] > 0).astype(int)
    else:
        df = df.merge(labels, on=["trade_date", "concept_code"], how="left")
        df = df.reset_index(drop=True)
        df["y"] = df["fwd10"].apply(lambda v: np.nan if pd.isna(v) else float(v > 0))
    df["is_backfilled"] = (df["trade_date"] < nodes[0]).astype(int)

    cols = list(FEATURES) + ["first_n", "board_n", "core_ret5", "is_backfilled"]
    cols = [c for c in cols if c in df.columns
            and df[c].notna().sum() >= max(20, int(len(df) * 0.5))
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
        return {"kind": "logit", "model": model, "median": med, "scaler": sc,
                "features": feats}
    model = HistGradientBoostingClassifier(
        max_iter=120, learning_rate=0.05, max_leaf_nodes=7,
        min_samples_leaf=10, l2_regularization=1.0, random_state=42)
    model.fit(x, y)
    return {"kind": "hgb", "model": model, "median": med, "features": feats}


def _predict(bundle: Dict[str, Any], df: pd.DataFrame) -> np.ndarray:
    x = df[bundle["features"]].fillna(bundle["median"])
    if bundle["kind"] == "logit":
        x = bundle["scaler"].transform(x)
    return bundle["model"].predict_proba(x)[:, 1]


def _oof(data: pd.DataFrame, feats: List[str], kind: str,
         folds: int = 4) -> pd.DataFrame:
    """时间块 OOF: 每块只用更早事件训练, 中间留 HORIZON 日隔离带."""
    dates = sorted(data["trade_date"].unique())
    chunk = max(1, len(dates) // folds)
    outs: List[pd.DataFrame] = []
    for k in range(1, folds):
        va_dates = dates[k * chunk:(k + 1) * chunk]
        if not va_dates:
            continue
        cut = matured_cutoff(va_dates[0], HORIZON)
        tr = data[data["trade_date"] <= cut]
        va = data[data["trade_date"].isin(set(va_dates))]
        if tr.empty or va.empty or tr["y"].nunique() < 2:
            continue
        b = _fit(kind, tr, feats)
        outs.append(pd.DataFrame({"trade_date": va["trade_date"],
                                  "concept_code": va["concept_code"],
                                  "tier": va["tier"],
                                  "fwd5": va["fwd5"], "fwd10": va["fwd10"],
                                  "y": va["y"],
                                  "p": _predict(b, va)}))
    if not outs:
        return pd.DataFrame()
    return pd.concat(outs, ignore_index=True)


def _group_gate(oof: pd.DataFrame, tier: str) -> Dict[str, Any]:
    sub = oof[oof["tier"] == tier].copy()
    n = len(sub)
    out: Dict[str, Any] = {"events": int(n), "sample_ok": bool(n >= 30)}
    if not n:
        return out
    overall = float(sub["fwd10"].mean())
    top = sub.nlargest(max(1, n // 2), "p")
    top_mean = float(top["fwd10"].mean())
    out.update({
        "overall_excess": round(overall * 100, 3),
        "top_half_excess": round(top_mean * 100, 3),
        "improvement": round((top_mean - overall) * 100, 3),
        "strong5_rate": round(float((sub["fwd5"] >= STRONG_MIN_RET).mean()), 4),
        "top_half_strong5_rate": round(float((top["fwd5"] >= STRONG_MIN_RET).mean()), 4),
    })
    return out


def train(data: pd.DataFrame, version: str) -> Dict[str, Any]:
    attrs = dict(data.attrs)
    data = data.dropna(subset=["y"]).reset_index(drop=True)
    data.attrs.update(attrs)
    feats: List[str] = data.attrs.get("features") or list(FEATURES)
    n = len(data)
    if n < MIN_EVENTS or data["y"].sum() < MIN_CLASS or (n - data["y"].sum()) < MIN_CLASS:
        return {"ok": False, "events": n, "positives": int(data["y"].sum()) if n else 0,
                "message": "点火样本或类别不足, 暂不训练"}

    candidates: Dict[str, Any] = {}
    for kind in ("logit", "hgb"):
        oof = _oof(data, feats, kind)
        if oof.empty or oof["y"].nunique() < 2:
            candidates[kind] = {"oof": oof, "auc": None}
            continue
        auc = float(_metrics(oof["y"].to_numpy(), oof["p"].to_numpy())["roc_auc"])
        candidates[kind] = {"oof": oof, "auc": auc}
    valid = {k: v for k, v in candidates.items() if v["auc"] is not None}
    if not valid:
        return {"ok": False, "events": n, "message": "OOF 无有效类别"}
    best_kind = max(valid, key=lambda k: valid[k]["auc"])
    oof = valid[best_kind]["oof"]

    t1 = _group_gate(oof, "T1")
    t2 = _group_gate(oof, "T2")
    gate = bool(t2.get("sample_ok") and (t2.get("improvement") or 0) >= 1.0)

    final = _fit(best_kind, data, feats)
    base = float(data["y"].mean())
    return {
        "ok": True, "version": version, "model": best_kind,
        "events": n, "positives": int(data["y"].sum()),
        "features": feats, "oof_auc": round(valid[best_kind]["auc"], 4),
        "candidates": {k: {"auc": (None if v["auc"] is None else round(v["auc"], 4))}
                       for k, v in candidates.items()},
        "tiers": {"T1": t1, "T2": t2},
        "gate": gate, "gate_rule": "T2 样本 >= 30 且 Top 半区 10 日超额较全组提升 >= +1%",
        "base_rate": round(base, 4), "bundle": final,
    }


def score_dataset(data: pd.DataFrame, result: Dict[str, Any]) -> pd.Series:
    p = _predict(result["bundle"], data)
    base = float(result["base_rate"])
    return pd.Series(np.clip(p * (base / max(float(np.mean(p)), 1e-6)), 1e-6, 1 - 1e-6),
                     index=data.index)


def write_signals(data: pd.DataFrame, score: pd.Series, version: str) -> int:
    rank = score.rank(pct=True)
    rows = [(str(d), str(c), SIGNAL_TYPE, version,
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


def load_ignition_signals(start: str, end: str) -> Dict[Tuple[str, str], Dict[str, Any]]:
    """读取点火延续概率, 同一事件取最新模型版本."""
    rows = execute_query(
        """
        SELECT DISTINCT ON (trade_date, entity_key)
               trade_date, entity_key, score, rank_pct
        FROM rotation_ml_signal_daily
        WHERE signal_type = %s AND trade_date BETWEEN %s AND %s
        ORDER BY trade_date, entity_key, created_at DESC
        """, (SIGNAL_TYPE, start, end))
    return {(str(r["trade_date"])[:10], str(r["entity_key"])):
            {"score": float(r["score"]) if r["score"] is not None else None,
             "rank_pct": float(r["rank_pct"]) if r["rank_pct"] is not None else None}
            for r in rows}


def write_observations(data: pd.DataFrame) -> int:
    """回填 T1/T2 点火观察行, 供页面按日展示 (只写观察表)."""
    from services.rotation.table_router import rotation_table
    from services.rotation_hub.ignition import save_observations

    codes = sorted(set(data["concept_code"].astype(str)))
    rows = execute_query(
        f"SELECT trade_date, concept_code, concept_name FROM {rotation_table()} "
        "WHERE trade_date BETWEEN %s AND %s AND concept_code IN %s",
        (str(data["trade_date"].min()), str(data["trade_date"].max()), tuple(codes)))
    names = {(str(r["trade_date"])[:10], str(r["concept_code"])): r.get("concept_name")
             for r in rows}
    items = [{
        "trade_date": str(r.trade_date),
        "concept_code": str(r.concept_code),
        "concept_name": names.get((str(r.trade_date), str(r.concept_code)))
        or str(r.concept_code),
        "tier": str(r.tier),
        "core_ret5": None if pd.isna(r.core_ret5) else round(float(r.core_ret5), 4),
        "first_n": int(r.first_n),
        "board_n": int(r.board_n),
        "in_sample_note": "P3 延续模型 shadow; 核心票成分按最老快照前推",
    } for r in data.itertuples()]
    return save_observations(items)


def save_artifact(version: str, result: Dict[str, Any]) -> str:
    from .train import MODEL_ROOT
    MODEL_ROOT.mkdir(parents=True, exist_ok=True)
    path = MODEL_ROOT / f"ignition_{version}.joblib"
    joblib.dump({
        "bundle": result["bundle"], "features": result["features"],
        "signal_type": SIGNAL_TYPE, "horizon": HORIZON,
        "model_kind": result["model"], "event_version": EVENT_VERSION,
    }, path)
    return str(path)
