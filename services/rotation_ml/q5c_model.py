# -*- coding: utf-8 -*-
"""P3 M3: Q5c 3 日爆发影子模型.

输入: 当前阶段 + Q5b 档位 + touch_n/seal_n/lhb_n (+缺失指示)。
标签: 未来 3 个交易日内出现 burst 档, 排除当日已 burst。
输出: rotation_ml_signal_daily, signal_type=q5c_burst, 默认 shadow。
"""
from __future__ import annotations

import json
import os
from datetime import date as _date, timedelta
from pathlib import Path
from typing import Any, Dict, List, Optional

import joblib
import numpy as np
import pandas as pd
from psycopg2.extras import Json, execute_values
from sklearn.ensemble import HistGradientBoostingClassifier
from sklearn.metrics import roc_auc_score
from sklearn.preprocessing import StandardScaler

from services.rotation.rotation_core import execute_query, get_connection
from services.rotation_state.stage_hmm import STAGE_KEYS as _HMM_KEYS
from services.rotation_state.versions import MAIN as STATE_VERSION, is_hmm

from .train import MODEL_ROOT

SIGNAL_TYPE = "q5c_burst"
MODEL_TYPE = "q5c_burst"
# 口径变了就换版本名, 免得新旧模型互相覆盖(与 Q2 同一套命名习惯).
MODEL_VERSION = ("q5c_hmm11_20261126" if is_hmm() else "q5c_v3_20261117_lag1")
LABEL_VERSION = "q5b_burst_3d"
# rotation_model_registry.feature_version 是 varchar(16), 名字不能超长.
FEATURE_VERSION = "stage+tier+pos" if is_hmm() else "stage+tier+mlag1"
HORIZON = 3
# 11 档的数据从 2025-01-13 起, 但 Q5b 档位(标签来源)从 2026-01-26 才有,
# 所以两种口径的实际窗口相同, 都是 2026-01-26 起——11 档的收益只能来自特征, 不是数据量.
TRAIN_START = "2026-01-26"
TRAIN_END = "2026-09-04"
END = "2026-11-24" if is_hmm() else "2026-11-16"
PURGE = 3
# 龙虎榜收盘后才发布, 不能作为当日特征; 统一用上一可用交易日的 lhb_n.
RAW_MICRO = ["touch_n", "seal_n", "lhb_n"]
MICRO = ["touch_n", "seal_n", "lhb_n_lag1"]
# stage_hmm.STAGE_KEYS 是按 int 编号的 dict, 页面/特征要英文键, 这里翻一次.
STAGES = (tuple(_HMM_KEYS[k] for k in sorted(_HMM_KEYS)) if is_hmm()
          else ("advance", "climax", "diverge", "ebb", "ferment", "ice"))
TIERS = ("burst", "rising", "steady", "fading", "dormant")


def _load_panel(start: str, end: str) -> pd.DataFrame:
    rows = execute_query(
        f"""
        SELECT trade_date::text AS trade_date, entity_key AS concept_code,
               stage, stage_days
        FROM trade_rotation_state_stage_v2
        WHERE state_version = '{STATE_VERSION}' AND entity_type = 'concept'
          AND trade_date BETWEEN %s AND %s
        """, (start, end))
    df = pd.DataFrame.from_records(rows)
    if df.empty:
        return df
    df["trade_date"] = df["trade_date"].astype(str).str[:10]
    df["concept_code"] = df["concept_code"].astype(str)
    return df


