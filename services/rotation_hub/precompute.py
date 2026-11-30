# -*- coding: utf-8 -*-
"""状态卡预计算: 先验表 + Q4c 回撤率 + Q5c 爆发率序列。

从 ``state_card`` 抽出(2026-11-30), 只有纯计算与 SQL, 不依赖 Flask/App。
调用方: ``state_card`` 经 re-export 保持旧接口(``from .precompute import ...``)。
"""
from __future__ import annotations

from collections import Counter
from typing import Any, Dict, List, Optional, Tuple

import pandas as pd

from services.rotation.rotation_core import concept_index_table, execute_query
from services.rotation.table_router import state_table
from services.rotation_state.signals import _bucket, _dist
from services.rotation_state.state_roles import in_role
from services.rotation_state.versions import MAIN as STATE_VERSION
from .structure import load_panel as load_structure_panel

# Q4c 大幅回撤(2026-11-13 定口径): 未来 5 日最大回撤 <= -8%,
# 主口径用 Q4a 风险分做历史分箱校准; 标签 5 个交易日才到期, 逐日只用到期样本。
Q4C_HORIZON = 5
Q4C_THRESHOLD = -0.08
# 尾部再切一刀: 0.9-1.0 挤在一档时, 最高档只有约 17.5%,
# 拆成 0.9-0.93 / 0.93-1.0 后实测约 19.4% / 21.8%, 避免尾部信息被平均掉。
Q4C_BINS = ((0.0, 0.2), (0.2, 0.4), (0.4, 0.6), (0.6, 0.8),
            (0.8, 0.9), (0.9, 0.93), (0.93, 1.0001))
# 校准需要至少 40 个交易日的成熟标签: 前 40 天样本太少, 分箱率会被单一行情段主导
Q4C_WARMUP_DAYS = 40
Q4C_MIN_SAMPLE = 100
# Q4c 主口径 V2(2026-11-17): 波动 + 拥挤的复合风险分。
# 体检: 20 日波动率单因子日截面 AUC 0.826, 加拥挤分位 0.841, 三个行情段都强于 Q4a;
# 全历史 AUC 0.6868 对 V1 0.6181, 五档单调、月度全正。
# 按日截面分位 20 桶累计到期命中率, 避免等渗外推; V1 保留为证据与回滚。
Q4C_VOL_W = 0.65
Q4C_CROWD_W = 0.35
Q4C_VOL_BUCKETS = 20
Q4C_VOL_BUFFER_DAYS = 45
# 概率并列时的排序权重: 1e-6 在 numeric(10,7) 下仍会碰撞(相邻名次差约 1e-9),
# 取 1e-4 后相邻名次差约 1e-7 可区分; 对概率本身的影响 <= 0.01pp, 显示精度不变。
Q4C_TIE_W = 1e-4

# Q4c 佐证基线(11 档, 2026-11-26 重估): 阶段 x 天数桶 的 5 日累计 -8% 回撤率。
# 窗口 2025-01-13~2026-11-24, filter 口径 147,322 行, 每格样本 >= 2,000。
# 与 6 档表**不可比**:"高位=高回撤"的直觉在 11 档不成立——风险集中在低位与分歧
# (冰点 8.6% / 低位启动 7.3% / 中位分歧 5.5%), 高位横盘与高潮反而最低(1.4% / 1.7%)。
# 重新生成: .tmp\probe_q4c_stage.py 与 .tmp\q4c_overall.py。
Q4C_STAGE_RATE_HMM = {
    "ice": (0.094, 0.107, 0.047),
    "low_shift": (0.048, 0.045, 0.048),
    "low_start": (0.066, 0.099, 0.051),
    "mid_shrink": (0.025, 0.029, 0.009),
    "mid_diverge": (0.056, 0.045, 0.039),
    "mid_limit": (0.029, 0.022, 0.011),
    "high_stall": (0.028, 0.024, 0.020),
    "high_flat": (0.016, 0.014, 0.005),
    "advance": (0.025, 0.018, 0.030),
    "high_spike": (0.031, 0.028, 0.025),
    "climax": (0.011, 0.021, 0.030),
}
Q4C_STAGE_RATE_HMM_FALLBACK = 0.038

