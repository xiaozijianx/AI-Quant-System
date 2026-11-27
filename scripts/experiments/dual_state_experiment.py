# -*- coding: utf-8 -*-
"""概念轮动双轴状态实验.

只读生产表, 结果写入 data/experiments/dual_state, 不写模型注册表,
不改主口径, 不接页面。

实验内容:
- A: 趋势档 x 结构阶段的联合状态
- B1: 统一趋势门槛修正 (hard/soft)
- B2: 二维网格折叠成单标签
- B3: KMeans 数据驱动基准
"""
from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional

# 允许直接以 script 方式运行时找到项目根目录
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

import numpy as np
import pandas as pd
from scipy.stats import spearmanr
from sklearn.cluster import KMeans
from sklearn.metrics import silhouette_score
from sklearn.preprocessing import StandardScaler

from services.rotation.rotation_core import concept_index_table, execute_query
from services.rotation_eval.dataset import load_dataset

START = "2026-01-26"
END = "2026-11-17"
OOS_START = "2026-09-07"
TRAIN_END = "2026-09-01"
OUT = Path("data/experiments/dual_state")
STAGES = ("ice", "ebb", "diverge", "ferment", "advance", "climax", "unknown")
FWD = ("fwd_1", "fwd_3", "fwd_5")


def _num(s: pd.Series) -> pd.Series:
    return pd.to_numeric(s, errors="coerce")


def _jsonable(v: Any) -> Any:
    if isinstance(v, dict):
        return {str(k): _jsonable(x) for k, x in v.items()}
    if isinstance(v, (list, tuple)):
        return [_jsonable(x) for x in v]
    if isinstance(v, (np.integer,)):
        return int(v)
    if isinstance(v, (np.floating,)):
        return None if not np.isfinite(v) else float(v)
    if isinstance(v, float) and not np.isfinite(v):
        return None
    if isinstance(v, pd.Timestamp):
        return str(v)[:10]
    return v


def load_panel() -> pd.DataFrame:
    ds = load_dataset(START, END)
    df = ds["df"].copy()
    df["trade_date"] = df["trade_date"].astype(str).str[:10]
    df["concept_code"] = df["concept_code"].astype(str)

    # t+1 开盘买入, t+h 收盘卖出
    rows = execute_query(
        f"""
        SELECT trade_date, concept_code, open_idx, close_idx
        FROM {concept_index_table()}
        WHERE trade_date >= %s AND close_idx > 0 AND open_idx > 0
        ORDER BY trade_date ASC
        """, (START,))
    idx = pd.DataFrame(rows)
    idx["trade_date"] = idx["trade_date"].astype(str).str[:10]
    idx["concept_code"] = idx["concept_code"].astype(str)
    idx["open_idx"] = _num(idx["open_idx"])
    idx["close_idx"] = _num(idx["close_idx"])
    idx = idx.groupby(["trade_date", "concept_code"], as_index=False)[
        ["open_idx", "close_idx"]].mean()
    om = idx.pivot(index="trade_date", columns="concept_code",
                   values="open_idx").sort_index()
    cm = idx.pivot(index="trade_date", columns="concept_code",
                   values="close_idx").sort_index()
    entry = om.shift(-1)
    fwd = None
    for h in (1, 3, 5):
        ret = cm.shift(-h) / entry - 1.0
        ret = ret.where(ret.abs() < 5.0)
        part = ret.reset_index().melt(
            id_vars="trade_date", var_name="concept_code",
            value_name=f"fwd_{h}")
        fwd = part if fwd is None else fwd.merge(
            part, on=["trade_date", "concept_code"], how="outer")
    df = df.drop(columns=[c for c in FWD if c in df.columns], errors="ignore")
    df = df.merge(fwd, on=["trade_date", "concept_code"], how="left")

    # v2 阶段: 结构 + 原始 + 待确认
    v2 = pd.DataFrame(execute_query(
        """
        SELECT trade_date::text AS trade_date, entity_key AS concept_code,
               stage, stage_raw, stage_pending, stage_days
        FROM trade_rotation_state_stage_v2
        WHERE state_version = 'state_v2' AND entity_type = 'concept'
          AND trade_date BETWEEN %s AND %s
        """, (START, END)))
    v2["trade_date"] = v2["trade_date"].astype(str).str[:10]
    v2["concept_code"] = v2["concept_code"].astype(str)
    df = df.rename(columns={"stage": "stage_v3", "stage_days": "stage_days_v3"})
    df = df.merge(v2, on=["trade_date", "concept_code"], how="left")
    df["stage"] = df["stage"].fillna("unknown")
    df["stage_raw"] = df["stage_raw"].fillna("unknown")
    df["stage_days"] = _num(df["stage_days"])

    df["s"] = _num(df["unified_score"])
    df["band"] = pd.cut(df["s"], bins=[-np.inf, 40, 70, np.inf],
                        labels=["weak", "mid", "strong"], right=False)
    df["band"] = df["band"].astype(str)
    df.loc[df["s"].isna(), "band"] = "unknown"
    ts = df["trend_state"].fillna("").astype(str)
    df["tdir"] = np.select(
        [ts.isin(["leading", "improving"]),
         ts.isin(["weakening", "lagging"])],
        ["up", "down"], default="flat")
    pend = df["stage_pending"].fillna("").astype(str)
    df["pending_flag"] = (~pend.isin(["", "unknown", "nan"]))
    return df