def _load_micro(start: str, end: str) -> pd.DataFrame:
    rows = execute_query(
        """
        SELECT trade_date::text AS trade_date, concept_code,
               feature_key, value
        FROM rotation_feature_micro_daily
        WHERE trade_date BETWEEN %s AND %s AND feature_key = ANY(%s)
        """, (start, end, RAW_MICRO))
    df = pd.DataFrame.from_records(rows)
    if df.empty:
        return pd.DataFrame(columns=["trade_date", "concept_code"] + MICRO)
    df["trade_date"] = df["trade_date"].astype(str).str[:10]
    df["concept_code"] = df["concept_code"].astype(str)
    df["value"] = pd.to_numeric(df["value"], errors="coerce")
    wide = df.pivot_table(index=["trade_date", "concept_code"],
                          columns="feature_key", values="value",
                          aggfunc="first").reset_index()
    wide.columns.name = None
    for c in RAW_MICRO:
        if c not in wide.columns:
            wide[c] = np.nan
    wide = wide.sort_values(["concept_code", "trade_date"]).reset_index(drop=True)
    # 龙虎榜收盘后才发布: 只用上一可用交易日的值, 当日值不进入特征
    wide["lhb_n_lag1"] = wide.groupby("concept_code", sort=False)["lhb_n"].shift(1)
    return wide[["trade_date", "concept_code"] + MICRO]


def _add_onehot(df: pd.DataFrame, use_pos: Optional[bool] = None) -> List[str]:
    if use_pos is None:
        use_pos = is_hmm() and not os.environ.get("Q5C_NO_POS")
    feats = ["stage_days"]
    for s in STAGES[:-1]:
        col = f"st_{s}"
        df[col] = (df["stage"] == s).astype(float)
        feats.append(col)
    for t in TIERS[:-1]:
        col = f"tier_{t}"
        df[col] = (df["tier"] == t).astype(float)
        feats.append(col)
    for f in MICRO:
        df[f"{f}_miss"] = df[f].isna().astype(float)
        feats.extend([f, f"{f}_miss"])
    if use_pos:
        from .state_model import DERIVED_FEATURES, HMM_POS_FEATURES
        for c in (*HMM_POS_FEATURES, *DERIVED_FEATURES):
            if c in df.columns:
                df[c] = pd.to_numeric(df[c], errors="coerce")
                feats.append(c)
    return feats


def build_dataset(start: str = TRAIN_START, end: str = END) -> pd.DataFrame:
    """训练/评估用数据集, 标签按概念未来 3 日是否 burst."""
    panel = _load_panel(start, end)
    if panel.empty:
        return panel
    rows = execute_query(
        """
        SELECT trade_date::text AS trade_date, entity_code AS concept_code,
               value_text AS tier
        FROM rotation_signal_daily
        WHERE signal_key = 'q5b_rule_day_strength'
          AND trade_date BETWEEN %s AND %s AND status <> 'unavailable'
        """, (start, end))
    tier = pd.DataFrame.from_records(rows)
    if tier.empty:
        return pd.DataFrame()
    tier["trade_date"] = tier["trade_date"].astype(str).str[:10]
    tier["concept_code"] = tier["concept_code"].astype(str)
    df = panel.merge(tier, on=["trade_date", "concept_code"], how="left")
    df["is_burst"] = (df["tier"] == "burst").astype(int)
    df = df.sort_values(["concept_code", "trade_date"]).reset_index(drop=True)
    g = df.groupby("concept_code", sort=False)["is_burst"]
    flags = pd.DataFrame({"trade_date": df["trade_date"],
                          "concept_code": df["concept_code"],
                          "is_burst": df["is_burst"]})
    hit = None
    for h in range(1, HORIZON + 1):
        cur = g.shift(-h).fillna(0).astype(int)
        hit = cur if hit is None else (hit | cur)
    flags["label"] = hit.fillna(0).astype(int)
    df = df.merge(flags[["trade_date", "concept_code", "label"]],
                  on=["trade_date", "concept_code"], how="left")
    df = df[df["is_burst"] == 0].copy()
    df = df.dropna(subset=["tier", "label"]).reset_index(drop=True)
    df = df.merge(_load_micro(start, end), on=["trade_date", "concept_code"],
                  how="left")
    if is_hmm():
        # 11 档下补位置特征: Q2 那边的实验证明"位置"是主贡献, Q5c 原来只有
        # 阶段/天数/档位/封板结构, 完全没有位置, 等于少了一半信息.
        from .state_model import (DERIVED_FEATURES, HMM_POS_FEATURES,
                                  _derived_features, _load_hmm_inputs)
        df = df.merge(_load_hmm_inputs(start, end),
                      on=["trade_date", "concept_code"], how="left")
        df = pd.concat([df, _derived_features(df)], axis=1)
        for c in (*HMM_POS_FEATURES, *DERIVED_FEATURES):
            if c not in df.columns:
                df[c] = np.nan
    return df