# Q5c 未来爆发(2026-11-14 定口径): 未来 3 个交易日内任一日达到 burst 档。
# 主口径用"当日档位 x 阶段桶"16 格的历史发生率, 扩张窗口, 标签 3 日到期才可用;
# 每格至少 100 个成熟样本, 不做逐级回退, 样本不足直接 unavailable。
Q5C_HORIZON = 3
Q5C_MIN_SAMPLE = 100
# P2 结构证据的五档实测爆发率 (2026-08-03 ~ 11-16, advance/diverge 10,174 行):
# 4.2/9.5/13.4/19.3/36.8%; 作为 V2 的固定校准表, 实验状态, M3 再按时间切分重估。
Q5C_STRUCT_RATES = (0.0423, 0.0953, 0.1337, 0.1926, 0.3681)
# 概率并列时的排序权重, 与 Q4c 同量级; 非结构阶段用 Q5b 分数做次级键。
Q5C_TIE_W = 1e-4
Q5C_STAGE_BUCKETS = {
    "advance": "up", "climax": "up", "ebb": "ebb", "diverge": "diverge",
    "ferment": "low", "ice": "low", "unknown": "low",
}
# 11 档 -> 同一个 4 桶(上行/退潮/分歧/低位)。不映射的话 11 档键全部落到 "low",
# 同一格混进不同档的样本, Q5c 的 V1/V2 校准概率会失真(2026-11-27 修)。
Q5C_STAGE_BUCKETS_HMM = {
    "advance": "up", "climax": "up", "high_spike": "up",
    "ice": "ebb", "mid_shrink": "ebb",
    "mid_diverge": "diverge", "high_stall": "diverge",
    "high_flat": "diverge",
    "low_shift": "low", "low_start": "low",
}
# 16 格 = 4 档 x 4 阶段桶; 断板与休眠样本少且语义接近, 合并成弱档
Q5C_TIER_GROUPS = {
    "burst": "burst", "rising": "rising", "steady": "steady",
    "fading": "weak", "dormant": "weak",
}
# 佐证只对今日未爆发且未走强的概念给"偏热提示", 避免和主口径重复
Q5C_IGNITE_TIERS = ("fading", "steady", "dormant")


def build_prior(start: str, end: str) -> Dict[str, Any]:
    """从 state_v2 历史构建次日/3 日阶段转移先验; 带 stage_days 桶."""
    rows = execute_query(
        f"""
        SELECT trade_date, entity_key AS concept_code, stage, stage_days
        FROM trade_rotation_state_stage_v2
        WHERE state_version = '{STATE_VERSION}' AND entity_type = 'concept'
          AND trade_date BETWEEN %s AND %s
        ORDER BY entity_key, trade_date
        """, (start, end))
    df = pd.DataFrame.from_records(rows)
    if df.empty:
        return {"ok": False, "message": "状态表为空"}
    df["trade_date"] = df["trade_date"].astype(str).str[:10]
    df["stage"] = df["stage"].astype(str)
    df["bucket"] = df["stage_days"].apply(_bucket)
    g = df.groupby("concept_code", sort=False)
    df["next1"] = g["stage"].shift(-1)
    df["next3"] = g["stage"].shift(-3)
    # Q4b 退潮 10 日先验: 未来 1-10 日内是否出现过 ebb。
    # 用阶段序列口径, 与 S3 的"20 日回撤"先验不是同一 target, 不能互相替代。
    df["next_ebb"] = (g["stage"].shift(-1).map(
        lambda s: 1.0 if in_role(s, "ebb") else 0.0)).astype(float)
    df["ebb_next10"] = (df.groupby("concept_code", sort=False)["next_ebb"]
                        .transform(lambda s: s.rolling(10, min_periods=1).sum()) > 0)

    def _counts(col: str):
        sub = df.dropna(subset=[col])
        c_bucket = sub.groupby(["stage", "bucket", col]).size().to_dict()
        c_stage = sub.groupby(["stage", col]).size().to_dict()
        c_global = sub.groupby(col).size().to_dict()
        return c_bucket, c_stage, c_global

    h1 = _counts("next1")
    h3 = _counts("next3")
    sub10 = df.dropna(subset=["ebb_next10"])
    return {
        "ok": True, "start": start, "end": end,
        "h1": h1[0], "h1_stage": h1[1], "h1_global": h1[2],
        "h3": h3[0], "h3_stage": h3[1], "h3_global": h3[2],
        "h10_ebb": sub10.groupby(["stage", "bucket"])["ebb_next10"].mean().to_dict(),
        "h10_ebb_stage": sub10.groupby("stage")["ebb_next10"].mean().to_dict(),
        "h10_ebb_global": (float(sub10["ebb_next10"].mean())
                           if not sub10.empty else 0.0),
    }


def _accumulate(cb: Counter, cs: Counter, cg: Counter,
                source: Counter) -> None:
    for (stage, bucket, nxt), v in source.items():
        cb[(stage, bucket, nxt)] += v
        cs[(stage, nxt)] += v
        cg[nxt] += v


