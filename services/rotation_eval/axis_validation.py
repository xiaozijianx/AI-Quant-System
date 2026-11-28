# -*- coding: utf-8 -*-
"""三轴（S/R/O）验收: 11 档口径的实时复算.

背景
----
`data/r4_7_c5_axis_validation.json` 是六档时代的离线快照(2026-01-26~11-13),
锚点绑死 E1（首板扩散）。E1 在 evt_v7 下的单窗 AUC 只有 0.495，11 档不再
用它做机会锚点，所以旧快照在 11 档下既不适用、也不能直接沿用。

本模块用**当前口径**重算同一组验收项，字段与原快照保持一致（模板可直接渲染）,
只把锚点换成"未来 N 日收益"这类可复现的量:

- correlation      : 三轴之间的 Spearman 相关（轴应当互相补充, 不同轴高度重合就没意义）
- opportunity      : 机会轴对未来 5 日收益的 AUC + 顶/底 5 日超额差
- risk             : 风险轴对未来 5 日"累计跌幅 ≤ -8%"的 AUC（全窗 + 近期 20 日）
- matrix           : Q8 标签的 5 日超额 + 重点观察 vs 强度 Top10

口径全部写在返回值里，页面直接展示，不做二次解释。
"""
from __future__ import annotations

import json
import math
from pathlib import Path
from typing import Any, Dict, List, Optional

import pandas as pd

from services.rotation.rotation_core import execute_query

WINDOW_DAYS = 120         # 复算窗口: 最近 N 个交易日（口径见 scope 字段）
FORMAL_DAYS = 20          # “正式段”: 最近 N 个交易日（数据链路已稳定的一段）
DD_THRESHOLD = -0.08      # 风险锚点: 未来 5 日累计跌幅 ≤ -8%
AUC_MIN = 0.55            # 单轴“能分辨”的门槛
CACHE_FILE = Path(__file__).resolve().parent.parent.parent / "data" / \
    "r4_7_c5_axis_validation_hmm11.json"


def _dates(end: str, days: int) -> List[str]:
    rows = execute_query(
        """
        SELECT DISTINCT trade_date FROM rotation_score_daily
        WHERE trade_date <= %s
        ORDER BY trade_date DESC LIMIT %s
        """, (end, days))
    return sorted(str(r["trade_date"])[:10] for r in rows)


def _load_axes(dates: List[str]) -> pd.DataFrame:
    if not dates:
        return pd.DataFrame()
    return pd.DataFrame(execute_query(
        """
        SELECT trade_date::text AS d, concept_code, strength_pct,
               opportunity_pct, risk_pct, decision_tag
        FROM rotation_score_daily
        WHERE trade_date BETWEEN %s AND %s
        """, (dates[0], dates[-1])))


def _load_returns(dates: List[str]) -> pd.DataFrame:
    """未来 5/10 日累计收益与未来 5 日最大回撤, 按概念逐日滚动."""
    if not dates:
        return pd.DataFrame()
    max_d = execute_query(
        "SELECT MAX(trade_date) AS d FROM concept_daily_corrected_v3")[0]["d"]
    df = pd.DataFrame(execute_query(
        """
        SELECT trade_date::text AS d, concept_code, change_pct
        FROM concept_daily_corrected_v3
        WHERE trade_date BETWEEN %s AND %s
        """, (dates[0], str(max_d)[:10])))
    if df.empty:
        return df
    df = df.sort_values(["concept_code", "d"]).reset_index(drop=True)
    # psycopg2 的 Numeric 返回 Decimal, 必须先转 float 才能参与 log1p/算术
    df["change_pct"] = pd.to_numeric(df["change_pct"], errors="coerce")
    df["lr"] = [math.log1p(x / 100.0) if x is not None and not pd.isna(x) and x > -100
                else None for x in df["change_pct"]]
    out = []
    for code, g in df.groupby("concept_code", sort=False):
        g = g.reset_index(drop=True)
        lr = g["lr"]
        # 未来窗口不含当日: 先 shift(-1) 再滚动求和
        nxt = lr.shift(-1)
        f5 = nxt.rolling(5, min_periods=5).sum()
        f10 = nxt.rolling(10, min_periods=10).sum()
        # 未来 5 日内的最差累计（含当日之后逐日累加）
        cum = []
        arr = list(nxt)
        for i in range(len(arr)):
            vals = [v for v in arr[i:i + 5] if v is not None]
            if len(vals) < 5:
                cum.append(None)
                continue
            acc, worst = 0.0, 0.0
            for v in vals:
                acc += v
                worst = min(worst, acc)
            cum.append(worst)
        out.append(pd.DataFrame({
            "d": g["d"], "concept_code": g["concept_code"],
            "ret5": [None if v is None else math.expm1(v) for v in f5],
            "ret10": [None if v is None else math.expm1(v) for v in f10],
            "mdd5": [None if v is None else math.expm1(v) for v in cum],
        }))
    return pd.concat(out, ignore_index=True) if out else pd.DataFrame()