def _match(row: pd.Series) -> Optional[bool]:
    st, b, d = row["stage"], row["band"], row["tdir"]
    if st == "unknown":
        return None
    if st == "ice":
        return b == "weak"
    if st == "ebb":
        return b == "weak" or d == "down"
    if st == "diverge":
        return b != "weak"
    if st == "ferment":
        return b in ("mid", "strong") and d == "up"
    if st == "advance":
        return b == "strong"
    if st == "climax":
        return b == "strong"
    return None


def b1_hard(row: pd.Series) -> str:
    st, b, d = row["stage"], row["band"], row["tdir"]
    if st == "unknown":
        return "unknown"
    if st == "ice":
        return "ice" if b == "weak" else "领先未扩散"
    if st == "ebb":
        return "ebb" if (b == "weak" or d == "down") else "结构退潮·趋势未弱"
    if st == "diverge":
        return "弱分歧" if b == "weak" else "diverge"
    if st == "ferment":
        return "ferment" if (b in ("mid", "strong") and d == "up") else "结构发酵·趋势不跟"
    if st == "advance":
        return "advance" if b == "strong" else "结构强·趋势弱"
    if st == "climax":
        return "climax" if b == "strong" else "结构高潮·趋势背离"
    return st


def build_labels(df: pd.DataFrame) -> pd.DataFrame:
    df = df.copy()
    df["joint"] = df["stage"] + "|" + df["band"]
    df["b1_hard"] = df.apply(b1_hard, axis=1)
    match = df.apply(_match, axis=1)
    df["b1_match"] = match
    df["b1_soft"] = df["stage"] + np.where(
        match.isna(), "|na",
        np.where(match.astype(bool), "|match", "|mismatch"))
    df["b2"] = df["stage"] + "|" + np.where(
        df["band"] == "strong", "strong", "nonstrong")
    # 稀疏格子合并, 避免几十个只有几条样本的标签
    def _merge_sparse(col: str, base: str, min_n: int = 100) -> pd.Series:
        counts = df[col].value_counts()
        keep = counts[counts >= min_n].index
        return df[col].where(df[col].isin(keep), df[base] + "|other")
    df["joint_m"] = _merge_sparse("joint", "stage")
    df["b2_m"] = _merge_sparse("b2", "stage")
    return df


