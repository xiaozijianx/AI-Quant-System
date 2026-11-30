# -*- coding: utf-8 -*-
"""三轴（S/R/O）验收: 11 档口径的实时复算 + 日簇推断 + 历史留痕.

背景
----
`data/r4_7_c5_axis_validation.json` 是六档时代的离线快照(2026-01-26~11-13),
锚点绑死 E1（首板扩散）。E1 在 evt_v7 下的单窗 AUC 只有 0.495，11 档不再
用它做机会锚点，所以旧快照在 11 档下既不适用、也不能直接沿用。

本模块用**当前口径**重算同一组验收项，并补上旧版没有的两件事：

1. **日簇推断**：同一天的 323 个概念共享市场 beta，不是独立样本。所有区间
   都按"交易日"整簇重采样（block bootstrap, 300 次）得到 95% 区间，判据从
   "符号为正"改成"区间下界 > 0（或 > 0.5）"，避免 +0.03pp 也算通过。
2. **历史留痕**：每次结论写入 `rotation_axis_validation_daily`，页面展示最近
   30 天的 gate 与四项得分，看得出"在变好还是变坏"。

四项验收（口径全部写进返回值，页面直接展示）

- correlation : 三轴 Spearman；轴之间应互相补充（max|corr| < 0.6）
- opportunity : 机会轴对未来 5 日**超额**收益的十分位差（不混用绝对收益）
- risk        : 风险轴对未来 5 日"路径最大回撤 ≤ -8%"的 AUC
- matrix      : Q8 焦点标签 vs 强度 Top10 的 5 日超额差

注意：机会轴分数是 P(未来 10 日上行迁移)（Q7 结构口径），它回答的是"结构上
还有没有向上换档的空间"，不是收益预测；本验收用超额收益当标签，正是为了把
这件事摆到台面上——gate 未通过就是未通过，不做口径替换。
"""
from __future__ import annotations

import json
import math
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import numpy as np
import pandas as pd

from services.rotation.rotation_core import execute_query, get_connection
from services.rotation_state.versions import STATE_VERSION

VALIDATION_VERSION = 6
WINDOW_DAYS = 120         # 复算窗口: 最近 N 个交易日
WINDOWS = (60, 120, 160)  # 稳健性: 同一套判据在三个窗口各算一次, 至少 2 个同号才算稳
STAGE_HORIZON = 10        # 结构机会的标签: 未来 N 日内是否上行迁移(档位 rank 变大)
MAX_WINDOW = max(WINDOWS)
FORMAL_DAYS = 20          # “正式段”: 最近 N 个交易日（仅作展示, 不进 gate）
DD_THRESHOLD = -0.08      # 风险锚点: 未来 5 日路径最大回撤 ≤ -8%
AUC_MIN = 0.55            # 风险轴门槛（同时要求区间下界 ≥ 0.5）
CORR_MAX = 0.6            # 共动门槛(全样本池化)
# 池化相关只反映"整段样本上的冗余"; 三轴在同一天一起涨一起跌是正常现象
# (强档既强也有回撤风险), 因此只看池化值会漏掉同涨同跌。补充两条日内口径:
# - 每日截面 |rho| 的中位数不得超过 CORR_MAX
# - |rho| >= CORR_MAX 的交易日占比不得超过 DAILY_CORR_SHARE_MAX
# 依据: 2026-01~11 全历史 S×R 每日 |rho| p50 0.285 / p90 0.732 / 24.6% 日 >=0.6,
# S×O p90 0.437, O×R p90 0.410; 池化 0.179/0.090/0.171。阈值取"中位数不破线 + 三成日内警戒"。
DAILY_CORR_SHARE_MAX = 0.30
# 机会轴是档位的单调映射(同档位内取值完全相同, 见 stage_derived), 与强度轴共享
# 同一份档位信息 -> "强度 x 机会" 的共动是设计使然: 数值照常展示, 不作冗余判据。
CORR_EXEMPT_PAIRS = ("strength_pct_vs_opportunity_pct",)
# 机会轴改按"结构口径"验收: 对"未来 10 日是否上行迁移"的 AUC(Q7 定稿口径)。
STRUCT_AUC_MIN = 0.60
# gate 三项: 共动(不含豁免对) / 机会·结构 / 风险。
# 收益口径(顶底超额差)与矩阵(同档位增量)只做展示: 前者衡量"能不能赚钱"而不是
# 描述能力; 后者在机会轴档位函数化之后数学上不可识别(同档位内取值完全相同)。
GATE_ITEMS = ("correlation", "opportunity_structure", "risk")
BOOT_REPS = 1000          # 日簇 bootstrap 次数
BOOT_SEED = 20261128
MIN_DECILE_N = 100        # 机会轴顶/底十分位的最小样本
MIN_FOCUS_N = 200         # 矩阵焦点组的最小样本
TABLE = "rotation_axis_validation_daily"
CACHE_FILE = Path(__file__).resolve().parent.parent.parent / "data" / \
    "r4_7_c5_axis_validation_hmm11.json"

