# -*- coding: utf-8 -*-
"""Q5b 爆发质量: 只对 burst 行附带的结构质量分 (影子).

三个条件各计 1 分:
- 首封时间 <= 10:00
- 龙虎榜上榜成员数 >= 5
- 两融净买为正

分数 = 质量分 / 3; 标签: 0-1 弱, 2 中, 3 强。
不改 Q5b 档位, 只写 q5b_burst_quality 影子信号。
"""
from __future__ import annotations

import sys
from pathlib import Path
from typing import Any, Dict, List

import pandas as pd
from psycopg2.extras import Json, execute_values

ROOT = Path(__file__).resolve().parent.parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from services.rotation.rotation_core import execute_query, get_connection  # noqa: E402

SIGNAL_KEY = "q5b_burst_quality"
FIRST_SEAL_CUTOFF = 600.0
LHB_MIN = 5
MARGIN_MIN = 0.0
FEATURES = ("first_seal_min", "lhb_n", "margin_net_ratio")
LABELS = {0: "弱", 1: "弱", 2: "中", 3: "强"}
_REGISTRY_READY = False


def _load(start: str, end: str) -> pd.DataFrame:
    burst = pd.DataFrame.from_records(execute_query(
        """
        SELECT trade_date::text AS trade_date, entity_code AS concept_code
        FROM rotation_signal_daily
        WHERE signal_key = 'q5b_rule_day_strength' AND value_text = 'burst'
          AND status <> 'unavailable' AND trade_date BETWEEN %s AND %s
        """, (start, end)))
    if burst.empty:
        return burst
    burst["trade_date"] = burst["trade_date"].astype(str).str[:10]
    burst["concept_code"] = burst["concept_code"].astype(str)
    feats = pd.DataFrame.from_records(execute_query(
        """
        SELECT trade_date::text AS trade_date, concept_code, feature_key, value
        FROM rotation_feature_micro_daily
        WHERE trade_date BETWEEN %s AND %s
          AND feature_key IN ('first_seal_min', 'lhb_n', 'margin_net_ratio')
        """, (start, end)))
    if feats.empty:
        return pd.DataFrame()
    feats["trade_date"] = feats["trade_date"].astype(str).str[:10]
    feats["concept_code"] = feats["concept_code"].astype(str)
    feats["value"] = pd.to_numeric(feats["value"], errors="coerce")
    wide = feats.pivot_table(index=["trade_date", "concept_code"],
                             columns="feature_key", values="value").reset_index()
    return burst.merge(wide, on=["trade_date", "concept_code"], how="left")


def compute(start: str, end: str) -> pd.DataFrame:
    df = _load(start, end)
    if df.empty:
        return df
    # 某日可能整体缺少某个特征列 (例如两融未发布); 补空列后再判条件,
    # 避免 KeyError 把整天质量直接打断。
    for c in FEATURES:
        if c not in df.columns:
            df[c] = float("nan")
    seal_ok = df["first_seal_min"].le(FIRST_SEAL_CUTOFF).fillna(False)
    lhb_ok = df["lhb_n"].ge(LHB_MIN).fillna(False)
    margin_ok = df["margin_net_ratio"].gt(MARGIN_MIN).fillna(False)
    df["quality"] = (seal_ok.astype(int) + lhb_ok.astype(int)
                     + margin_ok.astype(int))
    df["value"] = (df["quality"] / 3.0).round(4)
    df["value_text"] = df["quality"].map(LABELS)
    return df


def save(df: pd.DataFrame, start: str, end: str) -> int:
    if df.empty:
        return 0
    values: List[tuple] = []
    for r in df.itertuples():
        evidence = {
            "role": "佐证: burst 结构质量",
            "quality": int(r.quality),
            "first_seal_min": None if pd.isna(r.first_seal_min) else float(r.first_seal_min),
            "lhb_n": None if pd.isna(r.lhb_n) else float(r.lhb_n),
            "margin_net_ratio": (None if pd.isna(r.margin_net_ratio)
                                 else float(r.margin_net_ratio)),
            "rules": {"first_seal_min_le": FIRST_SEAL_CUTOFF,
                      "lhb_n_ge": LHB_MIN,
                      "margin_net_ratio_gt": MARGIN_MIN},
        }
        values.append((str(r.trade_date)[:10], str(r.concept_code),
                       float(r.value), str(r.value_text), Json(evidence)))
    conn = get_connection()
    try:
        with conn.cursor() as cur:
            cur.execute(
                """
                DELETE FROM rotation_signal_daily
                WHERE signal_key = %s AND trade_date BETWEEN %s AND %s
                """, (SIGNAL_KEY, start, end))
            execute_values(
                cur,
                """
                INSERT INTO rotation_signal_daily
                    (trade_date, entity_type, entity_code, signal_key, value,
                     value_text, status, as_of, evidence)
                VALUES %s
                ON CONFLICT (trade_date, entity_type, entity_code, signal_key)
                DO UPDATE SET value = EXCLUDED.value,
                    value_text = EXCLUDED.value_text,
                    status = EXCLUDED.status,
                    as_of = EXCLUDED.as_of,
                    evidence = EXCLUDED.evidence
                """,
                [(d, "concept", c, SIGNAL_KEY, v, t, "shadow", d, e)
                 for d, c, v, t, e in values],
                page_size=2000)
        conn.commit()
    finally:
        conn.close()
    return len(values)


