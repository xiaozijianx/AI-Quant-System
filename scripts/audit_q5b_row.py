# -*- coding: utf-8 -*-
"""Q5b 单行实验: 体检 + 变体对照 (只读).

Q5b 只回答"今天是否在爆发", 验收按项目既有规则:
结构单调、语义一致、覆盖稳定、分段可靠、阈值敏感性;
不使用收益或次日高潮作为验收依据。

变体:
- V1 现行: 0.45 涨停 + 0.20 首板 + 0.10 连板 + 0.15 最高板 + 0.10 广度
- V2 去广度: 0.50 涨停 + 0.25 首板 + 0.10 连板 + 0.15 最高板
- V3 质量标记: 现行档位 + 封板质量标记 (封板率/炸板率)
- V4 档位重校: 提高 burst 门槛, 降低 fading/steady 误判
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any, Dict, List

import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from services.rotation.rotation_core import execute_query  # noqa: E402

TIER_ORDER = ["dormant", "fading", "steady", "rising", "burst"]
MIN_MONTH_ROWS = 50


def _load() -> pd.DataFrame:
    state = pd.DataFrame.from_records(execute_query(
        """
        SELECT trade_date::text AS trade_date, entity_key AS concept_code,
               breadth_up_ratio
        FROM trade_rotation_state_base
        WHERE entity_type = 'concept' AND trade_date BETWEEN '2026-01-26' AND '2026-11-16'
        """))
    struct = pd.DataFrame.from_records(execute_query(
        """
        SELECT trade_date::text AS trade_date, concept_code,
               limit_up_count, new_first_board, lianban_count, highest_board,
               prev_limit_up_count
        FROM rotation_structure_daily
        WHERE trade_date BETWEEN '2026-01-26' AND '2026-11-16'
        """))
    sig = pd.DataFrame.from_records(execute_query(
        """
        SELECT trade_date::text AS trade_date, entity_code AS concept_code,
               value AS q5b_score, value_text AS q5b_tier
        FROM rotation_signal_daily
        WHERE signal_key = 'q5b_rule_day_strength' AND status <> 'unavailable'
          AND trade_date BETWEEN '2026-01-26' AND '2026-11-16'
        """))
    strength = pd.DataFrame.from_records(execute_query(
        """
        SELECT trade_date::text AS trade_date, concept_code, strength_pct
        FROM rotation_score_daily
        WHERE trade_date BETWEEN '2026-01-26' AND '2026-11-16'
        """))
    micro = pd.DataFrame.from_records(execute_query(
        """
        SELECT trade_date::text AS trade_date, concept_code, feature_key, value
        FROM rotation_feature_micro_daily
        WHERE feature_key IN ('seal_rate', 'fail_rate', 'first_seal_min', 'open_times_med')
          AND trade_date BETWEEN '2026-01-26' AND '2026-11-16'
        """))
    for df in (state, struct, sig, strength):
        df["trade_date"] = df["trade_date"].astype(str).str[:10]
        df["concept_code"] = df["concept_code"].astype(str)
    micro["trade_date"] = micro["trade_date"].astype(str).str[:10]
    micro["concept_code"] = micro["concept_code"].astype(str)
    micro["value"] = pd.to_numeric(micro["value"], errors="coerce")
    mp = micro.pivot_table(index=["trade_date", "concept_code"],
                           columns="feature_key", values="value").reset_index()

    df = state.merge(struct, on=["trade_date", "concept_code"], how="inner")
    df = df.merge(sig, on=["trade_date", "concept_code"], how="inner")
    df = df.merge(strength, on=["trade_date", "concept_code"], how="left")
    df = df.merge(mp, on=["trade_date", "concept_code"], how="left")
    for c in ("limit_up_count", "new_first_board", "lianban_count",
              "highest_board", "breadth_up_ratio", "q5b_score", "strength_pct"):
        df[c] = pd.to_numeric(df[c], errors="coerce")
    return df.sort_values(["concept_code", "trade_date"]).reset_index(drop=True)


def _tier(lu: int, nf: int, hb: int, t5: int = 5, t3: int = 3,
          t2: int = 2) -> str:
    if lu >= t5 or (lu >= t3 and nf >= 2):
        return "burst"
    if lu >= t2 and (nf >= 1 or hb >= 2):
        return "rising"
    if lu >= 1:
        return "steady"
    return "fading"


def _layer(df: pd.DataFrame) -> Dict[str, Any]:
    out: Dict[str, Any] = {}
    for tier in TIER_ORDER:
        sub = df[df["q5b_tier"] == tier]
        if sub.empty:
            continue
        out[tier] = {
            "n": int(len(sub)),
            "score": round(float(sub["q5b_score"].mean()), 2),
            "lu": round(float(sub["limit_up_count"].mean()), 2),
            "nf": round(float(sub["new_first_board"].mean()), 2),
            "lb": round(float(sub["lianban_count"].mean()), 2),
            "hb": round(float(sub["highest_board"].mean()), 2),
            "breadth": round(float(sub["breadth_up_ratio"].mean()), 4),
        }
    # 结构单调: 按 tier 顺序, 涨停与分数应递增
    for col in ("score", "lu", "nf", "lb", "hb"):
        vals = [out[t][col] for t in TIER_ORDER if t in out]
        out[f"mono_{col}"] = all(vals[i] <= vals[i + 1]
                                 for i in range(len(vals) - 1))
    return out


def _overlap(df: pd.DataFrame) -> Dict[str, Any]:
    corr = df.dropna(subset=["q5b_score", "strength_pct"]).groupby(
        "trade_date").apply(
        lambda g: g["q5b_score"].corr(g["strength_pct"], method="spearman")
        if len(g) >= 20 else np.nan).dropna()
    return {"corr_q5a_mean": round(float(corr.mean()), 4) if len(corr) else None,
            "days": int(len(corr))}


def _stability(df: pd.DataFrame) -> Dict[str, Any]:
    switch = df.groupby("concept_code")["q5b_tier"].apply(
        lambda s: int((s != s.shift()).sum() - 1))
    df = df.copy()
    df["ym"] = df["trade_date"].str[:7]
    monthly = df.groupby(["ym", "q5b_tier"]).size().unstack(fill_value=0)
    share = monthly.div(monthly.sum(axis=1), axis=0).round(4)
    return {
        "switch_mean": round(float(switch.mean()), 2),
        "switch_median": float(switch.median()),
        "monthly_burst_min": round(float(share.get("burst", pd.Series(dtype=float)).min()), 4)
        if "burst" in share else None,
        "monthly_burst_max": round(float(share["burst"].max()), 4)
        if "burst" in share else None,
        "months": int(len(share)),
    }


def _threshold_sensitivity(df: pd.DataFrame) -> Dict[str, Any]:
    base = [_tier(int(r.limit_up_count or 0), int(r.new_first_board or 0),
                  int(r.highest_board or 0)) for r in df.itertuples()]
    out: Dict[str, Any] = {}
    for name, t5, t3 in (("t5-1", 4, 3), ("t5+1", 6, 3),
                         ("t3-1", 5, 2), ("t3+1", 5, 4)):
        new = [_tier(int(r.limit_up_count or 0), int(r.new_first_board or 0),
                     int(r.highest_board or 0), t5, t3)
               for r in df.itertuples()]
        churn = np.mean([a != b for a, b in zip(base, new)])
        out[name] = round(float(churn), 4)
    return out


def _smooth_tier(df: pd.DataFrame, days: int = 2) -> pd.Series:
    """连续 days 日同档才切换, 降低档位抖动."""
    out = []
    for _, g in df.groupby("concept_code", sort=False):
        cur = None
        pending = None
        run = 0
        for tier in g["q5b_tier"].tolist():
            if cur is None:
                cur = tier
                run = 1
                pending = None
                out.append(cur)
                continue
            if tier == cur:
                run = 1
                pending = None
                out.append(cur)
                continue
            if tier == pending:
                run += 1
            else:
                pending = tier
                run = 1
            if run >= days:
                cur = tier
                run = 1
                pending = None
            out.append(cur)
    return pd.Series(out, index=df.index)


def _switch_stats(series: pd.Series, df: pd.DataFrame) -> Dict[str, Any]:
    tmp = df.assign(t=series)
    switch = tmp.groupby("concept_code")["t"].apply(
        lambda s: int((s != s.shift()).sum() - 1))
    return {"mean": round(float(switch.mean()), 2),
            "median": float(switch.median())}


def _variant_scores(df: pd.DataFrame) -> Dict[str, Any]:
    lu = df["limit_up_count"].fillna(0)
    nf = df["new_first_board"].fillna(0)
    lb = df["lianban_count"].fillna(0)
    hb = df["highest_board"].fillna(0)
    up = df["breadth_up_ratio"].fillna(0).clip(0, 1)
    v1 = (0.45 * np.minimum(lu / 8.0, 1.0) + 0.20 * np.minimum(nf / 5.0, 1.0)
          + 0.10 * np.minimum(lb / 4.0, 1.0) + 0.15 * np.minimum(hb / 6.0, 1.0)
          + 0.10 * up) * 100
    v2 = (0.50 * np.minimum(lu / 8.0, 1.0) + 0.25 * np.minimum(nf / 5.0, 1.0)
          + 0.10 * np.minimum(lb / 4.0, 1.0) + 0.15 * np.minimum(hb / 6.0, 1.0)) * 100
    out: Dict[str, Any] = {"v1_corr": {}, "v2_corr": {}}
    for name, score in (("v1", pd.Series(v1, index=df.index)),
                        ("v2", pd.Series(v2, index=df.index))):
        tmp = df.assign(s=score)
        corr = tmp.dropna(subset=["s", "strength_pct"]).groupby(
            "trade_date").apply(
            lambda g: g["s"].corr(g["strength_pct"], method="spearman")
            if len(g) >= 20 else np.nan).dropna()
        out[f"{name}_corr"] = {
            "mean": round(float(corr.mean()), 4) if len(corr) else None,
            "days": int(len(corr)),
        }
        layer = []
        for tier in TIER_ORDER:
            sub = tmp[tmp["q5b_tier"] == tier]
            if not sub.empty:
                layer.append(round(float(sub["s"].mean()), 2))
        out[f"{name}_score_layer"] = layer
        out[f"{name}_mono"] = all(layer[i] <= layer[i + 1]
                                  for i in range(len(layer) - 1))
    return out


def _quality_split(df: pd.DataFrame) -> Dict[str, Any]:
    """burst 内部按封板质量再分, 看结构延续是否不同."""
    burst = df[df["q5b_tier"] == "burst"].copy()
    if burst.empty:
        return {}
    burst["quality"] = ((burst["seal_rate"].fillna(0) >= 0.5)
                        & (burst["fail_rate"].fillna(1) <= 0.5))
    g = burst.groupby("quality")
    out = {}
    for flag, sub in g:
        out["good" if flag else "fragile"] = {
            "n": int(len(sub)),
            "seal_rate": round(float(sub["seal_rate"].mean()), 4),
            "fail_rate": round(float(sub["fail_rate"].mean()), 4),
            "first_seal_min": round(float(sub["first_seal_min"].mean()), 1)
            if sub["first_seal_min"].notna().any() else None,
            "next_day_lu_gt0": round(float((sub["next_lu"].fillna(0) > 0).mean()), 4),
            "next3_burst": round(float(sub["next3_burst"].mean()), 4),
        }
    return out


def main() -> None:
    parser = argparse.ArgumentParser(description="Q5b 单行实验")
    parser.add_argument("--report", default="data/q5b_row_experiment.json")
    args = parser.parse_args()

    df = _load()
    if df.empty:
        print(json.dumps({"ok": False, "message": "无 Q5b 数据"}, ensure_ascii=False))
        return
    # 次日涨停延续与 3 日内再爆发, 仅作结构延续描述
    df["next_lu"] = df.groupby("concept_code")["limit_up_count"].shift(-1)
    burst_next = (df.groupby("concept_code")["q5b_tier"]
                  .shift(-1).eq("burst") | df.groupby("concept_code")["q5b_tier"]
                  .shift(-2).eq("burst") | df.groupby("concept_code")["q5b_tier"]
                  .shift(-3).eq("burst"))
    df["next3_burst"] = burst_next.fillna(False)

    report = {
        "ok": True,
        "rows": int(len(df)), "days": int(df["trade_date"].nunique()),
        "coverage": {t: int((df["q5b_tier"] == t).sum()) for t in TIER_ORDER},
        "layer": _layer(df),
        "overlap": _overlap(df),
        "stability": _stability(df),
        "smooth2": {
            "switch": _switch_stats(_smooth_tier(df, 2), df),
            "distribution": _smooth_tier(df, 2).value_counts().to_dict(),
        },
        "threshold": _threshold_sensitivity(df),
        "variants": _variant_scores(df),
        "quality_split": _quality_split(df),
    }
    path = ROOT / args.report
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(report, ensure_ascii=False, indent=2, default=str),
                    encoding="utf-8")

    print(f"Q5b 实验: rows={report['rows']} days={report['days']}")
    print("档位分布:", report["coverage"])
    for tier in TIER_ORDER:
        item = report["layer"].get(tier)
        if item:
            print(f"  {tier:<8} n={item['n']:<6} score={item['score']:<6} "
                  f"lu={item['lu']:<4} nf={item['nf']:<4} hb={item['hb']:<4}")
    print("单调:", {k: report["layer"][k] for k in report["layer"]
                    if k.startswith("mono_")})
    print("与 Q5a 相关:", report["overlap"])
    print("稳定:", report["stability"])
    print("2日确认:", report["smooth2"])
    print("阈值敏感:", report["threshold"])
    print("变体:", report["variants"])
    print("burst 质量拆分:", report["quality_split"])


if __name__ == "__main__":
    main()