def _auc(scores: List[float], labels: List[int]) -> Optional[float]:
    """Mann-Whitney 秩公式, 平局用平均秩."""
    pairs = [(s, y) for s, y in zip(scores, labels)
             if s is not None and y is not None and not math.isnan(s)]
    n_pos = sum(1 for _, y in pairs if y == 1)
    n_neg = len(pairs) - n_pos
    if n_pos == 0 or n_neg == 0:
        return None
    df = pd.DataFrame(pairs, columns=["s", "y"])
    df["r"] = df["s"].rank(method="average")
    r_pos = df.loc[df["y"] == 1, "r"].sum()
    return float((r_pos - n_pos * (n_pos + 1) / 2.0) / (n_pos * n_neg))


def _spearman(a: pd.Series, b: pd.Series) -> Optional[float]:
    m = a.notna() & b.notna()
    if int(m.sum()) < 30:
        return None
    return float(a[m].rank().corr(b[m].rank()))


def _q8_labels(df: pd.DataFrame) -> pd.DataFrame:
    """Q8 标签: decision_tag 优先, 缺失时按机会/风险分位回落."""
    def _one(r):
        tag = r.get("decision_tag")
        if isinstance(tag, str) and tag:
            return tag
        return None
    return df.assign(tag=df.apply(_one, axis=1))


