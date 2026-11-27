# -*- coding: utf-8 -*-
"""P4-2 Q8 标签 v2 验收.

检查:
- 标签分布, 不再出现 50% "忽略";
- 每个标签的未来 3 日 burst 率与 3 日超额;
- 事件标签内, Q5b 结构确认 vs 未确认的 burst 差。
"""
from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any, Dict

import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from services.rotation.rotation_core import execute_query  # noqa: E402
from services.rotation_eval.event_eval import _load_close  # noqa: E402

START, END = "2026-01-26", "2026-11-16"
OUT = ROOT / "data" / "p4_q8_v2_eval.json"


def _scores() -> pd.DataFrame:
    rows = execute_query(
        """
        SELECT trade_date::text AS trade_date, concept_code,
               decision_tag, decision_tag_v2, strength_pct, risk_pct,
               opportunity_pct, opportunity_source,
               detail->>'q5b_tier' AS q5b_tier
        FROM rotation_score_daily
        WHERE trade_date BETWEEN %s AND %s
        """, (START, END))
    df = pd.DataFrame.from_records(rows)
    if df.empty:
        return df
    df["trade_date"] = df["trade_date"].astype(str).str[:10]
    df["concept_code"] = df["concept_code"].astype(str)
    return df


def _burst3() -> pd.DataFrame:
    rows = execute_query(
        """
        SELECT trade_date::text AS trade_date, entity_code AS concept_code,
               value_text
        FROM rotation_signal_daily
        WHERE signal_key = 'q5b_rule_day_strength'
          AND trade_date BETWEEN %s AND %s AND status <> 'unavailable'
        """, (START, END))
    df = pd.DataFrame.from_records(rows)
    if df.empty:
        return df
    df["trade_date"] = df["trade_date"].astype(str).str[:10]
    df["concept_code"] = df["concept_code"].astype(str)
    df["is_burst"] = (df["value_text"] == "burst").astype(int)
    df = df.sort_values(["concept_code", "trade_date"]).reset_index(drop=True)
    g = df.groupby("concept_code", sort=False)["is_burst"]
    flags = pd.DataFrame({"trade_date": df["trade_date"],
                          "concept_code": df["concept_code"],
                          "is_burst": df["is_burst"]})
    hit = None
    for h in (1, 2, 3):
        cur = g.shift(-h).fillna(0).astype(int)
        hit = cur if hit is None else (hit | cur)
    flags["burst3"] = hit.fillna(0).astype(int)
    flags = flags[flags["is_burst"] == 0]
    return flags[["trade_date", "concept_code", "burst3"]]


def _fwd3() -> pd.DataFrame:
    close = _load_close(START, END)
    ret = close.shift(-3) / close - 1.0
    excess = ret.sub(ret.mean(axis=1), axis=0)
    flat = excess.stack().rename("excess3").reset_index()
    flat.columns = ["trade_date", "concept_code", "excess3"]
    flat["trade_date"] = flat["trade_date"].astype(str).str[:10]
    flat["concept_code"] = flat["concept_code"].astype(str)
    return flat.dropna(subset=["excess3"])


def main() -> None:
    df = _scores()
    if df.empty:
        raise SystemExit("三轴表为空")
    df = df.merge(_burst3(), on=["trade_date", "concept_code"], how="left")
    df = df.merge(_fwd3(), on=["trade_date", "concept_code"], how="left")
    df["confirmed"] = df["q5b_tier"].isin(["burst", "rising"])
    df["event"] = df["opportunity_source"].isin(["E1", "T1T2"])

    dist = (df["decision_tag_v2"].value_counts(normalize=True)
            .round(4).to_dict())
    tags: Dict[str, Any] = {}
    for tag, g in df.groupby("decision_tag_v2"):
        tags[tag] = {
            "rows": int(len(g)),
            "share": round(float(len(g) / len(df)), 4),
            "burst3": round(float(g["burst3"].mean()), 4)
            if g["burst3"].notna().any() else None,
            "fwd3_mean": round(float(g["excess3"].mean()), 4)
            if g["excess3"].notna().any() else None,
            "fwd3_win": round(float((g["excess3"] > 0).mean()), 4)
            if g["excess3"].notna().any() else None,
        }
    ev = df[df["event"]]
    structure = {
        "confirmed_rows": int(len(ev[ev["confirmed"]])),
        "unconfirmed_rows": int(len(ev[~ev["confirmed"]])),
        "confirmed_burst3": round(float(ev[ev["confirmed"]]["burst3"].mean()), 4)
        if ev["confirmed"].any() else None,
        "unconfirmed_burst3": round(float(ev[~ev["confirmed"]]["burst3"].mean()), 4)
        if (~ev["confirmed"]).any() else None,
    }
    if structure["confirmed_burst3"] is not None and structure["unconfirmed_burst3"] is not None:
        structure["lift_pp"] = round(
            (structure["confirmed_burst3"] - structure["unconfirmed_burst3"]) * 100, 2)
    ignore_share = float((df["decision_tag_v2"] == "忽略").mean())
    checks = {
        "ignore_share_lt_0_5": ignore_share < 0.5,
        "confirmed_lift_ge_5pp": (structure.get("lift_pp") or 0) >= 5.0,
        "labels_not_empty": len(tags) >= 5,
    }
    payload = {
        "ok": True, "experiment": "P4-2 Q8 标签 v2",
        "rows": int(len(df)),
        "distribution": dist,
        "tags": tags,
        "event_structure": structure,
        "ignore_share": round(ignore_share, 4),
        "gate": {"passed": all(checks.values()), "checks": checks},
        "conclusion": ("通过, Q8 页面可切 v2" if all(checks.values())
                       else "未通过, Q8 保留 v1"),
    }
    OUT.parent.mkdir(parents=True, exist_ok=True)
    OUT.write_text(json.dumps(payload, ensure_ascii=False, indent=2,
                              default=str), encoding="utf-8")
    print(json.dumps(payload, ensure_ascii=False, indent=2, default=str))


if __name__ == "__main__":
    main()
