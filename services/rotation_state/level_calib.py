# -*- coding: utf-8 -*-
"""11 档下的"水平校准"（Q3b 走高 / Q4b 走低共用）。

问题（以 Q4b 为例）：模型给的 ``P(未来 3 日走低)`` 在全历史上是校准的
（预测 0.145 / 实际 0.155），但在 2026-09~11 的下跌段系统性偏低
（窗口内预测 0.183 / 实际 0.319）。原因是**同一档位的退化速度本身在变**
（高位横盘 0.21 → 0.53），不是特征缺失：把广度桶加进去做不出增量
（实测反而 h3 logloss −9.4%）。

做法：只调**水平**，不动**排序**——用最近 N 个"标签已实现"的交易日算
``mult = Σ实际 / Σ预测``，把模型概率整体乘上它。这样：
- 排序（AUC）不变，因为乘正数不改序；
- 水平随近期实际速度走，是因果的（标签 3 日后才知道，窗口截止到 d-3）；
- 完全可复算，数字进 evidence 与日志。

两个方向共用同一套代码，差别只在"起点集合 / 目标集合 / 比较方向"：

===========  ==================  ==================  ========
口径          起点(可算样本)      目标(标签成立)      方向
===========  ==================  ==================  ========
``q4b``      ``HMM_EBB_SRC``     ``HMM_WEAK``        rank 变小
``q3b``      ``HMM_START_SRC``   ``HMM_UP``          rank 变大
===========  ==================  ==================  ========

实测效果：Q4b 在 2026-09~11 上偏差 −0.135 → −0.047，logloss 0.645 → 0.613，
AUC 0.701 → 0.701；Q3b 见 ``docs/概念轮动-HMM11档替换计划-2026-11-25.md`` P6-11。
"""

from __future__ import annotations

import os
import threading
from typing import Any, Dict, Optional

import numpy as np
import pandas as pd

from services.rotation.rotation_core import execute_query
from services.rotation_state import state_roles
from services.rotation_state.stage_hmm import STAGE_KEYS as _KEYS
from services.rotation_state.stage_hmm import STAGE_LABELS as _LABELS
from services.rotation_state.versions import MAIN as STATE_VERSION
from services.rotation_state.versions import is_hmm

#: 校准用的最近交易日数（只统计标签已实现的日）
#: 15 日是在 2026-09~11 窗口上按「偏差 / logloss / AUC」三项同时挑的：
#: 10 日反应快但噪声大（AUC 掉到 0.687），30 日偏滞后（偏差只修到 −0.081）。
WINDOW_DAYS = 15
#: 乘数上下限：超出说明口径或数据出了问题，宁可不动也不放大
MULT_MIN, MULT_MAX = 0.5, 3.0
#: 样本太少时不动（例如冷启动第一周）
MIN_SAMPLES = 200
#: 标签需要 3 个交易日才能看到，取历史时再留 1 天缓冲
LABEL_LAG = 4

SPECS: Dict[str, Dict[str, Any]] = {
    "q4b": {
        "raw": "q4b_n3_ebb_raw",
        "sig": "q4b_n3_ebb",
        "src": state_roles.HMM_EBB_SRC,
        "tgt": state_roles.HMM_WEAK,
        "up": False,
        "label": "走低",
    },
    "q3b": {
        "raw": "q3b_n3_start_raw",
        "sig": "q3b_n3_start",
        "src": state_roles.HMM_START_SRC,
        "tgt": state_roles.HMM_UP,
        "up": True,
        "label": "走高",
    },
}

_CN2KEY = {_LABELS[k]: _KEYS[k] for k in _KEYS}
_RANK = state_roles.HMM_RANK
_CACHE: Dict[str, Dict[str, Any]] = {}
_LOCK = threading.Lock()
#: 回填时把整窗预测灌进来（逐日读表会让窗口早期没有"昨天的预测"可用）
_PRED: Dict[str, Optional[pd.DataFrame]] = {"q4b": None, "q3b": None}


