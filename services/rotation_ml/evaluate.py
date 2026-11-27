# -*- coding: utf-8 -*-
"""R4.5 ML 信号到期评估.

标签到期后按日汇总 start 信号的 AUC / PR-AUC / Brier / 校准误差,
写 rotation_model_eval_daily, 供重训决策与前端 ML 卡片展示。
"""
from __future__ import annotations

from typing import Any, Dict, Optional

import pandas as pd

from services.rotation.rotation_core import execute_query, get_connection
from psycopg2.extras import Json

from services.rotation_eval.ebb_pipeline import _calibration_error, _metrics

from .labeling import HORIZON, LABEL_TYPE, LABEL_VERSION

SIGNAL_TYPE = "start"


def evaluate(model_version: str, eval_date: Optional[str] = None,
             label_version: Optional[str] = None) -> Dict[str, Any]:
    if label_version is None:
        reg = execute_query(
            "SELECT label_version FROM rotation_model_registry WHERE model_version=%s",
            (model_version,))
        label_version = str(reg[0]["label_version"]) if reg else LABEL_VERSION

    rows = execute_query("""
        SELECT s.trade_date, s.entity_key AS concept_code, s.score, l.is_positive
        FROM rotation_ml_signal_daily s
        JOIN rotation_outcome_label l
          ON l.trade_date = s.trade_date AND l.concept_code = s.entity_key
         AND l.label_version = %s AND l.label_type = %s AND l.horizon = %s
        WHERE s.model_version = %s AND s.signal_type = %s
    """, (label_version, LABEL_TYPE, HORIZON, model_version, SIGNAL_TYPE))
    df = pd.DataFrame.from_records(rows)
    if df.empty:
        return {"ok": False, "message": "可评估样本为空"}
    df["trade_date"] = df["trade_date"].astype(str).str[:10]
    df["y"] = df["is_positive"].astype(int)
    p = pd.to_numeric(df["score"], errors="coerce").fillna(0).to_numpy()
    m = _metrics(df["y"].to_numpy(), p)
    m["cal_error"] = round(_calibration_error(df, p), 4)
    m["signal_type"] = SIGNAL_TYPE

    eval_d = eval_date or str(df["trade_date"].max())[:10]
    conn = get_connection()
    try:
        with conn.cursor() as cur:
            cur.execute("""
                INSERT INTO rotation_model_eval_daily
                (eval_date, model_version, horizon, metrics)
                VALUES (%s, %s, %s, %s::jsonb)
                ON CONFLICT (eval_date, model_version, horizon)
                DO UPDATE SET metrics=EXCLUDED.metrics
            """, (eval_d, model_version, HORIZON, Json(m)))
        conn.commit()
    finally:
        conn.close()
    return {"ok": True, "eval_date": eval_d, "model_version": model_version,
            "metrics": m}
