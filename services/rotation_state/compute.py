# -*- coding: utf-8 -*-
"""概念轮动状态计算: 严格涨停标签 + 概念日线成交额.

P1 只实现概念实体; 板块/题材沿用同一表结构, 后续阶段接入。
计算口径:
- 涨停家数/连板/最高板/新首板: dragon_limit_up_daily 严格涨停, 按概念标签归属
- 晋级率: 昨日该概念涨停股今日继续涨停的比例 (概念级口径, 非市场级)
- 断板数: 昨日 >=3 板但今日不再涨停的股票数
- 成交占比: 生产概念指数表.total_amount / 全 A 成交额
- 情绪分: 当日截面百分位加权 (涨停/连板/最高板/晋级率/新首板 - 断板)
- 生命周期: 可解释规则, 阈值后续用历史样本校准
"""
from __future__ import annotations

from collections import defaultdict
from datetime import date as _date
from datetime import timedelta
from typing import Any, Dict, List, Optional, Tuple

from services.dragon_review.query import _split_concepts
from services.rotation.member_canon import (
    MEMBER_VIEW,
    MIN_MEMBERS,
    TAU,
    load_member_sets,
    snapshot_dates,
    snapshot_for,
)
from services.rotation.rotation_core import (
    concept_index_table,
    execute_query,
)
from services.rotation.table_router import rotation_table, state_table

from .model import (
    CALC_STRICT,
    ENTITY_CONCEPT,
    STAGE_LABELS,
)
from .lifecycle import apply_lifecycle

# 计算回看缓冲: 取前 15 个自然日, 保证拿到上一交易日
_LOOKBACK_BUFFER_DAYS = 15


# ============================================================
# 基础查询
# ============================================================

def get_concept_dates(days: int = 90, end_date: Optional[str] = None) -> List[str]:
    """轮动结果表中已有的最近 N 个交易日 (升序), 作为状态表的宇宙基准."""
    conditions = []
    params: List[Any] = []
    if end_date:
        conditions.append("trade_date <= %s")
        params.append(end_date)
    where = ("WHERE " + " AND ".join(conditions)) if conditions else ""
    rows = execute_query(
        f"""
        SELECT DISTINCT trade_date
        FROM {rotation_table()}
        {where}
        ORDER BY trade_date DESC
        LIMIT %s
        """,
        tuple(params + [max(1, days)]),
    )
    return sorted(str(r["trade_date"]) for r in rows)


def _get_context_dates(start_date: str, days: int) -> List[str]:
    """取 start_date 之前的 N 个交易日, 用于短区间重建时预热滚动窗口."""
    if days <= 0:
        return []
    rows = execute_query(
        f"""
        SELECT DISTINCT trade_date
        FROM {rotation_table()}
        WHERE trade_date < %s
        ORDER BY trade_date DESC
        LIMIT %s
        """,
        (start_date, max(0, days)),
    )
    return sorted(str(r["trade_date"]) for r in rows)


def _load_previous_state(prev_date: Optional[str], entity_type: str,
                         calc_source: str) -> Dict[str, Dict[str, Any]]:
    """读取上一交易日的状态行, 用于短区间重建时延续阶段天数与阶段说明."""
    if not prev_date:
        return {}
    rows = execute_query(
        f"""
        SELECT * FROM {state_table()}
        WHERE trade_date = %s AND entity_type = %s AND calc_source = %s
        """,
        (prev_date, entity_type, calc_source),
    )
    return {str(r["entity_key"]): r for r in rows}


def _load_rotation_rows(dates: List[str]) -> List[Dict[str, Any]]:
    if not dates:
        return []
    return execute_query(
        f"""
        SELECT trade_date, concept_code, concept_name, member_count,
               rank, composite_rank, score, composite_score, phase,
               trend_state, trend_score, strength_pct, rrg_ratio, rrg_momentum
        FROM {rotation_table()}
        WHERE trade_date IN %s
        ORDER BY trade_date ASC, composite_rank ASC
        """,
        (tuple(dates),),
    )