def _fit(train: pd.DataFrame, feats: List[str]) -> Dict[str, Any]:
    med = train[feats].median()
    model = HistGradientBoostingClassifier(
        max_iter=200, learning_rate=0.05, max_leaf_nodes=15,
        min_samples_leaf=20, l2_regularization=1.0, random_state=42)
    model.fit(train[feats].fillna(med), train["label"].to_numpy())
    return {"kind": "hgb", "model": model, "median": med}


def _predict(bundle: Dict[str, Any], df: pd.DataFrame,
             feats: List[str]) -> np.ndarray:
    return bundle["model"].predict_proba(
        df[feats].fillna(bundle["median"]))[:, 1]


def _auc(y: pd.Series, s: pd.Series) -> Optional[float]:
    y = pd.to_numeric(y, errors="coerce")
    s = pd.to_numeric(s, errors="coerce")
    mask = y.notna() & s.notna()
    yv, sv = y[mask].astype(int).to_numpy(), s[mask].to_numpy()
    if len(yv) < 50 or len(np.unique(yv)) < 2:
        return None
    return round(float(roc_auc_score(yv, sv)), 4)


def _top(y: pd.Series, s: pd.Series, q: float = 0.9) -> Dict[str, Any]:
    y = pd.to_numeric(y, errors="coerce")
    s = pd.to_numeric(s, errors="coerce")
    mask = y.notna() & s.notna()
    yv, sv = y[mask].astype(int).to_numpy(), s[mask].to_numpy()
    if len(yv) < 50 or len(np.unique(yv)) < 2:
        return {"base": None, "top_precision": None, "top_lift": None}
    base = float(yv.mean())
    thr = float(np.quantile(sv, q))
    top = sv >= thr
    prec = float(yv[top].mean()) if top.any() else None
    return {"base": round(base, 4),
            "top_precision": None if prec is None else round(prec, 4),
            "top_lift": (None if prec is None or base <= 0
                         else round(prec / base, 2))}


def _layers(y: pd.Series, s: pd.Series) -> Dict[str, Any]:
    mask = y.notna() & s.notna()
    yv = y[mask].astype(int)
    sv = s[mask]
    try:
        bins = pd.qcut(sv.rank(method="first"), 5, labels=False,
                       duplicates="drop")
    except ValueError:
        return {"rates": [], "monotonic": None}
    rates = yv.groupby(bins).mean().tolist()
    return {"rates": [round(float(v), 4) for v in rates],
            "monotonic": all(rates[i] <= rates[i + 1]
                             for i in range(len(rates) - 1))}


def _monthly_top(df: pd.DataFrame, score: str, q: float = 0.9) -> Dict[str, Any]:
    part = df.dropna(subset=["label", score]).copy()
    if part.empty:
        return {}
    thr = float(part[score].quantile(q))
    top = part[part[score] >= thr].copy()
    top["ym"] = top["trade_date"].str[:7]
    grp = top.groupby("ym")["label"].agg(["mean", "size"])
    grp = grp[grp["size"] >= 5]
    if grp.empty:
        return {}
    return {"months": int(len(grp)),
            "min": round(float(grp["mean"].min()), 4),
            "median": round(float(grp["mean"].median()), 4),
            "max": round(float(grp["mean"].max()), 4)}