def _eta_squared(d: pd.DataFrame, label: str, col: str) -> Optional[float]:
    x = d[[label, col]].dropna()
    if len(x) < 50 or x[label].nunique() < 2:
        return None
    grand = x[col].mean()
    ss_total = ((x[col] - grand) ** 2).sum()
    if ss_total <= 0:
        return None
    ss_between = (x.groupby(label)[col]
                  .apply(lambda s: len(s) * (s.mean() - grand) ** 2).sum())
    return float(ss_between / ss_total)


def _rank_ic(d: pd.DataFrame, score: str, col: str = "fwd_3") -> Optional[float]:
    x = d[[score, col]].dropna()
    if len(x) < 50 or x[score].nunique() < 2:
        return None
    return float(spearmanr(x[score], x[col]).correlation)


def _label_ic(train: pd.DataFrame, test: pd.DataFrame, label: str,
              col: str = "fwd_3") -> Optional[float]:
    means = train.groupby(label)[col].mean()
    if means.empty:
        return None
    mapped = test[label].map(means)
    x = pd.DataFrame({"score": mapped, "ret": test[col]}).dropna()
    if len(x) < 50 or x["score"].nunique() < 2:
        return None
    return float(spearmanr(x["score"], x["ret"]).correlation)


def _label_table(d: pd.DataFrame, label: str, min_n: int = 30) -> pd.DataFrame:
    rows: List[Dict[str, Any]] = []
    for lab, g in d.groupby(label):
        if len(g) < min_n:
            continue
        row: Dict[str, Any] = {"label": lab, "n": len(g),
                               "share": len(g) / len(d)}
        for h in (1, 3, 5):
            v = g[f"fwd_{h}"].dropna()
            row[f"fwd{h}_mean"] = v.mean()
            row[f"fwd{h}_median"] = v.median()
            row[f"fwd{h}_win"] = (v > 0).mean() if len(v) else None
        rows.append(row)
    out = pd.DataFrame(rows)
    return out.sort_values("n", ascending=False) if not out.empty else out


def _spread(tab: pd.DataFrame, col: str = "fwd3_mean") -> Optional[float]:
    if tab.empty or col not in tab.columns:
        return None
    v = tab[col].dropna()
    if len(v) < 2:
        return None
    return float(v.max() - v.min())


def _duration(d: pd.DataFrame, label: str) -> pd.Series:
    runs: List[Any] = []
    x = d.sort_values(["concept_code", "trade_date"])
    for _, g in x.groupby("concept_code"):
        vals = g[label].tolist()
        if not vals:
            continue
        run = 1
        for i in range(1, len(vals)):
            if vals[i] == vals[i - 1]:
                run += 1
            else:
                runs.append((vals[i - 1], run))
                run = 1
        runs.append((vals[-1], run))
    if not runs:
        return pd.Series(dtype=float)
    return pd.DataFrame(runs, columns=["label", "len"]).groupby("label")["len"].mean()


def _transitions(d: pd.DataFrame, label: str) -> pd.DataFrame:
    x = d.sort_values(["concept_code", "trade_date"]).copy()
    x["next"] = x.groupby("concept_code")[label].shift(-1)
    return pd.crosstab(x[label], x["next"], normalize="index")


def _b3(df: pd.DataFrame) -> tuple:
    feats = ["s", "trend_score", "strength_pct", "c_breadth_pct",
             "c_heat_pct", "c_leader_pct", "member_count", "stage_days",
             "crowding_pct"]
    use = [c for c in feats if c in df.columns]
    x = df[use].apply(_num)
    x = x.fillna(x.median(numeric_only=True))
    x = x.replace([np.inf, -np.inf], np.nan).fillna(0)
    if len(x) < 100 or len(use) < 3:
        return None, None
    z = StandardScaler().fit_transform(x)
    km = KMeans(n_clusters=7, random_state=42, n_init=10)
    lab = km.fit_predict(z)
    if len(z) > 12000:
        idx = np.random.default_rng(42).choice(len(z), 12000, replace=False)
        zs, ls = z[idx], lab[idx]
    else:
        zs, ls = z, lab
    sil = float(silhouette_score(zs, ls))
    out = df.copy()
    out["b3_cluster"] = lab
    tab = (out.groupby("b3_cluster")
           .agg(n=("s", "size"), s_mean=("s", "mean"),
                fwd3_mean=("fwd_3", "mean"),
                fwd3_win=("fwd_3", lambda s: (s > 0).mean()))
           .reset_index())
    comp = pd.crosstab(out["b3_cluster"], out["stage"], normalize="index")
    return {"silhouette": sil, "features": use,
            "clusters": _jsonable(tab.to_dict("records")),
            "stage_mix": _jsonable(comp.to_dict("index"))}, out