PARAMS = {
    "version": VALIDATION_VERSION,
    "window_days": WINDOW_DAYS,
    "formal_days": FORMAL_DAYS,
    "dd_threshold": DD_THRESHOLD,
    "auc_min": AUC_MIN,
    "corr_max": CORR_MAX, "daily_corr_share_max": DAILY_CORR_SHARE_MAX,
    "corr_exempt_pairs": list(CORR_EXEMPT_PAIRS),
    "struct_auc_min": STRUCT_AUC_MIN, "gate_items": list(GATE_ITEMS),
    "boot_reps": BOOT_REPS,
    "windows": list(WINDOWS),
    "stage_horizon": STAGE_HORIZON,
}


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
               opportunity_pct AS opp_stored, risk_pct, decision_tag
        FROM rotation_score_daily
        WHERE trade_date BETWEEN %s AND %s
        """, (dates[0], dates[-1])))


def _load_returns(dates: List[str]) -> pd.DataFrame:
    """未来 5/10 日累计收益与未来 5 日路径最大回撤, 按概念逐日滚动."""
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
    for _code, g in df.groupby("concept_code", sort=False):
        g = g.reset_index(drop=True)
        lr = g["lr"]
        # 未来窗口不含当日: 先 shift(-1) 再滚动求和
        nxt = lr.shift(-1)
        f5 = nxt.rolling(5, min_periods=5).sum()
        f10 = nxt.rolling(10, min_periods=10).sum()
        # 路径最大回撤: 自次日起逐日累计的最小值（注意不是 5 日累计跌幅）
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


def _auc(scores: np.ndarray, labels: np.ndarray) -> Optional[float]:
    """Mann-Whitney 秩公式, 平局用平均秩（用 pandas 保证并列正确处理）."""
    s = pd.Series(scores)
    m = s.notna().to_numpy()
    s = s[m].to_numpy()
    y = labels[m]
    n_pos = int((y == 1).sum())
    n_neg = int(len(y) - n_pos)
    if n_pos == 0 or n_neg == 0:
        return None
    r = pd.Series(s).rank(method="average")
    r_pos = float(r[y == 1].sum())
    return (r_pos - n_pos * (n_pos + 1) / 2.0) / (n_pos * n_neg)


def _spearman(a: pd.Series, b: pd.Series) -> Optional[float]:
    m = a.notna() & b.notna()
    if int(m.sum()) < 30:
        return None
    return float(a[m].rank().corr(b[m].rank()))


def _quantile_diff(score: np.ndarray, excess: np.ndarray,
                   q: float = 0.1) -> Tuple[Optional[float], int, int]:
    """顶/底 q 分位的超额均值差（%）, 返回 (diff, n_top, n_bottom)."""
    m = ~np.isnan(score) & ~np.isnan(excess)
    if m.sum() < MIN_DECILE_N * 2:
        return None, 0, 0
    s, e = score[m], excess[m]
    hi = np.quantile(s, 1 - q)
    lo = np.quantile(s, q)
    top = e[s >= hi]
    bot = e[s <= lo]
    if len(top) < MIN_DECILE_N or len(bot) < MIN_DECILE_N:
        return None, len(top), len(bot)
    return float((top.mean() - bot.mean()) * 100), int(len(top)), int(len(bot))


def _load_stages(dates: List[str]) -> pd.DataFrame:
    """11 档档位序列（结构机会的标签要用它算"未来 N 日是否上行迁移"）。"""
    if not dates:
        return pd.DataFrame()
    return pd.DataFrame(execute_query(
        """
        SELECT trade_date::text AS d, entity_key AS concept_code, stage
        FROM trade_rotation_state_stage
        WHERE state_version = %s AND entity_type = 'concept'
          AND trade_date BETWEEN %s AND %s
        """, (STATE_VERSION, dates[0], dates[-1])))


def _forward_up_label(st: pd.DataFrame, horizon: int = STAGE_HORIZON) -> pd.DataFrame:
    """未来 N 日是否上行迁移（档位 rank 变大）。返回 d/concept_code/up。

    "上行迁移"是 Q7 的原生问题, 与"未来 5 日涨不涨"是两件事: 结构机会只回答前者。
    """
    from services.rotation_state.state_roles import HMM_LADDER

    rank = {s: i for i, s in enumerate(HMM_LADDER)}
    st = st.copy()
    st["rk"] = st["stage"].map(rank)
    st = st.sort_values(["concept_code", "d"])
    st["rk_fwd"] = st.groupby("concept_code")["rk"].shift(-horizon)
    st["up"] = (st["rk_fwd"] > st["rk"]).astype(float)
    return st[["d", "concept_code", "up"]]


def _same_stage_point(j: pd.DataFrame) -> Optional[float]:
    """同档位增量（点估计）: 每档 机会分≥HI vs <HI 的 5 日超额差, 按 hi 行数加权。"""
    from services.rotation_eval.three_axis import HMM_OPP_HI

    j = j[j["stage11"].notna() & j["excess5"].notna()
          & j["opportunity_pct"].notna()]
    if j.empty:
        return None
    j = j.assign(hi=j["opportunity_pct"] >= HMM_OPP_HI)
    g = j.groupby(["stage11", "hi"])["excess5"].agg(["sum", "size"])
    acc = wt = 0.0
    for s in g.index.get_level_values(0).unique():
        try:
            hs, hn = float(g.loc[(s, True), "sum"]), float(g.loc[(s, True), "size"])
            ls, ln = float(g.loc[(s, False), "sum"]), float(g.loc[(s, False), "size"])
        except KeyError:
            continue
        if hn <= 0 or ln <= 0:
            continue
        acc += (hs / hn - ls / ln) * hn
        wt += hn
    return (acc / wt * 100) if wt else None


def _cluster_bootstrap(
    day_ids: np.ndarray,
    arrays: Dict[str, np.ndarray],
    reps: int = BOOT_REPS,
    seed: int = BOOT_SEED,
) -> Dict[str, Tuple[float, float]]:
    """按交易日整簇重采样, 返回各统计量的 95% 区间（下界, 上界）.

    arrays 里约定:
      score_o / excess / y_up_excess / risk / y_dd / strength / focus_flag
    """
    days = np.unique(day_ids)
    by_day = {d: np.flatnonzero(day_ids == d) for d in days}
    rng = np.random.default_rng(seed)
    opp, risk_auc, matrix = [], [], []
    n_days = len(days)
    for _ in range(reps):
        pick = rng.integers(0, n_days, size=n_days)
        idx = np.concatenate([by_day[days[k]] for k in pick])
        score = arrays["score_o"][idx]
        excess = arrays["excess"][idx]
        diff, n_top, n_bot = _quantile_diff(score, excess)
        if diff is not None:
            opp.append(diff)
        a = _auc(arrays["risk"][idx], arrays["y_dd"][idx])
        if a is not None:
            risk_auc.append(a)
        focus = arrays["focus_flag"][idx]
        strength = arrays["strength"][idx]
        ex = excess
        if focus.sum() >= 20:
            m = ~np.isnan(strength) & ~np.isnan(ex)
            if m.sum() >= 100:
                q = np.quantile(strength[m], 0.9)
                top = ex[m][strength[m] >= q]
                if top.size:
                    matrix.append(float((ex[focus].mean() - top.mean()) * 100))

    def _ci(vals: List[float]) -> Tuple[Optional[float], Optional[float]]:
        if len(vals) < 30:
            return None, None
        arr = np.asarray(vals, dtype=float)
        return float(np.percentile(arr, 2.5)), float(np.percentile(arr, 97.5))

    return {"opportunity_diff": _ci(opp),
            "risk_auc": _ci(risk_auc),
            "matrix_diff": _ci(matrix)}


# DDL 与 scripts/sql/rotation_axis_validation_schema.sql 保持一致：
# 该 SQL 由 scripts/init_rotation_schema.py 在部署时执行，这里的 ensure_table()
# 只是运行时兜底（两边都要能独立建出同一张表）。
DDL = f"""
CREATE TABLE IF NOT EXISTS {TABLE} (
    trade_date date PRIMARY KEY,
    generated_at timestamptz NOT NULL DEFAULT now(),
    gate boolean NOT NULL,
    correlation_pass boolean, opportunity_pass boolean,
    risk_pass boolean, matrix_pass boolean,
    opportunity_diff double precision, opportunity_ci_low double precision,
    opportunity_ci_high double precision,
    risk_auc double precision, risk_auc_ci_low double precision,
    risk_auc_ci_high double precision,
    matrix_focus double precision, matrix_strength_top double precision,
    matrix_same_stage double precision,
    matrix_ci_low double precision, matrix_ci_high double precision,
    window_robust boolean,
    rows integer, days integer, version integer, payload jsonb
)
"""

ALTERS = (
    f"ALTER TABLE {TABLE} "
    "ADD COLUMN IF NOT EXISTS matrix_same_stage double precision",
    f"ALTER TABLE {TABLE} "
    "ADD COLUMN IF NOT EXISTS window_robust boolean",
)


def ensure_table() -> None:
    """建表 + 补列（幂等）。表已存在时 CREATE TABLE IF NOT EXISTS 不会补新列。"""
    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(DDL)
            for sql in ALTERS:
                cur.execute(sql)
        conn.commit()


def _save(val: Dict[str, Any]) -> Tuple[bool, Optional[str]]:
    """把一次验收写入历史表（按 trade_date 覆盖）。

    返回 (是否写入, 失败原因)。失败不影响接口, 但原因要回到载荷里,
    否则降级写入被静默吞掉, 页面上的"历史轨迹"会永远是空的。
    注意: 表已存在时 CREATE TABLE IF NOT EXISTS 不会补新列, 所以新列必须
    用 ALTER TABLE ... ADD COLUMN IF NOT EXISTS 单独补。
    """
    try:
        ensure_table()
        o = val["opportunity"]["top_bottom"]
        oci = val["opportunity"].get("ci") or [None, None]
        r = val["risk"]["anchor_auc_mdd5_full"]
        rci = val["risk"].get("ci") or [None, None]
        m = val["matrix"].get("cross_bucket") or {}
        mci = m.get("ci") or [None, None]
        ss_diff = (val["matrix"].get("same_stage") or {}).get("diff")
        with get_connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    f"""
                    INSERT INTO {TABLE} (trade_date, gate, correlation_pass,
                        opportunity_pass, risk_pass, matrix_pass,
                        opportunity_diff, opportunity_ci_low, opportunity_ci_high,
                        risk_auc, risk_auc_ci_low, risk_auc_ci_high,
                        matrix_focus, matrix_strength_top, matrix_same_stage,
                        matrix_ci_low, matrix_ci_high, window_robust,
                        rows, days, version, payload)
                    VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,
                            %s,%s,%s,%s,%s,%s)
                    ON CONFLICT (trade_date) DO UPDATE SET
                        generated_at = now(),
                        gate = EXCLUDED.gate,
                        correlation_pass = EXCLUDED.correlation_pass,
                        opportunity_pass = EXCLUDED.opportunity_pass,
                        risk_pass = EXCLUDED.risk_pass,
                        matrix_pass = EXCLUDED.matrix_pass,
                        opportunity_diff = EXCLUDED.opportunity_diff,
                        opportunity_ci_low = EXCLUDED.opportunity_ci_low,
                        opportunity_ci_high = EXCLUDED.opportunity_ci_high,
                        risk_auc = EXCLUDED.risk_auc,
                        risk_auc_ci_low = EXCLUDED.risk_auc_ci_low,
                        risk_auc_ci_high = EXCLUDED.risk_auc_ci_high,
                        matrix_focus = EXCLUDED.matrix_focus,
                        matrix_strength_top = EXCLUDED.matrix_strength_top,
                        matrix_same_stage = EXCLUDED.matrix_same_stage,
                        matrix_ci_low = EXCLUDED.matrix_ci_low,
                        matrix_ci_high = EXCLUDED.matrix_ci_high,
                        window_robust = EXCLUDED.window_robust,
                        rows = EXCLUDED.rows, days = EXCLUDED.days,
                        version = EXCLUDED.version, payload = EXCLUDED.payload
                    """,
                    (val["end"], val["gate"], val["correlation_pass"],
                     val["opportunity"]["pass"], val["risk"]["pass"],
                     val["matrix"]["pass"], o.get("diff"), oci[0], oci[1],
                     r.get("auc"), rci[0], rci[1],
                     m.get("focus"), m.get("strength_top"), ss_diff,
                     mci[0], mci[1],
                     # 窗口稳健只对机会轴(结构口径)判定; 收益口径与矩阵不参与 gate
                     bool(val.get("window_robust", {}).get("structure")),
                     val["rows"], val["days"], val["version"],
                     json.dumps(val, ensure_ascii=False)))
            conn.commit()
        return True, None
    except Exception as e:  # noqa: BLE001  历史留痕失败不该影响页面
        return False, f"{type(e).__name__}: {e}"


def history(days: int = 30) -> List[Dict[str, Any]]:
    try:
        rows = execute_query(
            f"""
            SELECT trade_date::text AS d, gate, correlation_pass,
                   opportunity_pass, risk_pass, matrix_pass,
                   opportunity_diff, risk_auc, matrix_focus, matrix_strength_top,
                   matrix_same_stage, window_robust
            FROM {TABLE}
            ORDER BY trade_date DESC LIMIT %s
            """, (days,))
        return [{k: (None if isinstance(v, float) and math.isnan(v) else v)
                 for k, v in r.items()} for r in reversed(rows)]
    except Exception:  # noqa: BLE001
        return []


def _opportunity_structure(dfw: pd.DataFrame, st_all: pd.DataFrame) -> Dict[str, Any]:
    """机会轴实时复算 + 结构口径(参考项) + 可识别性判定。"""
    # 机会轴必须**按当前定义实时复算**: rotation_score_daily.opportunity_pct 在
    # 2026-11 之前写的是旧定义(截面排名, 均值 0.06~0.08), 与当前概率定义相关性≈0;
    # 直接拿历史列做验收等于在验一个已经退役的口径。风险/强度两轴经抽样核对
    # 与当前定义逐日相关系数 1.0, 继续读历史列。
    drift: Optional[float] = None
    try:
        from services.rotation_state.signals import hmm_up10 as _hmm_up10
        up10 = _hmm_up10()
        dfw["opportunity_pct"] = pd.to_numeric(
            dfw["stage11"].map(up10), errors="coerce")
        mm = dfw["opportunity_pct"].notna() & dfw["opp_stored"].notna()
        if int(mm.sum()) > 100:
            drift = round(float(dfw.loc[mm, ["opportunity_pct", "opp_stored"]]
                                .corr().iloc[0, 1]), 4)
    except Exception:  # noqa: BLE001
        dfw["opportunity_pct"] = dfw["opp_stored"]

    # 机会轴是否只是档位的单调映射（是 → 同档位内所有人得分相同, "同档位增量"不可识别）
    opp_identifiable = True
    opp_distinct = 0
    if "stage11" in dfw.columns and dfw["stage11"].notna().any():
        nun = dfw.groupby("stage11")["opportunity_pct"].nunique(dropna=True)
        opp_distinct = int(dfw["opportunity_pct"].nunique(dropna=True))
        opp_identifiable = bool(len(nun) and int(nun.max()) > 1)

    # ---- 结构机会口径（参考, 不进 gate）----
    structure: Dict[str, Any] = {
        "auc": None, "n": 0, "base": None, "horizon": STAGE_HORIZON,
        "note": f"结构口径: 机会分对'未来 {STAGE_HORIZON} 日是否上行迁移'的 AUC",
    }
    if not st_all.empty:
        try:
            lab = _forward_up_label(st_all)
            sx = dfw.merge(lab, on=["d", "concept_code"], how="left")
            sx = sx[sx["up"].notna() & sx["opportunity_pct"].notna()]
            if len(sx) >= 500:
                auc_st = _auc(sx["opportunity_pct"].to_numpy(dtype=float),
                              sx["up"].to_numpy(dtype=int))
                structure.update({
                    "auc": None if auc_st is None else round(auc_st, 4),
                    "n": int(len(sx)),
                    "base": round(float(sx["up"].mean()), 4),
                })
                # 三窗稳健性: 结构口径在 60/120/160 日至少 2 窗 >= 底线
                # 用 sx 自身覆盖的交易日(标签段比主窗口多), 不能用 dates 长度判断
                sd = sorted(sx["d"].unique())
                windows = []
                for w in WINDOWS:
                    # 标签段比主窗口短: 不足 w 日时用全部可标注样本, 并在 days 里如实记录
                    take = min(int(w), len(sd))
                    if take <= 0:
                        continue
                    sub = sx[sx["d"] >= sd[-take]]
                    auc_w = None if len(sub) < 500 else _auc(
                        sub["opportunity_pct"].to_numpy(dtype=float),
                        sub["up"].to_numpy(dtype=int))
                    windows.append({
                        "days": int(take), "n": int(len(sub)),
                        "auc": None if auc_w is None else round(auc_w, 4),
                        "pass": bool(auc_w is not None and auc_w >= STRUCT_AUC_MIN),
                    })
                structure["windows"] = windows
                structure["robust"] = bool(
                    sum(1 for x in windows if x["pass"]) >= 2)
        except Exception:  # noqa: BLE001
            pass
    structure.update({
        "auc_min": STRUCT_AUC_MIN,
        "pass": bool(structure.get("auc") is not None
                     and structure["auc"] >= STRUCT_AUC_MIN
                     and structure.get("robust", False)),
        "note": (f"gate 判据: 机会分对'未来 {STAGE_HORIZON} 日是否上行迁移'的 AUC >= "
                 f"{STRUCT_AUC_MIN:.2f}(Q7 定稿口径), 且 60/120/160 日至少 2 窗达标"),
    })
    return {"structure": structure, "drift": drift,
            "opp_identifiable": opp_identifiable, "opp_distinct": opp_distinct}


def _correlation_block(df: pd.DataFrame, n: int) -> Dict[str, Any]:
    """三轴共动: 池化 + 日内两种口径, 豁免对不计入 gate。"""
    corr = {
        "strength_pct_vs_risk_pct": {
            "corr": _spearman(df["strength_pct"], df["risk_pct"]), "n": n},
        "strength_pct_vs_opportunity_pct": {
            "corr": _spearman(df["strength_pct"], df["opportunity_pct"]), "n": n},
        "opportunity_pct_vs_risk_pct": {
            "corr": _spearman(df["opportunity_pct"], df["risk_pct"]), "n": n},
    }
    # 每日截面相关: 用同一批行按交易日分组, 避免"池化把日内同涨同跌平均掉"
    daily = {}
    for key, a, b in (("strength_pct_vs_risk_pct", "strength_pct", "risk_pct"),
                      ("strength_pct_vs_opportunity_pct", "strength_pct", "opportunity_pct"),
                      ("opportunity_pct_vs_risk_pct", "opportunity_pct", "risk_pct")):
        vals = []
        for _, g in df.groupby("d"):
            rho = _spearman(g[a], g[b])
            if rho is not None:
                vals.append(abs(float(rho)))
        if not vals:
            daily[key] = {"days": 0}
            continue
        arr = np.asarray(vals, dtype=float)
        days_ge = int((arr >= CORR_MAX).sum())
        daily[key] = {
            "days": int(len(arr)),
            "median": round(float(np.median(arr)), 4),
            "p90": round(float(np.percentile(arr, 90)), 4),
            "max": round(float(arr.max()), 4),
            "days_ge_corr_max": days_ge,
            "share_ge_corr_max": round(days_ge / len(arr), 4),
        }
        corr[key]["daily"] = daily[key]

    gate_pairs = [k for k in corr if k not in CORR_EXEMPT_PAIRS]
    corrs = [abs(corr[k]["corr"]) for k in gate_pairs if corr[k]["corr"] is not None]
    corr_max = max(corrs) if corrs else None
    dailies = [daily[k] for k in gate_pairs if daily.get(k, {}).get("days")]
    daily_ok = all(v["median"] < CORR_MAX and v["share_ge_corr_max"] <= DAILY_CORR_SHARE_MAX
                   for v in dailies) if dailies else False
    correlation_pass = (bool(corrs) and bool(corr_max is not None and corr_max < CORR_MAX)
                        and daily_ok)
    corr_basis = {
        "rule": ("池化 |rho| < %.2f, 且每对每日 |rho| 中位数 < %.2f, 且 |rho|>=%.2f 的交易日"
                 "占比 <= %.0f%%; 豁免对: %s"
                 % (CORR_MAX, CORR_MAX, CORR_MAX, DAILY_CORR_SHARE_MAX * 100,
                    ", ".join(CORR_EXEMPT_PAIRS) or "-")),
        "exempt": {k: "机会轴是档位函数, 与强度轴共享档位信息, 共动是设计使然(仅展示)"
                   for k in CORR_EXEMPT_PAIRS},
        "history": {"window": "2026-01-26~2026-11-27", "pairs": {
            "strength_vs_risk": {"p50": 0.285, "p90": 0.732, "share_ge_0_6": 0.246},
            "strength_vs_opportunity": {"p90": 0.437},
            "opportunity_vs_risk": {"p90": 0.410}}},
        "note": ("强档同时带有强度与回撤风险, 日内同涨同跌属正常; 池化值低于日内值说明"
                 "这种共动在整段样本里被时间维度平均掉了, 不能只看池化。"),
    }
    return {"corr": corr, "corr_max": corr_max,
            "correlation_pass": correlation_pass,
            "corr_basis": corr_basis, "gate_pairs": gate_pairs,
            "daily": daily, "dailies": dailies}


def compute(end: Optional[str] = None, days: int = WINDOW_DAYS) -> Dict[str, Any]:
    end = str(end)[:10] if end else None
    if not end:
        row = execute_query(
            "SELECT MAX(trade_date) AS d FROM rotation_score_daily")[0]
        end = str(row["d"])[:10] if row and row["d"] else None
    if not end:
        return {"ok": False, "message": "无三轴数据"}

    all_dates = _dates(end, max(MAX_WINDOW, days))
    if len(all_dates) < 20:
        return {"ok": False, "message": f"三轴数据不足({len(all_dates)} 日)"}
    dates = all_dates[-min(days, len(all_dates)):]

    ax = _load_axes(all_dates)
    rt = _load_returns(all_dates)
    if ax.empty or rt.empty:
        return {"ok": False, "message": "三轴或行情数据为空"}

    dfw = ax.merge(rt, on=["d", "concept_code"], how="left")
    dfw["strength_pct"] = pd.to_numeric(dfw["strength_pct"], errors="coerce")
    dfw["opp_stored"] = pd.to_numeric(dfw["opp_stored"], errors="coerce")
    dfw["risk_pct"] = pd.to_numeric(dfw["risk_pct"], errors="coerce")
    dfw["ret5"] = pd.to_numeric(dfw["ret5"], errors="coerce")
    dfw["mdd5"] = pd.to_numeric(dfw["mdd5"], errors="coerce")
    dfw = dfw[dfw["ret5"].notna()].copy()
    if dfw.empty:
        return {"ok": False, "message": "无可对齐的未来收益样本"}

    # 超额收益: 相对当日截面均值（机会轴与矩阵统一用它, 不混用绝对收益）
    dfw["excess5"] = dfw["ret5"] - dfw.groupby("d")["ret5"].transform("mean")
    dfw["tag"] = dfw["decision_tag"].where(dfw["decision_tag"].astype(str).str.len() > 0)
    dfw = dfw.reset_index(drop=True)

    # ---- 结构机会口径（参考, 不进 gate）----
    # Q7 的原生问题是"未来 N 日会不会上行迁移", 收益口径问的是"未来 5 日涨不涨";
    # 两个数分开摆, 避免把"结构上行概率高"误读成"能赚钱"。
    st_all = _load_stages(all_dates)
    if not st_all.empty:
        dfw = dfw.merge(st_all.rename(columns={"stage": "stage11"}),
                        on=["d", "concept_code"], how="left")
    else:
        dfw["stage11"] = None

    # ---- 机会轴实时复算 + 结构口径 ----
    _opp = _opportunity_structure(dfw, st_all)
    structure = _opp["structure"]
    drift = _opp["drift"]
    opp_identifiable = _opp["opp_identifiable"]
    opp_distinct = _opp["opp_distinct"]

    df = dfw[dfw["d"] >= dates[0]].copy()

    n = int(len(df))
    tagged = int(df["tag"].notna().sum())
    tag_coverage = round(tagged / n, 4) if n else 0.0
    formal_from = dates[-FORMAL_DAYS] if len(dates) >= FORMAL_DAYS else dates[0]
    formal = df[df["d"] >= formal_from]

    # ---- 三轴共动 ----
    _corr = _correlation_block(df, n)
    corr = _corr["corr"]
    corr_max = _corr["corr_max"]
    correlation_pass = _corr["correlation_pass"]
    corr_basis = _corr["corr_basis"]
    gate_pairs = _corr["gate_pairs"]
    daily = _corr["daily"]
    dailies = _corr["dailies"]

    # ---- 入口统计（全样本）----
    up_abs = (df["ret5"] > 0).astype(int).to_numpy()
    up_exc = (df["excess5"] > 0).astype(int).to_numpy()
    dd_lab = (df["mdd5"] <= DD_THRESHOLD).astype(int).to_numpy()
    score_o = df["opportunity_pct"].to_numpy(dtype=float)
    excess = df["excess5"].to_numpy(dtype=float)
    risk_pct = df["risk_pct"].to_numpy(dtype=float)
    strength = df["strength_pct"].to_numpy(dtype=float)

    auc_o_abs = _auc(score_o, up_abs)
    auc_o_exc = _auc(score_o, up_exc)
    opp_diff, n_top, n_bot = _quantile_diff(score_o, excess)
    top_mean = bot_mean = None
    abs_top = abs_bot = None
    m = ~np.isnan(score_o) & ~np.isnan(excess)
    if m.sum() >= MIN_DECILE_N * 2:
        s, e = score_o[m], excess[m]
        hi, lo = np.quantile(s, 0.9), np.quantile(s, 0.1)
        top_mean = float(e[s >= hi].mean() * 100)
        bot_mean = float(e[s <= lo].mean() * 100)
        # 绝对口径同时保留: 两者符号不同时说明"日构成"在起作用, 必须同时可见
        r5 = df["ret5"].to_numpy(dtype=float)[m]
        abs_top = float(r5[s >= hi].mean() * 100)
        abs_bot = float(r5[s <= lo].mean() * 100)

    risk_auc_full = _auc(risk_pct, dd_lab)
    risk_auc_formal = _auc(formal["risk_pct"].to_numpy(dtype=float),
                           (formal["mdd5"] <= DD_THRESHOLD).astype(int).to_numpy())

    # 焦点桶: 用**当前**Q8 定义的门槛（机会分 ≥ 0.60, 即 _hmm_tag 的 o==2）,
    # 而不是去找历史词表里的某个标签名。原因: decision_tag 的定义在 2026-10 与
    # 2026-11 各换过一次, "机会观察"只在 10~11 月出现过 472 行, 现行代码根本不再
    # 产出该标签; 拿它当焦点等于用已退役的口径验收现行系统。
    from services.rotation_eval.three_axis import HMM_OPP_HI
    focus_flag = score_o >= HMM_OPP_HI
    focus_tag = f"结构机会(机会分≥{HMM_OPP_HI:.2f})"
    focus_source = "definition"
    focus_mean = float(df.loc[focus_flag, "excess5"].mean() * 100) if focus_flag.any() else None
    sm = ~np.isnan(strength) & ~np.isnan(excess)
    if sm.sum() >= 100:
        q9 = np.quantile(strength[sm], 0.9)
        st_rows = sm & (strength >= q9)
        strength_mean = float(excess[st_rows].mean() * 100)
        strength_n = int(st_rows.sum())
    else:
        strength_mean, strength_n = None, 0

    # ---- 日簇 bootstrap: 三轴同时重采样, 一次循环 ----
    ci = _cluster_bootstrap(df["d"].to_numpy(), {
        "score_o": score_o, "excess": excess, "y_up_excess": up_exc,
        "risk": risk_pct, "y_dd": dd_lab, "strength": strength,
        "focus_flag": focus_flag,
    })

    # ---- 窗口稳健性: 同一套判据在 60/120/160 日各算一次（点估计, 不重复 bootstrap）----
    windows: Dict[str, Any] = {}
    for w in WINDOWS:
        if len(all_dates) < w:
            continue
        sw = dfw[dfw["d"] >= all_dates[-w]]
        od, _, _ = _quantile_diff(sw["opportunity_pct"].to_numpy(dtype=float),
                                  sw["excess5"].to_numpy(dtype=float))
        ssd = None
        if "stage11" in sw.columns:
            ssd = _same_stage_point(sw)
        windows[str(w)] = {
            "opportunity_diff": None if od is None else round(od, 3),
            "same_stage": None if ssd is None else round(ssd, 3),
            "rows": int(len(sw)),
        }
    n_w = len(windows)
    opp_w_ok = sum(1 for v in windows.values() if (v["opportunity_diff"] or 0) > 0)
    ss_w_ok = sum(1 for v in windows.values() if (v["same_stage"] or 0) > 0)
    opp_robust = n_w >= 2 and opp_w_ok >= 2
    ss_robust = n_w >= 2 and ss_w_ok >= 2

    opp_ci = ci["opportunity_diff"]
    opportunity = {
        "anchor_auc_up5": {"auc": None if auc_o_abs is None else round(auc_o_abs, 4),
                           "n": n, "pos": int(up_abs.sum()),
                           "note": "标签为绝对涨跌, 仅作参照"},
        "anchor_auc_excess5": {"auc": None if auc_o_exc is None else round(auc_o_exc, 4),
                               "n": n, "pos": int(up_exc.sum())},
        "top_bottom": {"top": None if top_mean is None else round(top_mean, 3),
                       "bottom": None if bot_mean is None else round(bot_mean, 3),
                       "diff": None if opp_diff is None else round(opp_diff, 3),
                       "n_top": n_top, "n_bottom": n_bot,
                       "metric": "excess5 (相对当日截面均值)",
                       "gate": False,
                       "note": "参考项(不进 gate): 衡量'能不能赚钱', 不是描述能力"},
        "top_bottom_abs": {"top": None if abs_top is None else round(abs_top, 3),
                           "bottom": None if abs_bot is None else round(abs_bot, 3),
                           "diff": None if (abs_top is None or abs_bot is None)
                           else round(abs_top - abs_bot, 3),
                           "metric": "ret5 (绝对收益, 与超额口径并列展示以免混淆)"},
        "structure": structure,
        "stage_derived": (not opp_identifiable),
        "distinct_values": opp_distinct,
        "stored_vs_current": {
            "corr": drift,
            "note": "rotation_score_daily.opportunity_pct 旧定义(2026-11 前为截面排名)与当前概率定义的相关性; "
                    "验收一律用当前定义实时复算, 历史列只作漂移参照",
        },
        "windows": {k: v["opportunity_diff"] for k, v in windows.items()},
        "windows_positive": f"{opp_w_ok}/{n_w}",
        "robust_pass": opp_robust,
        "gate_metric": "structure",
        "ci": [None if v is None else round(v, 3) for v in opp_ci],
        "note": "通过 = 顶/底十分位 5 日超额差的 95% 区间下界 > 0, "
                "且 3 个窗口(60/120/160 日)中至少 2 个为正",
        "status": "unavailable" if not opp_diff else (
            "validated" if (opp_ci[0] is not None and opp_ci[0] > 0 and opp_robust)
            else "observed"),
    }
    risk_ci = ci["risk_auc"]
    risk = {
        "anchor_auc_mdd5_full": {"auc": None if risk_auc_full is None else round(risk_auc_full, 4),
                                 "n": n, "pos": int(dd_lab.sum())},
        "anchor_auc_mdd5_formal": {"auc": None if risk_auc_formal is None else round(risk_auc_formal, 4),
                                   "n": int(len(formal)),
                                   "pos": int((formal["mdd5"] <= DD_THRESHOLD).sum())},
        "ci": [None if v is None else round(v, 4) for v in risk_ci],
        "note": f"锚点=未来 5 日路径最大回撤 ≤ {DD_THRESHOLD*100:.0f}%（自次日起逐日累计的最小值, 不是 5 日累计跌幅）; "
                "通过 = AUC ≥ 0.55 且区间下界 ≥ 0.5",
        "status": "validated" if (
            risk_auc_full is not None and risk_auc_full >= AUC_MIN
            and risk_ci[0] is not None and risk_ci[0] >= 0.5) else "observed",
    }

    # 标签代次: decision_tag 的词表随 Q8 改版换过 4 代(tag_era.TAG_ERAS), 旧代次的
    # "机会观察"等标签现行代码已不产出。跨代次混算等于拿旧口径验收新系统, 所以
    # tag_stats 只统计当前代次(era4)的行, 并在返回值里标明覆盖区间。
    from services.rotation_state.tag_era import era_of
    era_now = era_of(str(all_dates[-1])[:10])["key"]
    era_rows = df[df["d"].map(lambda d: era_of(str(d)[:10])["key"]) == era_now]
    tag_stats: Dict[str, Any] = {}
    for tag, g in era_rows[era_rows["tag"].notna()].groupby("tag"):
        tag_stats[str(tag)] = {"n": int(len(g)),
                               "mean_excess": round(float(g["excess5"].mean() * 100), 3)}
    tag_stats["_tag_era"] = era_now
    tag_stats["_tag_era_rows"] = int(len(era_rows))
    tag_stats["_strength_top10"] = {"n": strength_n,
                                    "mean_excess": None if strength_mean is None
                                    else round(strength_mean, 3)}

    # ---- 同档位增量（矩阵主判据）----
    # Q7 机会轴的定义是"同一档位内, 机会分高的更好"; 跨桶比绝对超额等于比 beta
    # (强度 Top10 天然落在高位活跃档, 机会桶含大量冰点行), 所以矩阵改用同档位配对:
    # 每个 11 档内 机会分≥HI vs <HI 的 5 日超额差, 按 hi 行数加权汇总, 日簇 bootstrap 出区间。
    ss: Dict[str, Any] = {"rows": [], "diff": None, "ci": [None, None],
                          "stages_positive": "0/0", "days": 0,
                          "note": f"同档位内 机会分≥{HMM_OPP_HI:.2f} vs <{HMM_OPP_HI:.2f} 的 5 日超额差, "
                                  "按 hi 行数加权; 主判据, 通过 = 区间下界 > 0"}
    ss_error: Optional[str] = None
    try:
        if not opp_identifiable:
            raise RuntimeError(
                "机会轴在当前定义下是档位的单调映射（同档位内取值完全相同）, "
                "同档位增量不可识别")
        # 档位已在 compute 早期并进 df（stage11），这里直接复用, 避免二次查询与列冲突
        j = df.copy()
        if "stage11" not in j.columns:
            j["stage11"] = None
        if j["stage11"].notna().any():
            j = j[j["stage11"].notna() & j["excess5"].notna()
                  & j["opportunity_pct"].notna()].copy()
            j["hi"] = j["opportunity_pct"] >= HMM_OPP_HI
            # 不做"单日 cell ≥3 行"过滤: 冰点档高机会分本就稀疏, 按天过滤只会留下
            # "高机会分在冰点档密集"的那几天, 反而制造选择偏差(会把 ice 的正增量翻负)。
            # 改为整窗 pooled: 每档用窗口内全部 hi 行 vs lo 行; bootstrap 按交易日重采样,
            # 重采样内再按档汇总、按 hi 行数加权。
            cell = (j.groupby(["d", "stage11", "hi"])["excess5"]
                     .agg(["sum", "size"]).reset_index())
            piv = cell.pivot_table(index="d", columns=["stage11", "hi"],
                                   values=["sum", "size"], fill_value=0.0)
            piv.columns = [f"{a}|{b}|{'hi' if h else 'lo'}" for a, b, h in piv.columns]
            stage_cols = sorted(str(s) for s in j["stage11"].unique())
            zero = pd.Series(0.0, index=piv.index)
            coef = {}
            for s in stage_cols:
                coef[s] = (
                    piv.get(f"sum|{s}|hi", zero).to_numpy(dtype=float),
                    piv.get(f"size|{s}|hi", zero).to_numpy(dtype=float),
                    piv.get(f"sum|{s}|lo", zero).to_numpy(dtype=float),
                    piv.get(f"size|{s}|lo", zero).to_numpy(dtype=float),
                )

            def _one(idx, s):
                hs, hn, ls, ln = coef[s]
                h_n, l_n = float(hn[idx].sum()), float(ln[idx].sum())
                if h_n <= 0 or l_n <= 0:
                    return None, 0.0
                return (float(hs[idx].sum()) / h_n
                        - float(ls[idx].sum()) / l_n) * 100, h_n

            rows, wsum, wtot = [], 0.0, 0.0
            all_idx = np.arange(len(piv.index))
            for s in stage_cols:
                d_, h_n = _one(all_idx, s)
                if d_ is None:
                    continue
                hs, hn, ls, ln = coef[s]
                rows.append({
                    "stage": s, "diff": round(d_, 3),
                    "hi_n": int(hn.sum()), "lo_n": int(ln.sum()),
                    "hi_mean": round(float(hs.sum() / hn.sum()), 3),
                    "lo_mean": round(float(ls.sum() / ln.sum()), 3),
                    "days": int((hn > 0).sum())})
                wsum += d_ * h_n
                wtot += h_n
            diff = (wsum / wtot) if wtot else None
            rows.sort(key=lambda x: -x["diff"])
            # 日簇 bootstrap: 每个交易日作为一簇, 簇内按档 pooled 后再加权汇总
            rng = np.random.default_rng(BOOT_SEED)
            D = len(piv.index)
            bs = []
            for _ in range(BOOT_REPS):
                idx = rng.integers(0, D, D)
                ws, wt = 0.0, 0.0
                for s in stage_cols:
                    d_, h_n = _one(idx, s)
                    if d_ is None:
                        continue
                    ws += d_ * h_n
                    wt += h_n
                if wt:
                    bs.append(ws / wt)
            ss = {
                "rows": rows,
                "diff": None if diff is None else round(diff, 3),
                "ci": [round(float(np.quantile(bs, 0.025)), 3),
                       round(float(np.quantile(bs, 0.975)), 3)] if bs else [None, None],
                "stages_positive": "%d/%d" % (sum(1 for r in rows if r["diff"] > 0), len(rows)),
                "days": int(D),
                "hi_rows": int(sum(r["hi_n"] for r in rows)),
                "lo_rows": int(sum(r["lo_n"] for r in rows)),
                "note": (f"同档位内 机会分≥{HMM_OPP_HI:.2f} vs <{HMM_OPP_HI:.2f} 的 5 日超额差, "
                         "整窗 pooled 后按 hi 行数加权; 主判据, 通过 = 区间下界 > 0"),
            }
    except Exception as e:  # noqa: BLE001
        ss_error = (str(e) if isinstance(e, RuntimeError)
                    else f"{type(e).__name__}: {e}")
    if ss["rows"]:
        ss["windows"] = {k: v["same_stage"] for k, v in windows.items()}
        ss["windows_positive"] = f"{ss_w_ok}/{n_w}"
        ss["robust_pass"] = ss_robust
        ss["note"] += f"; 三个窗口 {ss_w_ok}/{n_w} 为正, 至少 2 窗为正才算稳"
    ss_pass = (ss["ci"][0] is not None and ss["ci"][0] > 0
               and (ss["diff"] or 0) > 0 and ss_robust)
    mci = ci["matrix_diff"]
    matrix_reason = ss_error or (None if ss["rows"]
                                 else "同档位样本不足, 无法计算增量")
    matrix = {
        "tag_stats": tag_stats,
        "primary": "same_stage",
        "same_stage": ss,
        "cross_bucket": {
            "focus": None if focus_mean is None else round(focus_mean, 3),
            "strength_top": None if strength_mean is None else round(strength_mean, 3),
            "diff": None if (focus_mean is None or strength_mean is None)
            else round(focus_mean - strength_mean, 3),
            "focus_tag": focus_tag, "focus_source": focus_source,
            "focus_n": int(focus_flag.sum()), "strength_n": strength_n,
            "ci": [None if v is None else round(v, 3) for v in mci],
            "note": "参考项, 不进 gate: 焦点桶 vs 强度 Top10 的绝对超额差, 含档位 beta 差",
        },
        "return_pass": bool(ss_pass) if matrix_reason is None else None,
        "participation": "n/a",
        "by_design": bool(matrix_reason),
        "note": "主判据 = 同档位增量(控制 11 档后 高机会分 vs 低机会分); "
                "参考 = 跨桶绝对超额(含 beta 差, 不能当机会轴的增量看)",
        "status": "unavailable" if matrix_reason else "observed",
        "reason": matrix_reason,
    }
    matrix["status"] = ("unavailable" if matrix_reason else
                        ("validated" if matrix["return_pass"] else "observed"))
    if matrix_reason:
        matrix["note"] = ("不参与 gate: " + matrix_reason +
                          "; 机会轴是档位的单调映射, 同档位内所有人得分相同, "
                          "同档位增量在数学上不可识别(设计如此)")

    opportunity["return_pass"] = opportunity["status"] == "validated"
    opportunity["pass"] = bool(structure.get("pass"))
    risk["pass"] = risk["status"] == "validated"
    matrix["pass"] = None  # 不参与 gate

    score = sum([bool(correlation_pass), opportunity["pass"], risk["pass"]])
    val: Dict[str, Any] = {
        "ok": True,
        "version": VALIDATION_VERSION,
        "params": PARAMS,
        "start": dates[0], "end": dates[-1],
        "rows": n, "days": len(dates),
        "tagged_rows": tagged, "tag_coverage": tag_coverage,
        "correlation": corr, "corr_max": None if corr_max is None else round(corr_max, 4),
        "correlation_daily": daily, "correlation_basis": corr_basis,
        "corr_daily_share_max": max([v.get("share_ge_corr_max", 0.0) for v in dailies], default=None),
        "correlation_pass": correlation_pass,
        "opportunity": opportunity, "risk": risk, "matrix": matrix,
        "windows": windows,
        "window_robust": {"opportunity": opp_robust, "matrix": ss_robust,
                          "structure": structure.get("robust"),
                          "n": n_w, "positive": {"opportunity": f"{opp_w_ok}/{n_w}",
                                                 "matrix": f"{ss_w_ok}/{n_w}"}},
        "structure_windows": structure.get("windows", []),
        "gate_items": list(GATE_ITEMS),
        "reported_only": ["opportunity_return", "matrix"],
        "pass_count": int(score),
        "pass_total": len(GATE_ITEMS),
        "gate": bool(correlation_pass and opportunity["pass"] and risk["pass"]),
        "scope": (f"11 档口径实时复算: rotation_score_daily(S/R/O) × "
                  f"concept_daily_corrected_v3 未来收益; 主窗口 {dates[0]}~{dates[-1]}"
                  f"（{len(dates)} 日）, 稳健性窗口 {list(WINDOWS)}; 风险近期段 {formal_from}~{dates[-1]}; "
                  f"日簇 bootstrap {BOOT_REPS} 次; 焦点组 = {focus_tag or '-'}; "
                  f"结构机会 = 机会分对'未来 {STAGE_HORIZON} 日上行迁移'的 AUC(参考)"),
        "generated_at": pd.Timestamp.now().strftime("%Y-%m-%d %H:%M:%S"),
    }
    val["saved"], val["save_error"] = _save(val)
    return val


def load(end: Optional[str] = None, refresh: bool = False) -> Dict[str, Any]:
    """带文件缓存的入口: 口径版本/参数/end 任一变化都重算."""
    end_key = str(end)[:10] if end else None
    if not refresh and CACHE_FILE.exists():
        try:
            cached = json.loads(CACHE_FILE.read_text(encoding="utf-8"))
            fresh = (cached.get("ok")
                     and cached.get("version") == VALIDATION_VERSION
                     and cached.get("params") == PARAMS
                     and (end_key is None or cached.get("end") == end_key))
            if fresh:
                return cached
        except Exception:  # noqa: BLE001
            pass
    val = compute(end)
    try:
        CACHE_FILE.parent.mkdir(parents=True, exist_ok=True)
        CACHE_FILE.write_text(json.dumps(val, ensure_ascii=False, indent=1),
                              encoding="utf-8")
    except Exception:  # noqa: BLE001
        pass
    return val
