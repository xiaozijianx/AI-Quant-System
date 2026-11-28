# -*- coding: utf-8 -*-
"""R5.2 转移先验评估: 先验 vs 保持当前状态 vs 均匀分布.

只读 v3 状态表; 先验按时间扩展窗口构建, 不使用未来转移:
- 次日先验只用 <= t-1 的已发生转移;
- 3 日先验只用 <= t-3 的已发生转移。
指标: 多分类 log-loss、Brier、top-1/top-2 准确率、ECE 校准误差。
"""
from __future__ import annotations

import json
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any, Dict, List

import numpy as np
import pandas as pd

from services.rotation.rotation_core import execute_query
from services.rotation_hub.state_card import ALPHABET as _ALPHABET, _bucket, _dist
from services.rotation_eval.eval_scope import state_source
from services.rotation_state.versions import is_hmm, MAIN as STATE_VERSION

# 口径决定字母表: 11 档用 HMM 的 11 个档位, 六档仍是原六阶段。
# 之前这里写死 `STAGES`, 11 档下"次日/3 日阶段分布"整张表都是空行。
STAGES = _ALPHABET


def _load(start: str, end: str) -> pd.DataFrame:
    rows = execute_query(
        f"""
        SELECT s.trade_date, s.entity_key AS concept_code,
               {('sv.stage' if is_hmm() else 's.stage')} AS stage,
               s.stage_days
        FROM {state_source('s')}
        WHERE s.entity_type = 'concept' AND s.trade_date BETWEEN %s AND %s
        ORDER BY s.entity_key, s.trade_date
        """, (start, end))
    df = pd.DataFrame.from_records(rows)
    if df.empty:
        return df
    df["trade_date"] = df["trade_date"].astype(str).str[:10]
    df["stage"] = df["stage"].astype(str)
    df["bucket"] = df["stage_days"].apply(_bucket)
    g = df.groupby("concept_code", sort=False)
    df["next1"] = g["stage"].shift(-1)
    df["next3"] = g["stage"].shift(-3)
    return df


def _transition_counts(df: pd.DataFrame, col: str) -> Dict[str, Counter]:
    out: Dict[str, Counter] = {}
    for r in df.dropna(subset=[col]).itertuples():
        key = (str(r.stage), str(r.bucket), str(getattr(r, col)))
        out.setdefault(str(r.trade_date), Counter())[key] += 1
    return out


def _accumulate(counter_b: Counter, counter_s: Counter, counter_g: Counter,
                source: Counter) -> None:
    for (stage, bucket, nxt), v in source.items():
        counter_b[(stage, bucket, nxt)] += v
        counter_s[(stage, nxt)] += v
        counter_g[nxt] += v


def _metrics(probs: List[Dict[str, float]], actual: List[str],
             current: List[str]) -> Dict[str, Any]:
    if not probs:
        return {"rows": 0}
    n = len(probs)
    logloss = 0.0
    brier = 0.0
    top1 = 0
    top2 = 0
    bins: Dict[int, List[tuple]] = defaultdict(list)
    for p, y, cur in zip(probs, actual, current):
        py = max(float(p.get(y, 0.0)), 1e-9)
        logloss += -np.log(py)
        brier += sum((float(p.get(s, 0.0)) - (1.0 if s == y else 0.0)) ** 2
                     for s in STAGES)
        order = sorted(STAGES, key=lambda s: p.get(s, 0.0), reverse=True)
        top1 += int(order[0] == y)
        top2 += int(y in order[:2])
        for s in STAGES:
            v = float(p.get(s, 0.0))
            bins[min(9, int(v * 10))].append((v, 1.0 if s == y else 0.0))
    ece = 0.0
    total = sum(len(v) for v in bins.values())
    for v in bins.values():
        if not v:
            continue
        avg_p = float(np.mean([x[0] for x in v]))
        avg_y = float(np.mean([x[1] for x in v]))
        ece += len(v) / total * abs(avg_p - avg_y)

    # 保持当前状态基线: 当前阶段 0.98, 其余均分 0.02
    p_persist = []
    for cur in current:
        p = {s: 0.004 for s in STAGES}
        p[cur] = 0.98
        p_persist.append(p)
    persist = _basic(p_persist, actual)
    uniform = {s: 1.0 / len(STAGES) for s in STAGES}
    uni = _basic([uniform] * n, actual)
    return {
        "rows": n,
        "prior": {"log_loss": round(float(logloss / n), 4),
                  "brier": round(float(brier / n), 4),
                  "top1": round(float(top1 / n), 4),
                  "top2": round(float(top2 / n), 4),
                  "ece": round(float(ece), 4)},
        "persistence": persist, "uniform": uni,
    }


def _basic(probs: List[Dict[str, float]], actual: List[str]) -> Dict[str, Any]:
    n = len(probs)
    logloss = 0.0
    brier = 0.0
    top1 = 0
    for p, y in zip(probs, actual):
        py = max(float(p.get(y, 0.0)), 1e-9)
        logloss += -np.log(py)
        brier += sum((float(p.get(s, 0.0)) - (1.0 if s == y else 0.0)) ** 2
                     for s in STAGES)
        top1 += int(max(STAGES, key=lambda s: p.get(s, 0.0)) == y)
    return {"log_loss": round(float(logloss / n), 4),
            "brier": round(float(brier / n), 4),
            "top1": round(float(top1 / n), 4)}


