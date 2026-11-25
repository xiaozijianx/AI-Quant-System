# -*- coding: utf-8 -*-
"""HMM 影子状态.

只写影子表 trade_rotation_state_hmm, 不修改生产状态链路。
流程:
1. train: 全量训练, 冻结均值/协方差/转移矩阵, 生成状态序号与命名, 保存 joblib;
2. backfill: 用冻结参数逐概念做前向滤波, 回填历史;
3. predict_day: 新交易日整批推断, 只更新当天, 不回溯历史标签.
"""
from __future__ import annotations

import json
from bisect import bisect_right
from datetime import date as _date
from datetime import timedelta
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import joblib
import numpy as np
import pandas as pd
from psycopg2.extras import Json, execute_values, execute_batch
from scipy import stats
from hmmlearn.hmm import GaussianHMM

from services.rotation.rotation_core import (
    build_market_benchmark,
    concept_index_table,
    execute_query,
    get_connection,
)

MODEL_VERSION = "hmm_state_v2"
MODEL_ROOT = Path(__file__).resolve().parent.parent.parent / "data" / "models"
TABLE = "trade_rotation_state_hmm"

INDEX_START = "2024-01-01"   # 概念指数首日, 为 250 日长期位置预热
SAMPLE_START = "2025-01-13"  # 250 日预热完成后的样本起点
N_STATES = 16
MIN_MERGE_POS = 0.40
MAX_MERGE_POS = 0.55

# 定稿的 16 档 -> 11 档合并映射, 编号按市场阶段排序
# 依据: 转移概率 + 短/中/长周期位置 + 涨停连板炸板 + 多空线 + 换稳定性
MERGE_11 = {
    6: 0,                  # 冰点
    2: 1, 9: 1, 11: 1,     # 低位异动
    14: 2, 15: 2,          # 低位启动
    10: 3,                 # 中位缩量横盘
    5: 4,                  # 中位分歧
    1: 5, 3: 5,            # 中位涨停
    13: 6,                 # 主升
    12: 7,                 # 高潮
    8: 8,                  # 高位滞涨
    0: 9, 4: 9,            # 高位横盘
    7: 10,                 # 高位冲高
}
STATE_NAMES_11 = {
    0: "冰点", 1: "低位异动", 2: "低位启动", 3: "中位缩量",
    4: "中位分歧", 5: "中位涨停", 6: "主升", 7: "高潮",
    8: "高位滞涨", 9: "高位横盘", 10: "高位冲高",
}

FEATURES = [
    "rs20", "ppos", "ppos60", "ppos250", "crowd", "turn_q",
    "vol_ratio", "lu_log", "lu_ratio5", "vp_bull", "vp_chg3",
    "hb_chg3", "dd_high20", "dkx_gap", "px_dev", "break_ratio",
    "brk_ratio",
]

_STATE_COLS = (
    "crowding_pct", "limit_up_count", "break_count", "highest_board",
    "turnover_pct", "breadth_up_ratio", "touch_fail_count", "break_ratio",
)


# ============================================================
# 建表
# ============================================================

def ensure_table() -> None:
    conn = get_connection()
    try:
        with conn.cursor() as cur:
            cur.execute(
                f"""
                CREATE TABLE IF NOT EXISTS {TABLE} (
                    trade_date    date        NOT NULL,
                    entity_type   varchar(20) NOT NULL,
                    entity_key    varchar(64) NOT NULL,
                    entity_name   varchar(128),
                    state_id      integer     NOT NULL,
                    state_rank    integer     NOT NULL,
                    state_name    varchar(32),
                    state_id_stable   integer,
                    state_rank_stable integer,
                    state_name_stable varchar(32),
                    state_days    integer,
                    state_prob    numeric(6,4),
                    model_version varchar(32) NOT NULL,
                    inputs        jsonb,
                    updated_at    timestamptz DEFAULT now(),
                    PRIMARY KEY (trade_date, entity_type, entity_key)
                )
                """
            )
            cur.execute(
                f"CREATE INDEX IF NOT EXISTS idx_{TABLE}_date "
                f"ON {TABLE} (trade_date)"
            )
            cur.execute(
                f"CREATE INDEX IF NOT EXISTS idx_{TABLE}_entity "
                f"ON {TABLE} (entity_type, entity_key, trade_date)"
            )
            # 旧表补列: 原始标签与一日跳跃平滑后的标签并存
            for col, typ in (("state_id_stable", "integer"),
                             ("state_rank_stable", "integer"),
                             ("state_name_stable", "varchar(32)"),
                             ("state_days", "integer")):
                cur.execute(
                    f"ALTER TABLE {TABLE} ADD COLUMN IF NOT EXISTS {col} {typ}"
                )
        conn.commit()
    finally:
        conn.close()