def _register(version: str, metrics: Dict[str, Any], path: Path,
              train: pd.DataFrame, status: str = "shadow") -> None:
    conn = get_connection()
    try:
        with conn.cursor() as cur:
            cur.execute("""
                INSERT INTO rotation_model_registry
                (model_version, model_type, label_version, feature_version,
                 horizon, train_start, train_end, metrics, artifact_path, status)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s::jsonb, %s, %s)
                ON CONFLICT (model_version) DO UPDATE SET
                    metrics=EXCLUDED.metrics, artifact_path=EXCLUDED.artifact_path,
                    train_end=EXCLUDED.train_end, status=EXCLUDED.status
            """, (version, MODEL_TYPE, LABEL_VERSION, FEATURE_VERSION,
                  HORIZON, str(train["trade_date"].min()),
                  str(train["trade_date"].max()), Json(metrics),
                  str(path), status))
        conn.commit()
    finally:
        conn.close()


def train(version: str = MODEL_VERSION, start: str = TRAIN_START,
          end: str = END, status: str = "shadow") -> Dict[str, Any]:
    data = build_dataset(start, end)
    if data.empty:
        return {"ok": False, "message": "Q5c 数据集为空"}
    dates = sorted(data["trade_date"].unique())
    train_cut = max(d for d in dates if d <= TRAIN_END)
    cut_i = dates.index(train_cut)
    purge_cut = dates[max(0, cut_i - PURGE)]
    train_df = data[data["trade_date"] <= purge_cut].copy()
    test = data[data["trade_date"] > train_cut].copy()
    if train_df.empty or test.empty:
        return {"ok": False, "message": "训练/留出切分为空"}

    feats = _add_onehot(train_df)
    _add_onehot(test)
    bundle = _fit(train_df, feats)
    p = _predict(bundle, test, feats)
    test["p"] = p
    holdout = {
        "rows": int(len(test)),
        "auc": _auc(test["label"], test["p"]),
        **_top(test["label"], test["p"]),
        "layers": _layers(test["label"], test["p"]),
        "monthly_top": _monthly_top(test, "p"),
    }
    gate = {
        "auc_ge_0_70": (holdout["auc"] or 0) >= 0.70,
        "lift_ge_2_5": (holdout["top_lift"] or 0) >= 2.5,
        "monotonic": bool(holdout["layers"].get("monotonic")),
        "monthly_min_ge_half_top": bool(
            holdout["monthly_top"] and holdout["top_precision"]
            and holdout["monthly_top"]["min"] >= 0.5 * holdout["top_precision"]),
    }
    passed = all(gate.values())

    MODEL_ROOT.mkdir(parents=True, exist_ok=True)
    path = MODEL_ROOT / f"{version}.joblib"
    joblib.dump({"bundle": bundle, "features": feats,
                 "kind": bundle["kind"], "horizon": HORIZON,
                 "feature_version": FEATURE_VERSION,
                 "label_version": LABEL_VERSION}, path)
    metrics = {
        "split": {"train_start": str(train_df["trade_date"].min()),
                  "train_end": purge_cut,
                  "holdout_start": str(test["trade_date"].min()),
                  "holdout_end": str(test["trade_date"].max()),
                  "train_rows": int(len(train_df)),
                  "test_rows": int(len(test)), "purge_days": PURGE},
        "features": feats,
        "holdout": holdout,
        "gate": passed,
        "gate_checks": gate,
        "conclusion": ("通过, shadow 运行" if passed else "未通过, 仅保存候选"),
    }
    _register(version, metrics, path, train_df, status=status)
    return {"ok": True, "model_version": version, "artifact": str(path),
            "metrics": metrics, "passed": passed}


def _selected_model(model_version: Optional[str] = None) -> Optional[Dict[str, Any]]:
    if model_version:
        rows = execute_query(
            "SELECT model_version, status, artifact_path FROM rotation_model_registry "
            "WHERE model_version = %s", (model_version,))
        return rows[0] if rows else None
    # 11 档与六档是两个不同模型, 不能靠 created_at 谁新选中谁。
    tag_sql = ("AND model_version LIKE 'q5c_hmm11%%'" if is_hmm()
               else "AND model_version NOT LIKE 'q5c_hmm11%%'")
    rows = execute_query(
        f"""
        SELECT model_version, status, artifact_path
        FROM rotation_model_registry
        WHERE model_type = %s AND status IN ('shadow', 'active')
          {tag_sql}
        ORDER BY (status = 'active') DESC, created_at DESC
        LIMIT 1
        """, (MODEL_TYPE,))
    return rows[0] if rows else None


