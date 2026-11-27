# -*- coding: utf-8 -*-
"""P3 M1b: Q2 v2 特征补全实验 (事件语义 + 多折概率验收).

与 M1 的区别:
- 不再按总覆盖率淘汰事件条件特征;
- 缺失拆成"没发生"与"没数据": no_touch/no_seal/no_lhb/no_block/no_margin;
- 补回 first_seal_min/open_times_med/block_discount;
- 增加当日截面分位、交互项、Q5b 档位/分数、Q0 市场状态、Q4a 风险;
- 回填微观样本降权;
- 3 折滚动时间切分, 以 log-loss/Brier 为主, top1 非劣。

产物: data/model_experiment_M1b.json
"""
from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import numpy as np
import pandas as pd
from sklearn.ensemble import HistGradientBoostingClassifier

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from services.rotation.rotation_core import execute_query  # noqa: E402
from services.rotation_ml.state_model import (  # noqa: E402
    STAGES,
    _feature_cols,
    _predict_proba,
    _score,
    _temperature,
    _fit_temperature,
    build_dataset,
)

START = "2026-01-26"
END = "2026-11-16"
BLOCKS = 4
PURGE = 3
OUT = ROOT / "data" / "model_experiment_M1b.json"
MICRO = ["touch_n", "seal_n", "seal_rate", "fail_rate",
         "first_seal_min", "open_times_med",
         "lhb_n", "lhb_net_ratio", "margin_net_ratio", "block_discount"]
RANK_COLS = ["touch_n", "seal_n", "seal_rate", "fail_rate",
             "first_seal_min", "open_times_med",
             "lhb_n", "margin_net_ratio", "block_discount"]
Q5B_TIERS = ("burst", "rising", "steady", "fading", "dormant")
Q0_REGIMES = ("strong", "warming", "mixed", "weak")


def _load_micro(start: str, end: str) -> pd.DataFrame:
    rows = execute_query(
        """
        SELECT trade_date::text AS trade_date, concept_code, feature_key,
               value, is_backfilled
        FROM rotation_feature_micro_daily
        WHERE trade_date BETWEEN %s AND %s
        """, (start, end))
    df = pd.DataFrame.from_records(rows)
    if df.empty:
        return pd.DataFrame(columns=["trade_date", "concept_code"] + MICRO)
    df["trade_date"] = df["trade_date"].astype(str).str[:10]
    df["concept_code"] = df["concept_code"].astype(str)
    df["value"] = pd.to_numeric(df["value"], errors="coerce")
    df["is_backfilled"] = df["is_backfilled"].fillna(False).astype(int)
    flag = (df.groupby(["trade_date", "concept_code"])["is_backfilled"]
            .max().rename("micro_backfilled").reset_index())
    wide = df[df["feature_key"].isin(MICRO)].pivot_table(
        index=["trade_date", "concept_code"], columns="feature_key",
        values="value", aggfunc="first").reset_index()
    wide.columns.name = None
    for c in MICRO:
        if c not in wide.columns:
            wide[c] = np.nan
    wide = wide.merge(flag, on=["trade_date", "concept_code"], how="left")
    return wide[["trade_date", "concept_code"] + MICRO + ["micro_backfilled"]]