# ============================================================
# 取数与特征
# ============================================================

def _load_raw(start: str, end: str) -> pd.DataFrame:
    """概念指数 + 状态字段, 从指数首日加载以保留滚动窗口."""
    idx = pd.DataFrame(execute_query(
        f"""
        SELECT trade_date::text AS d, concept_code AS code,
               close_idx, open_idx, high_idx, low_idx,
               total_amount, total_volume
        FROM {concept_index_table()}
        WHERE close_idx > 0 AND trade_date >= %s AND trade_date <= %s
        ORDER BY concept_code, trade_date
        """, (INDEX_START, end)))
    idx["d"] = idx["d"].str[:10]
    idx["code"] = idx["code"].astype(str)
    for c in ("close_idx", "open_idx", "high_idx", "low_idx",
              "total_amount", "total_volume"):
        idx[c] = pd.to_numeric(idx[c], errors="coerce")

    st = pd.DataFrame(execute_query(
        f"""
        SELECT trade_date::text AS d, entity_key AS code, {', '.join(_STATE_COLS)}
        FROM trade_rotation_state_base
        WHERE entity_type = 'concept' AND trade_date >= %s AND trade_date <= %s
        """, (start, end)))
    st["d"] = st["d"].str[:10]
    st["code"] = st["code"].astype(str)
    for c in _STATE_COLS:
        st[c] = pd.to_numeric(st[c], errors="coerce")

    df = idx.merge(st, on=["d", "code"], how="left")
    df = df.sort_values(["code", "d"]).reset_index(drop=True)
    g = df.groupby("code", sort=False)
    for c in ("crowding_pct", "limit_up_count", "break_count",
              "highest_board", "turnover_pct", "breadth_up_ratio"):
        df[c] = g[c].ffill().bfill()
    # 不在此截断: 保留 INDEX_START 起的完整序列, 供滚动特征预热
    return df.reset_index(drop=True)