def _build_day(trade_date: str) -> pd.DataFrame:
    panel = _load_panel(trade_date, trade_date)
    if panel.empty:
        return panel
    rows = execute_query(
        """
        SELECT entity_code AS concept_code, value_text AS tier
        FROM rotation_signal_daily
        WHERE trade_date = %s AND signal_key = 'q5b_rule_day_strength'
          AND status <> 'unavailable'
        """, (trade_date,))
    tier = pd.DataFrame.from_records(rows)
    if tier.empty:
        return pd.DataFrame()
    tier["concept_code"] = tier["concept_code"].astype(str)
    df = panel.merge(tier, on="concept_code", how="left")
    df = df.dropna(subset=["tier"]).reset_index(drop=True)
    # 拉一小段历史, 让 lhb_n_lag1 能取到上一可用交易日
    start = (_date.fromisoformat(trade_date[:10])
             - timedelta(days=10)).isoformat()
    micro = _load_micro(start, trade_date)
    micro = micro[micro["trade_date"] == trade_date].drop(columns=["trade_date"])
    df = df.merge(micro, on="concept_code", how="left")
    if is_hmm():
        # 与 build_dataset 同源: 位置特征必须一起算, 否则模型会报"缺少特征"
        from .state_model import (DERIVED_FEATURES, HMM_POS_FEATURES,
                                  _derived_features, _load_hmm_inputs)
        pos = _load_hmm_inputs(start, trade_date)
        pos = pos[pos["trade_date"] == trade_date].drop(columns=["trade_date"])
        df = df.merge(pos, on="concept_code", how="left")
        df = pd.concat([df, _derived_features(df)], axis=1)
        for c in (*HMM_POS_FEATURES, *DERIVED_FEATURES):
            if c not in df.columns:
                df[c] = np.nan
    return df


def predict_day(trade_date: str,
                model_version: Optional[str] = None) -> Dict[str, Any]:
    row = _selected_model(model_version)
    if not row:
        return {"ok": False, "message": "无可用 Q5c 模型"}
    version = str(row["model_version"])
    path = Path(str(row.get("artifact_path") or ""))
    if not path.exists():
        return {"ok": False, "message": f"模型文件不存在: {path}"}
    bundle_pack = joblib.load(path)
    feats: List[str] = bundle_pack["features"]
    bundle = bundle_pack["bundle"]
    df = _build_day(trade_date)
    if df.empty:
        return {"ok": False, "message": "预测日无档位或状态数据"}
    _add_onehot(df)
    p = _predict(bundle, df, feats)
    df["score"] = p
    df["rank_pct"] = df["score"].rank(pct=True)
    df["tier_q5b"] = df["tier"]
    df["tier"] = np.where(df["rank_pct"] >= 0.9, "high",
                          np.where(df["rank_pct"] >= 0.7, "mid", "low"))
    values = [(
        trade_date, str(r.concept_code), SIGNAL_TYPE, version,
        round(float(r.score), 6), round(float(r.rank_pct), 6), r.tier,
        Json({"stage": r.stage, "tier_q5b": r.tier_q5b}),
    ) for r in df.itertuples()]
    conn = get_connection()
    try:
        with conn.cursor() as cur:
            execute_values(cur, """
                INSERT INTO rotation_ml_signal_daily
                (trade_date, entity_key, signal_type, model_version,
                 score, rank_pct, tier, features)
                VALUES %s
                ON CONFLICT (trade_date, entity_key, signal_type, model_version)
                DO UPDATE SET score=EXCLUDED.score, rank_pct=EXCLUDED.rank_pct,
                              tier=EXCLUDED.tier, features=EXCLUDED.features
            """, values, page_size=500,
                template="(%s, %s, %s, %s, %s, %s, %s, %s::jsonb)")
        conn.commit()
    finally:
        conn.close()
    return {"ok": True, "trade_date": trade_date, "model_version": version,
            "status": row.get("status"), "rows": len(values),
            "mean_p": round(float(np.mean(p)), 4),
            "top": [
                {"concept_code": str(r.concept_code), "score": round(float(r.score), 4),
                 "tier": r.tier_q5b}
                for r in df.sort_values("score", ascending=False).head(10).itertuples()
            ]}


