# -*- coding: utf-8 -*-
"""D1 微观结构特征: 六张龙虎表按 E(t) 聚合到概念日.

口径:
- 成员: services.rotation.member_canon, weight >= 0.25, 成员数 >= 10, 快照 E(t)
- 事件率按成员计数, 金额比按金额加权
- 两融用 T-1 的余额变化, 避免 T+1 披露造成前视
- 快照晚于目标日的段 is_backfilled=True, 存在前视, 只用于发现
输出: rotation_feature_micro_daily, data/d1_micro_features_report.json
"""
from __future__ import annotations

import sys
from pathlib import Path
from typing import Any, Dict, List, Optional

import numpy as np
import pandas as pd
from psycopg2.extras import execute_values

ROOT = Path(__file__).resolve().parent.parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from services.rotation.rotation_core import execute_query, get_connection  # noqa: E402
from services.rotation.member_canon import load_member_sets  # noqa: E402
from services.rotation_eval.event_eval import _load_close  # noqa: E402

TABLE = "rotation_feature_micro_daily"
FEATURES = (
    "touch_n", "seal_n", "seal_rate", "fail_rate",
    "first_seal_min", "open_times_med",
    "seal_amt_ratio", "board_amt_ratio", "leader_seal_share",
    "lhb_n", "lhb_net_ratio",
    "block_discount", "margin_net_ratio",
)
# 事件率类按计数, 金额比按金额; 说明写进报告, 便于复核
FEATURE_NOTE = {
    "touch_n": "触板成员数",
    "seal_n": "封板成员数",
    "seal_rate": "封板成员数 / 触板成员数",
    "fail_rate": "炸板成员数 / 触板成员数",
    "first_seal_min": "最早首封时间, 距 00:00 分钟数, 越小越早",
    "open_times_med": "封板成员开板次数中位数",
    "seal_amt_ratio": "封单额合计 / 封板成员成交额合计",
    "board_amt_ratio": "板上成交额合计 / 封板成员成交额合计",
    "leader_seal_share": "最大封单额 / 封单额合计",
    "lhb_n": "龙虎榜上榜成员数",
    "lhb_net_ratio": "龙虎榜净买合计 / 上榜成员成交额合计",
    "block_discount": "大宗折价率按成交额加权, 负值为折价",
    "margin_net_ratio": "T-1 融资余额变化 / T-1 成员成交额",
}


def _frame(sql: str, params: Optional[tuple] = None) -> pd.DataFrame:
    rows = execute_query(sql, params)
    df = pd.DataFrame.from_records(rows)
    if df.empty:
        return df
    if "trade_date" in df.columns:
        df["trade_date"] = df["trade_date"].astype(str).str[:10]
    return df


def _load_dates(start: str, end: str) -> List[str]:
    rows = execute_query(
        """
        SELECT DISTINCT trade_date::text AS d FROM trade_stock_daily
        WHERE trade_date BETWEEN %s AND %s ORDER BY d
        """, (start, end))
    return [str(r["d"])[:10] for r in rows]


def _load_attempt(start: str, end: str) -> pd.DataFrame:
    return _frame(
        """
        SELECT trade_date::text AS trade_date, stock_code, touched, sealed, broken
        FROM dragon_limit_attempt_daily
        WHERE trade_date BETWEEN %s AND %s
        """, (start, end))


def _load_intraday(start: str, end: str) -> pd.DataFrame:
    df = _frame(
        """
        SELECT trade_date::text AS trade_date, stock_code, first_seal_time,
               open_times, board_amount, seal_amount_close
        FROM dragon_limit_intraday_daily
        WHERE trade_date BETWEEN %s AND %s
        """, (start, end))
    if not df.empty:
        for c in ("open_times", "board_amount", "seal_amount_close"):
            df[c] = pd.to_numeric(df[c], errors="coerce")
    return df