def build_prior_series(start: str, end: str) -> Dict[str, Dict[str, Any]]:
    """逐日构建扩展窗口先验: 次日只用 <=t-1 的转移, 3 日只用 <=t-3."""
    rows = execute_query(
        f"""
        SELECT trade_date, entity_key AS concept_code, stage, stage_days
        FROM trade_rotation_state_stage_v2
        WHERE state_version = '{STATE_VERSION}' AND entity_type = 'concept'
          AND trade_date BETWEEN %s AND %s
        ORDER BY entity_key, trade_date
        """, (start, end))
    df = pd.DataFrame.from_records(rows)
    if df.empty:
        return {}
    df["trade_date"] = df["trade_date"].astype(str).str[:10]
    df["stage"] = df["stage"].astype(str)
    df["bucket"] = df["stage_days"].apply(_bucket)
    g = df.groupby("concept_code", sort=False)
    df["next1"] = g["stage"].shift(-1)
    df["next3"] = g["stage"].shift(-3)
    # 退潮 10 日先验: 未来 1-10 日内是否出现 ebb, 供逐日回填的 q4b 先验格
    df["next_ebb"] = (g["stage"].shift(-1).map(
        lambda s: 1.0 if in_role(s, "ebb") else 0.0)).astype(float)
    df["ebb_next10"] = (df.groupby("concept_code", sort=False)["next_ebb"]
                        .transform(lambda s: s.rolling(10, min_periods=1).sum()) > 0)
    dates = sorted(df["trade_date"].unique())

    def _tr(col: str):
        out: Dict[str, Counter] = {}
        for r in df.dropna(subset=[col]).itertuples():
            out.setdefault(str(r.trade_date), Counter())[
                (str(r.stage), str(r.bucket), str(getattr(r, col)))] += 1
        return out

    def _tr10():
        """日期 -> (阶段, 天数桶) -> (命中数, 样本数), 用于退潮 10 日先验."""
        out: Dict[str, Dict[tuple, tuple]] = {}
        sub = df.dropna(subset=["ebb_next10"])
        for r in sub.itertuples():
            key = (str(r.stage), str(r.bucket))
            rec = out.setdefault(str(r.trade_date), {})
            s, n = rec.get(key, (0.0, 0))
            rec[key] = (s + float(r.ebb_next10), n + 1)
        return out

    tr1, tr3 = _tr("next1"), _tr("next3")
    tr10 = _tr10()
    c1b, c1s, c1g = Counter(), Counter(), Counter()
    c3b, c3s, c3g = Counter(), Counter(), Counter()
    s10b, n10b = Counter(), Counter()
    s10s, n10s = Counter(), Counter()
    s10g, n10g = Counter(), Counter()
    ptr1 = ptr3 = ptr10 = 0
    out: Dict[str, Dict[str, Any]] = {}
    for ti, t in enumerate(dates):
        while ptr1 <= ti - 1 and ptr1 < len(dates):
            _accumulate(c1b, c1s, c1g, tr1.get(dates[ptr1], Counter()))
            ptr1 += 1
        while ptr3 <= ti - 3 and ptr3 < len(dates):
            _accumulate(c3b, c3s, c3g, tr3.get(dates[ptr3], Counter()))
            ptr3 += 1
        # 10 日标签需要 t-10 才到期, 与 h3 的 t-3 同理, 避免未来函数
        while ptr10 <= ti - 10 and ptr10 < len(dates):
            for (stage, bucket), (s, n) in tr10.get(dates[ptr10], {}).items():
                s10b[(stage, bucket)] += s
                n10b[(stage, bucket)] += n
                s10s[stage] += s
                n10s[stage] += n
                s10g["all"] += s
                n10g["all"] += n
            ptr10 += 1
        out[t] = {
            "h1": dict(c1b), "h1_stage": dict(c1s),
            "h1_global": dict(c1g),
            "h3": dict(c3b), "h3_stage": dict(c3s),
            "h3_global": dict(c3g),
            "h10_ebb": {k: round(s10b[k] / n10b[k], 4)
                        for k in s10b if n10b[k]},
            "h10_ebb_stage": {k: round(s10s[k] / n10s[k], 4)
                              for k in s10s if n10s[k]},
            "h10_ebb_global": (round(s10g["all"] / n10g["all"], 4)
                               if n10g["all"] else 0.0),
        }
    # Q4c: 逐日把 Q4a 风险分箱校准并进同一份日期字典, 调用方无需改签名
    q4c = build_q4c_series(start, end)
    for t, item in out.items():
        item["q4c"] = q4c.get(t)
    # Q5c: 未来 3 日爆发率, 与 Q4c 共用逐日字典, compute_day 只做查表
    q5c = build_q5c_series(start, end)
    for t, item in out.items():
        item["q5c"] = q5c.get(t)
    return out


