# -*- coding: utf-8 -*-
"""M4 别名/概念簇候选审计: 只读, 不建表、不改排序.

对精选概念计算四类近重复证据:
- 名称包含关系;
- 成员集合的 Jaccard 与重叠系数;
- 涨停股共现(60 日);
- 概念指数收益相关(60/120 日)。
输出候选对与连通簇, 供人工确认真别名与子题材。
"""
from __future__ import annotations

import time
from collections import defaultdict
from typing import Any, Dict, List, Optional, Tuple

import numpy as np
import pandas as pd

from services.rotation.rotation_core import execute_query
from services.rotation.table_router import rotation_table
from .member_quality import M3_VERSION

JACCARD_STRONG = 0.50       # 强候选: 成员高度重叠
OVERLAP_STRONG = 0.70       # 强候选: 重叠系数
NAME_PARENT_JACCARD = 0.30  # 名称包含但成员重叠低, 更像父子题材
LU_DAYS = 60                # 涨停共现窗口
CORR_WINDOWS = (60, 120)    # 概念指数收益相关窗口
TOP_N = 60                  # 返回候选对数量


def _r(v: Any, digits: int = 4) -> Optional[float]:
    if v is None:
        return None
    try:
        x = float(v)
    except Exception:
        return None
    if pd.isna(x) or x in (float("inf"), float("-inf")):
        return None
    return round(x, digits)


def _load_concepts() -> pd.DataFrame:
    rows = execute_query(
        """
        SELECT concept_code, concept_name, is_curated, is_active
        FROM concept_meta
        WHERE is_curated = TRUE AND is_active = TRUE
        ORDER BY concept_code
        """
    )
    df = pd.DataFrame.from_records(rows)
    if df.empty:
        return df
    df["concept_code"] = df["concept_code"].astype(str)
    df["concept_name"] = df["concept_name"].astype(str)
    return df


def _load_members(latest_date: str) -> Dict[str, set]:
    rows = execute_query(
        """
        SELECT concept_code, stock_code FROM concept_stock_tag
        WHERE trade_date = %s
        """,
        (latest_date,),
    )
    out: Dict[str, set] = {}
    for r in rows:
        out.setdefault(str(r["concept_code"]), set()).add(str(r["stock_code"]))
    return out


def _load_limit_up(start: str, end: str) -> Dict[str, set]:
    rows = execute_query(
        """
        SELECT trade_date, stock_code FROM dragon_limit_up_daily
        WHERE trade_date >= %s AND trade_date <= %s
          AND is_strict_limit_up = TRUE
        """,
        (start, end),
    )
    out: Dict[str, set] = {}
    for r in rows:
        out.setdefault(str(r["trade_date"])[:10], set()).add(str(r["stock_code"]))
    return out


def _load_index(end: str, days: int = 140) -> pd.DataFrame:
    rows = execute_query(
        """
        SELECT trade_date, concept_code, close_idx FROM concept_daily_full
        WHERE trade_date >= %s AND trade_date <= %s
        """,
        (str(pd.Timestamp(end) - pd.Timedelta(days=days))[:10], end),
    )
    df = pd.DataFrame.from_records(rows)
    if df.empty:
        return df
    df["trade_date"] = df["trade_date"].astype(str).str[:10]
    df["concept_code"] = df["concept_code"].astype(str)
    df["close_idx"] = pd.to_numeric(df["close_idx"], errors="coerce")
    close = df.pivot(index="trade_date", columns="concept_code", values="close_idx").sort_index()
    return close.pct_change()


def _member_pairs(members: Dict[str, set]) -> Tuple[Dict[tuple, int], Dict[str, int]]:
    """用倒排索引统计概念对的成员交集数."""
    inv: Dict[str, List[str]] = defaultdict(list)
    for c, stocks in members.items():
        for s in stocks:
            inv[s].append(c)
    inter: Dict[tuple, int] = defaultdict(int)
    for cs in inv.values():
        cs = sorted(cs)
        for i in range(len(cs)):
            for j in range(i + 1, len(cs)):
                inter[(cs[i], cs[j])] += 1
    sizes = {c: len(s) for c, s in members.items()}
    return inter, sizes


def _limitup_cooccur(limit_up: Dict[str, set], members: Dict[str, set]) -> Dict[tuple, int]:
    """统计两个概念在同一天各自至少有 2 只成员涨停的次数."""
    inv: Dict[str, List[str]] = defaultdict(list)
    for c, stocks in members.items():
        for s in stocks:
            inv[s].append(c)
    co: Dict[tuple, int] = defaultdict(int)
    for stocks in limit_up.values():
        counts: Dict[str, int] = defaultdict(int)
        for s in stocks:
            for c in inv.get(s, []):
                counts[c] += 1
        cs = sorted(c for c, n in counts.items() if n >= 2)
        for i in range(len(cs)):
            for j in range(i + 1, len(cs)):
                co[(cs[i], cs[j])] += 1
    return co