def _load_lhb(start: str, end: str) -> pd.DataFrame:
    df = _frame(
        """
        SELECT trade_date::text AS trade_date, stock_code, net_buy, lhb_amount
        FROM dragon_lhb_daily
        WHERE trade_date BETWEEN %s AND %s
        """, (start, end))
    if not df.empty:
        for c in ("net_buy", "lhb_amount"):
            df[c] = pd.to_numeric(df[c], errors="coerce")
        # 同一股票同日可能有多条上榜原因, 取龙虎榜成交额最大的一条,
        # 避免不同原因名单重复计入净买
        df = (df.sort_values("lhb_amount", ascending=False)
              .drop_duplicates(["trade_date", "stock_code"]))
    return df


def _load_block(start: str, end: str) -> pd.DataFrame:
    df = _frame(
        """
        SELECT trade_date::text AS trade_date, stock_code, premium_rate, deal_amount
        FROM dragon_block_trade_daily
        WHERE trade_date BETWEEN %s AND %s
        """, (start, end))
    if not df.empty:
        for c in ("premium_rate", "deal_amount"):
            df[c] = pd.to_numeric(df[c], errors="coerce")
        # 源表单位为万元, 统一换算为元
        df["deal_amount"] = df["deal_amount"] * 10000.0
    return df


def _load_margin_net(start: str, end: str) -> pd.DataFrame:
    """融资余额日变化; 多取 20 个自然日用于首日差分."""
    lag_start = (pd.Timestamp(start) - pd.Timedelta(days=20)).strftime("%Y-%m-%d")
    df = _frame(
        """
        SELECT trade_date::text AS trade_date, stock_code,
               financing_balance - LAG(financing_balance) OVER (
                   PARTITION BY stock_code ORDER BY trade_date) AS margin_net
        FROM dragon_margin_daily
        WHERE trade_date BETWEEN %s AND %s
        """, (lag_start, end))
    if df.empty:
        return df
    df["margin_net"] = pd.to_numeric(df["margin_net"], errors="coerce")
    return df[df["trade_date"] >= start].dropna(subset=["margin_net"])


def _load_amount(start: str, end: str) -> pd.DataFrame:
    df = _frame(
        """
        SELECT trade_date::text AS trade_date, stock_code, amount
        FROM trade_stock_daily
        WHERE trade_date BETWEEN %s AND %s
        """, (start, end))
    if not df.empty:
        df["amount"] = pd.to_numeric(df["amount"], errors="coerce")
    return df


def _minutes(value: Any) -> Optional[float]:
    """把 HH:MM:SS 转成距 00:00 的分钟数."""
    if value is None or (isinstance(value, float) and np.isnan(value)):
        return None
    text = str(value).strip()
    if ":" not in text:
        return None
    hh, mm = text.split(":")[:2]
    return float(int(hh) * 60 + int(mm))


def _ratio(num: pd.Series, den: pd.Series) -> pd.Series:
    out = num / den.replace(0, np.nan)
    return out.replace([np.inf, -np.inf], np.nan)