def _build_features(df: pd.DataFrame) -> pd.DataFrame:
    df = df.sort_values(["code", "d"]).reset_index(drop=True)
    g = df.groupby("code", sort=False)

    df["ret1"] = g["close_idx"].pct_change()
    df["ret5"] = g["close_idx"].transform(lambda s: s / s.shift(5) - 1)
    df["ret10"] = g["close_idx"].transform(lambda s: s / s.shift(10) - 1)
    df["ret20"] = g["close_idx"].transform(lambda s: s / s.shift(20) - 1)

    df["amt_ma20"] = g["total_amount"].transform(
        lambda s: s.rolling(20, min_periods=5).mean())
    df["vol_ratio"] = df["total_amount"] / df["amt_ma20"]

    df["bull_amt"] = np.where(df["ret1"] > 0, df["total_amount"], 0.0)
    df["bear_amt"] = np.where(df["ret1"] < 0, df["total_amount"], 0.0)
    df["bull5"] = g["bull_amt"].transform(lambda s: s.rolling(5, min_periods=1).sum())
    df["bear5"] = g["bear_amt"].transform(lambda s: s.rolling(5, min_periods=1).sum())
    denom = (df["bull5"] + df["bear5"]).replace(0, np.nan)
    df["vp_bull"] = df["bull5"] / denom

    df["high20"] = g["close_idx"].transform(
        lambda s: s.rolling(20, min_periods=5).max())
    df["low20"] = g["close_idx"].transform(
        lambda s: s.rolling(20, min_periods=5).min())
    span = (df["high20"] - df["low20"]).replace(0, np.nan)
    df["ppos"] = ((df["close_idx"] - df["low20"]) / span).clip(0, 1)
    df["dd_high20"] = (df["close_idx"] / df["high20"] - 1).clip(-0.5, 0)

    for n in (20, 60):
        df[f"ma{n}"] = g["close_idx"].transform(
            lambda s, n=n: s.rolling(n, min_periods=min(20, n)).mean())
    df["px_ma60"] = (df["close_idx"] - df["ma60"]) / df["ma60"]

    panel = {}
    for code, gg in df.groupby("code"):
        s = gg.set_index(pd.to_datetime(gg["d"]))
        panel[code] = pd.DataFrame({
            "close": s["close_idx"].sort_index(),
            "amount": s["total_amount"].sort_index(),
        })
    bench = build_market_benchmark(panel)
    bench20 = bench["close"].pct_change(20)
    df["_dt"] = pd.to_datetime(df["d"])
    df["_b20"] = df["_dt"].map(bench20)
    df["rs20"] = df["ret20"] - df["_b20"]
    df = df.drop(columns=["_dt", "_b20"])

    df["lu_log"] = np.log1p(df["limit_up_count"].clip(lower=0))
    df["break_pct"] = np.where(
        df["limit_up_count"] > 0,
        df["break_count"] / df["limit_up_count"], 0.0)
    # 炸板率: 无涨停也无炸板时用当日全市场均值填充, 保留市场环境
    df["break_ratio"] = pd.to_numeric(df["break_ratio"], errors="coerce")
    mkt_br = df.groupby("d")["break_ratio"].transform("mean")
    df["break_ratio"] = df["break_ratio"].fillna(mkt_br).fillna(0.5)
    df["crowd"] = df["crowding_pct"]
    df["turn_q"] = df.groupby("d")["turnover_pct"].rank(pct=True)
    df["vp_chg3"] = g["vp_bull"].diff(3)
    df["hb_chg3"] = g["highest_board"].diff(3)

    # drop 后 groupby 仍指向旧表, 需重建
    g = df.groupby("code", sort=False)

    # 中长期位置 (60/250 日), 解决 20 日过短的问题
    for w in (60, 250):
        hi = g["close_idx"].transform(
            lambda s, w=w: s.rolling(w, min_periods=w).max())
        lo = g["close_idx"].transform(
            lambda s, w=w: s.rolling(w, min_periods=w).min())
        span = (hi - lo).replace(0, np.nan)
        df[f"ppos{w}"] = ((df["close_idx"] - lo) / span).clip(0, 1)

    # 涨停相对自身 5 日均值
    df["lu_ratio5"] = df["lu_log"] - g["lu_log"].transform(
        lambda s: s.rolling(5, min_periods=1).mean())

    # 断板比率: 高位断板数 / 涨停数 (事件层, 不进状态输入)
    df["brk_ratio"] = np.where(
        df["limit_up_count"] > 0,
        df["break_count"] / df["limit_up_count"], 0.0)

    # 多空线 DKX: mid 的 20 日线性加权(最新权重 20, 最旧 1)
    df["mid"] = (3 * df["close_idx"] + df["low_idx"]
                 + df["open_idx"] + df["high_idx"]) / 6.0
    wgt = np.arange(1, 21, dtype=float)
    df["dkx"] = df.groupby("code", sort=False)["mid"].transform(
        lambda s: s.rolling(20, min_periods=20).apply(
            lambda x: float(np.dot(x, wgt) / wgt.sum()), raw=True))
    df["madkx"] = df.groupby("code", sort=False)["dkx"].transform(
        lambda s: s.rolling(10, min_periods=10).mean())
    df["dkx_gap"] = df["dkx"] / df["madkx"] - 1
    df["px_dev"] = (df["close_idx"] - df["dkx"]) / df["dkx"]

    # 全局市场状态, 供模型区分"整体普涨"和"个股启动"
    df["mkt_lu"] = df.groupby("d")["lu_log"].transform("mean")
    df["mkt_ppos"] = df.groupby("d")["ppos"].transform("mean")
    df["mkt_up"] = df.groupby("d")["rs20"].transform(
        lambda s: (s > 0).mean())

    df["crowd"] = df["crowd"].fillna(df.groupby("d")["crowd"].transform("median"))
    return df


_RANK_PROBIT_COLS = ("turn_q", "crowd", "rs20", "vol_ratio", "vp_chg3",
                     "lu_ratio5", "hb_chg3", "break_ratio")
_LOGIT_COLS = ("vp_bull", "ppos", "ppos60", "ppos250")


def _logit(v: np.ndarray) -> np.ndarray:
    pv = np.clip(np.asarray(v, dtype=float), 0.01, 0.99)
    return np.log(pv / (1.0 - pv))


