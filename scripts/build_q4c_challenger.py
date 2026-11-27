# -*- coding: utf-8 -*-
"""Q4c 影子挑战模型 v2: 未来 5 日 -8% 回撤二分类, 走前向回测写长表.

2026-11-14 优化(由失败归因得出):
1. 特征收敛到 4 个: 20 日波动率 + 拥挤度截面分位 + 换手率 + 情绪分。
   体检: 单特征日 AUC vol20 0.826, 加拥挤 0.841, 继续加特征反而降到 0.707;
   逐个新增 18 个候选后, 只有情绪分有增量(+0.056, 主要修复第二折方向反转),
   其余上限 +0.017 或为负, 贪心第 2 步就停止。
2. 只用最近 60 个交易日训练, 降低 1-4 月与 4 月后波动率方向反转的影响。
3. 概率不再用等渗: 模型只出当日截面排序, 概率取训练期同分位桶的到期命中率,
   避免等渗在尾部外推到 99.9%。
4. 训练与预测之间保留 6 个交易日间隔, 且概率只用到期标签。

口径与主口径一致: 当日收盘起算, 未来 1-5 日最低收盘回撤 <= -8%。
用法:
    python scripts/build_q4c_challenger.py
"""
from __future__ import annotations

import sys
from pathlib import Path

import numpy as np
import pandas as pd
from psycopg2.extras import Json, execute_values
from sklearn.ensemble import HistGradientBoostingClassifier

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from services.rotation.rotation_core import (  # noqa: E402
    concept_index_table, execute_query, get_connection)
from services.rotation_ml.state_model import prepare_frame  # noqa: E402

START, END = "2026-01-26", "2026-11-12"
HORIZON = 5
THRESHOLD = -0.08
SIGNAL_KEY = "q4c_ml_5d"
INIT_TRAIN_DAYS = 60
FOLDS = 4
PURGE = 6
TRAIN_WINDOW = 60
BUCKETS = 20
MODEL_TAG = "q4c_hgb_v2_20261114"
FEATURES = ["vol20", "crowding_pct_xrank", "turnover_pct", "sentiment_score"]


def _labels() -> pd.DataFrame:
    rows = execute_query(
        f"""
        SELECT trade_date, concept_code, close_idx
        FROM {concept_index_table()}
        WHERE trade_date BETWEEN %s AND %s AND close_idx > 0
        """, (START, END))
    df = pd.DataFrame.from_records(rows)
    df["trade_date"] = df["trade_date"].astype(str).str[:10]
    df["concept_code"] = df["concept_code"].astype(str)
    df["close_idx"] = pd.to_numeric(df["close_idx"], errors="coerce")
    close = df.pivot(index="trade_date", columns="concept_code",
                     values="close_idx").sort_index()
    trough = (close.iloc[::-1].rolling(HORIZON, min_periods=1).min()
              .iloc[::-1].shift(-1))
    dd = (trough / close - 1.0).stack().rename("dd").reset_index()
    dd.columns = ["trade_date", "concept_code", "dd"]
    dd = dd[dd["dd"].notna()].copy()
    dd["y"] = (dd["dd"] <= THRESHOLD).astype(int)
    return dd[["trade_date", "concept_code", "y"]]


def _dataset() -> pd.DataFrame:
    feats = prepare_frame(START, END)
    if feats.empty:
        return feats
    df = feats.merge(_labels(), on=["trade_date", "concept_code"], how="inner")
    return df


def _fit_predict(train: pd.DataFrame, pred: pd.DataFrame):
    """训练 -> 当日截面排序 -> 训练期分位桶命中率."""
    med = train[FEATURES].median()
    model = HistGradientBoostingClassifier(
        max_iter=100, learning_rate=0.05, max_leaf_nodes=7,
        min_samples_leaf=60, l2_regularization=5.0, random_state=42)
    model.fit(train[FEATURES].fillna(med), train["y"])
    tr = train[["trade_date", "concept_code", "y"]].copy()
    tr["s"] = model.predict_proba(train[FEATURES].fillna(med))[:, 1]
    tr["r"] = tr.groupby("trade_date")["s"].rank(pct=True)
    tr["b"] = (tr["r"] * BUCKETS).astype(int).clip(upper=BUCKETS - 1)
    rate = tr.groupby("b")["y"].mean().to_dict()
    out = pred[["trade_date", "concept_code", "y"]].copy()
    out["s"] = model.predict_proba(pred[FEATURES].fillna(med))[:, 1]
    out["r"] = out.groupby("trade_date")["s"].rank(pct=True)
    out["b"] = (out["r"] * BUCKETS).astype(int).clip(upper=BUCKETS - 1)
    out["p"] = out["b"].map(rate)
    return out.dropna(subset=["p"])