def _date_features(mem: pd.DataFrame, attempt: pd.DataFrame,
                   intraday: pd.DataFrame, lhb: pd.DataFrame,
                   block: pd.DataFrame, margin: pd.DataFrame,
                   amount_today: pd.DataFrame,
                   amount_prev: pd.DataFrame) -> pd.DataFrame:
    """单日概念特征, 返回 concept_code + 若干特征列."""
    m = mem[["concept_code", "stock_code"]].merge(
        attempt[["stock_code", "touched", "sealed", "broken"]],
        on="stock_code", how="left")
    for c in ("touched", "sealed", "broken"):
        m[c] = m[c].fillna(False).astype(bool)
    m = m.merge(amount_today[["stock_code", "amount"]], on="stock_code", how="left")
    g = m.groupby("concept_code", sort=False)
    touch_n = g["touched"].sum()
    sealed_n = g["sealed"].sum()
    broken_n = g["broken"].sum()
    out = pd.DataFrame({
        "touch_n": touch_n,
        "seal_n": sealed_n,
        "seal_rate": _ratio(sealed_n, touch_n),
        "fail_rate": _ratio(broken_n, touch_n),
    })

    # 封板质量: 只看封住的成员
    sealed = m[m["sealed"]]
    si = sealed.merge(
        intraday[["stock_code", "first_seal_time", "open_times",
                  "board_amount", "seal_amount_close"]],
        on="stock_code", how="left")
    si["first_min"] = si["first_seal_time"].map(_minutes)
    if not si.empty:
        gg = si.groupby("concept_code", sort=False)
        seal_sum = gg["seal_amount_close"].sum(min_count=1)
        amt_sum = gg["amount"].sum(min_count=1)
        board_sum = gg["board_amount"].sum(min_count=1)
        feat = pd.DataFrame({
            "first_seal_min": gg["first_min"].min(),
            "open_times_med": gg["open_times"].median(),
            "seal_amt_ratio": _ratio(seal_sum, amt_sum),
            "board_amt_ratio": _ratio(board_sum, amt_sum),
            "leader_seal_share": _ratio(gg["seal_amount_close"].max(min_count=1),
                                        seal_sum),
        })
        out = out.join(feat, how="outer")

    # 龙虎榜验证
    li = m.merge(lhb[["stock_code", "net_buy", "lhb_amount"]],
                 on="stock_code", how="inner")
    if not li.empty:
        gl = li.groupby("concept_code", sort=False)
        feat = pd.DataFrame({
            "lhb_n": gl.size(),
            "lhb_net_ratio": _ratio(gl["net_buy"].sum(min_count=1),
                                    gl["amount"].sum(min_count=1)),
        })
        out = out.join(feat, how="outer")

    # 大宗折价, 按成交额加权
    bi = m.merge(block[["stock_code", "premium_rate", "deal_amount"]],
                 on="stock_code", how="inner")
    if not bi.empty:
        bi = bi.assign(w=bi["deal_amount"].fillna(0.0))
        gb = bi.groupby("concept_code", sort=False)
        weighted = (bi["premium_rate"] * bi["w"]).groupby(
            bi["concept_code"]).sum()
        feat = pd.DataFrame({"block_discount": _ratio(weighted, gb["w"].sum())})
        out = out.join(feat, how="outer")

    # 两融: 用 T-1 的余额变化, 分母用 T-1 成交额
    mi = m[["concept_code", "stock_code"]].merge(
        margin[["stock_code", "margin_net"]], on="stock_code", how="inner")
    if not mi.empty:
        mi = mi.merge(amount_prev[["stock_code", "amount"]], on="stock_code",
                      how="left")
        gm = mi.groupby("concept_code", sort=False)
        feat = pd.DataFrame({
            "margin_net_ratio": _ratio(gm["margin_net"].sum(min_count=1),
                                       gm["amount"].sum(min_count=1)),
        })
        out = out.join(feat, how="outer")
    return out.reset_index()


def _auc(y: pd.Series, s: pd.Series) -> Optional[float]:
    y = pd.to_numeric(y, errors="coerce")
    s = pd.to_numeric(s, errors="coerce")
    mask = y.notna() & s.notna()
    y, s = y[mask], s[mask]
    if len(y) < 100 or y.nunique() < 2:
        return None
    r = s.rank(method="average")
    n1 = int(y.sum())
    n0 = len(y) - n1
    return float((r[y == 1].sum() - n1 * (n1 + 1) / 2) / (n1 * n0))


def _seal_target_frame(dates: List[str], members: Dict[str, pd.DataFrame],
                       attempt_d: Dict[str, pd.DataFrame]) -> pd.DataFrame:
    """未来 3 日出现新的封板成员; 以股票级封板集合计算, 避免当日已封板造成泄漏."""
    rows: List[tuple] = []
    for i, d in enumerate(dates):
        mem = members.get(d)
        if mem is None or mem.empty:
            continue
        today = attempt_d.get(d)
        sealed_today = (set() if today is None or today.empty
                        else set(today.loc[today["sealed"], "stock_code"]))
        future: set = set()
        for h in (1, 2, 3):
            if i + h >= len(dates):
                break
            nd = attempt_d.get(dates[i + h])
            if nd is not None and not nd.empty:
                future |= set(nd.loc[nd["sealed"], "stock_code"])
        fresh = future - sealed_today
        sub = mem[["concept_code", "stock_code"]].copy()
        sub["hit"] = sub["stock_code"].isin(fresh).astype(int)
        for code, value in sub.groupby("concept_code")["hit"].max().items():
            rows.append((d, str(code), int(value)))
    return pd.DataFrame(rows, columns=[
        "trade_date", "concept_code", "seal_target"])


