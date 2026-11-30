# -*- coding: utf-8 -*-
"""题材识别结果校验与排名 (纯函数, 供 Agent 提交脚本和 API 复用).

固定部分:
    - 热点数量 3~8
    - 每个热点至少 2 只当日涨停股
    - 一只股票当日可归多个热点, 但主归属唯一
    - 覆盖率 = 已归类股票 / 当日涨停总数
    - 排名按板数加权
"""
from __future__ import annotations

from collections import Counter
from typing import Any, Dict, List, Tuple

from services.hotspot.config import (
    MAX_TOPICS,
    MIN_COVERAGE,
    MIN_TOPIC_STOCKS,
    MIN_TOPICS,
    UNCLASSIFIED,
)
from services.ladder.core import _board_weight


def validate_payload(payload: Dict[str, Any],
                     stocks: List[Dict[str, Any]],
                     trade_date: str | None = None) -> List[str]:
    """校验 Agent 提交的 topics/assignments, 返回错误列表 (空表示通过).

    trade_date 传入时额外校验证据日期: 回填历史日期时不允许引用交易日之后的新闻。
    """
    errors: List[str] = []
    stock_codes = {s["code"] for s in stocks}
    topics = payload.get("topics") or []
    assignments = payload.get("assignments") or []

    raw_topics = [
        t for t in topics
        if str(t.get("name") or "").strip() not in ("", UNCLASSIFIED)
    ]
    if len(raw_topics) < MIN_TOPICS:
        errors.append(f"热点数量 {len(raw_topics)} 少于 {MIN_TOPICS} 个")

    present_names = {str(t.get("name") or "").strip() for t in raw_topics}
    for t in raw_topics:
        name = str(t.get("name") or "").strip()
        codes = [c for c in (t.get("stock_codes") or []) if c in stock_codes]
        if len(codes) < MIN_TOPIC_STOCKS:
            errors.append(
                f"热点「{name}」只有 {len(codes)} 只当日涨停股, 至少 {MIN_TOPIC_STOCKS} 只"
            )
        bad = [c for c in (t.get("stock_codes") or []) if c not in stock_codes]
        if bad:
            errors.append(f"热点「{name}」包含非当日涨停股: {', '.join(bad[:5])}")
        # 证据日期护栏: 回填历史日期时, 交易日之后的新闻不能作为依据
        if trade_date:
            for ev in (t.get("evidence") or []):
                if not isinstance(ev, dict):
                    continue
                dc = str(ev.get("date_cn") or "").strip()
                if dc and dc > trade_date:
                    errors.append(
                        f"热点「{name}」的证据日期 {dc} 晚于交易日 {trade_date}, 不能用未来新闻"
                    )

    seen_codes: set[str] = set()
    seen_pairs: set[tuple[str, str]] = set()
    primary_count: Dict[str, int] = {}
    for a in assignments:
        code = str(a.get("stock_code") or "").strip()
        if code not in stock_codes:
            errors.append(f"归类包含非当日涨停股: {code}")
            continue
        topic = str(a.get("topic") or "").strip()
        if topic not in present_names and topic != UNCLASSIFIED:
            errors.append(f"股票 {code} 归到了不存在的热点「{topic}」")
        pair = (code, topic)
        if pair in seen_pairs:
            errors.append(f"股票 {code} 重复归入「{topic}」")
        seen_pairs.add(pair)
        seen_codes.add(code)
        if a.get("is_primary"):
            primary_count[code] = primary_count.get(code, 0) + 1

    missing = stock_codes - seen_codes
    if missing:
        errors.append(f"有 {len(missing)} 只涨停股未归类: {', '.join(sorted(missing)[:10])}")
    for code, n in primary_count.items():
        if n > 1:
            errors.append(f"股票 {code} 标了 {n} 个主归属, 主归属只能有一个")

    coverage = len(stock_codes & seen_codes) / len(stock_codes) if stock_codes else 0.0
    if coverage < MIN_COVERAGE:
        errors.append(f"覆盖率 {coverage:.1%} 低于门槛 {MIN_COVERAGE:.0%}")
    return errors