def _load_limit_up_rows(start: str, end: str) -> List[Dict[str, Any]]:
    """严格涨停明细 + 当日成交额 (龙头并列时按成交额排序)."""
    return execute_query(
        """
        SELECT l.trade_date, l.stock_code, l.stock_name,
               l.strict_consecutive_days, l.concepts, t.amount
        FROM dragon_limit_up_daily l
        LEFT JOIN trade_stock_daily t
               ON t.stock_code = l.stock_code AND t.trade_date = l.trade_date
        WHERE l.is_strict_limit_up = TRUE
          AND l.trade_date >= %s AND l.trade_date <= %s
        ORDER BY l.trade_date ASC, l.strict_consecutive_days DESC, l.stock_code ASC
        """,
        (start, end),
    )


def _load_break_rows(start: str, end: str) -> List[Dict[str, Any]]:
    """炸板明细: 盘中触板但收盘未封住 (与涨停数同源的原始概念归属)."""
    return execute_query(
        """
        SELECT l.trade_date, l.stock_code, l.stock_name, l.concepts
        FROM dragon_limit_up_daily l
        WHERE l.is_touch = TRUE AND l.is_strict_limit_up = FALSE
          AND l.trade_date >= %s AND l.trade_date <= %s
        ORDER BY l.trade_date ASC, l.stock_code ASC
        """,
        (start, end),
    )


def _load_concept_amounts(dates: List[str]) -> Dict[Tuple[str, str], float]:
    if not dates:
        return {}
    rows = execute_query(
        f"""
        SELECT trade_date, concept_code, total_amount
        FROM {concept_index_table()}
        WHERE trade_date IN %s
        """,
        (tuple(dates),),
    )
    out: Dict[Tuple[str, str], float] = {}
    for r in rows:
        if r["total_amount"] is None:
            continue
        out[(str(r["trade_date"]), str(r["concept_code"]))] = float(r["total_amount"])
    return out


def _load_all_a_amounts(start: str, end: str) -> Dict[str, float]:
    rows = execute_query(
        """
        SELECT trade_date, SUM(amount) AS amount
        FROM trade_stock_daily
        WHERE trade_date >= %s AND trade_date <= %s
        GROUP BY trade_date
        """,
        (start, end),
    )
    return {
        str(r["trade_date"]): float(r["amount"])
        for r in rows if r["amount"] is not None
    }


def _load_snapshot_map(dates: List[str]) -> Dict[str, str]:
    """目标日期 -> 成员快照日期 (不晚于当日; 首节点之前用首节点前推)."""
    target = sorted(str(d) for d in dates)
    if not target:
        return {}
    snaps = snapshot_dates(target[-1])
    if not snaps:
        # 目标日全部早于最早快照时, 回退到全部快照,
        # 与 load_member_sets 的首节点前推口径保持一致
        snaps = snapshot_dates()
    if not snaps:
        return {}
    return {d: snapshot_for(d, snaps) for d in target}


def _load_concept_turnover(dates: List[str]) -> Dict[Tuple[str, str], float]:
    """概念换手率: 成员成交额合计 / 成员流通市值合计 (由成交额与换手率反推).

    与概念指数同源, 使用统一成员集合 E(t); 连续量按 weight 加权,
    只统计成交额与换手率均有值的成员, 返回百分比数值。
    """
    mapping = _load_snapshot_map(dates)
    if not mapping:
        return {}
    pairs = sorted(mapping.items())
    out: Dict[Tuple[str, str], float] = {}
    for target, snap in pairs:
        # 逐日查询: 把 target_date / snap_date 作为常量传入, 避免 VALUES CTE
        # 让优化器对大表做全表扫描 (单日曾出现 10 分钟以上的慢查询).
        rows = execute_query(
            f"""
            WITH cnt AS (
                SELECT concept_code, COUNT(DISTINCT stock_code) AS n
                FROM {MEMBER_VIEW}
                WHERE trade_date = %s AND weight >= %s
                GROUP BY 1
            )
            SELECT t.concept_code,
                   SUM(t.weight * d.amount) AS amount_sum,
                   SUM(t.weight * d.amount * 100.0 / d.turnover_rate) AS float_cap
            FROM {MEMBER_VIEW} t
            JOIN cnt c ON c.concept_code = t.concept_code AND c.n >= %s
            JOIN trade_stock_daily d
              ON d.stock_code = t.stock_code AND d.trade_date = %s
            WHERE t.trade_date = %s AND t.weight >= %s
              AND d.amount > 0 AND d.turnover_rate > 0
            GROUP BY 1
            """,
            (snap, TAU, MIN_MEMBERS, target, snap, TAU),
        )
        for r in rows:
            amt = _f(r["amount_sum"])
            cap = _f(r["float_cap"])
            if amt is None or cap is None or cap <= 0:
                continue
            out[(str(target)[:10], str(r["concept_code"]))] = amt / cap * 100.0
    return out