def _zscore(df: pd.DataFrame) -> Tuple[pd.DataFrame, List[str]]:
    """特征变换 + 全量尺度归一.

    替代旧的按日截面 z: 截面 z 会抹掉时序绝对水平, 且与均匀/零膨胀/
    有界特征不匹配. 现按类型变换后再统一尺度.
    """
    cols: List[str] = []
    # 相对强弱类: 截面 rank -> probit
    for f in _RANK_PROBIT_COLS:
        r = df.groupby("d")[f].rank(pct=True)
        df[f"t_{f}"] = stats.norm.ppf(np.clip(r.values, 0.005, 0.995))
        cols.append(f"t_{f}")
    # 零膨胀: 拆"是否发生 + 强度"
    lu_m = df["limit_up_count"] > 0
    df["t_lu_flag"] = lu_m.astype(float)
    df["t_lu_pos"] = 0.0
    if lu_m.any():
        r = df.loc[lu_m].groupby("d")["limit_up_count"].rank(pct=True)
        df.loc[lu_m, "t_lu_pos"] = stats.norm.ppf(
            np.clip(r.values, 0.005, 0.995))
    cols += ["t_lu_flag", "t_lu_pos"]
    # 有界比例: logit
    for f in _LOGIT_COLS:
        df[f"t_{f}"] = _logit(df[f].values)
        cols.append(f"t_{f}")
    # 回撤/多空: 展开并压缩极端值
    df["t_dd_high20"] = np.log1p(-df["dd_high20"].values * 20.0)
    df["t_dkx_gap"] = np.tanh(df["dkx_gap"].values / 0.02)
    df["t_px_dev"] = np.tanh(df["px_dev"].values / 0.05)
    cols += ["t_dd_high20", "t_dkx_gap", "t_px_dev"]
    # 全局市场状态
    df["t_mkt_lu"] = np.tanh(df["mkt_lu"].values)
    df["t_mkt_ppos"] = _logit(df["mkt_ppos"].values)
    df["t_mkt_up"] = _logit(df["mkt_up"].values)
    cols += ["t_mkt_lu", "t_mkt_ppos", "t_mkt_up"]
    # 全量尺度归一
    df[cols] = df[cols].replace([np.inf, -np.inf], 0.0).fillna(0.0)
    sd = df[cols].std(ddof=0).replace(0, 1.0)
    df[cols] = df[cols] / sd
    return df, cols


# ============================================================
# 命名与合并
# ============================================================

def _state_name(ppos: float, lu: float, brk: float) -> str:
    """按涨停优先、位置其次命名."""
    if lu >= 0.30:
        if ppos < 0.35:
            return "低位异动"
        if ppos < 0.60:
            return "启动"
        if ppos < 0.75:
            return "主升初期"
        return "高潮炸板" if brk >= 0.10 else "主升"
    if ppos < 0.15:
        return "深冰"
    if ppos < 0.30:
        return "冰点"
    if ppos < 0.60:
        return "沉寂"
    return "高位滞涨"


def _build_meta(df: pd.DataFrame, labels: np.ndarray) -> Dict[str, Any]:
    d = df.assign(s=labels)
    prof = d.groupby("s").agg(
        ppos=("ppos", "mean"),
        lu=("lu_log", "mean"),
        brk=("break_pct", "mean"),
        share=("s", "size"),
    )
    prof["share"] = prof["share"] / len(d)
    order = prof.sort_values("ppos").index.tolist()
    rank = {int(s): i for i, s in enumerate(order)}

    names: Dict[int, str] = {}
    for s in order:
        names[int(s)] = _state_name(prof.loc[s, "ppos"], prof.loc[s, "lu"],
                                    prof.loc[s, "brk"])

    # 同名状态合并到占比最大的那档
    by_name: Dict[str, List[int]] = {}
    for s, nm in names.items():
        by_name.setdefault(nm, []).append(s)
    merge: Dict[int, int] = {int(s): int(s) for s in order}
    for nm, ids in by_name.items():
        if len(ids) < 2:
            continue
        keep = max(ids, key=lambda s: float(prof.loc[s, "share"]))
        for s in ids:
            if s != keep:
                merge[s] = keep

    # 合并后重排序号, 只保留有效状态 (自动版本, 保留供对照)
    merged_ids = sorted(set(merge.values()),
                        key=lambda s: float(prof.loc[s, "ppos"]))
    auto_rank = {int(s): i for i, s in enumerate(merged_ids)}
    auto_names = {int(s): names[s] for s in merged_ids}

    # 定稿使用人工确认的 11 档映射, 覆盖自动同名合并
    return {"rank": {s: s for s in range(len(STATE_NAMES_11))},
            "names": dict(STATE_NAMES_11),
            "merge": dict(MERGE_11),
            "auto_rank": auto_rank,
            "auto_names": auto_names,
            "names16": names,
            "profile": prof.round(3).to_dict(orient="index")}


# ============================================================
# 训练
# ============================================================

