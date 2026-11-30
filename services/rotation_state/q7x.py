# -*- coding: utf-8 -*-
"""Q7 截面增量（影子）: 同档位内"谁更可能在未来 10 日上行迁移".

背景
----
现行机会轴 `_hmm_up10()` 是档位函数: 同一档位内所有概念取值完全相同, 因此在
"控制档位"之后没有排序能力。本模块用 HMM 的 17 个截面输入 + 卡片概率 + 当日
事件, 训练一个二分类器预测 `未来 10 日档位 rank 是否上升`, 得到同档位内可排序
的概率 `p_up10_xsec`。

边界（必须如实标注）
------------------
* 它只回答"是否上行迁移", **不回答"涨不涨"**: 样本外档位内 AUC 0.569
  (CI [0.546, 0.596]), 但同档位内前 30% vs 后 30% 的 5 日超额差 −0.02pp
  (CI [−0.13, +0.10]) —— 没有收益 edge, 不得用于收益类 gate。
* 高位静档（high_flat / high_stall）档位内 AUC < 0.5, 即截面特征在高位更像
  均值回复; 页面上按档位分别展示, 不平均掉。
* 影子层: 只写卡片列 `p_up10_xsec`, 不进注册表主口径、不改 Q7 定义。
"""
from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any, Dict, List, Optional

import numpy as np
import pandas as pd

from services.rotation.rotation_core import execute_query
from services.rotation_state.versions import STATE_VERSION
from services.rotation_state.state_roles import HMM_LADDER

MODEL_VERSION = "q7x_20261129"
#: 项目根目录(services/rotation_state/q7x.py 往上两层)。
#: 必须绝对化: 一键采集用 subprocess 跑 scripts/ 下的脚本, cwd 是 scripts/,
#: 相对路径会落到 scripts/data/ 下, 表现为「模型不存在」(2026-11-30 踩过)。
PROJECT_ROOT = Path(__file__).resolve().parents[2]
MODEL_PATH = str(PROJECT_ROOT / "data" / "models" / f"{MODEL_VERSION}.joblib")

#: HMM 的 17 个截面输入（trade_rotation_state_hmm.inputs 的键）
INPUT_KEYS = (
    "ppos", "ppos60", "ppos250", "rs20", "px_dev", "turn_q", "crowd",
    "lu_log", "lu_ratio5", "vol_ratio", "vp_bull", "vp_chg3", "hb_chg3",
    "dkx_gap", "brk_ratio", "dd_high20", "break_ratio",
)
#: 卡片上与"上行迁移"相关的当日概率/天数
CARD_KEYS = ("p_start_next3_primary", "p_drawdown_5d", "p_burst_3d",
             "stage_days", "strength_pct")
#: evt_v7 的 10 个事件（当日是否命中）
EVENT_TYPES = ("E1", "E2", "E3", "E4", "E5", "B0", "B1a", "B1b", "B2", "B3")
STAGE_FEATURES = tuple(f"st_{s}" for s in HMM_LADDER)

FEATURES: List[str] = list(INPUT_KEYS) + list(CARD_KEYS) + \
    [f"ev_{e}" for e in EVENT_TYPES] + list(STAGE_FEATURES)


