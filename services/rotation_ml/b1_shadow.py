# -*- coding: utf-8 -*-
"""B1 shadow 模型: Q2 n3 复合状态 + Q5c 爆发.

只写:
- rotation_model_registry (status=shadow)
- rotation_state_b1_shadow
- rotation_q5c_b1_shadow
不修改 state_base / stage_v2 / state_card / 主口径信号。
"""
from __future__ import annotations

from pathlib import Path
from typing import Any, Dict, List, Tuple

import joblib
import numpy as np
import pandas as pd
from psycopg2.extras import Json, execute_values
from sklearn.ensemble import HistGradientBoostingClassifier
from sklearn.metrics import log_loss, roc_auc_score

from services.rotation.rotation_core import execute_query, get_connection
from services.rotation_ml import q5c_model as q5c
from services.rotation_ml import state_model as sm
from services.rotation_state.define_b1 import B1_LABELS, STAGES

MODEL_ROOT = Path(__file__).resolve().parent.parent.parent / "data" / "models"
SQL_ROOT = Path(__file__).resolve().parent.parent.parent / "scripts" / "sql"
Q2_VERSION = "state_b1_20261118_n3"
Q5C_VERSION = "q5c_b1_20261118"
Q2_TYPE = "state_b1"
Q5C_TYPE = "q5c_b1"
TRAIN_END = "2026-09-01"
OOS_START = "2026-09-07"
END = "2026-11-16"
PURGE = 3
BANDS = ("weak", "mid", "strong")

LABEL_STRUCTURE = {
    "ice": "ice", "ebb": "ebb", "diverge": "diverge",
    "ferment": "ferment", "advance": "advance", "climax": "climax",
    "领先未扩散": "ice", "结构退潮·趋势未弱": "ebb",
    "弱分歧": "diverge", "结构发酵·趋势不跟": "ferment",
    "结构强·趋势弱": "advance", "结构高潮·趋势背离": "climax",
}


def ensure_schema() -> None:
    conn = get_connection()
    try:
        with conn.cursor() as cur:
            cur.execute((SQL_ROOT / "rotation_b1_shadow_schema.sql").read_text(
                encoding="utf-8"))
        conn.commit()
    finally:
        conn.close()


def _b1_panel(start: str, end: str) -> pd.DataFrame:
    rows = execute_query(
        """
        SELECT trade_date::text AS trade_date, entity_key AS concept_code,
               structure, trend_band, trend_dir, state_b1, days
        FROM trade_rotation_state_b1
        WHERE state_version = 'state_b1' AND entity_type = 'concept'
          AND trade_date BETWEEN %s AND %s
        ORDER BY entity_key, trade_date
        """, (start, end))
    df = pd.DataFrame.from_records(rows)
    if df.empty:
        return df
    df["trade_date"] = df["trade_date"].astype(str).str[:10]
    df["concept_code"] = df["concept_code"].astype(str)
    df["days"] = pd.to_numeric(df["days"], errors="coerce").fillna(1)
    df["structure_of"] = df["state_b1"].map(LABEL_STRUCTURE)
    df = df.sort_values(["concept_code", "trade_date"]).reset_index(drop=True)
    g = df.groupby("concept_code", sort=False)
    df["next_state"] = g["state_b1"].shift(-3)
    df["next_structure"] = g["structure_of"].shift(-3)
    return df


def _base_features(df: pd.DataFrame) -> List[str]:
    base = [f for f in sm._feature_cols(True)
            if f not in ("stage_days", "stage_ferment")
            and not f.startswith("st_")]
    return [f for f in base if f in df.columns]


def _add_b1_onehot(df: pd.DataFrame) -> List[str]:
    feats = []
    for l in B1_LABELS:
        c = f"b1_{l}"
        df[c] = (df["state_b1"] == l).astype(float)
        feats.append(c)
    return feats


def _add_struct_onehot(df: pd.DataFrame) -> List[str]:
    feats = []
    for s in STAGES:
        c = f"s_{s}"
        df[c] = (df["structure_of"] == s).astype(float)
        feats.append(c)
    for b in BANDS:
        c = f"band_{b}"
        df[c] = (df["trend_band"] == b).astype(float)
        feats.append(c)
    return feats


def _q2_frame(start: str, end: str) -> pd.DataFrame:
    frame = sm.prepare_frame(start, end)
    if frame.empty:
        return frame
    b1 = _b1_panel(start, end)
    frame = frame.merge(
        b1[["trade_date", "concept_code", "state_b1", "structure_of",
            "trend_band", "days", "next_state", "next_structure"]],
        on=["trade_date", "concept_code"], how="inner")
    frame = frame[frame["state_b1"].isin(B1_LABELS)].copy()
    _add_b1_onehot(frame)
    _add_struct_onehot(frame)
    return frame