def train(start: str = SAMPLE_START, end: str = "",
          version: str = MODEL_VERSION) -> Dict[str, Any]:
    end = end or str(execute_query(
        "SELECT MAX(trade_date) AS d FROM trade_stock_daily")[0]["d"])[:10]
    # 状态字段必须与指数同样从 INDEX_START 起加载:
    # 若从 start 起加载, 2024 段状态字段为空, 会被 bfill 用未来值污染
    df = _build_features(_load_raw(INDEX_START, end))
    df = df[df["d"] >= start].reset_index(drop=True)
    # 长期位置与多空线需满窗口, 空值行不参与训练
    df = df[df["ppos250"].notna() & df["dkx_gap"].notna()].reset_index(
        drop=True)
    df, zcols = _zscore(df)
    lengths = df.groupby("code", sort=False).size().tolist()
    model = GaussianHMM(n_components=N_STATES, covariance_type="diag",
                        n_iter=150, tol=1e-3, random_state=52)
    model.fit(df[zcols].values, lengths)
    labels = model.predict(df[zcols].values, lengths)
    meta = _build_meta(df, labels)

    MODEL_ROOT.mkdir(parents=True, exist_ok=True)
    path = MODEL_ROOT / f"{version}.joblib"
    joblib.dump({
        "model": model,
        "features": FEATURES,
        "zcols": zcols,
        "rank": meta["rank"],
        "names": meta["names"],
        "merge": meta["merge"],
        "start": start,
        "end": end,
        "version": version,
    }, path)
    return {"ok": True, "version": version, "path": str(path),
            "rows": int(len(df)), "concepts": int(df["code"].nunique()),
            "start": start, "end": end,
            "names": {int(k): v for k, v in meta["names"].items()},
            "merge": {int(k): int(v) for k, v in meta["merge"].items()},
            "profile": meta["profile"]}


# ============================================================
# 前向滤波
# ============================================================

def _num(v: Any) -> Optional[float]:
    """浮点转 JSON 安全值, 非有限数写 None."""
    if v is None:
        return None
    f = float(v)
    return round(f, 4) if np.isfinite(f) else None


def _forward_filter(model: GaussianHMM, x: np.ndarray) -> Tuple[np.ndarray, np.ndarray]:
    """逐概念前向滤波, 返回 (标签, 当日状态概率).

    只用当天及以前观测, 历史标签不回溯。
    """
    log_emit = model._compute_log_likelihood(x)
    emit = np.exp(log_emit - log_emit.max(axis=1, keepdims=True))
    emit /= emit.sum(axis=1, keepdims=True)
    A = model.transmat_
    k = A.shape[0]

    # 初始分布用转移矩阵平稳分布
    vals, vecs = np.linalg.eig(A.T)
    stat = np.real(vecs[:, np.argmin(np.abs(vals - 1.0))])
    stat = np.abs(stat) / np.abs(stat).sum()

    labels = np.zeros(len(x), dtype=int)
    probs = np.zeros(len(x))
    alpha = stat
    for t in range(len(x)):
        alpha = (alpha @ A) * emit[t]
        total = alpha.sum()
        if total > 0:
            alpha = alpha / total
        labels[t] = int(np.argmax(alpha))
        probs[t] = float(alpha.max())
    return labels, probs


def _infer(df: pd.DataFrame, bundle: Dict[str, Any],
           mode: str = "viterbi") -> pd.DataFrame:
    """逐概念解码. viterbi 用整段最优, filter 用一步前向."""
    df, _ = _zscore(df.copy())
    out = []
    for code, gg in df.groupby("code", sort=False):
        gg = gg.sort_values("d").reset_index(drop=True)
        x = gg[bundle["zcols"]].values
        if mode == "viterbi":
            lab = bundle["model"].predict(x)
            prob = bundle["model"].predict_proba(x).max(axis=1)
        else:
            lab, prob = _forward_filter(bundle["model"], x)
        gg["state16"] = lab.astype(int)
        gg["state_id"] = [int(bundle["merge"].get(int(s), int(s))) for s in lab]
        gg["state_prob"] = prob
        out.append(gg[["d", "code", "state_id", "state16", "state_prob"]])
    return pd.concat(out, ignore_index=True)


def _smooth_seq(arr: np.ndarray, max_len: int = 1) -> np.ndarray:
    """把 A-B-A 且中间段 <= max_len 天的 B 并入 A, 迭代到稳定.

    只用于生成稳定标签, 不改动原始标签; 时间轴长度保持不变。
    """
    a = arr.copy()
    for _ in range(10):
        starts = [0]
        for i in range(1, len(a)):
            if a[i] != a[i - 1]:
                starts.append(i)
        starts.append(len(a))
        vals = [int(a[s]) for s in starts[:-1]]
        lens = [starts[i + 1] - starts[i] for i in range(len(starts) - 1)]
        if len(vals) < 3:
            break
        changed = False
        k = 1
        while k < len(vals) - 1:
            if vals[k - 1] == vals[k + 1] and vals[k] != vals[k - 1] \
                    and lens[k] <= max_len:
                a[starts[k]:starts[k] + lens[k]] = vals[k - 1]
                changed = True
                k += 2
            else:
                k += 1
        if not changed:
            break
    return a


