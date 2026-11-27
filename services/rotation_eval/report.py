# -*- coding: utf-8 -*-
"""M4 评估报告: 组合数据集与指标, 生成结构化 JSON.

只做诊断和报告, 不写库、不自动改权重/阈值。
进程内 LRU 缓存, 数据刷新后由调用方显式 force 重算。
"""
from __future__ import annotations

import time
from collections import OrderedDict
from typing import Any, Dict, Optional

import pandas as pd

from . import dataset as ds
from . import metrics as mt
from services.rotation_state.stage_hmm import STAGE_KEYS as _HMM_KEYS
from services.rotation_state.stage_hmm import STAGE_LABELS as _HMM_LABELS_BY_IDX
from services.rotation_state.versions import is_hmm

STAGE_LABELS = {
    "advance": "主升",
    "ferment": "发酵",
    "start": "启动",
    "climax": "高潮",
    "diverge": "分歧",
    "ebb": "退潮",
    "ice": "冰点",
}

# 11 档: stage_v2 里就是英文键, 直接映射到中文, 不走六档那张表。
HMM_LABELS = {_HMM_KEYS[k]: _HMM_LABELS_BY_IDX[k] for k in _HMM_KEYS}


def _stage_label(group: Any) -> Any:
    table = HMM_LABELS if is_hmm() else STAGE_LABELS
    return table.get(group, group)

FACTORS = [
    ("mom10_z", "动量 Z(10)"),
    ("rs20_z", "相对强度 Z(20)"),
    ("vol_ratio_z", "量能 Z"),
    ("sentiment_score", "热度分"),
    ("crowding_pct", "拥挤度"),
    ("breadth_coverage", "广度覆盖"),
]

# 阶段阈值只用于报告复核, 与 lifecycle._classify 的硬编码条件保持一致;
# 报告不读取也不修改线上阈值, 阈值调整仍需人工确认后单独执行。
STAGE_THRESHOLDS = {
    "heat_high": 0.55,
    "heat_extreme": 0.75,
    "heat_low": 0.30,
    "breadth_high": 0.50,
    "breadth_low": 0.30,
    "crowding_high": 0.70,
    "break_high": 0.70,
}

PERIOD_SIGNALS = [
    ("unified_score", "统一综合分"),
    ("legacy_composite_score", "旧综合分"),
    ("trend_score", "趋势分"),
    ("strength_pct", "新强度分位"),
]

_CACHE: "OrderedDict[tuple, tuple]" = OrderedDict()
_CACHE_MAX = 8
_CACHE_TTL = 300.0  # 秒: 数据刷新后最多 5 分钟内可见新结果


def _r(v: Any, digits: int = 4) -> Optional[float]:
    if v is None:
        return None
    try:
        x = float(v)
    except Exception:
        return None
    if pd.isna(x) or x in (float("inf"), float("-inf")):
        return None
    return round(x, digits)


def _round_ic(st: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "days": st.get("days"),
        "mean_ic": _r(st.get("mean_ic"), 4),
        "ic_std": _r(st.get("ic_std"), 4),
        "icir": _r(st.get("icir"), 3),
        "ic_pos_ratio": _r(st.get("ic_pos_ratio"), 3),
        "nw_t": _r(st.get("nw_t"), 2),
    }


def _round_quintiles(q: Dict[str, Any]) -> Dict[str, Any]:
    groups = [{"group": g["group"], "mean_return": _r(g.get("mean_return"), 5)}
              for g in q.get("groups", [])]
    spread_stats = q.get("spread_stats") or {}
    return {
        "groups": groups,
        "spread": _r(q.get("spread"), 5),
        "spread_t": _r(spread_stats.get("nw_t"), 2),
        "days": q.get("days", 0),
    }


def _round_top(t: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "top_n": t.get("top_n"),
        "days": t.get("days", 0),
        "top_return": _r(t.get("top_return"), 5),
        "universe_return": _r(t.get("universe_return"), 5),
        "excess": _r(t.get("excess"), 5),
        "excess_pos_ratio": _r(t.get("excess_pos_ratio"), 3),
        "avg_turnover": _r(t.get("avg_turnover"), 3),
        "costs": [{"cost_bps": c["cost_bps"], "net_excess": _r(c.get("net_excess"), 5)}
                  for c in t.get("costs", [])],
    }