def _q2_data(start: str, end: str) -> pd.DataFrame:
    frame = _q2_frame(start, end)
    if frame.empty:
        return frame
    frame = frame[frame["next_state"].isin(B1_LABELS)
                  & frame["next_structure"].isin(STAGES)].copy()
    frame["y"] = frame["next_state"].map(
        {l: i for i, l in enumerate(B1_LABELS)})
    frame["ys"] = frame["next_structure"].map(
        {s: i for i, s in enumerate(STAGES)})
    return frame


def _feats_flat(df: pd.DataFrame) -> List[str]:
    return _base_features(df) + _add_b1_onehot(df) + ["days"]


def _feats_struct(df: pd.DataFrame) -> List[str]:
    return _base_features(df) + _add_struct_onehot(df) + ["days"]


def _fit(tr: pd.DataFrame, feats: List[str], target: str):
    # 与生产 n3 对齐: 更保守的树, 避免 12 类复合状态过拟合
    model = HistGradientBoostingClassifier(
        max_iter=100, learning_rate=0.05, max_leaf_nodes=7,
        min_samples_leaf=20, l2_regularization=1.0, random_state=42)
    model.fit(tr[feats], tr[target])
    return model


def _proba(model, df: pd.DataFrame, feats: List[str],
           labels: List[str]) -> np.ndarray:
    p = model.predict_proba(df[feats])
    out = np.zeros((len(df), len(labels)))
    for j, c in enumerate(model.classes_):
        if isinstance(c, (int, np.integer)):
            out[:, int(c)] = p[:, j]
        else:
            out[:, labels.index(str(c))] = p[:, j]
    out = np.clip(out, 1e-12, 1.0)
    return out / out.sum(axis=1, keepdims=True)


def _temperature(p: np.ndarray, t: float) -> np.ndarray:
    z = np.log(np.clip(p, 1e-9, 1.0)) / t
    z -= z.max(axis=1, keepdims=True)
    e = np.exp(z)
    return e / e.sum(axis=1, keepdims=True)


def _fit_temperature(p: np.ndarray, y: np.ndarray) -> float:
    best_t, best_ll = 1.0, 1e9
    for t in np.arange(0.5, 5.01, 0.1):
        q = _temperature(p, float(t))
        ll = -np.mean(np.log(np.clip(q[np.arange(len(y)), y], 1e-9, 1.0)))
        if ll < best_ll:
            best_t, best_ll = float(t), float(ll)
    return round(best_t, 2)


def _ece(y: np.ndarray, p: np.ndarray, bins: int = 10) -> float:
    conf = p.max(axis=1)
    pred = p.argmax(axis=1)
    hit = (pred == y).astype(float)
    edges = np.linspace(0, 1, bins + 1)
    e = 0.0
    for i in range(bins):
        m = (conf >= edges[i]) & (conf < edges[i + 1] if i < bins - 1
                                  else conf <= 1.0)
        if m.sum():
            e += m.mean() * abs(hit[m].mean() - conf[m].mean())
    return float(e)


def _multi_metrics(y: np.ndarray, p: np.ndarray) -> Dict:
    return {
        "n": int(len(y)),
        "log_loss": round(float(log_loss(
            y, p, labels=list(range(p.shape[1])))), 4),
        "top1": round(float((p.argmax(axis=1) == y).mean()), 4),
        "ece": round(_ece(y, p), 4),
    }


def _auc_metrics(y: np.ndarray, p: np.ndarray) -> Dict:
    if len(np.unique(y)) < 2:
        return {"n": int(len(y)), "auc": None, "base": None,
                "top10": None, "lift": None}
    base = float(y.mean())
    auc = float(roc_auc_score(y, p))
    thr = float(np.quantile(p, 0.9))
    top = float(y[p >= thr].mean())
    return {"n": int(len(y)), "auc": auc, "base": base,
            "top10": top, "lift": float(top / base) if base else None}