def _spec(key: str) -> Dict[str, Any]:
    spec = SPECS.get(key)
    if spec is None:
        raise KeyError("未知的校准口径: %s" % key)
    return spec


def _signal_table() -> str:
    """写读哪张信号表：主口径写主表，影子进程才写后缀表。

    切换主口径后（2026-11-27）默认落 ``rotation_signal_daily``；
    旧实现按版本名拼后缀表，会让日更时的校准读不到当天的 raw 行。
    """
    shadow = os.getenv("ROTATION_SHADOW", "").strip().lower() in (
        "1", "true", "yes", "on")
    if shadow:
        return "rotation_signal_daily_%s" % STATE_VERSION
    return "rotation_signal_daily"


def prime_predictions(probs: Dict[str, Dict[str, Dict[str, float]]],
                      start: str, end: str) -> Dict[str, int]:
    """用一次 ``predict_range`` 的结果预置每个 (日期, 概念) 的原始概率。

    只影响回填路径；线上日更不调用它，照旧读信号表里昨天的落库 raw 值。
    返回 ``{"q4b": n, "q3b": n}``。
    """
    st = pd.DataFrame(execute_query(
        """
        SELECT trade_date::text AS d, entity_key AS code, state_name_stable AS nm
        FROM trade_rotation_state_hmm
        WHERE entity_type = 'concept'
          AND trade_date BETWEEN %s::date AND %s::date
        """, (start, end)))
    counts = {"q4b": 0, "q3b": 0}
    if st.empty:
        return counts
    st["d"] = st["d"].astype(str).str.slice(0, 10)
    st["nm"] = st["nm"].map(_CN2KEY).fillna(st["nm"])
    for key in ("q4b", "q3b"):
        fn = (state_roles.start_prob if _spec(key)["up"]
              else state_roles.ebb_prob)
        out = []
        for d, code, nm in zip(st["d"], st["code"], st["nm"]):
            p, _targets = fn(probs.get(d, {}).get(code, {}), nm)
            if p is not None:
                out.append((d, code, float(p)))
        _PRED[key] = (pd.DataFrame(out, columns=["d", "code", "p"])
                      if out else None)
        counts[key] = 0 if _PRED[key] is None else len(_PRED[key])
    return counts


def _load(days_before: int, date: str, key: str) -> pd.DataFrame:
    """取 date 之前若干自然日的「档位 + 已落库的原始预测」并算标签。"""
    spec = _spec(key)
    table = _signal_table()
    st = pd.DataFrame(execute_query(
        """
        SELECT trade_date::text AS d, entity_key AS code, state_name_stable AS nm
        FROM trade_rotation_state_hmm
        WHERE entity_type = 'concept'
          AND trade_date BETWEEN %s::date - %s AND %s::date
        """, (date, days_before, date)))
    if st.empty:
        return st
    pr = _PRED.get(key)
    if pr is not None and not pr.empty:
        pr = pr[pr["d"] <= str(date)[:10]].copy()
    else:
        # 只读**校准前**的原始概率; 老数据没有 raw 行时回落到已校准值(仍优于不动)
        pr = pd.DataFrame(execute_query(
            """
            SELECT trade_date::text AS d, entity_code AS code, value AS p
            FROM {t}
            WHERE signal_key = %s AND value IS NOT NULL
              AND trade_date BETWEEN %s::date - %s AND %s::date
            """.format(t=table), (spec["raw"], date, days_before, date)))
        if pr.empty:
            pr = pd.DataFrame(execute_query(
                """
                SELECT trade_date::text AS d, entity_code AS code, value AS p
                FROM {t}
                WHERE signal_key = %s AND value IS NOT NULL
                  AND trade_date BETWEEN %s::date - %s AND %s::date
                """.format(t=table), (spec["sig"], date, days_before, date)))
    if pr.empty:
        return st.iloc[0:0]
    for df in (st, pr):
        df["d"] = df["d"].astype(str).str.slice(0, 10)
    st["nm"] = st["nm"].map(_CN2KEY).fillna(st["nm"])
    st = st.sort_values(["code", "d"]).reset_index(drop=True)
    st["rank"] = st["nm"].map(_RANK)
    st["nm3"] = st.groupby("code")["nm"].shift(-3)
    st["rank3"] = st.groupby("code")["rank"].shift(-3)
    tgt, up = spec["tgt"], bool(spec["up"])
    st["y"] = [
        np.nan if not isinstance(a, str) or pd.isna(c) or pd.isna(b)
        else (1.0 if (a in tgt and ((c > b) if up else (c < b))) else 0.0)
        for a, b, c in zip(st["nm3"], st["rank"], st["rank3"])
    ]
    keep = st[st["nm"].isin(spec["src"])][["d", "code", "y"]]
    out = pr.merge(keep, on=["d", "code"], how="inner")
    out["p"] = pd.to_numeric(out["p"], errors="coerce")
    return out.dropna(subset=["p"])