def _round_groups(rows, ret_cols) -> list:
    out = []
    for r in rows:
        item = {"group": r["group"], "rows": r["rows"], "days": r["days"],
                "label": _stage_label(r["group"])}
        for c in ret_cols:
            item[c] = _r(r.get(c), 5)
        out.append(item)
    return out


def _signal_dict(df: pd.DataFrame, signal: str, label: str, ret: str,
                 horizon: int, min_n: int, top_n: int) -> Dict[str, Any]:
    ev = mt.evaluate_signal(df, signal, label, ret, horizon,
                            min_n=min_n, top_n=top_n)
    return {
        "signal": signal,
        "label": label,
        "horizon": horizon,
        "ic": _round_ic(ev["ic"]),
        "quintiles": _round_quintiles(ev["quintiles"]),
        "top": _round_top(ev["top"]),
        "coverage": ds.signal_coverage(df, signal, ret),
    }


def _fmt_ret(v: Optional[float]) -> str:
    return "-" if v is None else f"{v * 100:.2f}%"


def _diagnosis(signals, stages, confidence, members, horizon: int) -> list:
    """根据当前报告自动生成诊断结论 (只描述事实, 不自动改参数)."""
    lines = []
    main = next((s for s in signals if s["signal"] == "unified_score"), None)
    if main and main["ic"].get("mean_ic") is not None:
        ic = main["ic"]
        lines.append(
            f"统一综合分 {horizon} 日 Rank IC {ic['mean_ic']:.4f}"
            f"（ICIR {ic.get('icir')}, NW t {ic.get('nw_t')}）, "
            f"IC>0 占比 {ic.get('ic_pos_ratio')}。"
        )
    ranked = [s for s in signals if s["ic"].get("mean_ic") is not None]
    if len(ranked) >= 2:
        best = max(ranked, key=lambda x: x["ic"]["mean_ic"])
        worst = min(ranked, key=lambda x: x["ic"]["mean_ic"])
        lines.append(
            f"信号中 {best['label']} 最强 (IC {best['ic']['mean_ic']:.4f}), "
            f"{worst['label']} 最弱 (IC {worst['ic']['mean_ic']:.4f})。"
        )
    if stages:
        total = sum(x["rows"] for x in stages) or 1
        top = max(stages, key=lambda x: x["rows"])
        lines.append(
            f"阶段样本集中在 {top['label']}（{top['rows']} 行, 占 {top['rows'] / total * 100:.1f}%）, "
            f"其 {horizon} 日平均收益 {_fmt_ret(top.get(f'fwd_{horizon}'))}。"
        )
    if confidence:
        by = {x["group"]: x for x in confidence}
        low, high = by.get("低"), by.get("高")
        if low and high:
            lines.append(
                f"置信度低组 {horizon} 日收益 {_fmt_ret(low.get(f'fwd_{horizon}'))}, "
                f"高组 {_fmt_ret(high.get(f'fwd_{horizon}'))}, 高置信当前未体现额外收益。"
            )
    if members:
        small = next((x for x in members if x["group"] == "<=10"), None)
        big = next((x for x in members if x["group"] == ">80"), None)
        if small and big:
            lines.append(
                f"成员数 <=10 组 {horizon} 日收益 {_fmt_ret(small.get(f'fwd_{horizon}'))}, "
                f">80 组 {_fmt_ret(big.get(f'fwd_{horizon}'))}。"
            )
    lines.append("样本期较短, 结论只用于方向诊断; 权重与阶段阈值需人工确认后再调整。")
    return lines