def _load_concept_names() -> Dict[str, str]:
    rows = execute_query(
        """
        SELECT concept_code, concept_name
        FROM concept_meta
        WHERE is_active = TRUE AND is_curated = TRUE
        """
    )
    return {str(r["concept_name"]): str(r["concept_code"]) for r in rows}


# ============================================================
# 百分位
# ============================================================

def _pct_rank(values: List[Optional[float]]) -> List[Optional[float]]:
    """百分位打分 (0~1, 平均秩法); 缺失返回 None."""
    valid = [v for v in values if v is not None]
    n = len(valid)
    out: List[Optional[float]] = []
    for v in values:
        if v is None:
            out.append(None)
        elif n <= 1:
            out.append(0.5)
        else:
            below = sum(1 for x in valid if x < v)
            equal = sum(1 for x in valid if x == v)
            out.append((below + (equal - 1) / 2) / (n - 1))
    return out


def _f(v: Any) -> Optional[float]:
    if v is None:
        return None
    try:
        return float(v)
    except Exception:
        return None


def _trend_state(ratio: Any, momentum: Any) -> Optional[str]:
    """由 RRG 坐标判定趋势状态, 口径与 concept_snapshot._trend_state 一致.

    state 重建早于 snapshot, rotation 表的 trend_state 可能尚未写入,
    此时用 rrg_ratio / rrg_momentum 本地复算, 避免 advance 永久不可达。
    """
    r = _f(ratio)
    m = _f(momentum)
    if r is None or m is None:
        return None
    if r >= 100 and m >= 100:
        return "leading"
    if r >= 100:
        return "weakening"
    if m >= 100:
        return "improving"
    return "lagging"


def _i(v: Any, default: int = 0) -> int:
    try:
        return int(v)
    except Exception:
        return default


# ============================================================
# 指标 + 生命周期
# ============================================================

def _stage_reason(stage: str, row: Dict[str, Any], prev: Optional[Dict[str, Any]],
                  lu_avg5: float) -> str:
    """生成可解释的阶段说明 (前端详情直接展示)."""
    lu = row["limit_up_count"]
    hb = row["highest_board"]
    pr = row["promotion_rate"]
    br = row["break_count"]
    prev_lu = prev["limit_up_count"] if prev else None
    prev_hb = prev["highest_board"] if prev else None

    if stage == "ice":
        return f"无涨停，近5日均值 {lu_avg5:.1f} 家"

    pr_text = "-" if pr is None else f"{pr * 100:.1f}%"
    base = (f"涨停 {prev_lu if prev_lu is not None else '-'}->{lu}，"
            f"最高板 {prev_hb if prev_hb is not None else '-'}->{hb}，"
            f"晋级率 {pr_text}，断板 {br}")
    if stage == "climax":
        return "涨停接近20日高位，" + base
    if stage == "ebb":
        return "涨停回落，" + base
    if stage == "advance":
        return f"最高板 {hb}，涨停不低于5日均值，晋级率 {pr_text}"
    if stage == "ferment":
        return "涨停扩散，" + base
    if stage == "start":
        return "低位启动，" + base
    return base