def _register(version: str, model_type: str, label_version: str,
              feature_version: str, horizon: int, train: pd.DataFrame,
              metrics: Dict, path: Path) -> None:
    conn = get_connection()
    try:
        with conn.cursor() as cur:
            cur.execute("""
                INSERT INTO rotation_model_registry
                (model_version, model_type, label_version, feature_version,
                 horizon, train_start, train_end, metrics, artifact_path, status)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s::jsonb, %s, 'shadow')
                ON CONFLICT (model_version) DO UPDATE SET
                    metrics = EXCLUDED.metrics,
                    artifact_path = EXCLUDED.artifact_path,
                    train_end = EXCLUDED.train_end,
                    feature_version = EXCLUDED.feature_version,
                    label_version = EXCLUDED.label_version,
                    status = 'shadow'
            """, (version, model_type, label_version, feature_version, horizon,
                  str(train["trade_date"].min()),
                  str(train["trade_date"].max()), Json(metrics), str(path)))
        conn.commit()
    finally:
        conn.close()


def train_q2(version: str = Q2_VERSION) -> Dict[str, Any]:
    ensure_schema()
    data = _q2_data("2026-01-26", END)
    if data.empty:
        return {"ok": False, "message": "Q2 B1 数据为空"}
    tr = data[data["trade_date"] <= TRAIN_END]
    te = data[data["trade_date"] >= OOS_START]
    ff = _feats_flat(tr)
    _feats_flat(te)
    fs = _feats_struct(tr)
    _feats_struct(te)
    flat = _fit(tr, ff, "y")
    struct = _fit(tr, fs, "ys")

    dates = sorted(tr["trade_date"].unique())
    cal_dates = set(dates[-30:])
    fit = tr[~tr["trade_date"].isin(cal_dates)].copy()
    cal = tr[tr["trade_date"].isin(cal_dates)].copy()
    ff_cal = _feats_flat(fit)
    _feats_flat(cal)
    m_cal = _fit(fit, ff_cal, "y")
    p_cal = _proba(m_cal, cal, ff_cal, list(B1_LABELS))
    t = _fit_temperature(p_cal, cal["y"].to_numpy())

    p_flat = _proba(flat, te, ff, list(B1_LABELS))
    p_flat = _temperature(p_flat, t)
    p_struct = _proba(struct, te, fs, list(STAGES))
    # Q3b 主口径: 把 12 类折回结构, 再取发酵+主升
    p_fold = np.zeros((len(te), len(STAGES)))
    for i, lab in enumerate(B1_LABELS):
        p_fold[:, STAGES.index(LABEL_STRUCTURE[lab])] += p_flat[:, i]
    y = te["y"].to_numpy()
    ys = te["ys"].to_numpy()
    p3 = p_fold[:, [STAGES.index("ferment"),
                    STAGES.index("advance")]].sum(axis=1)
    y3 = te["next_structure"].isin(["ferment", "advance"]).to_numpy()
    m3 = (~te["structure_of"].isin(
        ["ferment", "advance", "climax"])).to_numpy()
    p4 = p_struct[:, STAGES.index("ebb")]
    y4 = (te["next_structure"] == "ebb").to_numpy()
    m4 = (~te["structure_of"].eq("ebb")).to_numpy()
    metrics = {
        "split": {"train_end": TRAIN_END, "oos_start": OOS_START,
                  "train_rows": int(len(tr)), "test_rows": int(len(te))},
        "composite": _multi_metrics(y, p_flat),
        "structure": _multi_metrics(ys, p_struct),
        "q3b": _auc_metrics(y3[m3], p3[m3]),
        "q4b": _auc_metrics(y4[m4], p4[m4]),
        "temperature": t,
        "features_flat": len(ff),
        "features_struct": len(fs),
    }
    MODEL_ROOT.mkdir(parents=True, exist_ok=True)
    path = MODEL_ROOT / f"{version}.joblib"
    joblib.dump({
        "flat": flat, "struct": struct,
        "features_flat": ff, "features_struct": fs,
        "temperature": t, "labels": list(B1_LABELS),
        "stages": list(STAGES), "train_end": TRAIN_END,
    }, path)
    _register(version, Q2_TYPE, "state_b1_3d", "b1_smooth3", 3, tr,
              metrics, path)
    return {"ok": True, "version": version, "metrics": metrics,
            "artifact": str(path)}


def _q5c_frame(start: str, end: str) -> pd.DataFrame:
    data = q5c.build_dataset(start, end)
    if data.empty:
        return data
    b1 = _b1_panel(start, end)
    data = data.merge(
        b1[["trade_date", "concept_code", "state_b1", "structure_of",
            "trend_band", "days"]],
        on=["trade_date", "concept_code"], how="inner")
    data = data[data["state_b1"].isin(B1_LABELS)
                & data["structure_of"].isin(STAGES)].copy()
    data["label"] = pd.to_numeric(data["label"], errors="coerce")
    data["days"] = pd.to_numeric(data["days"], errors="coerce").fillna(1)
    _add_b1_onehot(data)
    _add_struct_onehot(data)
    tier = pd.get_dummies(data["tier"].fillna("na"), prefix="tier", dtype=float)
    data = pd.concat([data, tier], axis=1)
    return data