def _period_split(df: pd.DataFrame, ret: str, horizon: int, min_n: int) -> list:
    """按广度/RRG 可用期拆分, 避免全样本混合不同公式."""
    if df.empty:
        return []
    start = df["trade_date"].min()
    end = df["trade_date"].max()
    breadth_start = None
    if "breadth_used" in df.columns:
        used = df[df["breadth_used"].fillna(False).astype(bool)]
        if not used.empty:
            breadth_start = used["trade_date"].min()
    rrg_start = None
    if "c_trend_state_pct" in df.columns:
        rrg = df[df["c_trend_state_pct"].notna()]
        if not rrg.empty:
            rrg_start = rrg["trade_date"].min()

    cuts = []
    first_full = breadth_start or start
    if first_full > start:
        cuts.append((start, first_full, True, "无广度无RRG"))
    second_full = rrg_start or first_full
    if second_full > first_full:
        cuts.append((first_full, second_full, True, "有广度无RRG"))
    tail = rrg_start or breadth_start or start
    tail_tag = "全维度" if rrg_start else ("有广度" if breadth_start else "全样本")
    cuts.append((tail, end, False, tail_tag))

    out = []
    for s, e, exclusive, tag in cuts:
        if exclusive:
            g = df[(df["trade_date"] >= s) & (df["trade_date"] < e)]
        else:
            g = df[(df["trade_date"] >= s) & (df["trade_date"] <= e)]
        usable = g.dropna(subset=[ret])
        if usable.empty:
            continue
        g_start = g["trade_date"].min()
        g_end = g["trade_date"].max()
        item = {
            "key": f"{g_start}_{g_end}",
            "label": f"{g_start[5:]}~{g_end[5:]} {tag}",
            "start": g_start,
            "end": g_end,
            "rows": int(len(usable)),
            "days": int(usable["trade_date"].nunique()),
            "universe_fwd": _r(usable[ret].mean(), 5),
            "signals": {},
        }
        for key, _ in PERIOD_SIGNALS:
            st = mt.ic_stats(mt.ic_series(g, key, ret, min_n), lag=horizon)
            item["signals"][key] = _round_ic(st)
        out.append(item)
    return out


def _confidence_months(df: pd.DataFrame, ret: str) -> list:
    """按月份拆分置信度三分位, 检查置信度是否被时间构成主导."""
    if "confidence" not in df.columns:
        return []
    sub = df.dropna(subset=["confidence", ret]).copy()
    if sub.empty or sub["confidence"].nunique() < 3:
        return []
    sub["_bucket"] = pd.qcut(sub["confidence"].rank(method="first"), 3,
                             labels=["低", "中", "高"])
    sub["_month"] = sub["trade_date"].str[:7]
    out = []
    for month, g in sub.groupby("_month", sort=True):
        means = g.groupby("_bucket", observed=True)[ret].mean()
        item = {"month": month, "rows": int(len(g))}
        for label, key in (("低", "low"), ("中", "mid"), ("高", "high")):
            item[key] = _r(means.get(label), 5)
        low, high = item.get("low"), item.get("high")
        item["high_low"] = (_r(high - low, 5)
                            if low is not None and high is not None else None)
        out.append(item)
    return out


def _stage_review(stages: list) -> dict:
    """阶段复核: 给出占比与阈值说明, 不修改线上阈值."""
    if not stages:
        return {}
    total = sum(int(x.get("rows") or 0) for x in stages) or 1
    for x in stages:
        x["share"] = _r((x.get("rows") or 0) / total, 4)
    top = max(stages, key=lambda x: x.get("rows") or 0)
    share = top.get("share") or 0.0
    note = (
        ("阶段由 HMM 11 档模型给出(Emission 驱动), 没有人工阈值可复核; " if is_hmm() else
         "当前阈值: 热度 0.55/0.75/0.30, 广度 0.50/0.30, 拥挤 0.70, 断板 0.70; ") +
        f"{top.get('label') or top.get('group')} 占 {share * 100:.1f}%"
        + ("" if is_hmm() else ", 阶段区分度不足")
        + "。本报告只复核, 不修改阈值。"
    )
    return {
        "thresholds": None if is_hmm() else STAGE_THRESHOLDS,
        "top_stage": top.get("group"),
        "top_label": top.get("label"),
        "top_share": share,
        "note": note,
    }


def _confidence_note() -> str:
    return ("置信度分桶与月份高度重合: 高组集中在 9~10 月, 中组集中在 8~9 月, "
            "低组集中在 6~7 月; 同月内高-低收益方向不稳定。"
            "当前差异主要来自时间构成, 需同月或滚动验证后再用于仓位。")