def main() -> None:
    OUT.mkdir(parents=True, exist_ok=True)
    print("loading panel...", flush=True)
    df = load_panel()
    print("rows", len(df), "dates", df.trade_date.nunique(), flush=True)
    df = build_labels(df)

    train = df[df.trade_date <= TRAIN_END]
    oos = df[df.trade_date >= OOS_START]
    result: Dict[str, Any] = {
        "sample": {"rows": len(df), "dates": int(df.trade_date.nunique()),
                   "train_rows": len(train), "oos_rows": len(oos)},
        "stage_dist": _jsonable(
            df.groupby("stage").size().sort_values(ascending=False).to_dict()),
        "band_dist": _jsonable(
            df.groupby("band").size().sort_values(ascending=False).to_dict()),
        "pending_share": float(df.pending_flag.mean()),
        "stage_band_share": _jsonable(
            pd.crosstab(df["stage"], df["band"], normalize="index")
            .to_dict("index")),
        "high_s": {},
        "forward": {},
        "ic": {},
        "duration": {},
        "b2": {},
        "b3": {},
    }

    high = df[df.s >= 70]
    result["high_s"]["n"] = len(high)
    result["high_s"]["stage_share"] = _jsonable(
        high.groupby("stage").size().to_dict())
    result["high_s"]["stage_share_of_high"] = _jsonable(
        (high.groupby("stage").size() / max(len(high), 1)).to_dict())
    result["high_s"]["b1_label"] = _jsonable(
        high.groupby("b1_hard").size().sort_values(ascending=False).to_dict())
    result["high_s"]["ice_ebb_share"] = float(
        high["stage"].isin(["ice", "ebb"]).mean()) if len(high) else None
    result["high_s"]["ice_ebb_share_all"] = float(
        df["stage"].isin(["ice", "ebb"]).mean())

    # B1 统一趋势错配率: 每个阶段都看
    mm = []
    for st, g in df.groupby("stage"):
        if st == "unknown":
            continue
        mm.append({"stage": st, "n": len(g),
                   "mismatch_rate": float((g["b1_match"] == False).mean()),
                   "high_s_rate": float((g["s"] >= 70).mean())})
    result["b1_mismatch"] = _jsonable(mm)

    for name, label in (("joint", "joint_m"), ("b1_hard", "b1_hard"),
                        ("b2", "b2_m")):
        tab_oos = _label_table(oos, label)
        tab_all = _label_table(df, label)
        if not tab_oos.empty:
            tab_oos.to_csv(OUT / f"forward_{name}_oos.csv", index=False,
                           encoding="utf-8-sig")
        if not tab_all.empty:
            tab_all.to_csv(OUT / f"forward_{name}_all.csv", index=False,
                           encoding="utf-8-sig")
        result["forward"][name] = {
            "oos_n_labels": int(tab_oos["label"].nunique()) if not tab_oos.empty else 0,
            "oos_spread_fwd3": _spread(tab_oos),
            "all_spread_fwd3": _spread(tab_all),
            "eta_oos": _eta_squared(oos, label, "fwd_3"),
            "eta_all": _eta_squared(df, label, "fwd_3"),
            "ic_oos": _label_ic(train, oos, label, "fwd_3"),
        }
        if name == "joint":
            _transitions(oos, label).to_csv(
                OUT / "transitions_joint_oos.csv", encoding="utf-8-sig")
            result["duration"][name] = _jsonable(
                _duration(oos, label).round(2).to_dict())
        if name == "b1_hard":
            _transitions(oos, label).to_csv(
                OUT / "transitions_b1_oos.csv", encoding="utf-8-sig")
            result["duration"][name] = _jsonable(
                _duration(oos, label).round(2).to_dict())

    # 市场环境基准: 本段 OOS 的 3 日平均收益
    result["oos_mean_fwd3"] = float(oos["fwd_3"].mean())
    result["all_mean_fwd3"] = float(df["fwd_3"].mean())

    # B1-soft: 不改阶段标签, 只检验"趋势匹配"是否提供增量
    soft = oos[["b1_match", "fwd_3"]].dropna()
    soft_ic = None
    if len(soft) > 50 and soft["b1_match"].nunique() > 1:
        soft_ic = float(spearmanr(soft["b1_match"].astype(float),
                                  soft["fwd_3"]).correlation)
    within = []
    for st, g in oos.groupby("stage"):
        gm = g[g["b1_match"] == True]["fwd_3"].dropna()
        gx = g[g["b1_match"] == False]["fwd_3"].dropna()
        if len(gm) >= 30 and len(gx) >= 30:
            within.append({
                "stage": st,
                "match_n": len(gm), "match_fwd3": float(gm.mean()),
                "mismatch_n": len(gx), "mismatch_fwd3": float(gx.mean()),
                "diff_match_minus_mismatch": float(gm.mean() - gx.mean()),
            })
    result["b1_soft"] = {
        "match_share_oos": float(oos["b1_match"].mean()),
        "match_ic_oos": soft_ic,
        "within_stage": _jsonable(within),
    }
    if within:
        pd.DataFrame(within).to_csv(
            OUT / "b1_soft_within_stage.csv", index=False, encoding="utf-8-sig")

    # S 自身 IC 基线
    result["ic"]["s_oos"] = _rank_ic(oos, "s")
    by_date = oos.groupby("trade_date").apply(
        lambda g: spearmanr(g["s"], g["fwd_3"]).correlation
        if len(g) > 20 and g["s"].nunique() > 2
        and g["fwd_3"].notna().sum() > 20 else np.nan).dropna()
    result["ic"]["s_oos_by_date"] = float(by_date.mean()) if len(by_date) else None

    # B2 压缩损失
    eta_joint = result["forward"]["joint"]["eta_oos"]
    eta_b2 = result["forward"]["b2"]["eta_oos"]
    eta_b1 = result["forward"]["b1_hard"]["eta_oos"]
    result["b2"]["eta_retention_vs_joint"] = (
        float(eta_b2 / eta_joint) if eta_b2 and eta_joint else None)
    result["b2"]["eta_retention_b1_vs_joint"] = (
        float(eta_b1 / eta_joint) if eta_b1 and eta_joint else None)
    result["b2"]["note"] = "eta 为 fwd_3 的组间方差占比; 保留率仅作压缩损失参考"

    # B3 基准
    b3, with_b3 = _b3(df)
    if b3:
        result["b3"] = b3
        with_b3.groupby("b3_cluster").size().to_csv(
            OUT / "b3_clusters.csv", encoding="utf-8-sig")
        result["b3"]["eta_all"] = _eta_squared(with_b3, "b3_cluster", "fwd_3")
        result["b3"]["note"] = "全样本 KMeans, 仅作基准; 前向指标含样本内信息"

    with open(OUT / "summary.json", "w", encoding="utf-8") as f:
        json.dump(_jsonable(result), f, ensure_ascii=False, indent=1)

    print(json.dumps(_jsonable(result), ensure_ascii=False, indent=1)[:8000])


if __name__ == "__main__":
    main()
