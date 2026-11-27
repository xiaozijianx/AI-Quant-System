# -*- coding: utf-8 -*-
"""Q5b 下游增量验证 (只读).

问题: Q5b 的档位在事件候选内, 是否还能区分未来机会。
- 事件集合: E1 或 点火 T1/T2
- 结果: 未来 3/5 日概念指数超额收益、胜率
- 控制 Q5a 强度后, Q5b 是否仍有增量
"""
from __future__ import annotations

import argparse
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
TIERS = ["dormant", "fading", "steady", "rising", "burst"]


def _load() -> pd.DataFrame:
    q5b = pd.DataFrame.from_records(execute_query(
        """
        SELECT trade_date::text AS trade_date, entity_code AS concept_code,
               value_text AS tier, value AS score
        FROM rotation_signal_daily
        WHERE signal_key = 'q5b_rule_day_strength' AND status <> 'unavailable'
          AND trade_date BETWEEN %s AND %s
        """, (START, END)))
    e1 = pd.DataFrame.from_records(execute_query(
        """
        SELECT trade_date::text AS trade_date, concept_code
        FROM rotation_event_label
        WHERE event_version = 'evt_v6' AND event_type = 'E1'
          AND trade_date BETWEEN %s AND %s
        """, (START, END)))
    ig = pd.DataFrame.from_records(execute_query(
        """
        SELECT trade_date::text AS trade_date, concept_code, tier
        FROM rotation_ignition_observation
        WHERE tier IN ('T1', 'T2') AND trade_date BETWEEN %s AND %s
        """, (START, END)))
    st = pd.DataFrame.from_records(execute_query(
        """
        SELECT trade_date::text AS trade_date, concept_code, strength_pct
        FROM rotation_score_daily
        WHERE trade_date BETWEEN %s AND %s
        """, (START, END)))
    for df in (q5b, e1, ig, st):
        df["trade_date"] = df["trade_date"].astype(str).str[:10]
        df["concept_code"] = df["concept_code"].astype(str)
    ev = pd.concat([e1.assign(ev="E1"),
                    ig.rename(columns={"tier": "ignition_tier"}).assign(ev="T1T2")],
                   ignore_index=True).drop_duplicates(
        ["trade_date", "concept_code"])
    df = q5b.merge(ev, on=["trade_date", "concept_code"], how="inner")
    df = df.merge(st, on=["trade_date", "concept_code"], how="left")
    return df


def _returns(close: pd.DataFrame, horizon: int) -> pd.DataFrame:
    ret = close.shift(-horizon) / close - 1.0
    excess = ret.sub(ret.mean(axis=1), axis=0)
    flat = excess.stack().rename("excess").reset_index()
    flat.columns = ["trade_date", "concept_code", "excess"]
    flat["trade_date"] = flat["trade_date"].astype(str).str[:10]
    flat["concept_code"] = flat["concept_code"].astype(str)
    return flat


def _block(df: pd.DataFrame, name: str) -> Dict[str, Any]:
    out: Dict[str, Any] = {"name": name, "rows": int(len(df)),
                           "base_fwd3": None, "base_fwd5": None,
                           "base_win": None, "tiers": {}}
    if df.empty:
        return out
    out["base_fwd3"] = round(float(df["fwd3"].dropna().mean()) * 100, 2)
    out["base_fwd5"] = round(float(df["fwd5"].dropna().mean()) * 100, 2)
    out["base_win"] = round(float((df["fwd3"].dropna() > 0).mean()), 4)
    for tier in TIERS:
        sub = df[df["tier"] == tier]
        if len(sub) < 20:
            continue
        out["tiers"][tier] = {
            "n": int(len(sub)),
            "fwd3": round(float(sub["fwd3"].dropna().mean()) * 100, 2)
            if sub["fwd3"].notna().any() else None,
            "fwd5": round(float(sub["fwd5"].dropna().mean()) * 100, 2)
            if sub["fwd5"].notna().any() else None,
            "win": round(float((sub["fwd3"].dropna() > 0).mean()), 4)
            if sub["fwd3"].notna().any() else None,
        }
    return out


def main() -> None:
    parser = argparse.ArgumentParser(description="Q5b 下游增量")
    parser.add_argument("--report", default="data/q5b_downstream.json")
    args = parser.parse_args()

    df = _load()
    close = _load_close(START, END)
    for h in (3, 5):
        df = df.merge(_returns(close, h).rename(columns={"excess": f"fwd{h}"}),
                      on=["trade_date", "concept_code"], how="left")
    if df.empty:
        print(json.dumps({"ok": False, "message": "无事件样本"}, ensure_ascii=False))
        return

    # 事件内总体与分事件
    report: Dict[str, Any] = {
        "ok": True, "rows": int(len(df)),
        "events": _block(df, "事件全集"),
        "by_event": {k: _block(g, k) for k, g in df.groupby("ev")},
    }

    # 控制 Q5a 强度: 在事件内按强度分位, 看 Q5b 是否还有增量
    tmp = df.dropna(subset=["strength_pct"]).copy()
    tmp["s_q"] = pd.qcut(tmp["strength_pct"].rank(method="first"), 4,
                         labels=False, duplicates="drop") + 1
    report["by_strength"] = {}
    for q, g in tmp.groupby("s_q"):
        block = _block(g, f"strength_q{int(q)}")
        report["by_strength"][f"q{int(q)}"] = block

    path = ROOT / args.report
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(report, ensure_ascii=False, indent=2, default=str),
                    encoding="utf-8")

    print(f"Q5b 下游: events={report['rows']}")
    e = report["events"]
    print(f"事件全集 base fwd3={e['base_fwd3']}% fwd5={e['base_fwd5']}% "
          f"win={e['base_win']}")
    for tier, item in e["tiers"].items():
        print(f"  {tier:<8} n={item['n']:<5} fwd3={item['fwd3']}% "
              f"fwd5={item['fwd5']}% win={item['win']}")
    print("\n控制强度后:")
    for q, block in report["by_strength"].items():
        print(f"  {q} base={block['base_fwd3']}% "
              f"{ {t: v['fwd3'] for t, v in block['tiers'].items()} }")


if __name__ == "__main__":
    main()