def _features_frame(start: str, end: str) -> pd.DataFrame:
    st = pd.DataFrame(execute_query(
        """
        SELECT trade_date::text AS d, entity_key AS concept_code, stage,
               stage_days AS st_days
        FROM trade_rotation_state_stage
        WHERE state_version = %s AND entity_type = 'concept'
          AND trade_date BETWEEN %s AND %s
        """, (STATE_VERSION, start, end)))
    if st.empty:
        return st

    inp = pd.DataFrame(execute_query(
        """
        SELECT trade_date::text AS d, entity_key AS concept_code, inputs::text AS j
        FROM trade_rotation_state_hmm
        WHERE entity_type = 'concept' AND trade_date BETWEEN %s AND %s
        """, (start, end)))
    inp = inp.drop_duplicates(["d", "concept_code"], keep="last")
    flat = pd.DataFrame([json.loads(x) if x else {} for x in inp["j"]])
    inp = pd.concat([inp[["d", "concept_code"]].reset_index(drop=True),
                     flat.reset_index(drop=True)], axis=1)
    for k in INPUT_KEYS:
        if k not in inp.columns:
            inp[k] = np.nan

    card = pd.DataFrame(execute_query(
        """
        SELECT trade_date::text AS d, concept_code, stage_days,
               p_start_next3_primary, p_drawdown_5d, p_burst_3d, strength_pct
        FROM rotation_state_card_daily
        WHERE trade_date BETWEEN %s AND %s
        """, (start, end)))
    card = card.drop_duplicates(["d", "concept_code"], keep="last")

    ev = pd.DataFrame(execute_query(
        """
        SELECT trade_date::text AS d, concept_code, event_type
        FROM rotation_event_label
        WHERE event_version = 'evt_v7' AND trade_date BETWEEN %s AND %s
        """, (start, end)))
    ev_cols = pd.DataFrame(columns=["d", "concept_code"] + [f"ev_{e}" for e in EVENT_TYPES])
    if not ev.empty:
        ev["f"] = 1.0
        wide = (ev.pivot_table(index=["d", "concept_code"], columns="event_type",
                              values="f", aggfunc="max")
                  .fillna(0.0).reset_index())
        wide.columns = [c if c in ("d", "concept_code") else f"ev_{c}"
                        for c in wide.columns]
        ev_cols = wide

    df = st.merge(inp[["d", "concept_code", *INPUT_KEYS]], on=["d", "concept_code"], how="left")
    df = df.merge(card, on=["d", "concept_code"], how="left",
                  suffixes=("", "_card"))
    df = df.merge(ev_cols, on=["d", "concept_code"], how="left")
    for e in EVENT_TYPES:
        c = f"ev_{e}"
        if c not in df.columns:
            df[c] = 0.0
        df[c] = df[c].fillna(0.0)
    # 卡片里也有 stage_days 时, 用 stage_v2 的 stage_days（与档位同源）
    df["stage_days"] = df["st_days"]
    for s in HMM_LADDER:
        df[f"st_{s}"] = (df["stage"] == s).astype(float)
    return df


def _labels(df: pd.DataFrame, start: str, end: str) -> pd.DataFrame:
    rank = {s: i for i, s in enumerate(HMM_LADDER)}
    df = df.sort_values(["concept_code", "d"]).reset_index(drop=True)
    df["rk"] = df["stage"].map(rank)
    df["rk_fwd"] = df.groupby("concept_code")["rk"].shift(-10)
    df["up10"] = (df["rk_fwd"] > df["rk"]).astype(float)
    df.loc[df["rk_fwd"].isna(), "up10"] = np.nan

    px = pd.DataFrame(execute_query(
        """
        SELECT trade_date::text AS d, concept_code, change_pct
        FROM concept_daily_corrected_v3
        WHERE trade_date BETWEEN %s AND %s
        """, (start, end)))
    if not px.empty:
        px["change_pct"] = pd.to_numeric(px["change_pct"], errors="coerce")
        px = px.sort_values(["concept_code", "d"])
        px["lr"] = np.log1p(px["change_pct"] / 100.0)
        px["nxt"] = px.groupby("concept_code")["lr"].shift(-1)
        px["fwd5"] = (px.groupby("concept_code")["nxt"]
                        .rolling(5, min_periods=5).sum()
                        .reset_index(level=0, drop=True))
        df = df.merge(px[["d", "concept_code", "fwd5"]], on=["d", "concept_code"], how="left")
        df["excess5"] = df["fwd5"] - df.groupby("d")["fwd5"].transform("mean")
    return df


def build_panel(start: str, end: str) -> pd.DataFrame:
    df = _features_frame(start, end)
    if df.empty:
        return df
    return _labels(df, start, end)


def _auc(scores: np.ndarray, labels: np.ndarray) -> float:
    labels = np.asarray(labels, dtype=float)
    ok = ~np.isnan(labels)
    s, y = np.asarray(scores, float)[ok], labels[ok]
    pos, neg = y.sum(), (1 - y).sum()
    if pos == 0 or neg == 0:
        return float("nan")
    r = pd.Series(s).rank(method="average").values
    return float((r[y == 1].sum() - pos * (pos + 1) / 2) / (pos * neg))


def within_stage_auc(df: pd.DataFrame, col: str = "p") -> Dict[str, Any]:
    acc = w = 0.0
    rows = {}
    for s, g in df.groupby("stage"):
        a = _auc(g[col].values, g["up10"].values)
        n = int(g["up10"].notna().sum())
        if np.isnan(a) or n < 100:
            continue
        rows[s] = round(a, 4)
        acc += a * n
        w += n
    return {"weighted": round(acc / w, 4) if w else None, "by_stage": rows}