def normalize_topics(raw_topics: List[Dict[str, Any]],
                     stocks: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """清洗候选热点: 股票必须来自当日涨停名单, 不足最少只数的剔除, 名称去重."""
    valid_codes = {s["code"] for s in stocks}
    out: List[Dict[str, Any]] = []
    seen_names: set[str] = set()
    for t in raw_topics:
        name = str(t.get("name") or "").strip()
        if not name or name == UNCLASSIFIED or name in seen_names:
            continue
        codes = [c for c in (t.get("stock_codes") or []) if c in valid_codes]
        codes = list(dict.fromkeys(codes))
        if len(codes) < MIN_TOPIC_STOCKS:
            continue
        seen_names.add(name)
        subs = [str(x).strip() for x in (t.get("sub_directions") or []) if str(x).strip()]
        out.append({
            "name": name,
            "parent": str(t.get("parent") or "").strip(),
            "narrative": str(t.get("narrative") or "").strip(),
            "sub_directions": subs,
            "stock_codes": codes,
            "confidence": float(t.get("confidence") or 0),
            "evidence": t.get("evidence") or [],
        })
    return out[:MAX_TOPICS]


def assign_stocks(raw_assignments: List[Dict[str, Any]],
                  stocks: List[Dict[str, Any]],
                  topics: List[Dict[str, Any]]) -> Tuple[List[Dict[str, Any]], float]:
    """清洗归类结果并计算覆盖率.

    一只股票可归多个题材 (同一题材只保留一条), 主归属唯一:
    显式标了 is_primary 就用标的; 没标或标了多个, 取置信度最高的一条。
    """
    stock_by_code = {s["code"]: s for s in stocks}
    topic_names = {t["name"] for t in topics}
    by_code: Dict[str, List[Dict[str, Any]]] = {}

    for a in raw_assignments:
        code = str(a.get("stock_code") or "").strip()
        if code not in stock_by_code:
            continue
        topic = str(a.get("topic") or "").strip()
        if topic not in topic_names:
            topic = UNCLASSIFIED
        bucket = by_code.setdefault(code, [])
        if any(r["topic"] == topic for r in bucket):
            continue
        bucket.append({
            "stock_code": code,
            "stock_name": stock_by_code[code]["name"],
            "topic": topic,
            "sub_direction": str(a.get("sub_direction") or "").strip(),
            "reason": str(a.get("reason") or "").strip(),
            "confidence": float(a.get("confidence") or 0),
            "board": stock_by_code[code]["board"],
            "is_primary": bool(a.get("is_primary")),
        })

    for s in stocks:
        if s["code"] in by_code:
            continue
        by_code[s["code"]] = [{
            "stock_code": s["code"],
            "stock_name": s["name"],
            "topic": UNCLASSIFIED,
            "sub_direction": "",
            "reason": "模型未覆盖, 自动归入未归类",
            "confidence": 0.0,
            "board": s["board"],
            "is_primary": True,
        }]

    # 主归属归一
    for items in by_code.values():
        marked = [r for r in items if r["is_primary"]]
        if len(marked) == 1:
            continue
        for r in items:
            r["is_primary"] = False
        max(items, key=lambda r: (r["confidence"], r["board"]))["is_primary"] = True

    flat = [r for items in by_code.values() for r in items]
    coverage = len(by_code) / len(stocks) if stocks else 0.0
    return flat, coverage


def build_topic_rows(topics: List[Dict[str, Any]],
                     assignments: List[Dict[str, Any]],
                     trade_date: str) -> List[Dict[str, Any]]:
    """按归类结果计算热点成分股、板数加权、状态, 并排名.

    多归属下同一只股可出现在多个题材里; 题材不足 2 只时:
      - 该股还有别的有效题材 -> 丢弃这条关系
      - 没有别的有效题材 -> 降级为「未归类」
    """
    valid_names = {t["name"] for t in topics}
    topic_counts = Counter(
        a["topic"] for a in assignments if a["topic"] in valid_names
    )
    dropped = {n for n in valid_names if topic_counts.get(n, 0) < MIN_TOPIC_STOCKS}

    by_code: Dict[str, List[Dict[str, Any]]] = {}
    for a in assignments:
        by_code.setdefault(a["stock_code"], []).append(a)

    kept: List[Dict[str, Any]] = []
    for items in by_code.values():
        real = [r for r in items
                if r["topic"] in valid_names and r["topic"] not in dropped]
        if real:
            kept.extend(real)
            continue
        pick = next((r for r in items if r.get("is_primary")), items[0])
        pick = dict(pick)
        pick["topic"] = UNCLASSIFIED
        pick["is_primary"] = True
        kept.append(pick)

    # 丢弃关系后可能把主归属丢掉了, 重新归一
    regroup: Dict[str, List[Dict[str, Any]]] = {}
    for r in kept:
        regroup.setdefault(r["stock_code"], []).append(r)
    for items in regroup.values():
        if sum(1 for r in items if r.get("is_primary")) == 1:
            continue
        for r in items:
            r["is_primary"] = False
        max(items, key=lambda r: (r["confidence"], r["board"]))["is_primary"] = True

    by_topic: Dict[str, List[Dict[str, Any]]] = {}
    for a in kept:
        by_topic.setdefault(a["topic"], []).append(a)

    rows: List[Dict[str, Any]] = []
    for t in topics:
        members = by_topic.get(t["name"], [])
        if len(members) < MIN_TOPIC_STOCKS:
            continue
        score = sum(_board_weight(int(a["board"])) for a in members)
        evidence = t.get("evidence") or []
        confidence = float(t.get("confidence") or 0)
        if not evidence:
            confidence = min(confidence, 0.5)
        rows.append({
            "topic_name": t["name"],
            "parent_theme": t.get("parent") or "",
            "narrative": t.get("narrative") or "",
            "evidence": evidence,
            "confidence": round(confidence, 2),
            "status": "draft",
            "stock_count": len(members),
            "max_board": max(int(a["board"]) for a in members),
            "weighted_score": score,
            "stock_codes": [a["stock_code"] for a in members],
        })

    rest = by_topic.get(UNCLASSIFIED, [])
    if rest:
        rows.append({
            "topic_name": UNCLASSIFIED,
            "parent_theme": "",
            "narrative": "未匹配到主线",
            "evidence": [],
            "confidence": 0.0,
            "status": "draft",
            "stock_count": len(rest),
            "max_board": max(int(a["board"]) for a in rest),
            "weighted_score": sum(_board_weight(int(a["board"])) for a in rest),
            "stock_codes": [a["stock_code"] for a in rest],
        })

    rows.sort(key=lambda r: (
        r["topic_name"] == UNCLASSIFIED,
        -r["weighted_score"],
        -r["max_board"],
        -r["stock_count"],
        r["topic_name"],
    ))
    for idx, r in enumerate(rows, 1):
        r["rank"] = idx
        r["topic_id"] = f"{trade_date.replace('-', '')}-{idx:02d}"
    return rows