def _classify_stage(row: Dict[str, Any], prev: Optional[Dict[str, Any]],
                    lu_avg5: float, lu_max20: int, hb_max20: int) -> str:
    """历史规则版阶段分类 (备用参考, 当前无调用方).

    生产阶段由 lifecycle.apply_lifecycle 计算 (见 compute_history 末尾调用),
    本函数仅保留早期规则用于口径追溯, 不要在新增代码中调用。
    """
    lu = row["limit_up_count"]
    hb = row["highest_board"]
    nf = row["new_first_board"]
    pr = row["promotion_rate"]
    br = row["break_count"]
    sent = row["sentiment_score"]

    # 冰点: 当日无涨停且近期也没有明显赚钱效应
    if lu == 0 and lu_avg5 <= 1:
        return "ice"

    prev_lu = prev["limit_up_count"] if prev else None
    prev_hb = prev["highest_board"] if prev else None

    # 退潮: 涨停显著低于近期均值, 高度下移或断板/晋级率走弱
    if prev_lu and prev_lu > 0 and lu < 0.6 * lu_avg5:
        if (prev_hb is not None and hb < prev_hb) or br > 0 or (pr is not None and pr < 0.3):
            return "ebb"

    # 高潮: 涨停接近 20 日高位, 但新首板/晋级率/断板开始转弱
    if lu >= 0.8 * max(lu_max20, 1) and hb >= 3:
        if br > 0 or (pr is not None and pr < 0.5) or (sent is not None and sent >= 0.85):
            return "climax"

    # 主升: 高度 >=3, 涨停不低于 5 日均值, 晋级率尚可
    if hb >= 3 and lu >= lu_avg5 and (pr is None or pr >= 0.4):
        return "advance"

    # 发酵: 涨停环比增加, 新首板扩散, 高度 >=2
    if prev_lu is not None and lu > prev_lu and nf >= 2 and hb >= 2:
        if pr is None or pr >= 0.35:
            return "ferment"

    # 启动: 从低位出现 >=2 家涨停, 高度还不高
    if lu >= 2 and (prev_lu is None or prev_lu <= 1) and hb <= 2:
        return "start"

    return "diverge"


def _risk_flags(row: Dict[str, Any], crowding_pct: Optional[float]) -> List[str]:
    flags: List[str] = []
    if row["highest_board"] >= 5:
        flags.append("high_board")
    if crowding_pct is not None and crowding_pct >= 0.9:
        flags.append("crowded")
    if row["stage"] == "climax":
        flags.append("divergence")
    if row["break_count"] >= 2 or row["stage"] == "ebb":
        flags.append("break_risk")
    return flags


# ============================================================
# 主计算
# ============================================================