def train(start: str = "2025-01-13", end: str = "2026-11-27",
          train_end: str = "2026-05-31", save: bool = True) -> Dict[str, Any]:
    """训练并保存。train_end 之后的数据只用于样本外评估。"""
    import joblib
    from sklearn.ensemble import HistGradientBoostingClassifier

    df = build_panel(start, end)
    if df.empty:
        return {"ok": False, "err": "空面板"}
    tr = (df["d"] <= train_end) & df["up10"].notna()
    te = (df["d"] > train_end) & df["up10"].notna()
    if not tr.any() or not te.any():
        return {"ok": False, "err": f"样本不足 train={int(tr.sum())} test={int(te.sum())}"}

    model = HistGradientBoostingClassifier(
        max_iter=300, learning_rate=0.06, max_leaf_nodes=31,
        min_samples_leaf=200, l2_regularization=1.0,
        early_stopping=True, validation_fraction=0.15, random_state=20261129)
    model.fit(df.loc[tr, FEATURES], df.loc[tr, "up10"].astype(int))

    test = df[te].copy()
    test["p"] = model.predict_proba(test[FEATURES])[:, 1]
    gauc = _auc(test["p"].values, test["up10"].values)
    w = within_stage_auc(test)

    payload = {
        "ok": True, "version": MODEL_VERSION, "features": FEATURES,
        "model": model, "train_start": start, "train_end": train_end,
        "test_end": end, "trained_at": pd.Timestamp.now().isoformat(timespec="seconds"),
    }
    if save:
        os.makedirs(os.path.dirname(MODEL_PATH), exist_ok=True)
        joblib.dump(payload, MODEL_PATH)
    return {
        "ok": True, "version": MODEL_VERSION, "panel": list(df.shape),
        "train_rows": int(tr.sum()), "test_rows": int(te.sum()),
        "test_auc": round(gauc, 4), "within_stage_auc": w["weighted"],
        "by_stage": w["by_stage"], "path": MODEL_PATH if save else None,
    }


_TRAIN_END_CACHE: Dict[str, Any] = {}


def train_end() -> Optional[str]:
    """样本内/外的分界日(模型 train_end)。读不到模型时返回 None。"""
    if "v" in _TRAIN_END_CACHE:
        return _TRAIN_END_CACHE["v"]
    payload = load_model()
    _TRAIN_END_CACHE["v"] = (payload or {}).get("train_end")
    return _TRAIN_END_CACHE["v"]


def in_sample(date: str) -> Optional[bool]:
    """该日期是否落在训练区间内: True=样本内(复盘时不可当真实信号)。"""
    te = train_end()
    if not te:
        return None
    return str(date)[:10] <= str(te)[:10]


def load_model() -> Optional[Dict[str, Any]]:
    import joblib
    if not os.path.exists(MODEL_PATH):
        return None
    try:
        return joblib.load(MODEL_PATH)
    except Exception:  # noqa: BLE001
        return None


def score_day(date: str) -> Dict[str, Any]:
    """给某日所有概念写 p_up10_xsec（卡片列）。"""
    payload = load_model()
    if not payload:
        return {"ok": False, "err": "模型不存在, 先跑 q7x.train()"}
    if date <= payload["train_end"]:
        # 训练段内打分属样本内, 允许但标注
        in_sample = True
    else:
        in_sample = False

    df = _features_frame(date, date)
    if df.empty:
        return {"ok": False, "err": f"{date} 无特征"}
    for f in payload["features"]:
        if f not in df.columns:
            df[f] = np.nan
    df["p"] = payload["model"].predict_proba(df[payload["features"]])[:, 1]

    rows = [(date, r["concept_code"], float(r["p"])) for _, r in df.iterrows()
            if r.get("concept_code")]
    if not rows:
        return {"ok": False, "err": "无可写行"}

    from services.rotation.rotation_core import get_connection
    conn = get_connection()
    try:
        with conn.cursor() as cur:
            cur.execute("ALTER TABLE rotation_state_card_daily "
                        "ADD COLUMN IF NOT EXISTS p_up10_xsec numeric(6,4)")
            cur.executemany(
                "UPDATE rotation_state_card_daily SET p_up10_xsec = %s "
                "WHERE trade_date = %s AND concept_code = %s",
                [(v, d, c) for d, c, v in rows])
        conn.commit()
    finally:
        conn.close()
    return {"ok": True, "date": date, "rows": len(rows),
            "model_version": payload["version"], "in_sample": in_sample,
            "mean": round(float(np.mean([r[2] for r in rows])), 4)}


def backfill(start: str, end: str) -> Dict[str, Any]:
    dates = [r["d"] for r in execute_query(
        "SELECT DISTINCT trade_date::text AS d FROM rotation_state_card_daily "
        "WHERE trade_date BETWEEN %s AND %s ORDER BY 1", (start, end))]
    done, failed = 0, []
    for d in dates:
        r = score_day(d)
        if r.get("ok"):
            done += 1
        else:
            failed.append((d, r.get("err")))
    return {"ok": not failed, "days": len(dates), "written": done,
            "failed": failed[:5]}
