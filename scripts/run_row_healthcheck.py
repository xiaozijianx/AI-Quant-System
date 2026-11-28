# -*- coding: utf-8 -*-
"""P0 逐行体检: 13 个问题域主口径的统一基线 (只读).

指标口径:
- 覆盖: 有效行数 / 交易日数 / 有效率
- 基准率: 真值在全体概念日中的发生率, 用于判断"排序之外还有没有绝对水位"
- 排序: AUC, 顶部 10% 的绝对命中率与提升倍数, 五档分层是否单调
- 校准: 概率类信号的分箱预测均值 vs 实际命中率
- 稳定: 按月看命中率的最小值与中位数, 避免单月偶然
- 支撑: 正例数, 顶部样本数, 有信号的天数

同时输出 full 与 strict 两个窗口:
- full: 2026-01-26 起, 用于发现
- strict: 2026-08-03 起, 真实成分快照窗口, 用于确认

产物: data/p0_row_healthcheck.json
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional

import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from services.rotation.rotation_core import execute_query  # noqa: E402
from services.rotation_eval.event_eval import _load_close  # noqa: E402
from services.rotation_eval.row_audit import (  # noqa: E402
    audit_day_row,
    audit_event_row,
    audit_market_xsec_row,
    audit_stage_row,
)
from services.rotation_hub.signal_registry import primary_key  # noqa: E402
from services.rotation_eval.events import PRODUCTION_EVENT_VERSION  # noqa: E402
from services.rotation_state.state_roles import members as _role_members  # noqa: E402
from services.rotation_state.versions import STATE_MAIN, MAIN as STATE_VERSION, is_hmm  # noqa: E402

FULL_START = "2026-01-26"
STRICT_START = "2026-08-03"
DRAWDOWN_THRESHOLD = -0.08
DRAWDOWN_HORIZON = 5
TOP_Q = 0.9
# 6 档: 发酵/主升; 11 档: 从 state_roles 取"已启动"集合(含中位涨停/低位启动等)。
# 之前写死 ("ferment","advance"), 11 档下这两个键根本不存在, Q3a 的启动率会恒为 0。
STARTED = _role_members("started")


# ============================================================
# 基础数据
# ============================================================
def _latest_date() -> str:
    rows = execute_query(
        "SELECT MAX(trade_date)::text AS d FROM trade_rotation_state_stage_v2 "
        "WHERE state_version = %s", (STATE_VERSION,))
    return str(rows[0]["d"])[:10] if rows and rows[0]["d"] else FULL_START


def _load_panel(start: str, end: str) -> pd.DataFrame:
    """概念日状态面板, 附带未来 1/2/3/5 日阶段."""
    rows = execute_query(
        """
        SELECT trade_date::text AS trade_date, entity_key AS concept_code, stage
        FROM trade_rotation_state_stage_v2
        WHERE state_version = %s AND trade_date BETWEEN %s AND %s
        ORDER BY entity_key, trade_date
        """, (STATE_VERSION, start, end))
    df = pd.DataFrame.from_records(rows)
    if df.empty:
        return df
    df["trade_date"] = df["trade_date"].astype(str).str[:10]
    df["concept_code"] = df["concept_code"].astype(str)
    g = df.groupby("concept_code", sort=False)
    for h in (1, 2, 3, 5):
        df[f"s{h}"] = g["stage"].shift(-h)
    return df


def _load_signal(key: str, start: str, end: str) -> pd.DataFrame:
    """读取长表信号, 剔除 unavailable."""
    rows = execute_query(
        """
        SELECT trade_date::text AS trade_date, entity_code AS concept_code,
               value, value_text, status
        FROM rotation_signal_daily
        WHERE signal_key = %s AND trade_date BETWEEN %s AND %s
          AND status <> 'unavailable'
        """, (key, start, end))
    df = pd.DataFrame.from_records(rows)
    if df.empty:
        return df
    df["trade_date"] = df["trade_date"].astype(str).str[:10]
    df["concept_code"] = df["concept_code"].astype(str)
    df["value"] = pd.to_numeric(df["value"], errors="coerce")
    return df


def _load_strength(start: str, end: str) -> pd.DataFrame:
    rows = execute_query(
        """
        SELECT trade_date::text AS trade_date, concept_code, strength_pct
        FROM rotation_score_daily
        WHERE trade_date BETWEEN %s AND %s
        """, (start, end))
    df = pd.DataFrame.from_records(rows)
    if df.empty:
        return df
    df["trade_date"] = df["trade_date"].astype(str).str[:10]
    df["concept_code"] = df["concept_code"].astype(str)
    df["strength_pct"] = pd.to_numeric(df["strength_pct"], errors="coerce")
    return df


def _fwd_excess(close: pd.DataFrame, horizon: int) -> pd.DataFrame:
    ret = close.shift(-horizon) / close - 1.0
    excess = ret.sub(ret.mean(axis=1), axis=0)
    flat = excess.stack().rename("excess").reset_index()
    flat.columns = ["trade_date", "concept_code", "excess"]
    flat["trade_date"] = flat["trade_date"].astype(str).str[:10]
    flat["concept_code"] = flat["concept_code"].astype(str)
    return flat


def _drawdown_label(close: pd.DataFrame, horizon: int = DRAWDOWN_HORIZON,
                    threshold: float = DRAWDOWN_THRESHOLD) -> pd.DataFrame:
    """未来 horizon 日最大回撤是否触及阈值, 与 Q4a/Q4c 标签同口径."""
    fwd_min = (close.shift(-1).rolling(horizon, min_periods=1).min()
               .shift(-(horizon - 1)))
    dd = fwd_min / close - 1.0
    flat = dd.stack().rename("dd").reset_index()
    flat.columns = ["trade_date", "concept_code", "dd"]
    flat["trade_date"] = flat["trade_date"].astype(str).str[:10]
    flat["concept_code"] = flat["concept_code"].astype(str)
    flat = flat.dropna(subset=["dd"])
    flat["label"] = (flat["dd"] <= threshold).astype(int)
    return flat


def _stage_label(panel: pd.DataFrame, stages: tuple, horizon: int = 3,
                 exclude_current: bool = False) -> pd.DataFrame:
    """未来 horizon 日内是否出现过目标阶段.

    exclude_current=True 时只保留当前不在目标阶段的样本, 用于"进入"口径,
    避免已在该阶段的概念靠"延续"刷高命中率。
    """
    cols = [f"s{h}" for h in range(1, horizon + 1) if f"s{h}" in panel.columns]
    src = panel
    if exclude_current:
        src = panel[~panel["stage"].isin(stages)]
    out = src[["trade_date", "concept_code"]].copy()
    hit = src[cols].isin(stages)
    out["label"] = hit.any(axis=1).astype(int)
    return out


def _burst_label(panel: pd.DataFrame, horizon: int = 3,
                 exclude_current: bool = True) -> pd.DataFrame:
    """未来 horizon 日内是否出现过 Q5b 的 burst 档位."""
    sig = _load_signal("q5b_rule_day_strength", panel["trade_date"].min(),
                       panel["trade_date"].max())
    if sig.empty:
        return pd.DataFrame()
    sig = sig.rename(columns={"value_text": "tier"})
    sig["is_burst"] = (sig["tier"] == "burst").astype(int)
    merged = panel[["trade_date", "concept_code"]].merge(
        sig[["trade_date", "concept_code", "is_burst"]],
        on=["trade_date", "concept_code"], how="left")
    merged["is_burst"] = merged["is_burst"].fillna(0).astype(int)
    merged = merged.sort_values(["concept_code", "trade_date"]).reset_index(drop=True)
    g = merged.groupby("concept_code", sort=False)["is_burst"]
    flags = pd.DataFrame({"trade_date": merged["trade_date"],
                          "concept_code": merged["concept_code"],
                          "is_burst": merged["is_burst"]})
    for h in range(1, horizon + 1):
        flags[f"b{h}"] = g.shift(-h)
    flags["label"] = flags[[f"b{h}" for h in range(1, horizon + 1)]].sum(axis=1).gt(0).astype(int)
    if exclude_current:
        flags = flags[flags["is_burst"] == 0]
    return flags[["trade_date", "concept_code", "label"]]


# ============================================================
# 指标
# ============================================================
def _auc(y: pd.Series, s: pd.Series) -> Optional[float]:
    y = pd.to_numeric(y, errors="coerce")
    s = pd.to_numeric(s, errors="coerce")
    mask = y.notna() & s.notna()
    y, s = y[mask], s[mask]
    if y.nunique() < 2 or len(y) < 30:
        return None
    r = s.rank(method="average")
    n1 = int(y.sum())
    n0 = len(y) - n1
    return float((r[y == 1].sum() - n1 * (n1 + 1) / 2) / (n1 * n0))


def _monthly_stats(df: pd.DataFrame, label: str, min_rows: int = 20) -> Dict[str, Any]:
    part = df.dropna(subset=[label]).copy()
    if part.empty:
        return {}
    part["ym"] = part["trade_date"].str[:7]
    grp = part.groupby("ym")[label].agg(["mean", "size"])
    grp = grp[grp["size"] >= min_rows]
    if grp.empty:
        return {}
    return {
        "months": int(len(grp)),
        "min": round(float(grp["mean"].min()), 4),
        "median": round(float(grp["mean"].median()), 4),
        "max": round(float(grp["mean"].max()), 4),
    }


def _monthly_top(df: pd.DataFrame, label: str, score: str, thr: float,
                 min_rows: int = 5) -> Dict[str, Any]:
    """按月看顶部桶的命中率, 衡量绝对水位是否只靠某一个月."""
    part = df[(df[score] >= thr)].dropna(subset=[label]).copy()
    if part.empty:
        return {}
    part["ym"] = part["trade_date"].str[:7]
    grp = part.groupby("ym")[label].agg(["mean", "size"])
    grp = grp[grp["size"] >= min_rows]
    if grp.empty:
        return {}
    return {
        "months": int(len(grp)),
        "n": int(grp["size"].sum()),
        "min": round(float(grp["mean"].min()), 4),
        "median": round(float(grp["mean"].median()), 4),
        "max": round(float(grp["mean"].max()), 4),
    }


def _eval_continuous(df: pd.DataFrame, score: str, label: str,
                     prob: bool = False) -> Dict[str, Any]:
    """连续分/概率的统一评估."""
    sub = df.dropna(subset=[score, label]).copy()
    out: Dict[str, Any] = {
        "rows": int(len(sub)),
        "days": int(sub["trade_date"].nunique()) if len(sub) else 0,
    }
    if sub.empty or sub[label].nunique() < 2:
        out["verdict"] = "无有效样本"
        return out
    base = float(sub[label].mean())
    auc = _auc(sub[label], sub[score])
    thr = float(sub[score].quantile(TOP_Q))
    top = sub[sub[score] >= thr]
    top_prec = float(top[label].mean()) if len(top) else None
    lift = (top_prec / base) if (top_prec is not None and base > 0) else None

    # 五档分层
    try:
        bins = pd.qcut(sub[score].rank(method="first"), 5, labels=False,
                       duplicates="drop")
        layer = sub.groupby(bins)[label].mean().tolist()
        mono = all(layer[i] <= layer[i + 1] for i in range(len(layer) - 1))
    except ValueError:
        layer, mono = [], None

    calib = None
    if prob:
        try:
            pb = pd.qcut(sub[score].rank(method="first"), 5, labels=False,
                         duplicates="drop")
            grp = sub.groupby(pb).agg(pred=(score, "mean"), actual=(label, "mean"),
                                      n=(label, "size"))
            calib = {
                "bins": [
                    {"pred": round(float(r.pred), 4),
                     "actual": round(float(r.actual), 4),
                     "n": int(r.n)}
                    for r in grp.itertuples()
                ],
                "max_gap": round(float((grp["pred"] - grp["actual"]).abs().max()), 4),
                "mean_pred": round(float(sub[score].mean()), 4),
                "mean_actual": round(base, 4),
            }
        except ValueError:
            calib = None

    monthly = _monthly_top(sub, label, score, thr)
    monthly_base = _monthly_stats(sub, label)
    out.update({
        "positives": int(sub[label].sum()),
        "base_rate": round(base, 4),
        "auc": None if auc is None else round(auc, 4),
        "top_threshold": round(thr, 4),
        "top_n": int(len(top)),
        "top_precision": None if top_prec is None else round(top_prec, 4),
        "top_lift": None if lift is None else round(lift, 2),
        "layers": [round(float(v), 4) for v in layer],
        "monotonic": mono,
        "monthly": monthly,
        "monthly_base": monthly_base,
        "calibration": calib,
    })
    out["verdict"] = _verdict(out, base)
    return out


def _verdict(m: Dict[str, Any], base: float) -> str:
    """可用性分级: 先看绝对命中率是否够高, 再看排序与稳定."""
    top = m.get("top_precision") or 0.0
    auc = m.get("auc") or 0.0
    monthly = m.get("monthly") or {}
    stable = (monthly.get("min") or 0.0) >= 0.5 * top if top else False
    if auc >= 0.60 and top >= max(0.25, 2 * base) and m.get("monotonic") and stable:
        return "可直接用"
    if auc >= 0.55 and top >= max(0.15, 1.3 * base):
        return "需再筛"
    return "仅参考"


def _eval_events(panel: pd.DataFrame, events: pd.DataFrame, label: str) -> Dict[str, Any]:
    """二值事件信号: 只看触发行的绝对命中率与对照基准率."""
    sub = panel.merge(events[["trade_date", "concept_code"]].drop_duplicates()
                      .assign(is_event=1),
                      on=["trade_date", "concept_code"], how="left")
    sub["is_event"] = sub["is_event"].fillna(0).astype(int)
    ev = sub[sub["is_event"] == 1].dropna(subset=[label])
    base = float(sub.dropna(subset=[label])[label].mean())
    if ev.empty:
        return {"events": 0, "verdict": "无有效样本"}
    prec = float(ev[label].mean())
    monthly = _monthly_stats(ev, label, min_rows=5)
    out = {
        "events": int(len(ev)),
        "event_days": int(ev["trade_date"].nunique()),
        "positives": int(ev[label].sum()),
        "base_rate": round(base, 4),
        "precision": round(prec, 4),
        "lift": round(prec / base, 2) if base else None,
        "monthly": monthly,
    }
    out["verdict"] = ("可直接用" if prec >= max(0.30, 2 * base)
                      else "需再筛" if prec >= max(0.20, 1.3 * base)
                      else "仅参考")
    return out


def _q2_block() -> Dict[str, Any]:
    """Q2 分布模型: 直接读模型的 holdout 指标, 不用二值 AUC 代替.

    11 档下读 `rotation_model_registry`（当前口径的 active 模型），
    六档沿用旧的 R5.3 报告文件——之前统一读旧文件, 11 档下会把
    六类模型的数字当成本口径展示。
    """
    if is_hmm():
        rows = execute_query(
            """
            SELECT model_version, label_version, horizon, metrics
            FROM rotation_model_registry
            WHERE model_type = 'state_dist' AND status = 'active'
              AND model_version LIKE 'hmm11%'
            ORDER BY horizon
            """)
        if not rows:
            return {"ok": False, "message": "缺少 11 档 Q2 模型注册记录"}
        out: Dict[str, Any] = {"ok": True, "state_version": STATE_VERSION,
                               "signal": "hmm11 Q2 分布模型", "type": "11 类分布",
                               "horizons": {}}
        for r in rows:
            m = r.get("metrics") or {}
            ho = m.get("holdout") or {}
            mod = ho.get("model") or {}
            pri = ho.get("prior") or {}
            out["horizons"][str(r["horizon"])] = {
                "version": r["model_version"],
                "holdout_rows": mod.get("rows"),
                "log_loss": mod.get("log_loss"),
                "top1": mod.get("top1"),
                "top2": mod.get("top2"),
                "ece": mod.get("ece"),
                "prior_log_loss": pri.get("log_loss"),
                "prior_top1": pri.get("top1"),
                "gate": m.get("gate"),
                "gate_criteria": m.get("gate_criteria"),
            }
        out["verdict"] = ("holdout 优于先验, 已过 gate"
                          if all((v or {}).get("gate")
                                 for v in out["horizons"].values())
                          else "holdout 优于先验, 未过 gate")
        return out
    path = ROOT / "data" / "r5_3_state_model.json"
    if not path.exists():
        return {"ok": False, "message": "缺少 R5.3 模型报告"}
    rep = json.loads(path.read_text(encoding="utf-8"))
    out = {"ok": bool(rep.get("ok")), "signal": "state_v2_20261113",
           "type": "六类分布", "horizons": {}}
    for h, item in (rep.get("horizons") or {}).items():
        out["horizons"][h] = {
            "version": item.get("version"),
            "holdout_rows": item.get("test_rows"),
            "log_loss": (item.get("model_metrics") or {}).get("log_loss"),
            "top1": (item.get("model_metrics") or {}).get("top1"),
            "top2": (item.get("model_metrics") or {}).get("top2"),
            "ece": (item.get("model_metrics") or {}).get("ece"),
            "prior_log_loss": (item.get("prior") or {}).get("log_loss"),
            "prior_top1": (item.get("prior") or {}).get("top1"),
            "gate": item.get("gate"),
            "gate_criteria": item.get("gate_criteria"),
        }
    out["verdict"] = "holdout 优于先验, 未过 gate"
    return out


def _merge(panel: pd.DataFrame, sig: pd.DataFrame, label_df: pd.DataFrame,
           value_col: str = "value", rename: str = "score") -> pd.DataFrame:
    df = panel[["trade_date", "concept_code", "stage"]].merge(
        sig[["trade_date", "concept_code", value_col]].rename(
            columns={value_col: rename}),
        on=["trade_date", "concept_code"], how="inner")
    if label_df is not None and not label_df.empty:
        df = df.merge(label_df, on=["trade_date", "concept_code"], how="left")
    return df


# ============================================================
# 数据使用审计
# ============================================================
DRAGON_TABLES = (
    "dragon_limit_attempt_daily",
    "dragon_limit_intraday_daily",
    "dragon_lhb_daily",
    "dragon_margin_daily",
    "dragon_block_trade_daily",
    "dragon_northbound_daily",
)


def _data_usage() -> List[Dict[str, Any]]:
    """看新增数据是否只在采集层出现, 业务层尚未消费."""
    files = [p for p in (ROOT / "services").rglob("*.py")
             if "collection" not in p.parts]
    texts = {p: p.read_text(encoding="utf-8", errors="ignore") for p in files}
    out: List[Dict[str, Any]] = []
    for table in DRAGON_TABLES:
        cols = [r["column_name"] for r in execute_query(
            "SELECT column_name FROM information_schema.columns "
            "WHERE table_name = %s ORDER BY ordinal_position", (table,))]
        hit_files = [str(p.relative_to(ROOT)) for p, t in texts.items() if table in t]
        used_cols = [c for c in cols
                     if any(c in t for t in texts.values()) and c not in
                     ("trade_date", "stock_code", "created_at", "id")]
        out.append({
            "table": table,
            "columns": len(cols),
            "service_files": hit_files,
            "used_columns": used_cols,
            "unused_columns": [c for c in cols if c not in used_cols
                               and c not in ("trade_date", "stock_code",
                                             "created_at", "id")],
        })
    return out


# ============================================================
# 逐行
# ============================================================
def _run_window(panel: pd.DataFrame, close: pd.DataFrame,
                start: str, end: str, with_audits: bool) -> Dict[str, Any]:
    fwd3 = _fwd_excess(close, 3)
    fwd3["label"] = (fwd3["excess"] > 0).astype(int)
    dd = _drawdown_label(close)
    start3 = _stage_label(panel, STARTED, 3, exclude_current=True)
    ebb3 = _stage_label(panel, ("ebb",), 3, exclude_current=True)
    burst3 = _burst_label(panel)
    rows: Dict[str, Any] = {}

    # Q3a 当期启动: E1 事件行 vs 未来 5 日启动
    q3a_key = primary_key("Q3a")
    q3a = _load_signal(q3a_key, start, end) if q3a_key else pd.DataFrame()
    if not q3a.empty:
        start5 = _stage_label(panel, STARTED, 5)
        p5 = panel[["trade_date", "concept_code", "stage"]].merge(
            start5, on=["trade_date", "concept_code"], how="left")
        rows["Q3a"] = {
            "signal": q3a_key,
            "target": ("next5_rise_rank" if is_hmm()
                       else "next5_enter_ferment_or_advance"),
            **_eval_events(p5, q3a, "label"),
        }

    # 连续行: 一律按注册表主口径取信号键, 避免体检与页面口径分叉
    specs = [
        ("Q3b", "signal", primary_key("Q3b"), start3, True),
        ("Q4a", "signal", primary_key("Q4a"), dd[["trade_date", "concept_code", "label"]], False),
        ("Q4b", "signal", primary_key("Q4b"), ebb3, True),
        ("Q4c", "signal", primary_key("Q4c"), dd[["trade_date", "concept_code", "label"]], True),
        ("Q5c", "signal", primary_key("Q5c"), burst3, True),
        ("Q7", "signal", primary_key("Q7"), fwd3[["trade_date", "concept_code", "label"]], False),
    ]
    for name, kind, key, label_df, is_prob in specs:
        if not key or label_df is None or label_df.empty:
            continue
        sig = _load_signal(key, start, end)
        if sig.empty:
            continue
        df = _merge(panel, sig, label_df)
        rows[name] = {
            "signal": key,
            "rows": int(len(df)),
            "days": int(df["trade_date"].nunique()) if len(df) else 0,
            **_eval_continuous(df, "score", "label", prob=is_prob),
        }

    # Q5a 截面强度
    st = _load_strength(start, end)
    if not st.empty:
        df = _merge(panel, st, fwd3[["trade_date", "concept_code", "label"]],
                    value_col="strength_pct")
        rows["Q5a"] = {
            "signal": "strength_pct", "rows": int(len(df)),
            "days": int(df["trade_date"].nunique()) if len(df) else 0,
            **_eval_continuous(df, "score", "label"),
        }

    # Q8 判断标记: 读 Q8 v2 主口径 (decision_tag_v2), 只看分布与覆盖
    q8_rows = execute_query(
        """
        SELECT trade_date::text AS trade_date, decision_tag_v2 AS tag
        FROM rotation_score_daily
        WHERE trade_date BETWEEN %s AND %s AND decision_tag_v2 IS NOT NULL
        """, (start, end))
    q8 = pd.DataFrame.from_records(q8_rows)
    if not q8.empty:
        q8["trade_date"] = q8["trade_date"].astype(str).str[:10]
        dist = q8["tag"].fillna("空").value_counts(normalize=True)
        rows["Q8"] = {
            "signal": "q8_rule_decision_v2", "rows": int(len(q8)),
            "days": int(q8["trade_date"].nunique()),
            "dist": {str(k): round(float(v), 4) for k, v in dist.items()},
            "verdict": "已切页面 v2",
        }
    else:
        q8 = _load_signal("q8_q5b_flag", start, end)
        if not q8.empty:
            dist = q8["value_text"].fillna("空").value_counts(normalize=True)
            rows["Q8"] = {
                "signal": "q8_q5b_flag", "rows": int(len(q8)),
                "days": int(q8["trade_date"].nunique()),
                "dist": {str(k): round(float(v), 4) for k, v in dist.items()},
                "verdict": "仅展示",
            }

    if with_audits:
        rows["Q2"] = _q2_block()
        try:
            rows["Q0"] = audit_market_xsec_row(start, end)
        except Exception as exc:  # 只读体检, 单行失败不阻断其他行
            rows["Q0"] = {"ok": False, "message": str(exc)}
        try:
            rows["Q1"] = audit_stage_row(start, end)
        except Exception as exc:  # 只读体检, 单行失败不阻断其他行
            rows["Q1"] = {"ok": False, "message": str(exc)}
        try:
            rows["Q5b"] = audit_day_row(start, end)
        except Exception as exc:
            rows["Q5b"] = {"ok": False, "message": str(exc)}
        try:
            rows["Q6"] = audit_event_row(start, end)
        except Exception as exc:
            rows["Q6"] = {"ok": False, "message": str(exc)}
    return rows


def _summarize(rows: Dict[str, Any]) -> List[Dict[str, Any]]:
    out: List[Dict[str, Any]] = []
    for name, r in rows.items():
        if not isinstance(r, dict) or r.get("ok") is False:
            continue
        if name == "Q1":
            ev = r.get("event") or {}
            out.append({
                "row": name, "signal": STATE_MAIN, "days": (r.get("coverage") or {}).get("dates"),
                "base_rate": None, "auc": None, "top_precision": ev.get("rate"),
                "top_lift": None, "monotonic": None,
                "monthly_min": None, "verdict": "见明细",
            })
            continue
        if name == "Q2":
            h3 = (r.get("horizons") or {}).get("3") or {}
            out.append({
                "row": name, "signal": r.get("signal"),
                "days": None, "base_rate": None, "auc": None,
                "top_precision": h3.get("top1"), "top_lift": None,
                "monotonic": None, "monthly_min": None,
                "verdict": ("holdout 过 gate" if h3.get("gate")
                            else "holdout 有增量, 未过 gate"),
            })
            continue
        if name == "Q0":
            ret = r.get("return") or {}
            warm = ret.get("warm") or {}
            out.append({
                "row": name, "signal": "market_xsec",
                "days": (r.get("coverage") or {}).get("dates"),
                "base_rate": None, "auc": None,
                "top_precision": None, "top_lift": None,
                "monotonic": None, "monthly_min": None,
                "verdict": "见明细",
                "warm_f3": warm.get("f3"),
            })
            continue
        if name == "Q5b":
            out.append({
                "row": name, "signal": "q5b_rule_day_strength",
                "days": (r.get("coverage") or {}).get("days"),
                "base_rate": None, "auc": None,
                "top_precision": None, "top_lift": None,
                "monotonic": (r.get("monotonic") or {}).get("score_mean"),
                "monthly_min": None,
                "verdict": "见明细",
            })
            continue
        if name == "Q6":
            lead = (r.get("lead") or {})
            inc = (r.get("increment") or {})
            e1 = inc.get("E1") or {}
            out.append({
                "row": name, "signal": PRODUCTION_EVENT_VERSION, "days": None,
                "base_rate": e1.get("mig_ctrl"), "auc": None,
                "top_precision": e1.get("mig_event"), "top_lift": None,
                "monotonic": None, "monthly_min": None,
                "verdict": "见明细",
            })
            continue
        monthly = r.get("monthly") or {}
        out.append({
            "row": name, "signal": r.get("signal"),
            "days": r.get("days"),
            "base_rate": r.get("base_rate"),
            "auc": r.get("auc"),
            "top_precision": r.get("top_precision", r.get("precision")),
            "top_lift": r.get("top_lift", r.get("lift")),
            "monotonic": r.get("monotonic"),
            "monthly_min": monthly.get("min"),
            "verdict": r.get("verdict"),
        })
    out.sort(key=lambda x: x["row"])
    return out


def main() -> None:
    parser = argparse.ArgumentParser(description="P0 逐行体检")
    parser.add_argument("--start", default=FULL_START)
    parser.add_argument("--end", default=None)
    parser.add_argument("--report", default="data/p0_row_healthcheck.json")
    args = parser.parse_args()

    end = args.end or _latest_date()
    close = _load_close(args.start, end)
    panel = _load_panel(args.start, end)
    if close.empty or panel.empty:
        print(json.dumps({"ok": False, "message": "行情或状态数据为空"},
                         ensure_ascii=False))
        return

    full = _run_window(panel, close, args.start, end, with_audits=True)
    strict = _run_window(panel, close, STRICT_START, end, with_audits=False)

    result = {
        "ok": True,
        "start": args.start, "strict_start": STRICT_START, "end": end,
        "criteria": {
            "top_q": TOP_Q,
            "可直接用": "AUC>=0.60 且 顶部绝对命中率>=max(25%, 2x基准率) 且 分层单调 且 月度最低>=0.5x顶部命中率",
            "需再筛": "AUC>=0.55 且 顶部绝对命中率>=max(15%, 1.3x基准率)",
            "drawdown": f"{DRAWDOWN_HORIZON} 日内最大回撤 <= {DRAWDOWN_THRESHOLD}",
            "说明": "分级只用于排序优先级, 不是硬门槛; 绝对命中率越高越好",
        },
        "full": {"rows": full, "summary": _summarize(full)},
        "strict": {"rows": strict, "summary": _summarize(strict)},
        "data_usage": _data_usage(),
    }
    path = ROOT / args.report
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(result, ensure_ascii=False, indent=2, default=str),
                    encoding="utf-8")

    print(f"P0 体检完成: {args.start} ~ {end} (strict {STRICT_START} 起)")
    print(f"报告: {path}")

    def _fmt(value: Any, digits: int) -> str:
        return "-" if value is None else f"{float(value):.{digits}f}"

    for tag in ("full", "strict"):
        print(f"\n[{tag}]")
        print(f"{'行':<12}{'信号':<24}{'AUC':>7}{'基准':>7}{'顶部命中':>8}"
              f"{'倍数':>6}{'月最低':>7}  判定")
        for r in result[tag]["summary"]:
            print(f"{r['row']:<12}{str(r['signal']):<24}"
                  f"{_fmt(r['auc'], 3):>7}{_fmt(r['base_rate'], 3):>7}"
                  f"{_fmt(r['top_precision'], 3):>8}{_fmt(r['top_lift'], 2):>6}"
                  f"{_fmt(r['monthly_min'], 3):>7}  {r['verdict']}")


if __name__ == "__main__":
    main()