def _univariate(long: pd.DataFrame, close: pd.DataFrame,
                target: pd.DataFrame, tag: str) -> Dict[str, Any]:
    """单变量体检: 3 日超额收益分层 + 未来首次封板的绝对命中率."""
    ret = close.shift(-3) / close - 1.0
    excess = ret.sub(ret.mean(axis=1), axis=0)
    flat = excess.stack().rename("fwd3").reset_index()
    flat.columns = ["trade_date", "concept_code", "fwd3"]
    flat["trade_date"] = flat["trade_date"].astype(str).str[:10]
    flat["concept_code"] = flat["concept_code"].astype(str)
    fwd_min = (close.shift(-1).rolling(5, min_periods=1).min().shift(-4))
    dd = fwd_min / close - 1.0
    dd_flat = dd.stack().rename("dd5").reset_index()
    dd_flat.columns = ["trade_date", "concept_code", "dd5"]
    dd_flat["trade_date"] = dd_flat["trade_date"].astype(str).str[:10]
    dd_flat["concept_code"] = dd_flat["concept_code"].astype(str)
    flat = flat.merge(dd_flat, on=["trade_date", "concept_code"], how="left")
    flat["dd5"] = np.where(flat["dd5"].isna(), np.nan,
                           (flat["dd5"] <= -0.05).astype(float))
    m = long.merge(flat, on=["trade_date", "concept_code"], how="left")
    if target is None or target.empty:
        m["seal_target"] = np.nan
    else:
        m = m.merge(target, on=["trade_date", "concept_code"], how="left")
    seal_n = (long[long["feature_key"] == "seal_n"]
              [["trade_date", "concept_code", "value"]]
              .rename(columns={"value": "seal_n"}))
    m = m.merge(seal_n, on=["trade_date", "concept_code"], how="left")

    out: Dict[str, Any] = {}
    for key, g in m.groupby("feature_key"):
        g = g.dropna(subset=["value"])
        if len(g) < 500:
            continue
        item: Dict[str, Any] = {"rows": int(len(g))}
        try:
            buckets = pd.qcut(g["value"].rank(method="first"), 5,
                              labels=False, duplicates="drop")
        except ValueError:
            continue

        # 目标一: 未来 3 日超额收益
        r = g.dropna(subset=["fwd3"])
        if len(r) >= 500:
            layer = r.groupby(buckets.loc[r.index])["fwd3"].agg(["mean", "size"])
            means = [float(v) for v in layer["mean"].tolist()]
            ic = r.groupby("trade_date").apply(
                lambda x: x["value"].corr(x["fwd3"], method="spearman")
                if len(x) >= 30 else np.nan).dropna()
            item["fwd3"] = {
                "layer_pct": [round(v * 100, 3) for v in means],
                "top_bottom_pp": round((means[-1] - means[0]) * 100, 3),
                "monotonic": all(means[i] <= means[i + 1]
                                 for i in range(len(means) - 1)),
                "ic_mean": round(float(ic.mean()), 4) if len(ic) else None,
                "ic_days": int(len(ic)),
            }

        # 目标二: 未来 3 日出现新的封板成员; 只保留当日未封板的样本
        b = g.dropna(subset=["seal_target"])
        b = b[b["seal_n"].fillna(0) == 0]
        if len(b) >= 500 and b["seal_target"].nunique() == 2:
            base = float(b["seal_target"].mean())
            hit = b.groupby(buckets.loc[b.index])["seal_target"].agg(
                ["mean", "size"])
            rates = [float(v) for v in hit["mean"].tolist()]
            thr = float(b["value"].quantile(0.9))
            top = b[b["value"] >= thr]
            top_hit = float(top["seal_target"].mean()) if len(top) else None
            item["seal3"] = {
                "base_rate": round(base, 4),
                "layer_rate": [round(v, 4) for v in rates],
                "monotonic": all(rates[i] <= rates[i + 1]
                                 for i in range(len(rates) - 1)),
                "auc": round(_auc(b["seal_target"], b["value"]), 4)
                if _auc(b["seal_target"], b["value"]) is not None else None,
                "top_precision": None if top_hit is None else round(top_hit, 4),
                "top_lift": (None if top_hit is None or base == 0
                             else round(top_hit / base, 2)),
            }
        # 目标三: 未来 5 日最大回撤 <= -5%
        d = g.dropna(subset=["dd5"])
        if len(d) >= 500 and d["dd5"].nunique() == 2:
            base_dd = float(d["dd5"].mean())
            thr_dd = float(d["value"].quantile(0.9))
            top_dd = d[d["value"] >= thr_dd]
            top_dd_hit = float(top_dd["dd5"].mean()) if len(top_dd) else None
            item["dd5"] = {
                "base_rate": round(base_dd, 4),
                "auc": round(_auc(d["dd5"], d["value"]), 4)
                if _auc(d["dd5"], d["value"]) is not None else None,
                "top_precision": (None if top_dd_hit is None
                                  else round(top_dd_hit, 4)),
                "top_lift": (None if top_dd_hit is None or base_dd == 0
                             else round(top_dd_hit / base_dd, 2)),
            }

        out[key] = item
    return {"tag": tag, "rows": int(len(m)), "features": out}