def _q5c_feats(df: pd.DataFrame) -> List[str]:
    b1 = [f"b1_{l}" for l in B1_LABELS]
    st = [f"s_{s}" for s in STAGES]
    tier = [c for c in df.columns if c.startswith("tier_")]
    feats = b1 + st + ["days"] + tier + list(q5c.MICRO)
    return [f for f in feats if f in df.columns]


def _q5c_day_frame(trade_date: str) -> pd.DataFrame:
    """单日预测特征: 不依赖未来标签, 供日更链路使用."""
    data = q5c._build_day(trade_date)
    if data.empty:
        return data
    b1 = _b1_panel(trade_date, trade_date)
    if b1.empty:
        return pd.DataFrame()
    data = data.merge(
        b1[["trade_date", "concept_code", "state_b1", "structure_of",
            "trend_band", "days"]],
        on=["trade_date", "concept_code"], how="inner")
    data = data[data["state_b1"].isin(B1_LABELS)
                & data["structure_of"].isin(STAGES)].copy()
    data["days"] = pd.to_numeric(data["days"], errors="coerce").fillna(1)
    _add_b1_onehot(data)
    _add_struct_onehot(data)
    tier = pd.get_dummies(data["tier"].fillna("na"), prefix="tier", dtype=float)
    return pd.concat([data, tier], axis=1)


def _write_q5c(params: List[Tuple]) -> None:
    """写入 B1 爆发影子表, 按 (日期, 概念, 版本) 覆盖."""
    conn = get_connection()
    try:
        with conn.cursor() as cur:
            execute_values(cur, """
                INSERT INTO rotation_q5c_b1_shadow
                (trade_date, concept_code, model_version, score, rank_pct)
                VALUES %s
                ON CONFLICT (trade_date, concept_code, model_version)
                DO UPDATE SET score = EXCLUDED.score,
                              rank_pct = EXCLUDED.rank_pct,
                              updated_at = NOW()
            """, params, page_size=1000)
        conn.commit()
    finally:
        conn.close()


def train_q5c(version: str = Q5C_VERSION) -> Dict[str, Any]:
    ensure_schema()
    data = _q5c_frame("2026-01-26", END)
    data = data.dropna(subset=["label"]).copy()
    if data.empty:
        return {"ok": False, "message": "Q5c B1 数据为空"}
    feats = _q5c_feats(data)
    tr = data[data["trade_date"] <= TRAIN_END]
    te = data[data["trade_date"] >= OOS_START]
    dates = sorted(te["trade_date"].unique())
    if len(dates) > 3:
        te = te[te["trade_date"] <= dates[-4]]
    model = HistGradientBoostingClassifier(
        max_iter=200, learning_rate=0.07, max_leaf_nodes=31,
        l2_regularization=1.0, random_state=42)
    model.fit(tr[feats], tr["label"])
    p = model.predict_proba(te[feats])[:, 1]
    metrics = {
        "split": {"train_end": TRAIN_END, "oos_start": OOS_START,
                  "train_rows": int(len(tr)), "test_rows": int(len(te))},
        "holdout": _auc_metrics(te["label"].to_numpy(), p),
        "features": len(feats),
    }
    MODEL_ROOT.mkdir(parents=True, exist_ok=True)
    path = MODEL_ROOT / f"{version}.joblib"
    joblib.dump({"model": model, "features": feats,
                 "labels": list(B1_LABELS), "stages": list(STAGES),
                 "train_end": TRAIN_END}, path)
    _register(version, Q5C_TYPE, "q5b_burst_3d", "b1s3+tier+mlag1",
              3, tr, metrics, path)
    return {"ok": True, "version": version, "metrics": metrics,
            "artifact": str(path)}