def compute_history(dates: List[str], entity_type: str = ENTITY_CONCEPT,
                    calc_source: str = CALC_STRICT,
                    warmup_days: int = 0) -> List[Dict[str, Any]]:
    """批量计算指定日期的概念状态, 返回待落库的行列表.

    warmup_days > 0 时额外计算之前的 N 个交易日, 用于短区间重建预热
    5/20 日滚动窗口与阶段连续性; 只返回目标日期的行。
    """
    target_dates = sorted(str(d) for d in dates)
    if not target_dates:
        return []
    dates = target_dates
    if warmup_days > 0:
        dates = _get_context_dates(target_dates[0], warmup_days) + target_dates
    start = dates[0]
    y, m, d = (int(x) for x in start.split("-"))
    buffer_start = (_date(y, m, d) - timedelta(days=_LOOKBACK_BUFFER_DAYS)).isoformat()
    end = dates[-1]

    rotation_rows = _load_rotation_rows(dates)
    if not rotation_rows:
        return []
    limit_rows = _load_limit_up_rows(buffer_start, end)
    break_rows = _load_break_rows(buffer_start, end)
    concept_amounts = _load_concept_amounts(dates)
    all_a_amounts = _load_all_a_amounts(buffer_start, end)
    concept_turnover = _load_concept_turnover(target_dates)
    name_to_code = _load_concept_names()

    # 当日宇宙: 只使用轮动结果表中的概念, 保证与旧页一致
    rotation_by_date: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    for r in rotation_rows:
        rotation_by_date[str(r["trade_date"])].append(r)

    # 涨停明细只统计统一成员集合 E(t) 内的 (概念, 股票) 对
    member_sets = load_member_sets(dates)
    # 成员权重: 涨停结构加权口径 (B1.1 影子字段, 不替换现有不加权计数)
    member_weight = {
        d: {(str(c), str(s)): float(w)
            for c, s, w in zip(g["concept_code"], g["stock_code"], g["weight"])}
        for d, g in member_sets.items()
    }
    member_total = {
        d: g.groupby("concept_code")["weight"].sum().to_dict()
        for d, g in member_sets.items()
    }
    limit_by_date: Dict[str, Dict[str, List[Dict[str, Any]]]] = defaultdict(lambda: defaultdict(list))
    for r in limit_rows:
        dkey = str(r["trade_date"])
        stock_code = str(r["stock_code"])
        wmap = member_weight.get(dkey, {})
        board = _i(r["strict_consecutive_days"], 1)
        stock = {
            "code": stock_code,
            "name": r["stock_name"] or stock_code,
            "board": board,
            "amount": _f(r["amount"]) or 0.0,
        }
        for name in _split_concepts(r["concepts"]):
            code = name_to_code.get(name)
            if code and (code, stock_code) in wmap:
                item = dict(stock)
                item["weight"] = wmap[(code, stock_code)]
                limit_by_date[dkey][code].append(item)

    # 炸板明细: 与涨停数同源 (concepts 归属 + 成员集合过滤)
    break_by_date: Dict[str, Dict[str, List[str]]] = defaultdict(
        lambda: defaultdict(list))
    for r in break_rows:
        dkey = str(r["trade_date"])
        stock_code = str(r["stock_code"])
        wmap = member_weight.get(dkey, {})
        for name in _split_concepts(r["concepts"]):
            code = name_to_code.get(name)
            if code and (code, stock_code) in wmap:
                break_by_date[dkey][code].append(stock_code)

    # 上一交易日 (以涨停数据实际存在的日期为准)
    limit_dates = sorted(limit_by_date.keys())
    prev_date: Dict[str, Optional[str]] = {}
    for i, dkey in enumerate(limit_dates):
        prev_date[dkey] = limit_dates[i - 1] if i > 0 else None

    rows: List[Dict[str, Any]] = []
    for dkey in dates:
        prev_dkey = prev_date.get(dkey)
        day_rows: List[Dict[str, Any]] = []
        for r in rotation_by_date.get(dkey, []):
            code = str(r["concept_code"])
            today = limit_by_date.get(dkey, {}).get(code, [])
            prev_list = limit_by_date.get(prev_dkey, {}).get(code, []) if prev_dkey else []

            lu = len(today)
            tf = len(break_by_date.get(dkey, {}).get(code, []))
            lb = sum(1 for s in today if s["board"] >= 2)
            nf = sum(1 for s in today if s["board"] == 1)
            hb = max((s["board"] for s in today), default=0)
            # 加权涨停结构: 成员权重越高, 涨停贡献越大 (影子, 不改 lu/lb/nf)
            w_member = float(member_total.get(dkey, {}).get(code, 0.0))
            w_lu = sum(s["weight"] for s in today)
            w_lb = sum(s["weight"] for s in today if s["board"] >= 2)
            w_nf = sum(s["weight"] for s in today if s["board"] == 1)
            w_board = sum(s["weight"] * s["board"] for s in today)

            if prev_list:
                prev_codes = {s["code"] for s in prev_list}
                today_codes = {s["code"] for s in today}
                pr = len(prev_codes & today_codes) / len(prev_codes)
                br = sum(1 for s in prev_list
                         if s["board"] >= 3 and s["code"] not in today_codes)
                prev_w = sum(s["weight"] for s in prev_list)
                w_pr = (sum(s["weight"] for s in prev_list
                            if s["code"] in today_codes) / prev_w
                        if prev_w > 0 else None)
                w_br = sum(s["weight"] for s in prev_list
                           if s["board"] >= 3 and s["code"] not in today_codes)
            else:
                pr = None
                br = 0
                w_pr = None
                w_br = 0.0

            leader = None
            if today:
                leader = max(today, key=lambda s: (s["board"], s["amount"], s["code"]))
            weighted = {
                "member_weight": round(w_member, 6),
                "limit_up_weight": round(w_lu, 6),
                "first_board_weight": round(w_nf, 6),
                "lianban_weight": round(w_lb, 6),
                "board_weight_sum": round(w_board, 6),
                "limit_up_share": (round(w_lu / w_member, 6)
                                   if w_member > 0 else None),
                "promotion_rate": (round(w_pr, 6)
                                   if w_pr is not None else None),
                "break_weight": round(w_br, 6),
                "leader_weight": round(leader["weight"], 6) if leader else 0.0,
            }

            concept_amount = concept_amounts.get((dkey, code))
            all_amount = all_a_amounts.get(dkey)
            amount_ratio = (concept_amount / all_amount
                            if concept_amount and all_amount else None)
            leader_amount_ratio = (leader["amount"] / concept_amount
                                   if leader and concept_amount and concept_amount > 0 else None)
            turnover = concept_turnover.get((dkey, code))

            day_rows.append({
                "trade_date": dkey,
                "entity_type": entity_type,
                "entity_key": code,
                "calc_source": calc_source,
                "entity_name": r["concept_name"] or code,
                "member_count": _i(r["member_count"], 0),
                "limit_up_count": lu,
                "lianban_count": lb,
                "new_first_board": nf,
                "highest_board": hb,
                "promotion_rate": round(pr, 6) if pr is not None else None,
                "break_count": br,
                "touch_fail_count": tf,
                "break_ratio": (round(tf / (lu + tf), 6)
                                if (lu + tf) > 0 else None),
                "amount_ratio": round(amount_ratio, 8) if amount_ratio is not None else None,
                "leader_code": leader["code"] if leader else None,
                "leader_name": leader["name"] if leader else None,
                "leader_board": leader["board"] if leader else None,
                "leader_amount_ratio": (round(leader_amount_ratio, 6)
                                        if leader_amount_ratio is not None else None),
                "leader_changed": None,
                "trend_state": (r.get("trend_state")
                                or _trend_state(r.get("rrg_ratio"), r.get("rrg_momentum"))),
                "trend_score": _f(r.get("trend_score")),
                "strength_pct": _f(r.get("strength_pct")),
                "sentiment_score": None,
                "stage": None,
                "stage_reason": None,
                "stage_days": 0,
                "crowding_pct": None,
                "breadth_up_ratio": None,
                "breadth_ma20_ratio": None,
                "breadth_coverage": None,
                "turnover_pct": round(turnover, 6) if turnover is not None else None,
                "state_score": None,
                "confidence": None,
                "inputs": {"weighted_limit_up": weighted},
                "risk_flags": [],
                "data_quality": {
                    "limit_up_source": calc_source,
                    "has_concept_amount": concept_amount is not None,
                    "has_all_a_amount": all_amount is not None,
                },
                # 内部字段, 不入库
                "_composite_rank": _i(r["composite_rank"], 0),
                "_score": _f(r["score"]),
            })

        # 当日截面百分位 -> 情绪分 + 拥挤度分位
        if day_rows:
            lu_pr = _pct_rank([float(x["limit_up_count"]) for x in day_rows])
            lb_pr = _pct_rank([float(x["lianban_count"]) for x in day_rows])
            hb_pr = _pct_rank([float(x["highest_board"]) for x in day_rows])
            nf_pr = _pct_rank([float(x["new_first_board"]) for x in day_rows])
            pr_pr = _pct_rank([x["promotion_rate"] if x["promotion_rate"] is not None else 0.0
                               for x in day_rows])
            br_pr = _pct_rank([float(x["break_count"]) for x in day_rows])
            am_pr = _pct_rank([x["amount_ratio"] for x in day_rows])
            for i, x in enumerate(day_rows):
                raw = (0.30 * (lu_pr[i] or 0) + 0.20 * (lb_pr[i] or 0)
                       + 0.20 * (hb_pr[i] or 0) + 0.15 * (pr_pr[i] or 0)
                       + 0.10 * (nf_pr[i] or 0) - 0.15 * (br_pr[i] or 0))
                x["sentiment_score"] = round(max(0.0, min(1.0, raw)), 6)
                x["crowding_pct"] = round(am_pr[i], 6) if am_pr[i] is not None else None
        rows.extend(day_rows)

    # M2 生命周期: 趋势 + 热度 + 广度 + 拥挤 + 龙头, 短区间重建沿用上一交易日状态种子
    seed: Dict[str, Dict[str, Any]] = {}
    prev_dates = _get_context_dates(dates[0], 1)
    if prev_dates:
        seed = _load_previous_state(prev_dates[-1], entity_type, calc_source)
    # 广度只需覆盖目标日期及其前 2 个交易日 (供 3 日平滑); 预热日期不重复算广度
    breadth_dates = set(target_dates)
    for d in target_dates:
        if d in dates:
            idx = dates.index(d)
            breadth_dates.update(dates[max(0, idx - 2):idx + 1])
    apply_lifecycle(rows, seed, entity_type, calc_source, sorted(breadth_dates))

    # 清理内部字段后, 只返回目标日期 (预热日期不落库)
    target_set = set(target_dates)
    for x in rows:
        x.pop("_composite_rank", None)
        x.pop("_score", None)
    return [x for x in rows if x["trade_date"] in target_set]