def predict_range(start: str, end: str,
                  model_version: Optional[str] = None) -> Dict[str, Any]:
    rows = execute_query(
        f"""
        SELECT DISTINCT trade_date::text AS d
        FROM trade_rotation_state_stage_v2
        WHERE state_version = '{STATE_VERSION}' AND entity_type = 'concept'
          AND trade_date BETWEEN %s AND %s ORDER BY d
        """, (start, end))
    dates = [str(r["d"])[:10] for r in rows]
    total = 0
    days = 0
    skipped: List[Dict[str, str]] = []
    for d in dates:
        res = predict_day(d, model_version)
        if res.get("ok"):
            total += int(res.get("rows") or 0)
            days += 1
        else:
            skipped.append({"date": d, "message": str(res.get("message"))})
    return {"ok": bool(days), "days": days, "rows": total,
            "start": dates[0] if dates else None,
            "end": dates[-1] if dates else None, "skipped": skipped[:5]}


# 两种口径训练出的是两个不同模型(Q2 分布上的投影不同、特征也不同), 值不可互换,
# 所以 11 档单独占一个 key; 这与 Q3b/Q4b 共用一个 key 的处理不同。
PRIMARY_SIGNAL = "q5c_hmm_ml_burst_3d" if is_hmm() else "q5c_ml_burst_3d"


def _shadow_rows(trade_date: str, version: str) -> List[Dict[str, Any]]:
    return execute_query(
        """
        SELECT entity_key AS concept_code, score, rank_pct, tier, features
        FROM rotation_ml_signal_daily
        WHERE trade_date = %s AND signal_type = %s AND model_version = %s
        ORDER BY entity_key
        """, (trade_date, SIGNAL_TYPE, version))


def _mark_unavailable(trade_date: str) -> None:
    conn = get_connection()
    try:
        with conn.cursor() as cur:
            cur.execute(
                "DELETE FROM rotation_signal_daily WHERE trade_date = %s "
                "AND signal_key = %s", (trade_date, PRIMARY_SIGNAL))
            cur.execute(
                """
                UPDATE rotation_state_card_daily
                SET p_burst_3d = NULL, burst_3d_status = 'unavailable'
                WHERE trade_date = %s
                """, (trade_date,))
            cur.execute(
                """
                UPDATE rotation_state_card_daily
                SET summary_text = regexp_replace(
                    summary_text, '3日爆发(-|[0-9]+%%)', '3日爆发-')
                WHERE trade_date = %s
                """, (trade_date,))
        conn.commit()
    finally:
        conn.close()