def _stable_ids(res: pd.DataFrame, merge: Dict[int, int],
                max_len: int = 1) -> np.ndarray:
    """先对 16 档原始标签做一日跳跃平滑, 再映射到合并档.

    与定稿口径一致: 平滑作用在细分状态上, 避免合并后误伤真实边界。
    """
    out = np.empty(len(res), dtype=int)
    for _, gg in res.groupby("code", sort=False):
        s = _smooth_seq(gg["state16"].values.astype(int), max_len)
        out[gg.index.values] = [int(merge.get(int(x), int(x))) for x in s]
    return out


def _stable_days(res: pd.DataFrame) -> np.ndarray:
    """按概念统计稳定标签已连续停留的天数, 与 res 行序一致."""
    out = np.ones(len(res), dtype=int)
    for _, gg in res.groupby("code", sort=False):
        a = gg["state_id_stable"].values.astype(int)
        d = np.ones(len(a), dtype=int)
        for i in range(1, len(a)):
            d[i] = d[i - 1] + 1 if a[i] == a[i - 1] else 1
        out[gg.index.values] = d
    return out


# ============================================================
# 回填
# ============================================================

def backfill(start: str = SAMPLE_START, end: str = "",
             version: str = MODEL_VERSION,
             retrain: bool = True,
             mode: str = "filter") -> Dict[str, Any]:
    """回填影子表. retrain=False 时复用已保存模型, 只重新推断标签.

    mode: filter(默认, 因果, 与生产 predict_day 同口径) / viterbi(整段最优,
    后视, 仅用于研究对照). 库里 2026-11-25 之前的历史行是 viterbi 口径,
    用 filter 重跑会整体变化, 这是有意的口径收敛。
    """
    ensure_table()
    if retrain:
        trained = train(start, end, version)
        bundle = joblib.load(trained["path"])
        end = trained["end"]
    else:
        bundle = joblib.load(MODEL_ROOT / f"{version}.joblib")
        end = end or str(execute_query(
            "SELECT MAX(trade_date) AS d FROM trade_stock_daily")[0]["d"])[:10]

    # 与 train 保持同一取数口径, 避免状态字段预热差异
    df = _build_features(_load_raw(INDEX_START, end))
    df = df[df["d"] >= start].reset_index(drop=True)
    res = _infer(df, bundle, mode=mode)
    res["state_id_stable"] = _stable_ids(res, bundle["merge"])
    res["state_days"] = _stable_days(res)

    rank = {int(k): int(v) for k, v in bundle["rank"].items()}
    names = {int(k): v for k, v in bundle["names"].items()}
    info = df.set_index(["d", "code"])[FEATURES]

    rows = []
    for r in res.itertuples():
        sid = int(r.state_id)
        sid_st = int(r.state_id_stable)
        inputs = info.loc[(r.d, r.code)]
        rows.append((
            r.d, "concept", r.code, None, sid, rank.get(sid, sid),
            names.get(sid), sid_st, rank.get(sid_st, sid_st),
            names.get(sid_st), int(r.state_days),
            round(float(r.state_prob), 4), version,
            Json({f: _num(inputs[f]) for f in FEATURES}),
        ))

    conn = get_connection()
    try:
        with conn.cursor() as cur:
            cur.execute(f"DELETE FROM {TABLE} WHERE model_version = %s",
                        (version,))
            execute_values(
                cur,
                f"""
                INSERT INTO {TABLE}
                    (trade_date, entity_type, entity_key, entity_name,
                     state_id, state_rank, state_name,
                     state_id_stable, state_rank_stable, state_name_stable,
                     state_days, state_prob, model_version, inputs)
                VALUES %s
                ON CONFLICT (trade_date, entity_type, entity_key)
                DO UPDATE SET
                    state_id = EXCLUDED.state_id,
                    state_rank = EXCLUDED.state_rank,
                    state_name = EXCLUDED.state_name,
                    state_id_stable = EXCLUDED.state_id_stable,
                    state_rank_stable = EXCLUDED.state_rank_stable,
                    state_name_stable = EXCLUDED.state_name_stable,
                    state_days = EXCLUDED.state_days,
                    state_prob = EXCLUDED.state_prob,
                    model_version = EXCLUDED.model_version,
                    inputs = EXCLUDED.inputs,
                    updated_at = now()
                """,
                rows,
                page_size=2000,
            )
        conn.commit()
    finally:
        conn.close()

    dist = res["state_id"].value_counts(normalize=True).round(3)
    return {"ok": True, "version": version, "rows": len(rows),
            "start": start, "end": end, "mode": mode,
            "states": int(res["state_id"].nunique()),
            "distribution": {int(k): float(v) for k, v in dist.items()},
            "names": {int(k): v for k, v in names.items()}}