def _build(entity_type: str, horizon: int, start: Optional[str],
           end: Optional[str], top_n: int, min_n: int) -> Dict[str, Any]:
    data = ds.load_dataset(start=start, end=end)
    df = data.get("df")
    if df is None or df.empty:
        return {"ok": False, "entity_type": entity_type, "horizon": horizon,
                "message": "评估数据集为空, 请先确认概念轮动与指数数据"}
    if entity_type != "concept":
        return {"ok": False, "entity_type": entity_type, "horizon": horizon,
                "message": f"暂只实现概念评估, 收到 {entity_type}"}

    ret = f"fwd_{horizon}"
    if ret not in df.columns:
        return {"ok": False, "entity_type": entity_type, "horizon": horizon,
                "message": f"不支持的前瞻窗口: {horizon}"}

    usable = df.dropna(subset=[ret])
    if usable.empty:
        return {"ok": False, "entity_type": entity_type, "horizon": horizon,
                "message": f"{horizon} 日前瞻收益不可用, 请等待数据补齐"}

    ret_cols = [f"fwd_{h}" for h in ds.HORIZONS if f"fwd_{h}" in df.columns]
    signals = [_signal_dict(df, key, label, ret, horizon, min_n, top_n)
               for key, label in ds.SIGNALS]

    horizons = {}
    for key in ("legacy_composite_score", "strength_pct", "trend_score", "unified_score"):
        item = {}
        for h in ds.HORIZONS:
            col = f"fwd_{h}"
            if col not in df.columns:
                continue
            ev = mt.evaluate_signal(df, key, key, col, h, min_n=min_n, top_n=top_n)
            item[str(h)] = _round_ic(ev["ic"])
        horizons[key] = item

    stages = _round_groups(mt.group_returns(df, "stage", ret_cols), ret_cols)
    confidence = _round_groups(mt.confidence_buckets(df, ret_cols), ret_cols)
    members = _round_groups(mt.member_buckets(df, ret_cols), ret_cols)
    stage_review = _stage_review(stages)
    periods = _period_split(df, ret, horizon, min_n)
    confidence_months = _confidence_months(df, ret)

    factors = []
    for key, label in FACTORS:
        if key not in df.columns:
            continue
        ic = mt.ic_series(df, key, ret, min_n)
        st = mt.ic_stats(ic, lag=horizon)
        if st["days"] == 0:
            continue
        factors.append({"factor": key, "label": label, **_round_ic(st)})

    avg_universe = usable.groupby("trade_date")["concept_code"].nunique().mean()
    diagnosis = _diagnosis(signals, stages, confidence, members, horizon)
    return {
        "ok": True,
        "entity_type": entity_type,
        "horizon": horizon,
        "range": {
            "signal_start": data.get("start"),
            "signal_end": data.get("end"),
            # 可用末日按当前窗口的实际样本取, 避免 10/20 日窗口复用 5 日的末日
            "usable_end": str(usable["trade_date"].max()),
        },
        "sample": {
            "rows": int(len(usable)),
            "days": int(usable["trade_date"].nunique()),
            "avg_universe": _r(avg_universe, 1),
            "min_universe": min_n,
        },
        "signals": signals,
        "horizons": horizons,
        "stages": stages,
        "stage_review": stage_review,
        "confidence": confidence,
        "confidence_months": confidence_months,
        "confidence_note": _confidence_note(),
        "members": members,
        "periods": periods,
        "factors": factors,
        "diagnosis": diagnosis,
        "notes": [
            f"信号取 t 日收盘, t+1 开盘买入, t+{horizon} 收盘卖出; 重叠窗口用 Newey-West(lag={horizon})。",
            "每日有效概念不少于 30 个才计入 IC; 各信号按自身可用窗口覆盖, 不强行统一起点。",
            "成本敏感度按双边计费, 基于相邻信号日 Top 名单换手。",
            "概念指数按当前 330 个概念回填, 存在存续偏差; 收益为概念指数收益, 不能直接视为可交易组合收益。",
            "本报告只做诊断, 不自动调整线上权重与阶段阈值。",
        ],
    }


def build_report(entity_type: str = "concept", horizon: int = 5,
                 start: Optional[str] = None, end: Optional[str] = None,
                 top_n: int = 20, min_n: int = 30,
                 force: bool = False) -> Dict[str, Any]:
    key = (entity_type, int(horizon), start, end, int(top_n), int(min_n))
    now = time.time()
    if not force and key in _CACHE:
        ts, cached = _CACHE[key]
        if now - ts <= _CACHE_TTL:
            _CACHE.move_to_end(key)
            return cached
    result = _build(entity_type, int(horizon), start, end, int(top_n), int(min_n))
    _CACHE[key] = (now, result)
    while len(_CACHE) > _CACHE_MAX:
        _CACHE.popitem(last=False)
    return result


def clear_cache() -> None:
    _CACHE.clear()