def _write_primary(trade_date: str, version: str) -> Dict[str, Any]:
    rows = _shadow_rows(trade_date, version)
    if not rows:
        _mark_unavailable(trade_date)
        return {"ok": False, "trade_date": trade_date,
                "message": "当日无 ML 影子预测, 主口径标 unavailable"}
    values = []
    for r in rows:
        score = r.get("score")
        values.append((
            trade_date, "concept", str(r["concept_code"]), PRIMARY_SIGNAL,
            None if score is None else round(float(score), 6),
            r.get("tier"), "experimental", trade_date,
            Json({"model_version": version,
                  "rank_pct": (None if r.get("rank_pct") is None
                               else round(float(r["rank_pct"]), 6)),
                  "source": "rotation_ml_signal_daily",
                  "features": r.get("features")}),
        ))
    conn = get_connection()
    try:
        with conn.cursor() as cur:
            cur.execute(
                "DELETE FROM rotation_signal_daily WHERE trade_date = %s "
                "AND signal_key = %s", (trade_date, PRIMARY_SIGNAL))
            execute_values(cur, """
                INSERT INTO rotation_signal_daily
                (trade_date, entity_type, entity_code, signal_key, value,
                 value_text, status, as_of, evidence)
                VALUES %s
            """, values, page_size=1000)
            cur.execute(
                """
                UPDATE rotation_state_card_daily c
                SET p_burst_3d = s.value, burst_3d_status = 'experimental'
                FROM rotation_signal_daily s
                WHERE c.trade_date = %s AND s.trade_date = c.trade_date
                  AND s.entity_type = 'concept'
                  AND s.entity_code = c.concept_code
                  AND s.signal_key = %s
                """, (trade_date, PRIMARY_SIGNAL))
            cur.execute(
                """
                UPDATE rotation_state_card_daily
                SET p_burst_3d = NULL, burst_3d_status = 'unavailable'
                WHERE trade_date = %s AND concept_code NOT IN (
                    SELECT entity_code FROM rotation_signal_daily
                    WHERE trade_date = %s AND signal_key = %s)
                """, (trade_date, trade_date, PRIMARY_SIGNAL))
            cur.execute(
                """
                UPDATE rotation_state_card_daily
                SET summary_text = regexp_replace(
                    summary_text, '3日爆发(-|[0-9]+%%)',
                    '3日爆发' || round((p_burst_3d * 100)::numeric, 0)::text || '%%')
                WHERE trade_date = %s AND p_burst_3d IS NOT NULL
                """, (trade_date,))
            cur.execute(
                """
                UPDATE rotation_state_card_daily
                SET summary_text = regexp_replace(
                    summary_text, '3日爆发(-|[0-9]+%%)', '3日爆发-')
                WHERE trade_date = %s AND p_burst_3d IS NULL
                """, (trade_date,))
        conn.commit()
    finally:
        conn.close()
    return {"ok": True, "trade_date": trade_date, "model_version": version,
            "rows": len(values)}


def sync_primary(trade_date: str, model_version: Optional[str] = None,
                 refresh: bool = False) -> Dict[str, Any]:
    """把当日 ML 影子预测提升为主口径, 同步长表与状态卡 p_burst_3d."""
    row = _selected_model(model_version)
    if not row:
        return {"ok": False, "message": "无可用 Q5c 模型"}
    version = str(row["model_version"])
    if refresh or not _shadow_rows(trade_date, version):
        res = predict_day(trade_date, version)
        if not res.get("ok") and not _shadow_rows(trade_date, version):
            _mark_unavailable(trade_date)
            return {"ok": False, "trade_date": trade_date,
                    "message": str(res.get("message"))}
    return _write_primary(trade_date, version)


def sync_range(start: str, end: str,
               model_version: Optional[str] = None) -> Dict[str, Any]:
    """回填区间主口径; 只同步已有影子预测的日期, 不改更早的历史."""
    row = _selected_model(model_version)
    if not row:
        return {"ok": False, "message": "无可用 Q5c 模型"}
    version = str(row["model_version"])
    dates = [str(r["trade_date"])[:10] for r in execute_query(
        f"""
        SELECT DISTINCT trade_date FROM trade_rotation_state_stage_v2
        WHERE state_version = '{STATE_VERSION}' AND entity_type = 'concept'
          AND trade_date BETWEEN %s AND %s ORDER BY trade_date
        """, (start, end))]
    days = 0
    rows = 0
    skipped: List[Dict[str, str]] = []
    for d in dates:
        res = sync_primary(d, version)
        if res.get("ok"):
            days += 1
            rows += int(res.get("rows") or 0)
        else:
            skipped.append({"date": d, "message": str(res.get("message"))})
    return {"ok": bool(days), "model_version": version, "days": days,
            "rows": rows, "start": dates[0] if dates else None,
            "end": dates[-1] if dates else None, "skipped": skipped[:5]}


def save_report(payload: Dict[str, Any],
                path: Optional[str] = None) -> str:
    target = Path(path) if path else (
        Path(__file__).resolve().parent.parent.parent
        / "data" / "q5c_model_shadow.json")
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(json.dumps(payload, ensure_ascii=False, indent=2,
                                 default=str), encoding="utf-8")
    return str(target)