def _signal(key: str, start: str, end: str) -> pd.DataFrame:
    rows = execute_query(
        """
        SELECT trade_date::text AS trade_date, entity_code AS concept_code,
               value, value_text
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
    return df[["trade_date", "concept_code", "value", "value_text"]]


def _semantics(df: pd.DataFrame) -> None:
    """把事件条件缺失与真实缺失分开, 原地补列."""
    df["touch_missing"] = df["touch_n"].isna().astype(float)
    df["seal_missing"] = df["seal_n"].isna().astype(float)
    df["touch_n"] = df["touch_n"].fillna(0.0)
    df["seal_n"] = df["seal_n"].fillna(0.0)
    df["no_touch"] = (df["touch_n"] <= 0).astype(float)
    df["no_seal"] = (df["seal_n"] <= 0).astype(float)
    # 没触板时封板率/炸板率按 0 处理; 有触板时原始值保留
    for c in ("seal_rate", "fail_rate"):
        df[c] = df[c].fillna(0.0)
    # 没封板时首封/开板次数用收盘哨兵, 由 no_seal 标志区分
    df["first_seal_min"] = df["first_seal_min"].fillna(240.0)
    df["open_times_med"] = df["open_times_med"].fillna(0.0)
    # 龙虎榜/大宗/两融缺失表示当日没有该事件, 不是数据断档
    df["no_lhb"] = df["lhb_n"].isna().astype(float)
    df["no_block"] = df["block_discount"].isna().astype(float)
    df["no_margin"] = df["margin_net_ratio"].isna().astype(float)
    for c in ("lhb_n", "lhb_net_ratio", "block_discount", "margin_net_ratio"):
        df[c] = df[c].fillna(0.0)
    df["micro_backfilled"] = df["micro_backfilled"].fillna(0).astype(float)


def _add_derived(df: pd.DataFrame) -> List[str]:
    """当日截面分位与交互项; 分位按 trade_date 计算, 不使用未来信息."""
    derived: List[str] = []
    g = df.groupby("trade_date")
    for c in RANK_COLS:
        name = f"{c}_xrank"
        # 首封时间与开板次数越小越好, 取反让分位方向一致
        if c in ("first_seal_min", "open_times_med"):
            df[name] = 1.0 - g[c].rank(pct=True)
        else:
            df[name] = g[c].rank(pct=True)
        derived.append(name)
    df["seal_rate_x_limit_up"] = df["seal_rate"] * df["limit_up_count"]
    df["fail_rate_x_climax"] = df["fail_rate"] * df["st_climax"]
    df["lhb_x_seal"] = df["lhb_n"] * df["seal_n"]
    df["seal_per_member"] = (df["seal_n"]
                             / df["member_count"].replace(0, np.nan))
    derived.extend(["seal_rate_x_limit_up", "fail_rate_x_climax",
                    "lhb_x_seal", "seal_per_member"])
    return derived


def _fit_hgb(train: pd.DataFrame, feats: List[str],
             weights: np.ndarray) -> Dict[str, Any]:
    med = train[feats].median()
    model = HistGradientBoostingClassifier(
        max_iter=100, learning_rate=0.05, max_leaf_nodes=7,
        min_samples_leaf=20, l2_regularization=1.0, random_state=42)
    model.fit(train[feats].fillna(med), train["y_idx"].to_numpy(),
              sample_weight=weights)
    return {"kind": "hgb", "model": model, "median": med,
            "features": feats, "classes": list(model.classes_)}


def _predict(bundle: Dict[str, Any], df: pd.DataFrame) -> np.ndarray:
    return _predict_proba(bundle, df)


def _ece(p: np.ndarray, y: np.ndarray) -> float:
    p = np.clip(p, 1e-9, 1.0)
    p = p / p.sum(axis=1, keepdims=True)
    bins: Dict[int, List[Tuple[float, float]]] = {}
    for i in range(len(y)):
        for j in range(len(STAGES)):
            b = min(9, int(p[i, j] * 10))
            bins.setdefault(b, []).append((p[i, j], 1.0 if j == y[i] else 0.0))
    total = sum(len(v) for v in bins.values())
    return float(sum(len(v) / total * abs(np.mean([x[0] for x in v])
                                          - np.mean([x[1] for x in v]))
                     for v in bins.values()))


def _logloss(y: np.ndarray, p: np.ndarray) -> float:
    p = np.clip(p, 1e-9, 1.0)
    p = p / p.sum(axis=1, keepdims=True)
    return float(-np.mean(np.log(p[np.arange(len(y)), y])))


def _brier(y: np.ndarray, p: np.ndarray) -> float:
    onehot = np.zeros_like(p)
    onehot[np.arange(len(y)), y] = 1.0
    return float(np.mean(np.sum((p - onehot) ** 2, axis=1)))


def _bootstrap(y: np.ndarray, p_new: np.ndarray, p_base: np.ndarray,
               fn, rounds: int = 200) -> Dict[str, float]:
    rng = np.random.default_rng(42)
    deltas = []
    n = len(y)
    for _ in range(rounds):
        idx = rng.integers(0, n, n)
        deltas.append(fn(y[idx], p_new[idx]) - fn(y[idx], p_base[idx]))
    arr = np.asarray(deltas)
    return {"mean": round(float(arr.mean()), 6),
            "p05": round(float(np.quantile(arr, 0.05)), 6),
            "p95": round(float(np.quantile(arr, 0.95)), 6)}


def _top1(y: np.ndarray, p: np.ndarray) -> float:
    return float(np.mean(np.argmax(p, axis=1) == y))


def _folds(dates: List[str], blocks: int = BLOCKS,
           purge: int = PURGE):
    n = len(dates)
    bounds = [round(i * n / blocks) for i in range(blocks + 1)]
    for k in range(blocks - 1):
        tr_dates = dates[:max(1, bounds[k + 1] - purge)]
        te_dates = dates[bounds[k + 1]:bounds[k + 2]]
        if tr_dates and te_dates:
            yield k + 1, tr_dates, te_dates


def main() -> None:
    data = build_dataset(START, END)
    if data.empty:
        raise SystemExit("Q2 数据集为空")
    data = data.dropna(subset=["next3"])
    data = data[data["next3"].isin(STAGES)].reset_index(drop=True)
    data = data.merge(_load_micro(START, END),
                      on=["trade_date", "concept_code"], how="left")
    _semantics(data)

    q5b = _signal("q5b_rule_day_strength", START, END).rename(
        columns={"value": "q5b_score", "value_text": "q5b_tier"})
    q0 = _signal("q0_xsec_market_regime", START, END).rename(
        columns={"value_text": "q0_regime"})
    q4a = _signal("q4a_risk_v2", START, END).rename(
        columns={"value": "q4a_risk"})
    data = data.merge(q5b[["trade_date", "concept_code",
                           "q5b_score", "q5b_tier"]],
                      on=["trade_date", "concept_code"], how="left")
    data = data.merge(q0[["trade_date", "concept_code", "q0_regime"]],
                      on=["trade_date", "concept_code"], how="left")
    data = data.merge(q4a[["trade_date", "concept_code", "q4a_risk"]],
                      on=["trade_date", "concept_code"], how="left")
    for t in Q5B_TIERS[:-1]:
        data[f"q5b_{t}"] = (data["q5b_tier"] == t).astype(float)
    for r in Q0_REGIMES[:-1]:
        data[f"q0_{r}"] = (data["q0_regime"] == r).astype(float)

    data["y_idx"] = data["next3"].map({s: i for i, s in enumerate(STAGES)})
    derived = _add_derived(data)
    base_feats = _feature_cols()
    micro_feats = MICRO + ["touch_missing", "seal_missing", "no_touch",
                           "no_seal", "no_lhb", "no_block", "no_margin",
                           "micro_backfilled"]
    # 精简版: 只保留封板结构组, 不加龙虎/大宗/两融与派生项
    structure_feats = ["touch_n", "seal_n", "seal_rate", "fail_rate",
                       "first_seal_min", "open_times_med",
                       "touch_missing", "seal_missing", "no_touch",
                       "no_seal", "micro_backfilled"]
    full_feats = (base_feats + micro_feats + derived
                  + ["q5b_score"] + [f"q5b_{t}" for t in Q5B_TIERS[:-1]]
                  + [f"q0_{r}" for r in Q0_REGIMES[:-1]] + ["q4a_risk"])
    full_feats = [f for f in dict.fromkeys(full_feats)
                  if f in data.columns and data[f].nunique(dropna=True) > 1]

    dates = sorted(data["trade_date"].unique())
    oof: List[pd.DataFrame] = []
    fold_report: Dict[str, Any] = {}
    for fold, tr_dates, te_dates in _folds(dates):
        tr = data[data["trade_date"].isin(tr_dates)].copy()
        te = data[data["trade_date"].isin(te_dates)].copy()
        if tr.empty or te.empty or tr["y_idx"].nunique() < 2:
            continue
        weights = np.ones(len(tr))
        # 统一权重版本: 先排除回填降权的影响, 确认特征本身的增量
        weights_micro = weights
        out = te[["trade_date", "concept_code", "stage", "next3",
                  "y_idx"]].copy()
        out["fold"] = fold
        fold_report[str(fold)] = {
            "train_dates": len(tr_dates), "test_dates": len(te_dates),
            "train_rows": int(len(tr)), "test_rows": int(len(te)),
            "train_start": tr_dates[0], "train_end": tr_dates[-1],
            "test_start": te_dates[0], "test_end": te_dates[-1],
        }
        for name, feats in (("base", base_feats),
                            ("micro_structure", base_feats + structure_feats),
                            ("micro_event", base_feats + micro_feats),
                            ("micro_full", full_feats)):
            use = [f for f in feats if f in data.columns]
            w = weights if name == "base" else weights_micro
            bundle = _fit_hgb(tr, use, w)
            # 温度校准只用训练末段, 避免用测试期拟合
            cal_dates = tr_dates[-max(1, int(len(tr_dates) * 0.2)):]
            cal = tr[tr["trade_date"].isin(cal_dates)]
            p_cal = _predict(bundle, cal) if not cal.empty else None
            t = 1.0
            if p_cal is not None and cal["y_idx"].nunique() > 1:
                t = _fit_temperature(p_cal, cal["y_idx"].to_numpy())
            out[f"p_{name}"] = _temperature(_predict(bundle, te), t).tolist()
            out[f"t_{name}"] = t
        oof.append(out)

    if not oof:
        raise SystemExit("多折预测为空")
    pooled = pd.concat(oof, ignore_index=True)
    y = pooled["y_idx"].to_numpy()

    def metrics(name: str) -> Dict[str, Any]:
        p = np.asarray(pooled[f"p_{name}"].tolist())
        p = np.clip(p, 1e-9, 1.0)
        p = p / p.sum(axis=1, keepdims=True)
        return {"rows": int(len(y)), "log_loss": round(_logloss(y, p), 4),
                "brier": round(_brier(y, p), 4),
                "ece": round(_ece(p, y), 4),
                "top1": round(_top1(y, p), 4),
                "top2": round(float(np.mean([
                    y[i] in np.argsort(-p[i])[:2] for i in range(len(y))])), 4)}

    results = {name: metrics(name) for name in
               ("base", "micro_structure", "micro_event", "micro_full")}
    p_base = np.asarray(pooled["p_base"].tolist())
    deltas: Dict[str, Any] = {}
    for name in ("micro_structure", "micro_event", "micro_full"):
        p_new = np.asarray(pooled[f"p_{name}"].tolist())
        deltas[name] = {
            "log_loss": _bootstrap(y, p_new, p_base, _logloss),
            "brier": _bootstrap(y, p_new, p_base, _brier),
            "top1": _bootstrap(y, p_new, p_base, _top1),
        }

    # 子集: 已知当前阶段 / 发生切换
    known = pooled["stage"].isin(STAGES).to_numpy()
    change = (pooled["stage"].isin(STAGES)
              & (pooled["stage"] != pooled["next3"])).to_numpy()
    subsets: Dict[str, Any] = {}
    for tag, mask in (("known", known), ("change", change)):
        if mask.sum() < 50:
            continue
        item = {"rows": int(mask.sum())}
        for name in ("base", "micro_structure", "micro_event", "micro_full"):
            p = np.asarray(pooled[f"p_{name}"].tolist())[mask]
            item[name] = {"log_loss": round(_logloss(y[mask], p), 4),
                          "brier": round(_brier(y[mask], p), 4),
                          "top1": round(_top1(y[mask], p), 4)}
        subsets[tag] = item

    best = min(("micro_structure", "micro_event", "micro_full"),
               key=lambda n: results[n]["log_loss"])
    checks = {
        "best": best,
        "log_loss_ci_below_0": deltas[best]["log_loss"]["p95"] < 0,
        "brier_ci_below_0": deltas[best]["brier"]["p95"] < 0,
        "top1_non_inferior": deltas[best]["top1"]["mean"] >= -0.002,
        "ece_not_worse": results[best]["ece"] <= results["base"]["ece"] + 0.005,
    }
    # 分折一致性: 逐折重算 log-loss
    fold_consistency = []
    for fold, sub in pooled.groupby("fold"):
        yy = sub["y_idx"].to_numpy()
        lb = _logloss(yy, np.asarray(sub["p_base"].tolist()))
        ln = _logloss(yy, np.asarray(sub[f"p_{best}"].tolist()))
        fold_consistency.append({"fold": int(fold), "base": round(lb, 4),
                                 "best": round(ln, 4),
                                 "better": bool(ln < lb)})
    checks["fold_consistency"] = all(x["better"] for x in fold_consistency)
    passed = all(v for k, v in checks.items() if k != "best")

    payload = {
        "ok": True, "experiment": "M1b Q2 v2 特征补全",
        "design": {
            "start": START, "end": END, "blocks": BLOCKS,
            "purge_days": PURGE, "folds": fold_report,
            "model": "HGB (max_iter=100, leaves=7, lr=0.05, l2=1.0)",
            "gate": "log-loss/Brier 的 90% bootstrap 上界 <0; top1 非劣 (>= -0.002); ECE 不退化; 各折 log-loss 均改善",
        },
        "features": {
            "base": base_feats, "micro_structure": structure_feats,
            "micro_event": micro_feats,
            "derived": derived,
            "full_extra": [f for f in full_feats if f not in base_feats + micro_feats],
        },
        "coverage": {f: round(float(data[f].notna().mean()), 4)
                     for f in MICRO},
        "sample": {
            "rows": int(len(data)),
            "dates": int(data["trade_date"].nunique()),
            "backfilled_share": round(float((data["micro_backfilled"] > 0).mean()), 4),
            "unknown_current_share": round(float((data["stage"] == "unknown").mean()), 4),
        },
        "results": results,
        "deltas": deltas,
        "subsets": subsets,
        "fold_consistency": fold_consistency,
        "gate": {"passed": bool(passed), "checks": checks},
        "conclusion": ("通过, 可进入 Q2 影子模型" if passed
                       else "未通过, 保留现行 Q2 主口径"),
    }
    OUT.parent.mkdir(parents=True, exist_ok=True)
    OUT.write_text(json.dumps(payload, ensure_ascii=False, indent=2,
                              default=str), encoding="utf-8")
    print(json.dumps({
        "ok": True, "output": str(OUT), "design": payload["design"],
        "sample": payload["sample"], "results": results,
        "deltas": deltas, "subsets": subsets,
        "fold_consistency": fold_consistency,
        "gate": payload["gate"], "conclusion": payload["conclusion"],
    }, ensure_ascii=False, indent=2, default=str))


if __name__ == "__main__":
    main()