# ============================================================
# 缺口补齐
# ============================================================

def catch_up(end: str = "", version: str = MODEL_VERSION) -> Dict[str, Any]:
    """补齐影子表缺失日期(漏跑几天/周一补周五都能用).

    与 backfill 的差别: 不 retrain、不清空历史, 只写 (库内最新日, end] 区间;
    state_days 仍按全序列计算, 因此缺口处不会把连续天数重置成 1。
    """
    ensure_table()
    if not end:
        end = str(execute_query(
            "SELECT MAX(trade_date) AS d FROM trade_stock_daily")[0]["d"])[:10]
    bundle = joblib.load(MODEL_ROOT / f"{version}.joblib")
    last_row = execute_query(
        f"SELECT MAX(trade_date)::text AS d FROM {TABLE} "
        "WHERE model_version = %s", (version,))
    last = (last_row[0]["d"] or "")[:10] if last_row else ""
    if last and end <= last:
        return {"ok": True, "skipped": True, "reason": "已是最新",
                "last": last, "end": end}

    df = _build_features(_load_raw(INDEX_START, end))
    df = df[df["d"] >= SAMPLE_START].reset_index(drop=True)
    res = _infer(df, bundle, mode="filter")
    res["state_id_stable"] = _stable_ids(res, bundle["merge"])
    res["state_days"] = _stable_days(res)
    res = res[res["d"] > last].copy()
    if res.empty:
        return {"ok": True, "skipped": True, "reason": "区间内无新数据",
                "last": last, "end": end}

    rank = {int(k): int(v) for k, v in bundle["rank"].items()}
    names = {int(k): v for k, v in bundle["names"].items()}
    info = df.set_index(["d", "code"])[FEATURES]

    rows = []
    for r in res.itertuples():
        sid = int(r.state_id)
        sid_st = int(r.state_id_stable)
        inputs = info.loc[(r.d, r.code)]
        rows.append((
            r.d, "concept", r.code, None, sid, rank.get(sid, sid),
            names.get(sid), sid_st, rank.get(sid_st, sid_st),
            names.get(sid_st), int(r.state_days),
            round(float(r.state_prob), 4), version,
            Json({f: _num(inputs[f]) for f in FEATURES}),
        ))
    dates = sorted(str(x)[:10] for x in res["d"].unique())

    conn = get_connection()
    try:
        with conn.cursor() as cur:
            cur.execute(
                f"DELETE FROM {TABLE} WHERE model_version = %s "
                "AND trade_date = ANY(%s::date[])", (version, dates))
            execute_values(
                cur,
                f"""
                INSERT INTO {TABLE}
                    (trade_date, entity_type, entity_key, entity_name,
                     state_id, state_rank, state_name,
                     state_id_stable, state_rank_stable, state_name_stable,
                     state_days, state_prob, model_version, inputs)
                VALUES %s
                ON CONFLICT (trade_date, entity_type, entity_key)
                DO UPDATE SET
                    state_id = EXCLUDED.state_id,
                    state_rank = EXCLUDED.state_rank,
                    state_name = EXCLUDED.state_name,
                    state_id_stable = EXCLUDED.state_id_stable,
                    state_rank_stable = EXCLUDED.state_rank_stable,
                    state_name_stable = EXCLUDED.state_name_stable,
                    state_days = EXCLUDED.state_days,
                    state_prob = EXCLUDED.state_prob,
                    model_version = EXCLUDED.model_version,
                    inputs = EXCLUDED.inputs,
                    updated_at = now()
                """,
                rows,
                page_size=2000,
            )
        conn.commit()
    finally:
        conn.close()

    return {"ok": True, "mode": "filter", "rows": len(rows),
            "dates": dates, "last_before": last, "end": end}


# ============================================================
# 单日推断
# ============================================================