def ensure_table() -> None:
    sql = (ROOT / "scripts" / "sql" / "rotation_feature_micro_schema.sql").read_text(
        encoding="utf-8")
    conn = get_connection()
    try:
        with conn.cursor() as cursor:
            cursor.execute(sql)
        conn.commit()
    finally:
        conn.close()


def build(start: str, end: str, write: bool = True) -> Dict[str, Any]:
    dates = _load_dates(start, end)
    if not dates:
        return {"ok": False, "message": "区间无交易日"}
    members = load_member_sets(dates)
    if not members:
        return {"ok": False, "message": "无成分快照"}

    attempt = _load_attempt(start, end)
    intraday = _load_intraday(start, end)
    lhb = _load_lhb(start, end)
    block = _load_block(start, end)
    margin = _load_margin_net(start, end)
    amount = _load_amount(start, end)
    close = _load_close(start, end)

    def by_date(df: pd.DataFrame) -> Dict[str, pd.DataFrame]:
        if df.empty:
            return {}
        return {str(k): v for k, v in df.groupby("trade_date", sort=False)}

    attempt_d, intraday_d = by_date(attempt), by_date(intraday)
    lhb_d, block_d, margin_d = by_date(lhb), by_date(block), by_date(margin)
    amount_d = by_date(amount)

    empty = pd.DataFrame(columns=["stock_code", "amount"])
    records: List[tuple] = []
    expected = 0
    for i, d in enumerate(dates):
        mem = members.get(d)
        if mem is None or mem.empty:
            continue
        expected += int(mem["concept_code"].nunique())
        prev = dates[i - 1] if i else None
        feats = _date_features(
            mem,
            attempt_d.get(d, attempt.iloc[0:0]),
            intraday_d.get(d, intraday.iloc[0:0]),
            lhb_d.get(d, lhb.iloc[0:0]),
            block_d.get(d, block.iloc[0:0]),
            margin_d.get(prev, margin.iloc[0:0]) if prev else margin.iloc[0:0],
            amount_d.get(d, empty),
            amount_d.get(prev, empty) if prev else empty,
        )
        if feats.empty:
            continue
        snap = str(mem["snapshot_date"].iloc[0])[:10]
        backfilled = bool(mem["is_backfilled"].iloc[0])
        for key in FEATURES:
            if key not in feats.columns:
                continue
            sub = feats[["concept_code", key]].dropna()
            for code, value in sub.itertuples(index=False):
                records.append((d, str(code), key, float(value), snap, backfilled))

    long = pd.DataFrame(records, columns=[
        "trade_date", "concept_code", "feature_key", "value",
        "snapshot_date", "is_backfilled"])

    report: Dict[str, Any] = {
        "ok": True, "start": start, "end": end, "dates": len(dates),
        "member_concept_days": expected, "records": int(len(long)),
        "feature_note": FEATURE_NOTE,
    }
    if long.empty:
        report["message"] = "无可用特征"
        return report

    # 覆盖与分布
    coverage: Dict[str, Any] = {}
    for key, g in long.groupby("feature_key"):
        v = pd.to_numeric(g["value"], errors="coerce").dropna()
        coverage[key] = {
            "rows": int(len(v)),
            "days": int(g["trade_date"].nunique()),
            "concepts": int(g["concept_code"].nunique()),
            "coverage": round(len(v) / expected, 4) if expected else None,
            "min": round(float(v.min()), 4),
            "p10": round(float(v.quantile(0.1)), 4),
            "median": round(float(v.median()), 4),
            "p90": round(float(v.quantile(0.9)), 4),
            "max": round(float(v.max()), 4),
        }
    report["coverage"] = coverage

    # 单变量体检: strict 用真实快照, discovery 含回填
    target = _seal_target_frame(dates, members, attempt_d)
    strict = long[~long["is_backfilled"]]
    report["univariate"] = {
        "strict": _univariate(strict, close, target, "strict") if not strict.empty else {},
        "discovery": _univariate(long, close, target, "discovery"),
    }

    if write:
        ensure_table()
        values = [tuple(r) for r in long.itertuples(index=False)]
        conn = get_connection()
        try:
            with conn.cursor() as cursor:
                cursor.execute(
                    f"DELETE FROM {TABLE} WHERE trade_date BETWEEN %s AND %s",
                    (start, end))
                execute_values(
                    cursor,
                    f"""
                    INSERT INTO {TABLE}
                        (trade_date, concept_code, feature_key, value,
                         snapshot_date, is_backfilled)
                    VALUES %s
                    ON CONFLICT (trade_date, concept_code, feature_key)
                    DO UPDATE SET value = EXCLUDED.value,
                        snapshot_date = EXCLUDED.snapshot_date,
                        is_backfilled = EXCLUDED.is_backfilled,
                        created_at = now()
                    """,
                    values, page_size=5000)
            conn.commit()
        finally:
            conn.close()
        report["written"] = len(values)
    return report