def evaluate(start: str = "2026-01-26", end: str = "2026-10-30",
             warmup: int = 20) -> Dict[str, Any]:
    df = _load(start, end)
    if df.empty:
        return {"ok": False, "message": "状态表为空"}
    dates = sorted(df["trade_date"].unique())
    tr1 = _transition_counts(df, "next1")
    tr3 = _transition_counts(df, "next3")

    c1b, c1s, c1g = Counter(), Counter(), Counter()
    c3b, c3s, c3g = Counter(), Counter(), Counter()
    ptr1 = ptr3 = 0
    samples = {1: [], 3: []}
    currents = {1: [], 3: []}
    actuals = {1: [], 3: []}
    date_logs = {1: defaultdict(list), 3: defaultdict(list)}

    for ti, t in enumerate(dates):
        while ptr1 <= ti - 1 and ptr1 < len(dates):
            _accumulate(c1b, c1s, c1g, tr1.get(dates[ptr1], Counter()))
            ptr1 += 1
        while ptr3 <= ti - 3 and ptr3 < len(dates):
            _accumulate(c3b, c3s, c3g, tr3.get(dates[ptr3], Counter()))
            ptr3 += 1
        if ti < warmup:
            continue
        sub = df[df["trade_date"] == t]
        for r in sub.itertuples():
            cur = str(r.stage)
            bucket = str(r.bucket)
            for h, cb, cs, cg, col in (
                    (1, c1b, c1s, c1g, "next1"),
                    (3, c3b, c3s, c3g, "next3")):
                y = getattr(r, col)
                if pd.isna(y):
                    continue
                p = _dist(cb, cs, cg, cur, bucket)
                samples[h].append(p)
                currents[h].append(cur)
                actuals[h].append(str(y))
                date_logs[h][t].append(-np.log(max(p.get(str(y), 0.0), 1e-9)))

    out: Dict[str, Any] = {
        "ok": True, "start": start, "end": end,
        "warmup_dates": warmup, "dates": len(dates), "rows": int(len(df)),
        "state_version": STATE_VERSION,
        "stages": list(STAGES),
        "by_horizon": {},
    }
    for h in (1, 3):
        m = _metrics(samples[h], actuals[h], currents[h])
        m["actual_stage_counts"] = dict(Counter(actuals[h]))
        m["predicted_top1_counts"] = dict(Counter(
            max(STAGES, key=lambda s: p.get(s, 0.0)) for p in samples[h]))
        # 每阶段实际占比与先验给出的平均概率
        per = {}
        for s in STAGES:
            idx = [i for i, y in enumerate(actuals[h]) if y == s]
            if not idx:
                continue
            per[s] = {
                "n": len(idx),
                "avg_p": round(float(np.mean([samples[h][i].get(s, 0.0)
                                               for i in idx])), 4),
                "top1_recall": round(float(np.mean([
                    int(max(STAGES, key=lambda x: samples[h][i].get(x, 0.0)) == s)
                    for i in idx])), 4),
            }
        m["per_stage"] = per
        dl = {d: float(np.mean(v)) for d, v in date_logs[h].items() if v}
        if dl:
            worst = sorted(dl.items(), key=lambda kv: kv[1], reverse=True)[:5]
            best = sorted(dl.items(), key=lambda kv: kv[1])[:5]
            m["worst_dates"] = [{"date": d, "log_loss": round(v, 4)} for d, v in worst]
            m["best_dates"] = [{"date": d, "log_loss": round(v, 4)} for d, v in best]
        out["by_horizon"][str(h)] = m

    p1 = out["by_horizon"]["1"]["prior"]
    per1 = out["by_horizon"]["1"]["persistence"]
    p3 = out["by_horizon"]["3"]["prior"]
    per3 = out["by_horizon"]["3"]["persistence"]
    out["conclusion"] = {
        "prior_beats_uniform_1d": bool(
            p1["log_loss"] < out["by_horizon"]["1"]["uniform"]["log_loss"]),
        "prior_beats_persistence_1d": bool(
            p1["log_loss"] < per1["log_loss"]),
        "prior_beats_uniform_3d": bool(
            p3["log_loss"] < out["by_horizon"]["3"]["uniform"]["log_loss"]),
        "prior_beats_persistence_3d": bool(
            p3["log_loss"] < per3["log_loss"]),
        "note": "先验只作为 fallback; 若劣于 persistence, 状态卡应优先保留当前状态并降低置信度",
    }
    return out


def save_report(payload: Dict[str, Any], path: str = None) -> str:
    target = Path(path) if path else (
        Path(__file__).resolve().parent.parent.parent
        / "data" / "r5_2_state_prior_eval.json")
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(json.dumps(payload, ensure_ascii=False, indent=2, default=str),
                      encoding="utf-8")
    return str(target)