def _prev_trade_date(trade_date: str) -> Optional[str]:
    """上一个交易日的概念指数日期, 用于次日 settle 昨日稳定标签."""
    rows = execute_query(
        f"SELECT MAX(trade_date)::text AS d FROM {concept_index_table()} "
        "WHERE trade_date < %s", (trade_date,))
    return str(rows[0]["d"])[:10] if rows and rows[0]["d"] else None


def predict_day(trade_date: str, version: str = MODEL_VERSION,
                lookback_days: int = 120) -> Dict[str, Any]:
    """新交易日增量推断: 前向滤波(因果), 写当日并 settle 昨日.

    口径说明:
    - 生产必须因果, 用 `_forward_filter` 而不是整段 Viterbi; Viterbi 的每日
      标签会随窗口整体移动, 且对当日而言含未来信息。
    - 特征必须与 backfill 同一条路径: 状态字段从 INDEX_START 全量加载, 否则
      更早的行会被 bfill 成常数, 前向滤波会长期黏在同一档(state_days 虚高到
      上百天)。推断区间同样截到 SAMPLE_START, 保证与 backfill 逐日一致。
    - `state_id_stable` 的 A-B-A 平滑需要次日观测, 因此当日写入的是"待确认"
      值; 次日运行时本函数会把昨日一并重算并更新成最终值。
    - `state_days` 由全序列稳定标签连续计数得到, 不再从 120 日窗口重算(旧实现
      会把窗口当上限, 系统性偏短)。lookback_days 仅保留兼容, 不再使用。
    """
    ensure_table()
    path = MODEL_ROOT / f"{version}.joblib"
    bundle = joblib.load(path)

    df = _build_features(_load_raw(INDEX_START, trade_date))
    day = df[df["d"] == trade_date].copy()
    if day.empty:
        return {"ok": False, "message": "当日没有概念指数数据", "date": trade_date}
    df = df[df["d"] >= SAMPLE_START].reset_index(drop=True)

    res = _infer(df, bundle, mode="filter")
    res["state_id_stable"] = _stable_ids(res, bundle["merge"])
    res["state_days"] = _stable_days(res)

    prev = _prev_trade_date(trade_date)
    write_dates = [x for x in (prev, trade_date) if x]
    today = res[res["d"] == trade_date]
    rows_all = res[res["d"].isin(write_dates)]

    rank = {int(k): int(v) for k, v in bundle["rank"].items()}
    names = {int(k): v for k, v in bundle["names"].items()}
    info = df.set_index(["d", "code"])

    conn = get_connection()
    try:
        with conn.cursor() as cur:
            cur.execute(
                f"DELETE FROM {TABLE} WHERE trade_date = ANY(%s::date[]) "
                "AND model_version = %s",
                (write_dates, version))
        params = []
        for r in rows_all.itertuples():
            sid = int(r.state_id)
            sid_st = int(r.state_id_stable)
            i = info.loc[(r.d, r.code)]
            params.append((
                r.d, "concept", r.code, None, sid, rank.get(sid, sid),
                names.get(sid), sid_st, rank.get(sid_st, sid_st),
                names.get(sid_st), int(r.state_days),
                round(float(r.state_prob), 4), version,
                Json({f: _num(i[f]) for f in FEATURES}),
            ))
        with conn.cursor() as cur:
            execute_batch(
                cur,
                f"""
                INSERT INTO {TABLE}
                    (trade_date, entity_type, entity_key, entity_name,
                     state_id, state_rank, state_name,
                     state_id_stable, state_rank_stable, state_name_stable,
                     state_days, state_prob, model_version, inputs)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                ON CONFLICT (trade_date, entity_type, entity_key)
                DO UPDATE SET
                    state_id = EXCLUDED.state_id,
                    state_rank = EXCLUDED.state_rank,
                    state_name = EXCLUDED.state_name,
                    state_id_stable = EXCLUDED.state_id_stable,
                    state_rank_stable = EXCLUDED.state_rank_stable,
                    state_name_stable = EXCLUDED.state_name_stable,
                    state_days = EXCLUDED.state_days,
                    state_prob = EXCLUDED.state_prob,
                    model_version = EXCLUDED.model_version,
                    inputs = EXCLUDED.inputs,
                    updated_at = now()
                """,
                params,
                page_size=1000,
            )
        conn.commit()
    finally:
        conn.close()

    dist = today["state_id"].value_counts(normalize=True).round(3)
    return {"ok": True, "date": trade_date, "version": version,
            "rows": int(len(today)), "written": int(len(params)),
            "dates": write_dates, "mode": "filter",
            "distribution": {int(k): float(v) for k, v in dist.items()},
            "names": {int(k): v for k, v in names.items()}}