def _corr_map(ret: pd.DataFrame, window: int) -> Dict[tuple, float]:
    if ret.empty:
        return {}
    sub = ret.tail(window)
    corr = sub.corr(min_periods=max(20, window // 3))
    out: Dict[tuple, float] = {}
    for a in corr.index:
        for b in corr.columns:
            if a < b:
                out[(a, b)] = float(corr.loc[a, b])
    return out


def _concept_core(name: str) -> str:
    """去掉通用后缀, 得到概念名核心词."""
    for suffix in ("概念", "板块", "指数", "行业"):
        if name.endswith(suffix) and len(name) > len(suffix):
            return name[:-len(suffix)]
    return name


def _share_substr(a: str, b: str, n: int = 2) -> bool:
    """核心词是否共享至少 n 个连续字符."""
    if len(a) < n or len(b) < n:
        return False
    return any(a[i:i + n] in b for i in range(len(a) - n + 1))


def _name_relation(a: str, b: str) -> Tuple[bool, bool]:
    """返回 (是否包含, 谁包含谁)."""
    if a in b or b in a:
        return True, len(a) <= len(b)
    return False, False


def _find_groups(pairs: List[Dict[str, Any]], concepts: Dict[str, str],
                 sizes: Dict[str, int]) -> List[Dict[str, Any]]:
    """按 alias/family 规则生成展示组: 星型成组, 不做链式传递."""
    edges = [p for p in pairs if p["layer"] in ("alias", "family")]
    edges.sort(key=lambda x: (0 if x["layer"] == "alias" else 1, -x["score"]))
    assigned: set = set()
    groups: List[Dict[str, Any]] = []
    for e in edges:
        a, b = e["concept_a"], e["concept_b"]
        if a in assigned or b in assigned:
            continue
        # 组头取成员数多的一方, 并列取名称短的一方
        center, _ = ((a, b)
                     if (sizes.get(a, 0), -len(concepts[a])) >=
                     (sizes.get(b, 0), -len(concepts[b]))
                     else (b, a))
        group = {center}
        for q in edges:
            if q["concept_a"] == center and q["concept_b"] not in assigned:
                group.add(q["concept_b"])
            elif q["concept_b"] == center and q["concept_a"] not in assigned:
                group.add(q["concept_a"])
        group -= assigned
        if len(group) < 2:
            continue
        inner = [p for p in edges
                 if p["concept_a"] in group and p["concept_b"] in group]
        layer = "alias" if any(p["layer"] == "alias" for p in inner) else "family"
        corr_vals = [p["corr60"] for p in inner if p["corr60"] is not None]
        groups.append({
            "layer": layer,
            "size": len(group),
            "head": {"code": center, "name": concepts[center],
                     "members": sizes.get(center, 0)},
            "concepts": [
                {"code": c, "name": concepts[c], "members": sizes.get(c, 0)}
                for c in sorted(group, key=lambda x: -sizes.get(x, 0))
            ],
            "evidence": {
                "min_jaccard": min(p["jaccard"] for p in inner),
                "max_overlap": max(p["overlap"] for p in inner),
                "min_corr60": min(corr_vals) if corr_vals else None,
                "max_cooccur_days": max(p["limitup_cooccur_days"] for p in inner),
            },
        })
        assigned |= group
    return sorted(groups, key=lambda x: (-x["size"], -x["evidence"]["min_jaccard"]))


def build_topn_overlap_audit(end: Optional[str] = None, top_n: int = 20,
                             include_candidates: bool = False) -> Dict[str, Any]:
    """TopN 重复占位与覆盖率审计: 原始 Top20 vs 归组后 Top20 组.

    归组后每组只占一个名额, 组内概念成员并集用于覆盖率计算。
    include_candidates=True 时把候选对也并入正式组, 用于对比。
    """
    audit = build_alias_audit(end)
    if not audit.get("ok"):
        return audit
    mapping: Dict[str, str] = {}
    sizes: Dict[str, int] = {}
    for g in audit["groups"]:
        for c in g["concepts"]:
            mapping[c["code"]] = g["head"]["code"]
            sizes[c["code"]] = c["members"]
    if include_candidates:
        for p in audit["candidates"]:
            a, b = p["concept_a"], p["concept_b"]
            ga, gb = mapping.get(a, a), mapping.get(b, b)
            if ga == gb:
                continue
            sa = sizes.get(a, p["members_a"])
            sb = sizes.get(b, p["members_b"])
            head, other = (ga, gb) if sa >= sb else (gb, ga)
            mapping[a] = head
            mapping[b] = head
            for c, g in list(mapping.items()):
                if g == other:
                    mapping[c] = head

    dates_rows = execute_query(
        """
        SELECT DISTINCT trade_date FROM concept_member_quality
        WHERE version = %s ORDER BY trade_date
        """,
        (M3_VERSION,),
    )
    dates = [str(r["trade_date"])[:10] for r in dates_rows]

    pool_rows = execute_query(
        f"""
        SELECT trade_date, concept_code, member_count, unified_rank
        FROM {rotation_table()}
        WHERE trade_date::text = ANY(%s)
        """,
        (dates,),
    )
    pool: Dict[str, List[tuple]] = {}
    for r in pool_rows:
        d = str(r["trade_date"])[:10]
        mc = int(r["member_count"]) if r["member_count"] is not None else 0
        if mc < 20:
            continue
        rank = float(r["unified_rank"]) if r["unified_rank"] is not None else 1e9
        pool.setdefault(d, []).append((rank, str(r["concept_code"])))

    tag_rows = execute_query(
        """
        SELECT trade_date, concept_code, stock_code FROM concept_stock_tag
        WHERE trade_date::text = ANY(%s)
        """,
        (dates,),
    )
    tags: Dict[str, Dict[str, set]] = {}
    for r in tag_rows:
        d = str(r["trade_date"])[:10]
        tags.setdefault(d, {}).setdefault(str(r["concept_code"]), set()).add(
            str(r["stock_code"]))

    lu_rows = execute_query(
        """
        SELECT trade_date, stock_code FROM dragon_limit_up_daily
        WHERE trade_date::text = ANY(%s) AND is_strict_limit_up = TRUE
        """,
        (dates,),
    )
    lu: Dict[str, set] = {}
    for r in lu_rows:
        lu.setdefault(str(r["trade_date"])[:10], set()).add(str(r["stock_code"]))

    by_date = []
    for d in dates:
        ranked = [c for _, c in sorted(pool.get(d, []))]
        if not ranked:
            continue
        day_tags = tags.get(d, {})
        day_lu = lu.get(d, set())
        if not day_lu:
            continue
        raw_top = ranked[:top_n]
        raw_members = set()
        for c in raw_top:
            raw_members |= day_tags.get(c, set())
        raw_cov = len(raw_members & day_lu) / len(day_lu)

        selected: Dict[str, set] = {}
        for c in ranked:
            g = mapping.get(c, c)
            if g not in selected:
                if len(selected) >= top_n:
                    break
                selected[g] = set()
            selected[g].add(c)
        group_members = set()
        for cs in selected.values():
            for c in cs:
                group_members |= day_tags.get(c, set())
        group_cov = len(group_members & day_lu) / len(day_lu)

        raw_groups: Dict[str, List[str]] = {}
        for c in raw_top:
            raw_groups.setdefault(mapping.get(c, c), []).append(c)
        dup_pairs = sum(len(v) - 1 for v in raw_groups.values() if len(v) > 1)

        by_date.append({
            "trade_date": d,
            "limit_up_total": len(day_lu),
            "raw_coverage": _r(raw_cov, 3),
            "group_coverage": _r(group_cov, 3),
            "coverage_delta": _r(group_cov - raw_cov, 3),
            "raw_top_concepts": len(raw_top),
            "raw_groups": len(raw_groups),
            "dup_pairs": dup_pairs,
            "grouped_groups": len(selected),
            "grouped_concepts": sum(len(v) for v in selected.values()),
        })

    if not by_date:
        return {"ok": False, "message": "无可用日期"}
    return {
        "ok": True,
        "end": end,
        "top_n": top_n,
        "groups": len(audit["groups"]),
        "summary": {
            "days": len(by_date),
            "raw_coverage_mean": _r(np.mean([x["raw_coverage"] for x in by_date]), 3),
            "group_coverage_mean": _r(np.mean([x["group_coverage"] for x in by_date]), 3),
            "coverage_delta_mean": _r(np.mean([x["coverage_delta"] for x in by_date]), 3),
            "dup_pairs_mean": _r(np.mean([x["dup_pairs"] for x in by_date]), 2),
            "dup_pairs_total": int(sum(x["dup_pairs"] for x in by_date)),
            "grouped_groups_mean": _r(np.mean([x["grouped_groups"] for x in by_date]), 2),
            "grouped_concepts_mean": _r(np.mean([x["grouped_concepts"] for x in by_date]), 2),
        },
        "by_date": by_date,
        "notes": [
            "原始 Top20 按 unified_rank 取前 20; 归组后每组只占一个名额, 组内概念可超过 20 个。",
            "覆盖率 = TopN 概念成员并集覆盖全市场涨停股的比例。",
            "dup_pairs 是原始 Top20 中同组概念占用的额外名额数。",
        ],
    }


def build_alias_audit(end: Optional[str] = None) -> Dict[str, Any]:
    t0 = time.time()
    if end is None:
        rows = execute_query("SELECT MAX(trade_date) AS d FROM concept_stock_tag")
        end = str(rows[0]["d"])[:10] if rows and rows[0]["d"] else None
    if end is None:
        return {"ok": False, "message": "成员快照为空"}

    concepts = _load_concepts()
    if concepts.empty:
        return {"ok": False, "message": "精选概念为空"}
    names = dict(zip(concepts["concept_code"], concepts["concept_name"]))
    members = _load_members(end)
    members = {c: members.get(c, set()) for c in names}

    lu = _load_limit_up(str(pd.Timestamp(end) - pd.Timedelta(days=LU_DAYS + 10))[:10], end)
    ret = _load_index(end)
    corr60 = _corr_map(ret, CORR_WINDOWS[0])
    corr120 = _corr_map(ret, CORR_WINDOWS[1])

    inter, sizes = _member_pairs(members)
    co = _limitup_cooccur(lu, members)

    pairs: List[Dict[str, Any]] = []
    for (a, b), n_inter in inter.items():
        sa, sb = sizes.get(a, 0), sizes.get(b, 0)
        union = sa + sb - n_inter
        jac = n_inter / union if union > 0 else 0.0
        overlap = n_inter / min(sa, sb) if min(sa, sb) > 0 else 0.0
        name_has, a_shorter = _name_relation(names[a], names[b])
        c60 = corr60.get((a, b))
        c120 = corr120.get((a, b))
        co_n = co.get((a, b), 0)
        # 综合分仅用于排序: 成员重叠为主, 名称和收益相关为辅
        score = 0.55 * jac + 0.25 * overlap + 0.10 * (1.0 if name_has else 0.0) \
            + 0.05 * (c60 if c60 is not None else 0.0) \
            + 0.05 * min(co_n / 10.0, 1.0)
        # 三层规则: 真别名 / 父子近邻 / 高重合候选
        core_a, core_b = _concept_core(names[a]), _concept_core(names[b])
        same_core = core_a == core_b
        contain = core_a in core_b or core_b in core_a
        # 共享连续两字(如"华为""电池""安全"), 不是任意两字
        share2 = _share_substr(core_a, core_b, 2)
        layer = "weak"
        if sa >= 10 and sb >= 10 and c60 is not None and c60 >= 0.85:
            # 名称无关但成员几乎同一批、走势几乎一致, 也算真别名
            if (same_core or contain) and jac >= 0.50 and c60 >= 0.90:
                layer = "alias"
            elif jac >= 0.60 and overlap >= 0.80 and c60 >= 0.99:
                layer = "alias"
            elif (contain or share2) and jac >= 0.30 and overlap >= 0.60 \
                    and c60 >= 0.90 and co_n >= 3:
                layer = "family"
            elif jac >= 0.35 and overlap >= 0.70 and c60 >= 0.95 and co_n >= 3:
                layer = "candidate"
        relation = layer
        pairs.append({
            "concept_a": a,
            "concept_b": b,
            "name_a": names[a],
            "name_b": names[b],
            "members_a": sa,
            "members_b": sb,
            "intersection": int(n_inter),
            "jaccard": _r(jac, 3),
            "overlap": _r(overlap, 3),
            "name_contains": name_has,
            "a_shorter_name": a_shorter,
            "limitup_cooccur_days": int(co_n),
            "corr60": _r(c60, 3),
            "corr120": _r(c120, 3),
            "score": _r(score, 3),
            "layer": layer,
            "relation": relation,
        })

    pairs.sort(key=lambda x: -x["score"])
    groups = _find_groups(pairs, names, sizes)
    candidates = [p for p in pairs if p["layer"] == "candidate"]
    alias_pairs = [p for p in pairs if p["layer"] == "alias"]
    family_pairs = [p for p in pairs if p["layer"] == "family"]

    return {
        "ok": True,
        "end": end,
        "concepts": len(names),
        "pairs_total": len(pairs),
        "alias_pairs": len(alias_pairs),
        "family_pairs": len(family_pairs),
        "candidate_pairs": len(candidates),
        "groups": groups[:40],
        "group_summary": {
            "groups": len(groups),
            "concepts_in_groups": sum(g["size"] for g in groups),
            "largest_group": groups[0]["size"] if groups else 0,
            "alias_groups": sum(1 for g in groups if g["layer"] == "alias"),
            "family_groups": sum(1 for g in groups if g["layer"] == "family"),
        },
        "candidates": candidates[:30],
        "top_pairs": pairs[:TOP_N],
        "elapsed_sec": round(time.time() - t0, 1),
        "notes": [
            "只读审计, 不建映射表、不改排序。",
            "alias 为真别名; family 为父子/近邻; candidate 为仅成员高重合、需要人工确认的候选。",
            "组头取成员数最多的概念; 组内概念只在展示层归组, 不合并原始表。",
        ],
    }
