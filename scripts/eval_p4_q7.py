# -*- coding: utf-8 -*-
"""P4-1 Q7 机会窗口 v2 验收.

对比:
- v1: q7_event_opportunity (原 10 日携带);
- v2: q7_event_opportunity_v2 (3 日窗口 + 衰减 + 质量)。
标签: 未来 3 日超额收益 > 0; 结构确认用未来 3 日 burst。
验收: v2 AUC >=0.60; 顶部 20% >=2x 基准; 月度最低 >=0.5x 顶部;
      结构确认组相对未确认组的 3 日 burst 提升 >=5pp。

产物: data/p4_q7_v2_eval.json
"""
from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any, Dict, Optional

import numpy as np
import pandas as pd
from sklearn.metrics import roc_auc_score

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from services.rotation.rotation_core import execute_query  # noqa: E402
from services.rotation_eval.event_eval import _load_close  # noqa: E402

START, END = "2026-01-26", "2026-11-16"
OUT = ROOT / "data" / "p4_q7_v2_eval.json"


def _signal(key: str) -> pd.DataFrame:
    rows = execute_query(
        """
        SELECT trade_date::text AS trade_date, entity_code AS concept_code,
               value, evidence
        FROM rotation_signal_daily
        WHERE signal_key = %s AND trade_date BETWEEN %s AND %s
        """, (key, START, END))
    df = pd.DataFrame.from_records(rows)
    if df.empty:
        return df
    df["trade_date"] = df["trade_date"].astype(str).str[:10]
    df["concept_code"] = df["concept_code"].astype(str)
    df["value"] = pd.to_numeric(df["value"], errors="coerce")
    return df


def _fwd3() -> pd.DataFrame:
    close = _load_close(START, END)
    ret = close.shift(-3) / close - 1.0
    excess = ret.sub(ret.mean(axis=1), axis=0)
    flat = excess.stack().rename("excess3").reset_index()
    flat.columns = ["trade_date", "concept_code", "excess3"]
    flat["trade_date"] = flat["trade_date"].astype(str).str[:10]
    flat["concept_code"] = flat["concept_code"].astype(str)
    flat = flat.dropna(subset=["excess3"])
    flat["label"] = (flat["excess3"] > 0).astype(int)
    return flat[["trade_date", "concept_code", "label"]]


def _burst_label() -> pd.DataFrame:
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


def _auc(y, s) -> Optional[float]:
    y = pd.to_numeric(y, errors="coerce")
    s = pd.to_numeric(s, errors="coerce")
    m = y.notna() & s.notna()
    if y[m].nunique() < 2:
        return None
    return round(float(roc_auc_score(y[m].astype(int), s[m])), 4)


def _top(y, s, q=0.8) -> Dict[str, Any]:
    y = pd.to_numeric(y, errors="coerce")
    s = pd.to_numeric(s, errors="coerce")
    m = y.notna() & s.notna()
    yv, sv = y[m].astype(int).to_numpy(), s[m].to_numpy()
    base = float(yv.mean())
    thr = float(np.quantile(sv, q))
    top = sv >= thr
    prec = float(yv[top].mean())
    return {"base": round(base, 4), "top_precision": round(prec, 4),
            "top_lift": round(prec / base, 2) if base else None}


def _monthly(df: pd.DataFrame, score: str, q=0.8) -> Dict[str, Any]:
    part = df.dropna(subset=["label", score]).copy()
    if part.empty:
        return {}
    thr = float(part[score].quantile(q))
    top = part[part[score] >= thr].copy()
    top["ym"] = top["trade_date"].str[:7]
    grp = top.groupby("ym")["label"].agg(["mean", "size"])
    grp = grp[grp["size"] >= 3]
    if grp.empty:
        return {}
    return {"months": int(len(grp)),
            "min": round(float(grp["mean"].min()), 4),
            "median": round(float(grp["mean"].median()), 4),
            "max": round(float(grp["mean"].max()), 4)}


def main() -> None:
    v2 = _signal("q7_event_opportunity_v2").rename(columns={"value": "v2"})
    v1 = _signal("q7_event_opportunity").rename(columns={"value": "v1"})
    fwd = _fwd3()
    burst = _burst_label()
    df = v2.merge(fwd, on=["trade_date", "concept_code"], how="inner")
    df = df.merge(v1[["trade_date", "concept_code", "v1"]],
                  on=["trade_date", "concept_code"], how="left")
    df = df.merge(burst, on=["trade_date", "concept_code"], how="left")
    df["confirmed"] = df["evidence"].apply(
        lambda e: bool((e or {}).get("confirmed")))
    # burst3 只对"当日未爆发"的行有值; 当前已爆发的行保持 NaN, 不当作 0
    conf = df[df["confirmed"] & df["burst3"].notna()]
    unconf = df[(~df["confirmed"]) & df["burst3"].notna()]

    out = {}
    for name in ("v1", "v2"):
        out[name] = {
            "rows": int(df[name].notna().sum()),
            "auc": _auc(df["label"], df[name]),
            **_top(df["label"], df[name]),
            "monthly": _monthly(df, name),
        }
    conf = df[df["confirmed"] & df["burst3"].notna()]
    unconf = df[(~df["confirmed"]) & df["burst3"].notna()]
    structure = {
        "confirmed_rows": int(len(conf)),
        "unconfirmed_rows": int(len(unconf)),
        "confirmed_burst3": round(float(conf["burst3"].mean()), 4)
        if len(conf) else None,
        "unconfirmed_burst3": round(float(unconf["burst3"].mean()), 4)
        if len(unconf) else None,
    }
    if structure["confirmed_burst3"] is not None and structure["unconfirmed_burst3"] is not None:
        structure["lift_pp"] = round(
            (structure["confirmed_burst3"] - structure["unconfirmed_burst3"]) * 100, 2)

    v2m = out["v2"]
    checks = {
        "auc_ge_0_60": (v2m["auc"] or 0) >= 0.60,
        "top20_ge_2x": (v2m["top_precision"] or 0) >= 2 * (v2m["base"] or 1),
        "monthly_min_ge_half_top": bool(
            v2m["monthly"] and v2m["top_precision"]
            and v2m["monthly"]["min"] >= 0.5 * v2m["top_precision"]),
        "confirmed_lift_ge_5pp": (structure.get("lift_pp") or 0) >= 5.0,
    }
    payload = {
        "ok": True, "experiment": "P4-1 Q7 窗口 v2",
        "rows": int(len(df)),
        "label_base": round(float(df["label"].mean()), 4),
        "results": out,
        "structure": structure,
        "gate": {"passed": all(checks.values()), "checks": checks},
        "conclusion": ("通过, Q7 可切 v2" if all(checks.values())
                       else "未通过, Q7 保留事件门控 v1"),
    }
    OUT.parent.mkdir(parents=True, exist_ok=True)
    OUT.write_text(json.dumps(payload, ensure_ascii=False, indent=2,
                              default=str), encoding="utf-8")
    print(json.dumps(payload, ensure_ascii=False, indent=2, default=str))


if __name__ == "__main__":
    main()