def main() -> None:
    df = _dataset()
    if df.empty:
        print("样本为空")
        return
    missing = [c for c in FEATURES if c not in df.columns]
    if missing:
        print(f"缺少特征 {missing}")
        return
    dates = sorted(df["trade_date"].unique())
    print(f"样本 {len(df)} 行 / {len(dates)} 日, 基线 {df['y'].mean() * 100:.1f}%")

    preds = []
    remaining = dates[INIT_TRAIN_DAYS:]
    block = max(1, len(remaining) // FOLDS)
    for k in range(FOLDS):
        fold_dates = remaining[k * block:(k + 1) * block] \
            if k < FOLDS - 1 else remaining[k * block:]
        if not fold_dates:
            continue
        start_idx = dates.index(fold_dates[0])
        train_end = dates[max(0, start_idx - PURGE)]
        train_start = dates[max(0, start_idx - PURGE - TRAIN_WINDOW)]
        train = df[(df["trade_date"] >= train_start)
                   & (df["trade_date"] <= train_end)]
        pred = df[df["trade_date"].isin(fold_dates)]
        if train.empty or pred.empty:
            continue
        part = _fit_predict(train, pred)
        preds.append(part)
        print(f"  fold {k + 1}: 训练 {train_start}~{train_end} ({len(train)} 行), "
              f"预测 {len(part)} 行")
    if not preds:
        print("无预测")
        return
    out = pd.concat(preds, ignore_index=True)
    base = out["y"].mean()
    brier = float(np.mean((out["p"] - out["y"]) ** 2))
    brier0 = float(np.mean((base - out["y"]) ** 2))
    ll = float(-np.mean(out["y"] * np.log(out["p"].clip(1e-3)) +
                        (1 - out["y"]) * np.log((1 - out["p"]).clip(1e-3))))
    ll0 = float(-np.mean(out["y"] * np.log(max(base, 1e-3)) +
                         (1 - out["y"]) * np.log(max(1 - base, 1e-3))))
    aucs = []
    for _, g in out.groupby("trade_date"):
        if g["y"].nunique() == 2 and g["p"].nunique() > 1:
            from sklearn.metrics import roc_auc_score
            aucs.append(roc_auc_score(g["y"], g["p"]))
    print(f"\n覆盖 {len(out)} 行 / {out['trade_date'].nunique()} 日, "
          f"基线 {base * 100:.1f}%")
    print(f"Brier {brier:.4f} / 基线 {brier0:.4f}, "
          f"log_loss {ll:.4f} / {ll0:.4f}")
    print(f"日截面 AUC 均值 {float(np.mean(aucs)):.3f}")
    for lo, hi in ((.8, .9), (.9, .95), (.95, 1.0)):
        rk = out.groupby("trade_date")["p"].rank(pct=True)
        g = out[(rk > lo) & (rk <= hi)]
        print(f"日排名 {lo:.2f}-{hi:.2f}: n={len(g):>5} "
              f"实际={g['y'].mean() * 100:5.1f}% 概率均值={g['p'].mean() * 100:5.1f}%")
    top = out[out["b"] >= BUCKETS - 1]
    print(f"最高桶: n={len(top)} 实际={top['y'].mean() * 100:.1f}% "
          f"概率均值={top['p'].mean() * 100:.1f}% 最大={out['p'].max() * 100:.1f}%")

    conn = get_connection()
    try:
        with conn.cursor() as cur:
            cur.execute(
                "DELETE FROM rotation_signal_daily WHERE signal_key = %s "
                "AND trade_date BETWEEN %s AND %s", (SIGNAL_KEY, START, END))
            rows = [(
                str(r.trade_date), "concept", str(r.concept_code), SIGNAL_KEY,
                round(float(r.p), 4), None, "experimental", str(r.trade_date),
                Json({"horizon": HORIZON, "target": "fwd_drawdown_le_-8pct",
                      "model": MODEL_TAG, "walk_forward": True,
                      "features": FEATURES, "train_window": TRAIN_WINDOW,
                      "calibration": "当日截面 20 桶训练期命中率",
                      "role": "影子挑战: 紧凑特征+分位概率"}),
            ) for r in out.itertuples()]
            execute_values(cur, """
                INSERT INTO rotation_signal_daily
                (trade_date, entity_type, entity_code, signal_key, value,
                 value_text, status, as_of, evidence) VALUES %s
            """, rows, page_size=1000)
        conn.commit()
    finally:
        conn.close()
    print(f"写入 {len(out)} 行 {SIGNAL_KEY}")


if __name__ == "__main__":
    main()