def _prior(prior: Dict[str, Any], stage: str, stage_days: Optional[float],
           horizon: int) -> Dict[str, float]:
    if not prior or "h1" not in prior:
        return {s: round(1.0 / len(ALPHABET), 4) for s in ALPHABET}
    if horizon == 1:
        return _dist(prior["h1"], prior["h1_stage"], prior["h1_global"],
                     stage, _bucket(stage_days))
    return _dist(prior["h3"], prior["h3_stage"], prior["h3_global"],
                 stage, _bucket(stage_days))


def _ebb_prior(prior: Dict[str, Any], stage: str,
               stage_days: Optional[float]) -> Optional[float]:
    """Q4b 退潮 10 日先验: 阶段+天数桶 -> 阶段 -> 全局逐级回退."""
    if not prior or "h10_ebb" not in prior:
        return None
    v = prior["h10_ebb"].get((stage, _bucket(stage_days)))
    if v is None:
        v = prior["h10_ebb_stage"].get(stage)
    if v is None:
        v = prior.get("h10_ebb_global")
    return None if v is None else round(float(v), 4)


def _q4c_bin(v: Optional[float]) -> Optional[str]:
    """Q4a 风险分 -> 固定分箱标签; 与 build_q4c_series 的分箱一致.

    标签保留两位小数, 否则 0.9-0.93 与 0.93-1.0 会格式化重合。
    """
    if v is None:
        return None
    for lo, hi in Q4C_BINS:
        if lo <= v < hi:
            return f"{lo:.2f}-{min(hi, 1.0):.2f}"
    return None


def _q4c_vol_buckets(start: str, end: str) -> pd.DataFrame:
    """Q4c V2 主口径: 20 日波动率 + 拥挤度的当日截面复合风险桶.

    波动率需要 45 个自然日缓冲, 缓冲段只用于计算, 不输出。
    分桶按当日截面复合分的分位切 20 档, 0 最低风险, 19 最高风险。
    返回列: trade_date, concept_code, vc_bucket, vc_score。
    vc_score 只用于概率并列时的 tie-breaker, 不改变分桶与校准。
    """
    vol_start = (pd.Timestamp(start) - pd.Timedelta(days=Q4C_VOL_BUFFER_DAYS)).strftime("%Y-%m-%d")
    rows = execute_query(
        f"""
        SELECT trade_date, concept_code, close_idx
        FROM {concept_index_table()}
        WHERE trade_date BETWEEN %s AND %s AND close_idx > 0
        """, (vol_start, end))
    px = pd.DataFrame.from_records(rows)
    if px.empty:
        return pd.DataFrame()
    px["trade_date"] = px["trade_date"].astype(str).str[:10]
    px["concept_code"] = px["concept_code"].astype(str)
    px["close_idx"] = pd.to_numeric(px["close_idx"], errors="coerce")
    close = px.pivot(index="trade_date", columns="concept_code",
                     values="close_idx").sort_index()
    vol = close.pct_change().rolling(20, min_periods=15).std()
    vol = vol.stack().rename("vol20").reset_index()
    vol.columns = ["trade_date", "concept_code", "vol20"]
    vol = vol[vol["trade_date"] >= start]

    crowd_rows = execute_query(
        f"""
        SELECT trade_date, entity_key AS concept_code, crowding_pct
        FROM {state_table()}
        WHERE entity_type = 'concept' AND trade_date BETWEEN %s AND %s
        """, (start, end))
    crowd = pd.DataFrame.from_records(crowd_rows)
    if crowd.empty:
        return pd.DataFrame()
    crowd["trade_date"] = crowd["trade_date"].astype(str).str[:10]
    crowd["concept_code"] = crowd["concept_code"].astype(str)
    crowd["crowding_pct"] = pd.to_numeric(crowd["crowding_pct"], errors="coerce")
    vc = vol.merge(crowd, on=["trade_date", "concept_code"], how="inner")
    if vc.empty:
        return vc
    g = vc.groupby("trade_date")
    vc["r_vol"] = g["vol20"].rank(pct=True)
    vc["r_crowd"] = g["crowding_pct"].rank(pct=True)
    vc["vc_score"] = Q4C_VOL_W * vc["r_vol"] + Q4C_CROWD_W * vc["r_crowd"]
    vc = vc.dropna(subset=["vc_score"])
    vc["vc_rank"] = vc.groupby("trade_date")["vc_score"].rank(pct=True)
    vc["vc_bucket"] = (vc["vc_rank"] * Q4C_VOL_BUCKETS).astype(int) \
        .clip(upper=Q4C_VOL_BUCKETS - 1)
    return vc[["trade_date", "concept_code", "vc_bucket", "vc_score"]]


