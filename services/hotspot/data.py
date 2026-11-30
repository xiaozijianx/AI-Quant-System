# -*- coding: utf-8 -*-
"""题材识别 Agent 的数据准备 (Step 1).

只做数据库读取和结构整理, 不调用大模型:
    - 当日严格涨停股 (含成交额/换手/量比/概念/申万板块)
    - 近 N 日新闻标题
    - 昨日热点 (判断延续)
    - 近 N 个交易日涨停序列 (判断题材持续性)
"""
from __future__ import annotations

from collections import defaultdict
from datetime import date as _date
from typing import Any, Dict, List

from services.ladder.core import (
    _build_stock,
    _load_loose_concepts,
    _load_stock_extras,
    _load_volume_ratio,
)
from services.rotation.rotation_core import execute_query

from services.hotspot.config import LIMIT_UP_LOOKBACK_DAYS


def _as_date(value: str | _date) -> _date:
    """把 YYYY-MM-DD 字符串或 date 统一转成 date."""
    if isinstance(value, _date):
        return value
    return _date.fromisoformat(str(value))


def load_day_stocks(trade_date: str | _date) -> List[Dict[str, Any]]:
    """当日严格涨停股 (概念来自成分股标签).

    返回字段: code/name/board/change_pct/sector_1/sector_2/concepts/
              amount/turnover_rate/volume_ratio
    """
    d = _as_date(trade_date).isoformat()
    rows = execute_query(
        """
        SELECT trade_date, stock_code, stock_name, change_pct, strict_consecutive_days,
               sector_1, sector_2, concepts
        FROM dragon_limit_up_daily
        WHERE trade_date = %s AND is_strict_limit_up = TRUE
        ORDER BY strict_consecutive_days DESC, stock_code ASC
        """,
        (d,),
    )
    if not rows:
        return []

    loose, _members = _load_loose_concepts([d])
    vol_map = _load_volume_ratio([d])
    extra_map = _load_stock_extras([d])

    stocks = [
        _build_stock(r, list(loose.get(d, {}).get(r["stock_code"], [])), vol_map)
        for r in rows
    ]

    result: List[Dict[str, Any]] = []
    for s in stocks:
        extra = extra_map.get((d, s["code"])) or {}
        s["amount"] = extra.get("amount")
        s["turnover_rate"] = extra.get("turnover_rate")
        s["board"] = int(s.get("board") or 1)
        result.append(s)
    return result


def load_previous_topics(trade_date: str | _date) -> List[Dict[str, Any]]:
    """上一个有热点记录的交易日的主线 (用于判断延续/切换)."""
    d = _as_date(trade_date).isoformat()
    rows = execute_query(
        """
        SELECT trade_date, topic_id, topic_name, narrative, stock_count, max_board
        FROM dragon_daily_hotspot
        WHERE trade_date = (
            SELECT MAX(trade_date) FROM dragon_daily_hotspot WHERE trade_date < %s
        )
        ORDER BY rank ASC
        """,
        (d,),
    )
    return [
        {
            "trade_date": str(r["trade_date"]),
            "topic_id": r["topic_id"],
            "topic_name": r["topic_name"],
            "narrative": r["narrative"] or "",
            "stock_count": int(r["stock_count"] or 0),
            "max_board": int(r["max_board"] or 0),
        }
        for r in rows
    ]