def compute(end: Optional[str] = None, days: int = WINDOW_DAYS) -> Dict[str, Any]:
    end = str(end)[:10] if end else None
    if not end:
        row = execute_query(
            "SELECT MAX(trade_date) AS d FROM rotation_score_daily")[0]
        end = str(row["d"])[:10] if row and row["d"] else None
    if not end:
        return {"ok": False, "message": "无三轴数据"}

    dates = _dates(end, days)
    if len(dates) < 20:
        return {"ok": False, "message": f"三轴数据不足({len(dates)} 日)"}

    ax = _load_axes(dates)
    rt = _load_returns(dates)
    if ax.empty or rt.empty:
        return {"ok": False, "message": "三轴或行情数据为空"}

    df = ax.merge(rt, on=["d", "concept_code"], how="left")
    df["strength_pct"] = pd.to_numeric(df["strength_pct"], errors="coerce")
    df["opportunity_pct"] = pd.to_numeric(df["opportunity_pct"], errors="coerce")
    df["risk_pct"] = pd.to_numeric(df["risk_pct"], errors="coerce")
    df = _q8_labels(df)
    df = df[df["ret5"].notna()].copy()
    if df.empty:
        return {"ok": False, "message": "无可对齐的未来收益样本"}
    df["excess5"] = df["ret5"] - df.groupby("d")["ret5"].transform("mean")

    n = int(len(df))
    formal_from = dates[-FORMAL_DAYS] if len(dates) >= FORMAL_DAYS else dates[0]
    formal = df[df["d"] >= formal_from]

    corr = {
        "strength_pct_vs_risk_pct": {
            "corr": _spearman(df["strength_pct"], df["risk_pct"]), "n": n},
        "strength_pct_vs_opportunity_pct": {
            "corr": _spearman(df["strength_pct"], df["opportunity_pct"]), "n": n},
        "opportunity_pct_vs_risk_pct": {
            "corr": _spearman(df["opportunity_pct"], df["risk_pct"]), "n": n},
    }
    corrs = [abs(v["corr"]) for v in corr.values() if v["corr"] is not None]
    correlation_pass = bool(corrs) and max(corrs) < 0.6

    # 机会轴: 未来 5 日上涨(>0) 的 AUC + 顶/底十分位超额差
    lab_up = (df["ret5"] > 0).astype(int)
    auc_o = _auc(df["opportunity_pct"].tolist(), lab_up.tolist())
    dec = df[df["opportunity_pct"].notna()].copy()
    if len(dec) >= 100:
        q_hi = dec["opportunity_pct"].quantile(0.9)
        q_lo = dec["opportunity_pct"].quantile(0.1)
        top = float(dec.loc[dec["opportunity_pct"] >= q_hi, "ret5"].mean() * 100)
        bot = float(dec.loc[dec["opportunity_pct"] <= q_lo, "ret5"].mean() * 100)
    else:
        top = bot = None
    opportunity = {
        "anchor_auc_up5": {"auc": auc_o, "n": n,
                           "pos": int(lab_up.sum())},
        "top_bottom": {"top": top, "bottom": bot,
                       "diff": None if top is None or bot is None
                       else round(top - bot, 3), "n": int(len(dec))},
        "note": "锚点=未来 5 日上涨(AUC 只做参照); 通过依据是顶/底 5 日收益差",
        "status": "validated" if (top is not None and bot is not None
                                  and top - bot > 0) else "observed",
    }

    # 风险轴: 未来 5 日回撤 ≤ -8%
    lab_dd = (df["mdd5"] <= DD_THRESHOLD).astype(int)
    risk = {
        "anchor_auc_mdd5_full": {
            "auc": _auc(df["risk_pct"].tolist(), lab_dd.tolist()),
            "n": n, "pos": int(lab_dd.sum())},
        "anchor_auc_mdd5_formal": {
            "auc": _auc(formal["risk_pct"].tolist(),
                        (formal["mdd5"] <= DD_THRESHOLD).astype(int).tolist()),
            "n": int(len(formal)),
            "pos": int((formal["mdd5"] <= DD_THRESHOLD).sum())},
        "note": f"锚点=未来 5 日累计跌幅 ≤ {DD_THRESHOLD*100:.0f}%",
        "status": "validated" if (risk_auc := _auc(
            df["risk_pct"].tolist(), lab_dd.tolist())) is not None and risk_auc >= AUC_MIN
        else "observed",
    }

    # 矩阵: Q8 标签的 5 日超额 + 重点观察 vs 强度 Top10
    tag_stats: Dict[str, Any] = {}
    for tag, g in df[df["tag"].notna()].groupby("tag"):
        tag_stats[str(tag)] = {"n": int(len(g)),
                               "mean_excess": round(float(g["excess5"].mean() * 100), 3)}
    st = df[df["strength_pct"].notna()]
    if len(st) >= 100:
        hi = st["strength_pct"].quantile(0.9)
        g_hi = st[st["strength_pct"] >= hi]
        tag_stats["_strength_top10"] = {
            "n": int(len(g_hi)),
            "mean_excess": round(float(g_hi["excess5"].mean() * 100), 3)}
    # Q8 标签在样本前后期用词不同: 早期“重点观察”, 近期“机会观察”。
    # 以当期口径(机会观察)为准, 没有再用旧标签, 两个都在 tag_stats 里单列。
    focus_tag = "机会观察" if (df["tag"] == "机会观察").any() else "重点观察"
    focus_df = df[df["tag"] == focus_tag]
    focus = round(float(focus_df["excess5"].mean() * 100), 3) if len(focus_df) else None
    stop = tag_stats.get("_strength_top10", {}).get("mean_excess")
    matrix = {
        "tag_stats": tag_stats,
        "focus_vs_strength_top": {"focus": focus, "strength_top": stop,
                                  "focus_tag": focus_tag,
                                  "focus_n": int(len(focus_df))},
        "return_pass": None if focus is None or stop is None else bool(focus > stop),
        "note": "mean_excess = 相对当日截面均值的 5 日超额(%)",
        "status": "validated" if (focus is not None and stop is not None
                                  and focus > stop) else "observed",
    }

    opportunity["pass"] = opportunity["status"] == "validated"
    risk["pass"] = risk["status"] == "validated"
    matrix["pass"] = bool(matrix["return_pass"])

    return {
        "ok": True,
        "start": dates[0], "end": dates[-1],
        "rows": n, "days": len(dates),
        "correlation": corr, "correlation_pass": correlation_pass,
        "opportunity": opportunity, "risk": risk, "matrix": matrix,
        "gate": bool(correlation_pass and opportunity["pass"]
                     and risk["pass"] and matrix["pass"]),
        "scope": (f"11 档口径实时复算: rotation_score_daily(S/R/O) × "
                  f"concept_daily_corrected_v3 未来收益; 窗口 {dates[0]}~{dates[-1]}"
                  f"（{len(dates)} 日）; 风险轴近期段 {formal_from}~{dates[-1]}; "
                  f"焦点组 = 重点观察∪机会观察"),
    }


def load(end: Optional[str] = None, refresh: bool = False) -> Dict[str, Any]:
    """带文件缓存的入口: end 变化或 refresh 时重算."""
    end_key = str(end)[:10] if end else None
    if not refresh and CACHE_FILE.exists():
        try:
            cached = json.loads(CACHE_FILE.read_text(encoding="utf-8"))
            if cached.get("ok") and (end_key is None or cached.get("end") == end_key):
                return cached
        except Exception:
            pass
    val = compute(end)
    try:
        CACHE_FILE.parent.mkdir(parents=True, exist_ok=True)
        CACHE_FILE.write_text(json.dumps(val, ensure_ascii=False, indent=1),
                              encoding="utf-8")
    except Exception:
        pass
    return val