# ============================================================
# 市场情绪 (概览顶部)
# ============================================================

def compute_market_sentiment(trade_date: str) -> Dict[str, Any]:
    """市场级情绪温度计 (复用天梯列头口径)."""
    prev_rows = execute_query(
        """
        SELECT MAX(trade_date) AS d
        FROM dragon_limit_up_daily
        WHERE is_strict_limit_up = TRUE AND trade_date < %s
        """,
        (trade_date,),
    )
    prev_date = str(prev_rows[0]["d"]) if prev_rows and prev_rows[0]["d"] else None

    current = execute_query(
        """
        SELECT stock_code, strict_consecutive_days
        FROM dragon_limit_up_daily
        WHERE is_strict_limit_up = TRUE AND trade_date = %s
        """,
        (trade_date,),
    )
    previous = execute_query(
        """
        SELECT stock_code, strict_consecutive_days
        FROM dragon_limit_up_daily
        WHERE is_strict_limit_up = TRUE AND trade_date = %s
        """,
        (prev_date,),
    ) if prev_date else []

    total = len(current)
    highest = max((_i(r["strict_consecutive_days"], 1) for r in current), default=0)
    lianban = sum(1 for r in current if _i(r["strict_consecutive_days"], 1) >= 2)
    prev_total = len(previous)
    promotion = (lianban / prev_total) if prev_total else None
    today_codes = {str(r["stock_code"]) for r in current}
    breaks = sum(1 for r in previous
                 if _i(r["strict_consecutive_days"], 1) >= 3
                 and str(r["stock_code"]) not in today_codes)

    return {
        "trade_date": trade_date,
        "prev_date": prev_date,
        "total_limit_up": total,
        "highest_board": highest,
        "lianban_count": lianban,
        "prev_limit_up": prev_total,
        "promotion_rate": round(promotion, 4) if promotion is not None else None,
        "break_count": breaks,
    }


__all__ = [
    "get_concept_dates",
    "compute_history",
    "compute_market_sentiment",
    "STAGE_LABELS",
]