def previous_trade_date(trade_date: str) -> Optional[str]:
    """取 trade_date 之前最近的交易日; 没有则返回 None."""
    rows = execute_query(
        "SELECT MAX(trade_date)::text AS d FROM trade_stock_daily "
        "WHERE trade_date < %s", (trade_date,))
    if not rows or not rows[0].get("d"):
        return None
    return str(rows[0]["d"])[:10]


def build_daily(trade_date: str, write: bool = True) -> Dict[str, Any]:
    """日更入口: 带上一个交易日作为上下文, 保证当日特征可算.

    margin_net_ratio 的分母取 T-1 成交额, 两融余额取 T-1 变化,
    只算单日会缺前一日上下文; 因此起点前移一个交易日, 写入仍按区间幂等覆盖。
    返回值只保留日更关心的摘要, 完整覆盖与单变量报告仍由 build 输出。
    """
    prev = previous_trade_date(trade_date)
    report = build(prev or trade_date, trade_date, write=write)
    if report.get("ok") and not report.get("records"):
        report = {**report, "ok": False, "message": "当日无微观结构特征"}
    summary = {k: report.get(k) for k in
               ("ok", "start", "end", "dates", "member_concept_days",
                "records", "written", "message")}
    summary["features"] = sorted((report.get("coverage") or {}).keys())
    return summary