def load_map(trade_date: str) -> Dict[str, Dict[str, Any]]:
    """读取某日爆发质量, 返回 {concept_code: {score, label}}."""
    rows = execute_query(
        """
        SELECT entity_code AS concept_code, value, value_text
        FROM rotation_signal_daily
        WHERE signal_key = %s AND trade_date = %s AND status = 'shadow'
        """, (SIGNAL_KEY, trade_date))
    out: Dict[str, Dict[str, Any]] = {}
    for r in rows:
        out[str(r["concept_code"])] = {
            "score": None if r["value"] is None else float(r["value"]),
            "label": r["value_text"],
        }
    return out


def attach(rows: List[Dict[str, Any]], trade_date: str) -> List[Dict[str, Any]]:
    """给 burst 行附加质量字段; 其他档位置空."""
    quality = load_map(trade_date)
    for r in rows:
        code = str(r.get("concept_code") or r.get("entity_key") or "")
        item = quality.get(code) if r.get("day_strength_tier") == "burst" else None
        r["burst_quality"] = item["score"] if item else None
        r["burst_quality_label"] = item["label"] if item else None
    return rows


def build(start: str, end: str) -> Dict[str, Any]:
    _ensure_registry_once()
    burst_rows = execute_query(
        """
        SELECT COUNT(*) AS n FROM rotation_signal_daily
        WHERE signal_key = 'q5b_rule_day_strength' AND value_text = 'burst'
          AND status <> 'unavailable' AND trade_date BETWEEN %s AND %s
        """, (start, end))
    burst_n = int(burst_rows[0]["n"]) if burst_rows else 0
    df = compute(start, end)
    if df.empty:
        if burst_n == 0:
            return {"ok": True, "rows": 0, "message": "区间无 burst 行"}
        return {"ok": False, "rows": 0,
                "message": f"微观特征缺失: burst {burst_n} 行无法计算质量"}
    written = save(df, start, end)
    return {
        "ok": True, "rows": int(len(df)), "written": written,
        "distribution": {str(k): int(v) for k, v in
                         df["value_text"].value_counts().items()},
        "quality": {str(k): int(v) for k, v in
                    df["quality"].value_counts().sort_index().items()},
    }


def build_daily(trade_date: str) -> Dict[str, Any]:
    """日更入口: 只算当日, 依赖状态卡已写入 Q5b 档位与微观特征已构建."""
    return build(trade_date, trade_date)


def _ensure_registry_once() -> None:
    """注册表与表结构只确保一次, 避免日更反复建表."""
    global _REGISTRY_READY
    if _REGISTRY_READY:
        return
    from .signal_registry import ensure_table as ensure_registry_table
    ensure_registry_table()
    ensure_registry()
    _REGISTRY_READY = True


def ensure_registry() -> None:
    sql = """
    INSERT INTO rotation_signal_registry
        (signal_key, question, algorithm, target, horizon, scale, status,
         is_primary, source_table, source_field, source_filter, owner_stage,
         evidence, updated_at, role)
    VALUES
        ('q5b_burst_quality', 'Q5b', 'rule', 'burst_quality', 0, 'score',
         'shadow', false, 'rotation_signal_daily', 'value',
         '{"signal_key": "q5b_burst_quality"}'::jsonb, 'S4',
         '{"role": "佐证: burst 结构质量", "rules": "首封<=10:00, 龙虎榜>=5家, 两融净买>0", "audit": "194 日 5303 个 burst: 质量 弱/中/强 次日概念仍有涨停 76.5%/85.6%/94.3%, 3 日内再爆发 55.3%/69.1%/83.4% (2026-11-16 按 E(t) 结构重算)"}'::jsonb,
         now(), 'corroborate')
    ON CONFLICT (signal_key) DO UPDATE SET
        evidence = EXCLUDED.evidence,
        updated_at = now()
    """
    conn = get_connection()
    try:
        with conn.cursor() as cur:
            cur.execute(sql)
        conn.commit()
    finally:
        conn.close()