def predict_q2(start: str, end: str, version: str = Q2_VERSION) -> Dict:
    ensure_schema()
    path = MODEL_ROOT / f"{version}.joblib"
    if not path.exists():
        return {"ok": False, "message": "Q2 模型文件不存在"}
    art = joblib.load(path)
    frame = _q2_frame(start, end)
    if frame.empty:
        return {"ok": False, "message": "Q2 预测数据为空"}
    ff = art["features_flat"]
    fs = art["features_struct"]
    for f in ff + fs:
        if f not in frame.columns:
            frame[f] = 0.0
    p_flat = _temperature(_proba(art["flat"], frame, ff, art["labels"]),
                          float(art["temperature"]))
    p_struct = _proba(art["struct"], frame, fs, art["stages"])
    labels = art["labels"]
    stages = art["stages"]
    p_fold = np.zeros((len(frame), len(stages)))
    for i, lab in enumerate(labels):
        p_fold[:, stages.index(LABEL_STRUCTURE[lab])] += p_flat[:, i]
    params = []
    for i, r in enumerate(frame.itertuples()):
        ps = {l: round(float(p_flat[i, j]), 6) for j, l in enumerate(labels)}
        pst = {s: round(float(p_struct[i, j]), 6)
               for j, s in enumerate(stages)}
        params.append((
            r.trade_date, r.concept_code, version,
            labels[int(np.argmax(p_flat[i]))],
            round(float(p_flat[i].max()), 6), Json(ps),
            stages[int(np.argmax(p_struct[i]))], Json(pst),
            round(float(p_fold[i, [stages.index("ferment"),
                                   stages.index("advance")]].sum()), 6),
            round(float(p_struct[i, stages.index("ebb")]), 6),
            float(art["temperature"]),
        ))
    conn = get_connection()
    try:
        with conn.cursor() as cur:
            execute_values(cur, """
                INSERT INTO rotation_state_b1_shadow
                (trade_date, concept_code, model_version, top_state, top_prob,
                 p_state, top_structure, p_structure, p_start_structural,
                 p_ebb_structural, temperature)
                VALUES %s
                ON CONFLICT (trade_date, concept_code, model_version)
                DO UPDATE SET top_state = EXCLUDED.top_state,
                              top_prob = EXCLUDED.top_prob,
                              p_state = EXCLUDED.p_state,
                              top_structure = EXCLUDED.top_structure,
                              p_structure = EXCLUDED.p_structure,
                              p_start_structural = EXCLUDED.p_start_structural,
                              p_ebb_structural = EXCLUDED.p_ebb_structural,
                              temperature = EXCLUDED.temperature,
                              updated_at = NOW()
            """, params, page_size=1000,
                template="(%s,%s,%s,%s,%s,%s::jsonb,%s,%s::jsonb,%s,%s,%s)")
        conn.commit()
    finally:
        conn.close()
    return {"ok": True, "rows": len(params), "version": version}


def predict_q5c(start: str, end: str, version: str = Q5C_VERSION) -> Dict:
    ensure_schema()
    path = MODEL_ROOT / f"{version}.joblib"
    if not path.exists():
        return {"ok": False, "message": "Q5c 模型文件不存在"}
    art = joblib.load(path)
    data = _q5c_frame(start, end)
    if data.empty:
        return {"ok": False, "message": "Q5c 预测数据为空"}
    feats = art["features"]
    for f in feats:
        if f not in data.columns:
            data[f] = 0.0
    p = art["model"].predict_proba(data[feats])[:, 1]
    data["score"] = p
    data["rank_pct"] = data.groupby("trade_date")["score"].rank(pct=True)
    params = [(r.trade_date, r.concept_code, version,
               round(float(r.score), 6), round(float(r.rank_pct), 6))
              for r in data.itertuples()]
    _write_q5c(params)
    return {"ok": True, "rows": len(params), "version": version}


def predict_q5c_day(trade_date: str,
                    version: str = Q5C_VERSION) -> Dict:
    """单日 B1 爆发预测: 标签未到期也能出分, 供每日收盘链路调用."""
    ensure_schema()
    path = MODEL_ROOT / f"{version}.joblib"
    if not path.exists():
        return {"ok": False, "message": "Q5c 模型文件不存在"}
    art = joblib.load(path)
    data = _q5c_day_frame(trade_date)
    if data.empty:
        return {"ok": False, "message": "Q5c 当日特征为空"}
    feats = art["features"]
    for f in feats:
        if f not in data.columns:
            data[f] = 0.0
    p = art["model"].predict_proba(data[feats])[:, 1]
    data["score"] = p
    data["rank_pct"] = data["score"].rank(pct=True)
    params = [(trade_date, r.concept_code, version,
               round(float(r.score), 6), round(float(r.rank_pct), 6))
              for r in data.itertuples()]
    _write_q5c(params)
    return {"ok": True, "rows": len(params), "version": version,
            "date": trade_date}
