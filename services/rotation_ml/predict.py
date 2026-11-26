# -*- coding: utf-8 -*-
"""R4.5 每日启动信号预测.

读取候选/激活模型, 对当日概念输出 start 概率、横截面分位与分档,
写入 rotation_ml_signal_daily。默认 shadow: 只写库与展示, 不进排序。
"""
from __future__ import annotations

from pathlib import Path
from typing import Any, Dict, List, Optional

import joblib
import numpy as np
import pandas as pd
from psycopg2.extras import Json, execute_values

from services.rotation.rotation_core import execute_query, get_connection
from services.rotation.table_router import rotation_v3_mode, state_table
from services.rotation_state.versions import is_hmm

from .calibration import anchor_probabilities, base_rate_from_db
from .features import load_features
from .labeling import LABEL_VERSION
from .train import MODEL_ROOT

SIGNAL_TYPE = "start"
T1_RANK = 0.90
T2_RANK = 0.70


def ensure_signal_table() -> None:
    sql = (Path(__file__).resolve().parent.parent.parent
           / "scripts" / "sql" / "rotation_ml_signal_schema.sql").read_text(encoding="utf-8")
    conn = get_connection()
    try:
        with conn.cursor() as cur:
            cur.execute(sql)
        conn.commit()
    finally:
        conn.close()


def _selected_model(model_version: Optional[str] = None) -> Optional[Dict[str, Any]]:
    """指定版本优先; 否则优先 active, 没有 active 时用最新 candidate."""
    if model_version:
        rows = execute_query(
            "SELECT model_version, status, artifact_path, metrics "
            "FROM rotation_model_registry WHERE model_version=%s", (model_version,))
        return rows[0] if rows else None
    mode = "v3" if rotation_v3_mode() else "prod"
    # 11 档模型(hmm11_*)与六档模型(state_v2_*/state_b1_*)不能互相选中:
    # 它们用不同的标签口径训练, 混用会让概率直接错位。
    tag_sql = ("AND model_version LIKE 'hmm11%%'" if is_hmm()
               else "AND model_version NOT LIKE 'hmm11%%'")
    rows = execute_query(
        f"""
        SELECT model_version, status, artifact_path, metrics
        FROM rotation_model_registry
        WHERE model_type LIKE %s
          AND COALESCE(metrics->>'data_mode', 'prod') = %s
          {tag_sql}
        ORDER BY (status = 'active') DESC,
                 COALESCE((metrics->>'gate')::boolean, false) DESC,
                 created_at DESC
        LIMIT 1
        """, ("%_start", mode))
    return rows[0] if rows else None


def _tier(p: float) -> str:
    if p >= T1_RANK:
        return "T1"
    if p >= T2_RANK:
        return "T2"
    return "T3"


def predict(trade_date: Optional[str] = None,
            model_version: Optional[str] = None) -> Dict[str, Any]:
    row = _selected_model(model_version)
    if not row:
        return {"ok": False, "message": "无可用启动模型, 请先训练"}
    version = str(row["model_version"])
    path = Path(str(row.get("artifact_path") or ""))
    if not path.exists():
        return {"ok": False, "message": f"模型文件不存在: {path}"}

    d = trade_date
    if d is None:
        rows = execute_query(f"SELECT MAX(trade_date) AS d FROM {state_table()}")
        d = str(rows[0]["d"])[:10] if rows and rows[0]["d"] else None
    if not d:
        return {"ok": False, "message": "无状态数据"}

    bundle = joblib.load(path)
    feats: List[str] = bundle["features"]
    feats_df = load_features(d, d)
    if feats_df.empty:
        return {"ok": False, "message": "预测日特征为空"}
    feats_df = feats_df[feats_df["trade_date"] == d].copy()
    if feats_df.empty:
        return {"ok": False, "message": "预测日无概念特征"}

    x = feats_df[feats].fillna(bundle["bundle"]["median"])
    if bundle["bundle"]["kind"] == "logit":
        x = bundle["bundle"]["scaler"].transform(x)
    p_raw = bundle["bundle"]["model"].predict_proba(x)[:, 1]
    # 概率水平锚定到近期已成熟标签日的基准率; 名次沿用原始概率, 不用 isotonic
    # (分段常数映射会制造并列值, 抹平横截面名次)
    base_rate = base_rate_from_db(
        label_version=bundle.get("label_version") or LABEL_VERSION, asof=d)
    p = anchor_probabilities(feats_df, p_raw, base_rate)
    feats_df["score"] = p
    feats_df["rank_pct"] = feats_df["score"].rank(pct=True)
    feats_df["tier"] = feats_df["rank_pct"].apply(_tier)

    ensure_signal_table()
    values = [(
        d, str(r.concept_code), SIGNAL_TYPE, version,
        round(float(r.score), 6), round(float(r.rank_pct), 6), r.tier,
        Json({f: (None if pd.isna(getattr(r, f)) else float(getattr(r, f)))
              for f in feats}),
    ) for r in feats_df.itertuples()]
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
    return {"ok": True, "trade_date": d, "model_version": version,
            "status": row.get("status"), "rows": len(values),
            "mean_p": round(float(np.mean(p)), 4),
            "mean_raw": round(float(np.mean(p_raw)), 4),
            "anchor_base_rate": None if base_rate is None else round(base_rate, 4),
            "signals": [
                {"concept_code": str(r.concept_code),
                 "concept_name": str(getattr(r, "entity_name", "")),
                 "score": round(float(r.score), 4),
                 "rank_pct": round(float(r.rank_pct), 4),
                 "tier": r.tier}
                for r in feats_df.sort_values("score", ascending=False).itertuples()
            ]}