def compute_mult(date: str, key: str = "q4b",
                 window: int = WINDOW_DAYS) -> Dict[str, Any]:
    """算 date 当日的水平乘数（只用 date 之前已实现标签的交易日）。"""
    _spec(key)
    date = str(date)[:10]
    ck = "%s|%s|%s" % (key, date, window)
    with _LOCK:
        if ck in _CACHE:
            return dict(_CACHE[ck])
    info: Dict[str, Any] = {"date": date, "key": key, "mult": 1.0, "n": 0,
                            "actual": None, "pred": None, "days": 0,
                            "applied": False, "reason": ""}
    if not is_hmm():
        info["reason"] = "非 11 档口径"
        _CACHE[ck] = dict(info)
        return info
    try:
        df = _load(60, date, key)
    except Exception as exc:                      # noqa: BLE001
        info["reason"] = "取数失败: %s" % exc
        _CACHE[ck] = dict(info)
        return info
    if df.empty:
        info["reason"] = "无历史样本"
        _CACHE[ck] = dict(info)
        return info
    known = df[df["y"].notna()]
    days = sorted(known["d"].unique())[-window:]
    if not days:
        info["reason"] = "无已实现标签"
        _CACHE[ck] = dict(info)
        return info
    sub = known[known["d"].isin(days)]
    n = int(len(sub))
    actual = float(sub["y"].mean()) if n else 0.0
    pred = float(sub["p"].mean()) if n else 0.0
    info.update({"n": n, "actual": round(actual, 4), "pred": round(pred, 4),
                 "days": len(days), "window": [days[0], days[-1]]})
    if n < MIN_SAMPLES or pred <= 1e-9:
        info["reason"] = "样本不足(%d<%d)" % (n, MIN_SAMPLES)
        _CACHE[ck] = dict(info)
        return info
    mult = actual / pred
    if not np.isfinite(mult):
        mult = 1.0
    mult = float(min(MULT_MAX, max(MULT_MIN, mult)))
    info["mult"] = round(mult, 4)
    info["applied"] = abs(mult - 1.0) > 1e-6
    info["reason"] = "ok"
    _CACHE[ck] = dict(info)
    return info


def latest_mult(date: str, key: str = "q4b") -> float:
    """给状态卡用的乘数（失败一律回落 1.0，不阻断主链路）。"""
    return float(compute_mult(date, key).get("mult") or 1.0)


def calibrate(p: Optional[float], mult: float) -> Optional[float]:
    if p is None or mult is None or abs(mult - 1.0) < 1e-9:
        return p
    return round(min(0.95, max(0.01, float(p) * float(mult))), 4)


def clear_cache() -> None:
    with _LOCK:
        _CACHE.clear()