def build_q4c_series(start: str, end: str) -> Dict[str, Dict[str, Any]]:
    """逐日 Q4c 校准: Q4a 风险分箱 -> 未来 5 日 -8% 回撤率.

    只用标签已到期的样本: t 日标签需要 t+5 个交易日, 因此 t 日只累计
    dates[i-5] 及之前的命中/样本, 不引入未来函数。
    前 Q4C_WARMUP_DAYS 个交易日不满 40 个成熟标签, 返回空概率 (unavailable),
    避免用单一行情段的短历史冒充概率。
    返回 {日期: {"bins": {分箱: 概率或 None}, "n": 累计样本, "cut": 截止日}}。
    """
    rows = execute_query(
        f"""
        SELECT trade_date, concept_code, close_idx
        FROM {concept_index_table()}
        WHERE trade_date BETWEEN %s AND %s AND close_idx > 0
        """, (start, end))
    close = pd.DataFrame.from_records(rows)
    if close.empty:
        return {}
    close["trade_date"] = close["trade_date"].astype(str).str[:10]
    close["concept_code"] = close["concept_code"].astype(str)
    close["close_idx"] = pd.to_numeric(close["close_idx"], errors="coerce")
    close = close.pivot(index="trade_date", columns="concept_code",
                        values="close_idx").sort_index()
    trough = (close.iloc[::-1].rolling(Q4C_HORIZON, min_periods=1).min()
              .iloc[::-1].shift(-1))
    dd = (trough / close - 1.0).stack().rename("dd").reset_index()
    dd.columns = ["trade_date", "concept_code", "dd"]
    dd = dd[dd["dd"].notna()].copy()
    dd["y"] = (dd["dd"] <= Q4C_THRESHOLD).astype(int)

    risk_rows = execute_query(
        """
        SELECT trade_date::text AS trade_date, entity_code AS concept_code,
               value
        FROM rotation_signal_daily
        WHERE signal_key = 'q4a_risk_v2' AND trade_date BETWEEN %s AND %s
          AND status <> 'unavailable'
        """, (start, end))
    risk = pd.DataFrame.from_records(risk_rows)
    if risk.empty:
        return {}
    risk["trade_date"] = risk["trade_date"].str[:10]
    risk["concept_code"] = risk["concept_code"].astype(str)
    risk["risk"] = pd.to_numeric(risk["value"], errors="coerce")
    m = risk.merge(dd, on=["trade_date", "concept_code"], how="inner")
    m["bin"] = m["risk"].apply(_q4c_bin)
    m = m.dropna(subset=["bin"])
    if m.empty:
        return {}
    g = (m.groupby(["trade_date", "bin"])
         .agg(n=("y", "size"), hit=("y", "sum")).reset_index())
    piv_n = (g.pivot(index="trade_date", columns="bin", values="n")
             .fillna(0).sort_index().cumsum())
    piv_h = (g.pivot(index="trade_date", columns="bin", values="hit")
             .fillna(0).sort_index().cumsum())
    bins = list(piv_n.columns)
    dates = [str(r["trade_date"])[:10] for r in execute_query(
        f"SELECT DISTINCT trade_date FROM {state_table()} "
        "WHERE entity_type = 'concept' AND trade_date BETWEEN %s AND %s "
        "ORDER BY trade_date", (start, end))]
    if not dates:
        return {}
    # 截止日 = t 往前第 5 个交易日; 不足 5 天时用首日, 累计为 0 -> 概率为空
    cuts = [dates[max(0, i - Q4C_HORIZON)] for i in range(len(dates))]
    snap_n = piv_n.reindex(cuts, method="ffill").fillna(0)
    snap_h = piv_h.reindex(cuts, method="ffill").fillna(0)
    out: Dict[str, Dict[str, Any]] = {}
    for i, t in enumerate(dates):
        vals: Dict[str, Optional[float]] = {}
        total = 0
        warm = i < Q4C_WARMUP_DAYS + Q4C_HORIZON
        for b in bins:
            n = float(snap_n.iloc[i][b])
            h = float(snap_h.iloc[i][b])
            total += n
            vals[b] = (None if warm or n < Q4C_MIN_SAMPLE
                       else round(h / n, 4))
        out[t] = {"bins": vals, "n": int(total), "cut": cuts[i]}

    # 佐证: 波动+拥挤复合分的 20 桶校准, 与主口径同一份到期样本截断
    vc = _q4c_vol_buckets(start, end)
    if not vc.empty:
        vcm = vc.merge(dd, on=["trade_date", "concept_code"], how="inner")
        if not vcm.empty:
            g2 = (vcm.groupby(["trade_date", "vc_bucket"])
                  .agg(n=("y", "size"), hit=("y", "sum")).reset_index())
            vn = (g2.pivot(index="trade_date", columns="vc_bucket", values="n")
                  .fillna(0).sort_index().cumsum())
            vh = (g2.pivot(index="trade_date", columns="vc_bucket", values="hit")
                  .fillna(0).sort_index().cumsum())
            vsnap_n = vn.reindex(cuts, method="ffill").fillna(0)
            vsnap_h = vh.reindex(cuts, method="ffill").fillna(0)
            by_date = {str(d): dict(zip(g["concept_code"], g["vc_bucket"]))
                       for d, g in vc.groupby("trade_date")}
            score_by_date = {str(d): dict(zip(g["concept_code"], g["vc_score"]))
                             for d, g in vc.groupby("trade_date")}
            for i, t in enumerate(dates):
                item = out.get(t)
                if item is None:
                    continue
                vbins: Dict[int, Optional[float]] = {}
                warm = i < Q4C_WARMUP_DAYS + Q4C_HORIZON
                for b in vn.columns:
                    n = float(vsnap_n.iloc[i][b])
                    h = float(vsnap_h.iloc[i][b])
                    vbins[int(b)] = (None if warm or n < Q4C_MIN_SAMPLE
                                     else round(h / n, 4))
                item["vol_bins"] = vbins
                item["vol_buckets"] = by_date.get(t) or {}
                item["vol_scores"] = score_by_date.get(t) or {}
    return out