def load_history_context(trade_date: str | _date,
                        days: int = 3,
                        concept: str | None = None) -> List[Dict[str, Any]]:
    """最近 N 个交易日 (不含当日) 的涨停结构、概念和题材主线.

    容缺:
        - 某天没有题材识别结果: topics 为空, 涨停股和概念照常返回;
        - 某天没有涨停数据: stocks 为空, 该天仍保留日期占位。
    concept: 传入概念名时, 额外返回该概念每天对应的涨停股代码 (按需钻取)。
    """
    d = _as_date(trade_date).isoformat()
    date_rows = execute_query(
        """
        SELECT DISTINCT trade_date
        FROM dragon_limit_up_daily
        WHERE trade_date < %s
        ORDER BY trade_date DESC
        LIMIT %s
        """,
        (d, max(1, int(days))),
    )
    dates = sorted(str(r["trade_date"]) for r in date_rows)
    if not dates:
        return []

    rows = execute_query(
        """
        SELECT trade_date, stock_code, stock_name, strict_consecutive_days,
               sector_1, sector_2
        FROM dragon_limit_up_daily
        WHERE is_strict_limit_up = TRUE AND trade_date IN %s
        ORDER BY trade_date ASC, strict_consecutive_days DESC, stock_code ASC
        """,
        (tuple(dates),),
    )
    loose, _members = _load_loose_concepts(dates)

    topic_rows = execute_query(
        """
        SELECT trade_date, topic_name, rank, stock_count, max_board
        FROM dragon_daily_hotspot
        WHERE trade_date IN %s
        ORDER BY trade_date ASC, rank ASC
        """,
        (tuple(dates),),
    )
    rel_rows = execute_query(
        """
        SELECT s.trade_date, s.stock_code, s.sub_direction, s.is_primary,
               h.topic_name
        FROM dragon_daily_hotspot_stock s
        JOIN dragon_daily_hotspot h
          ON h.trade_date = s.trade_date AND h.topic_id = s.topic_id
        WHERE s.trade_date IN %s
        ORDER BY s.trade_date ASC, s.stock_code ASC, h.rank ASC
        """,
        (tuple(dates),),
    )

    topics_by_date: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    for r in topic_rows:
        topics_by_date[str(r["trade_date"])].append({
            "name": r["topic_name"],
            "stock_count": int(r["stock_count"] or 0),
            "max_board": int(r["max_board"] or 0),
        })

    names_by_stock: Dict[tuple, List[str]] = defaultdict(list)
    sub_by_stock: Dict[tuple, str] = {}
    for r in rel_rows:
        key = (str(r["trade_date"]), str(r["stock_code"]))
        names_by_stock[key].append(r["topic_name"])
        if r["is_primary"] and r["sub_direction"]:
            sub_by_stock[key] = str(r["sub_direction"]).strip()

    stocks_by_date: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    concept_members: Dict[tuple, set] = defaultdict(set)
    for r in rows:
        day = str(r["trade_date"])
        code = str(r["stock_code"])
        stocks_by_date[day].append({
            "code": code,
            "name": r["stock_name"],
            "board": int(r["strict_consecutive_days"] or 1),
            "sector_2": r["sector_2"] or "",
            "topics": names_by_stock.get((day, code), []),
            "sub_direction": sub_by_stock.get((day, code), ""),
        })
        for c in (loose.get(day, {}).get(code) or []):
            concept_members[(day, c)].add(code)

    result: List[Dict[str, Any]] = []
    for day in dates:
        # 概念只给"当天有几只涨停股带这个标签": 题材至少 2 只股票才成立,
        # 单只独有标签不足以成题材。需要具体股票时用 concept 参数钻取。
        # 概念名保持原样, 不做任何改名或合并。
        concepts = {
            c: len(codes)
            for (day_, c), codes in sorted(concept_members.items())
            if day_ == day and len(codes) >= 2
        }
        item: Dict[str, Any] = {
            "date": day,
            "has_topic": bool(topics_by_date.get(day)),
            "topics": topics_by_date.get(day, []),
            "concept_min_stocks": 2,
            "concepts": concepts,
            "stocks": stocks_by_date.get(day, []),
        }
        if concept:
            item["concept_members"] = sorted(concept_members.get((day, concept), set()))
        result.append(item)
    return result


def load_recent_limit_up(trade_date: str | _date,
                        lookback_days: int = LIMIT_UP_LOOKBACK_DAYS) -> Dict[str, List[str]]:
    """近 N 个交易日每只股票的严格涨停日期 (含当日)."""
    d = _as_date(trade_date)
    date_rows = execute_query(
        """
        SELECT DISTINCT trade_date
        FROM dragon_limit_up_daily
        WHERE trade_date <= %s
        ORDER BY trade_date DESC
        LIMIT %s
        """,
        (d.isoformat(), lookback_days),
    )
    dates = [str(r["trade_date"]) for r in date_rows]
    if not dates:
        return {}

    rows = execute_query(
        """
        SELECT stock_code, trade_date
        FROM dragon_limit_up_daily
        WHERE is_strict_limit_up = TRUE AND trade_date IN %s
        ORDER BY stock_code ASC, trade_date ASC
        """,
        (tuple(dates),),
    )
    out: Dict[str, List[str]] = {}
    for r in rows:
        out.setdefault(str(r["stock_code"]), []).append(str(r["trade_date"]))
    return out


def recent_trade_dates(days: int = 1) -> List[str]:
    """dragon_limit_up_daily 最近 N 个交易日 (升序)."""
    rows = execute_query(
        """
        SELECT DISTINCT trade_date
        FROM dragon_limit_up_daily
        ORDER BY trade_date DESC
        LIMIT %s
        """,
        (max(1, days),),
    )
    return sorted(str(r["trade_date"]) for r in rows)