def _q5c_stage_bucket(stage: str) -> str:
    """阶段 -> 4 桶: 上行(推进/高潮)、退潮、分歧、低位(发酵/冰点/未判断)."""
    table = Q5C_STAGE_BUCKETS_HMM
    return table.get(str(stage), "low")


def _q5c_tier_group(tier: Optional[str]) -> Optional[str]:
    """当日档位 -> 校准表的 4 档; 断板与休眠合并为弱档."""
    if tier is None:
        return None
    return Q5C_TIER_GROUPS.get(str(tier), "weak")


def _q5c_days_bucket(stage_days: Optional[float]) -> str:
    d = 0 if stage_days is None else int(stage_days)
    if d <= 3:
        return "1-3"
    if d <= 7:
        return "4-7"
    return "8+"


def build_q5c_series(start: str, end: str) -> Dict[str, Dict[str, Any]]:
    """逐日 Q5c 校准: 当日档位 x 阶段桶 -> 未来 3 日爆发率.

    历史档位严格复刻生产 compute_panel: 绝对涨停结构 + 放量确认 + 点火强化
    + 断板/休眠; 只用有严格涨停明细的交易日, 避免把缺失日算成休眠。
    标签 t+1~t+3 到期后才进入累计; 每格至少 Q5C_MIN_SAMPLE 个成熟样本,
    不做逐级回退, 样本不足输出 None。
    返回 {日期: {"burst": {格: 概率}, "n": 累计样本, "cut": 截止日,
                 "ignite": {格: 概率}, "ignite_n": 累计样本}}。
    """
    rows = execute_query(
        f"""
        SELECT s.trade_date, s.entity_key AS concept_code,
               s.limit_up_count, s.new_first_board, s.lianban_count,
               s.highest_board, s.turnover_pct,
               COALESCE(v.stage, s.stage) AS stage,
               COALESCE(v.stage_days, s.stage_days) AS stage_days
        FROM {state_table()} s
        LEFT JOIN trade_rotation_state_stage_v2 v
          ON v.trade_date = s.trade_date AND v.entity_key = s.entity_key
         AND v.state_version = '{STATE_VERSION}' AND v.entity_type = 'concept'
        WHERE s.entity_type = 'concept' AND s.trade_date BETWEEN %s AND %s
        """, (start, end))
    df = pd.DataFrame.from_records(rows)
    if df.empty:
        return {}
    df["trade_date"] = df["trade_date"].astype(str).str[:10]
    df["concept_code"] = df["concept_code"].astype(str)
    for c in ("limit_up_count", "new_first_board", "lianban_count",
              "highest_board"):
        df[c] = pd.to_numeric(df[c], errors="coerce").fillna(0).astype(int)
    df["turnover_pct"] = pd.to_numeric(df["turnover_pct"], errors="coerce")
    df["stage"] = df["stage"].fillna("unknown").astype(str)

    # 覆盖日: 严格涨停明细缺失的交易日不判档, 也不进入历史样本
    cov = {str(r["trade_date"])[:10] for r in execute_query(
        "SELECT DISTINCT trade_date FROM dragon_limit_up_daily "
        "WHERE is_strict_limit_up = TRUE AND trade_date BETWEEN %s AND %s",
        (start, end))}
    # 结构表按 E(t) 重建, 有结构的日期直接采用, 覆盖日同步扩展
    sp = load_structure_panel(start, end)
    if not sp.empty:
        cov |= set(sp["trade_date"].unique())
    ignition_keys = set()
    for r in execute_query(
            "SELECT trade_date, concept_code FROM rotation_ignition_observation "
            "WHERE trade_date BETWEEN %s AND %s", (start, end)):
        ignition_keys.add((str(r["trade_date"])[:10], str(r["concept_code"])))

    # 上一交易日涨停家数: 与生产一致, 按全局日期对齐, 缺行记 0
    dates = sorted(df["trade_date"].unique())
    prev_of = {d: dates[i - 1] for i, d in enumerate(dates) if i > 0}
    prev = df[["trade_date", "concept_code", "limit_up_count"]].rename(
        columns={"trade_date": "prev_date", "limit_up_count": "prev_lu"})
    df["prev_date"] = df["trade_date"].map(prev_of)
    df = df.merge(prev, on=["prev_date", "concept_code"], how="left")
    df["prev_lu"] = pd.to_numeric(df["prev_lu"], errors="coerce").fillna(0)

    # 结构口径: 有重建结构的 concept-day 覆盖状态表字段; 其余日期仍用状态表口径
    if not sp.empty:
        sp2 = sp.rename(columns={
            "limit_up_count": "st_lu", "new_first_board": "st_nf",
            "lianban_count": "st_lb", "highest_board": "st_hb",
            "prev_limit_up_count": "st_plu"})
        df = df.merge(sp2, on=["trade_date", "concept_code"], how="left")
        df["limit_up_count"] = (df["st_lu"].fillna(df["limit_up_count"])
                                .astype(int))
        df["new_first_board"] = (df["st_nf"].fillna(df["new_first_board"])
                                 .astype(int))
        df["lianban_count"] = (df["st_lb"].fillna(df["lianban_count"])
                               .astype(int))
        df["highest_board"] = (df["st_hb"].fillna(df["highest_board"])
                               .astype(int))
        df["prev_lu"] = df["st_plu"].fillna(df["prev_lu"]).astype(int)

    # 放量确认按当日全市场截面排名, 必须在过滤覆盖日之前计算
    df["vol_confirm"] = (df.groupby("trade_date")["turnover_pct"]
                         .rank(pct=True).fillna(0.0) >= 0.7)
    df["ignite"] = [(t, c) in ignition_keys
                    for t, c in zip(df["trade_date"], df["concept_code"])]
    lu, nf, hb = (df["limit_up_count"], df["new_first_board"],
                  df["highest_board"])
    strong = (lu >= 5) | ((lu >= 3) & (nf >= 2)) | (df["ignite"] & (lu >= 3))
    mid = ((lu >= 2) & ((nf >= 1) | (hb >= 2))) | (df["ignite"] & (lu >= 2))
    tier = pd.Series("dormant", index=df.index)
    tier = tier.mask(df["prev_lu"] >= 1, "fading")
    tier = tier.mask(lu >= 1, "steady")
    tier = tier.mask(mid, "rising")
    tier = tier.mask(strong & ~df["vol_confirm"], "rising")
    tier = tier.mask(strong & df["vol_confirm"], "burst")
    df["tier"] = tier
    df["is_burst"] = (df["tier"] == "burst").astype(int)

    df = df[df["trade_date"].isin(cov)].copy()
    if df.empty:
        return {}
    df = df.sort_values(["concept_code", "trade_date"]).reset_index(drop=True)
    g = df.groupby("concept_code", sort=False)["is_burst"]
    # 未来 3 个观测日内任一日 burst; 末尾不足 3 日的标签不完整, 置空不累计
    df["y"] = pd.concat([g.shift(-1), g.shift(-2), g.shift(-3)],
                        axis=1).max(axis=1)

    # 佐证所用"偏热"概率: 11 档 p_next3_hmm 里 冲高+高潮 的占比
    cli = execute_query(
        "SELECT trade_date::text AS trade_date, concept_code, p_next3_hmm "
        "FROM rotation_state_card_daily WHERE trade_date BETWEEN %s AND %s",
        (start, end))
    cdf = pd.DataFrame.from_records(cli)
    if cdf.empty:
        return {}
    cdf["trade_date"] = cdf["trade_date"].str[:10]
    cdf["concept_code"] = cdf["concept_code"].astype(str)
    cdf["p_next3_climax"] = [
        float(sum((v or 0.0) for k, v in (d or {}).items()
                  if k in ("high_spike", "climax")))
        if isinstance(d, dict) else 0.0
        for d in cdf["p_next3_hmm"]]
    df = df.merge(cdf, on=["trade_date", "concept_code"], how="left")
    df["climax_tier"] = (df.groupby("trade_date")["p_next3_climax"]
                         .rank(pct=True).mul(3).clip(upper=2.999)
                         .fillna(0).astype(int))
    df["cell"] = (df["tier"].map(_q5c_tier_group) + "|"
                  + df["stage"].map(_q5c_stage_bucket))
    df["icell"] = (df["stage_days"].map(_q5c_days_bucket) + "|"
                   + df["climax_tier"].astype(str))
    df["icell_ok"] = df["tier"].isin(Q5C_IGNITE_TIERS)

    used = df.dropna(subset=["y"]).copy()
    if used.empty:
        return {}
    g1 = (used.groupby(["trade_date", "cell"])
          .agg(n=("y", "size"), hit=("y", "sum")).reset_index())
    pn = g1.pivot(index="trade_date", columns="cell", values="n") \
        .fillna(0).cumsum()
    ph = g1.pivot(index="trade_date", columns="cell", values="hit") \
        .fillna(0).cumsum()
    iu = used[used["icell_ok"]]
    in_ = pd.DataFrame()
    ih = pd.DataFrame()
    if not iu.empty:
        g2 = (iu.groupby(["trade_date", "icell"])
              .agg(n=("y", "size"), hit=("y", "sum")).reset_index())
        in_ = g2.pivot(index="trade_date", columns="icell", values="n") \
            .fillna(0).cumsum()
        ih = g2.pivot(index="trade_date", columns="icell", values="hit") \
            .fillna(0).cumsum()

    out_dates = sorted(df["trade_date"].unique())
    # 截止日 = t 往前第 3 个交易日: 该日标签的 t+1~t+3 都已到期
    cuts = [out_dates[max(0, i - Q5C_HORIZON)] for i in range(len(out_dates))]
    snap_n = pn.reindex(cuts, method="ffill").fillna(0)
    snap_h = ph.reindex(cuts, method="ffill").fillna(0)
    isnap_n = (in_.reindex(cuts, method="ffill").fillna(0)
               if not in_.empty else pd.DataFrame())
    isnap_h = (ih.reindex(cuts, method="ffill").fillna(0)
               if not ih.empty else pd.DataFrame())
    out: Dict[str, Dict[str, Any]] = {}
    for i, t in enumerate(out_dates):
        vals: Dict[str, Optional[float]] = {}
        total = 0
        for c in pn.columns:
            n = float(snap_n.iloc[i][c])
            h = float(snap_h.iloc[i][c])
            total += n
            vals[c] = (round(h / n, 4) if n >= Q5C_MIN_SAMPLE else None)
        ivals: Dict[str, Optional[float]] = {}
        itotal = 0
        for c in in_.columns:
            n = float(isnap_n.iloc[i][c])
            h = float(isnap_h.iloc[i][c])
            itotal += n
            ivals[c] = (round(h / n, 4) if n >= Q5C_MIN_SAMPLE else None)
        out[t] = {"burst": vals, "n": int(total), "cut": cuts[i],
                  "ignite": ivals, "ignite_n": int(itotal)}
    return out


def _q4c_stage_rate(stage: str, stage_days: Optional[float]) -> float:
    """Q4c 佐证: 阶段 x 天数 的 5 日 -8% 回撤实测基线."""
    d = 0 if stage_days is None else int(stage_days)
    row = Q4C_STAGE_RATE_HMM.get(stage)
    if row is None:
        return Q4C_STAGE_RATE_HMM_FALLBACK
    return row[0] if d <= 3 else (row[1] if d <= 7 else row[2])

    if stage == "advance":
        return 0.065 if d <= 3 else (0.054 if d <= 7 else 0.036)
    if stage == "climax":
        return 0.078 if d <= 3 else (0.115 if d <= 7 else 0.155)
    if stage == "diverge":
        return 0.085
    if stage == "ebb":
        return 0.112
    if stage == "ferment":
        return 0.078
    if stage == "ice":
        return 0.052
    return 0.111 if stage == "unknown" else 0.075
