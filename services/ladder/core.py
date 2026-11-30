# -*- coding: utf-8 -*-
"""板块 / 概念 涨停天梯 (超短线情绪周期线, 阶梯为主轴).

设计要点 (与"板块轮动 / 概念轮动"的区别):
    轮动看的是板块指数的动量与拐点; 天梯只看涨停结构本身, 主结构就是"连板阶梯":
        一天一列 -> 列内按 板数 从高到低 (6板/5板/.../1板) -> 每层横排该层全部涨停股。
    板块 / 概念 不再作为分组维度, 而是每只股票的属性标签 (前端用色标 + 点击筛选)。

概念口径 (concept_source):
    loose  -- 宽松: 直接用 concept_stock_tag 原始成分股标签 (有点关系就算), 情绪优先
    strict -- 严格: 沿用 dragon_limit_up_daily.concepts (上游 CASE-A4 按 total_score>=0.40 筛过)

情绪刻度 (列头, 用于判断分歧 / 分歧转一致):
    total_limit_up  当日涨停家数
    highest_board   当日最高板
    lianban_count   当日连板(>=2板)家数
    promotion_rate  晋级率 = 连板家数 / 昨日涨停家数 (昨日涨停股今日继续涨停的比例)
    break_count     断板数 = 昨日 >=3 板但今日不再涨停的家数 (退潮信号)

数据源: dragon_limit_up_daily (CASE-A5), concept_stock_tag / concept_meta (CASE-A4)。
"""
from __future__ import annotations

from collections import defaultdict
from datetime import date as _date
from datetime import timedelta
from typing import Any, Dict, List, Optional, Set, Tuple

from services.dragon_review.query import _split_concepts, _to_float
from services.rotation.rotation_core import execute_query
from services.rotation.table_router import rotation_table

DEFAULT_DAYS = 5
MAX_DAYS = 20
# 量比: 当日成交量 / 之前 N 个交易日平均成交量
VOLUME_RATIO_WINDOW = 5
VOLUME_LOOKBACK_DAYS = 25
# 断板行只展示"昨日 >= N 板"的断板股 (低板断板没有情绪含义)
BREAK_MIN_PREV_BOARD = 3
# 板块/概念 近期走势默认回溯天数
DEFAULT_HISTORY_DAYS = 40
MAX_HISTORY_DAYS = 250
# 天梯固定 6 行: level 6..1 从高到低; level=6 表示"6板及以上"(封顶)
CAP_BOARD = 6
# 概念合格门槛之一: 该概念成分股数(快照内全部成员) >= N
MIN_CONCEPT_MEMBER = 5
# 概念合格门槛之二: 该概念当日涨停家数 >= N
MIN_CONCEPT_LIMIT_UP = 2

# 归属维度: concept(只用概念) / sector(只用申万二级板块) / topic(只用题材识别结果)
# 三者互斥, 切换即整套分类口径替换, 不同时叠加。
MODES = ("concept", "sector", "topic")
# 排序口径: limit_up(当日涨停家数) / score(轮动强度得分) / composite(轮动综合得分)
SORT_MODES = ("limit_up", "score", "composite")
# 多归属 top-K: 一只股票最多进入它最强的 K 个概念分区(按当前排序口径取前 K);
# K=1 等价于原来的"单归属"。默认 2, 可选 1~3。
DEFAULT_MULTI_K = 2
MAX_MULTI_K = 3
# 概念页里"一个合格概念都没有"的股票归入此分区
NO_CONCEPT_LABEL = "无概念"
# 板块页里 sector_2 为空的股票归入此分区
NO_SECTOR_LABEL = "未分类"
# 父级聚合视图(按概念/按板块): 一个父级块内股票数 >= N 才独立成块,
# 不足的并入"其他"块, 避免长尾独苗概念把页面撑得过长。
DEFAULT_GROUP_MIN_SIZE = 2
MAX_GROUP_MIN_SIZE = 3
OTHER_CONCEPT_LABEL = "其他概念"
OTHER_SECTOR_LABEL = "其他板块"
# 题材页: 没有题材归属的股票 / 题材成分不足并入的块
NO_TOPIC_LABEL = "无题材"
OTHER_TOPIC_LABEL = "其他题材"
# 题材页子题材: 归并后不足 N 只的并入"其他子题材" (避免索引条全是单只股票的小条目)
SUB_MIN_SIZE = 2
SUB_OTHER_LABEL = "其他子题材"
# limit_up 排序口径: 单股板数价值 = round(board^1.4)。
# 1板=1, 2板=3, 3板=5, 4板=7, 5板=10, 6板=12, 7板=15, 8板=18。
# 介于线性(1/2/3/4/5)和平方之间: 2板强于两个1板, 5板封在10分, 不会像三角数/平方那样夸张。
BOARD_WEIGHT_EXPONENT = 1.4
# 概念簇: L0 只合并"同义概念"(名称有包含关系 + 当日涨停股高度共现), 不做语义聚类。
# 例: 机器人概念 / 人形机器人 -> 一个块; 但"新能源汽车"不会被并进来。
# 细分题材(减速器/灵巧手)与概念库外的题材(华字辈)留给 L1 别名表 / L2 大模型。
CONCEPT_CLUSTER_MIN_SIZE = 3
CONCEPT_CLUSTER_MIN_INTERSECT = 3
CONCEPT_CLUSTER_JACCARD = 0.5
CONCEPT_CLUSTER_OVERLAP = 0.7


# ============================================================
# 交易日 / 原始数据
# ============================================================

def get_available_dates(days: int = 60) -> List[str]:
    """dragon_limit_up_daily 中已有的最近 N 个交易日 (升序)."""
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


def _pick_dates(days: int, end_date: Optional[str]) -> List[str]:
    """挑出要展示的交易日 (升序, 最多 MAX_DAYS 天)."""
    days = max(1, min(int(days or DEFAULT_DAYS), MAX_DAYS))
    pool = get_available_dates(days=days + 40)
    if not pool:
        return []
    if end_date:
        pool = [d for d in pool if d <= end_date]
    return pool[-days:] if pool else []


def _load_limit_up(dates: List[str]) -> List[Dict[str, Any]]:
    """取区间内全部严格涨停股明细 (按日期升序).

    只取 is_strict_limit_up = TRUE 的行: 该列由 CASE-A5 按板块涨停价精确判定,
    已排除 20cm 档位中未真正封板的个股(如 +10% 的创业板股)与次新股。
    更早的历史行该列为 NULL(未判定), 因此这里显式要求 TRUE, 不用 NULL 兜底。

    板数取 strict_consecutive_days(严格口径连板数), 而非龙头复盘使用的
    consecutive_days(宽口径), 保证"板数行"与"是否真涨停"同一口径。
    """
    if not dates:
        return []
    return execute_query(
        """
        SELECT trade_date, stock_code, stock_name, change_pct,
               strict_consecutive_days, sector_1, sector_2, concepts
        FROM dragon_limit_up_daily
        WHERE trade_date >= %s AND trade_date <= %s
          AND is_strict_limit_up = TRUE
        ORDER BY trade_date ASC, strict_consecutive_days DESC, stock_code ASC
        """,
        (min(dates), max(dates)),
    )


# ============================================================
# 概念来源: loose(原始标签) / strict(dragon_limit_up_daily.concepts)
# ============================================================

def _snapshot_for(date_str: str) -> Optional[str]:
    """取 <= date_str 的最近一次 concept_stock_tag 快照日期."""
    rows = execute_query(
        "SELECT MAX(trade_date) AS d FROM concept_stock_tag WHERE trade_date <= %s",
        (date_str,),
    )
    if not rows or not rows[0]["d"]:
        return None
    return str(rows[0]["d"])


def _load_loose_concepts(
    dates: List[str],
) -> Tuple[Dict[str, Dict[str, List[str]]], Dict[str, Dict[str, int]]]:
    """宽松口径原料: 同一次查询一并产出"股票->概念"与"概念->成分股数".

    返回 (按显示日期的股票概念表, 按显示日期的概念成分股数):
        {显示日期: {stock_code: [概念名, ...]}}
        {显示日期: {概念名: 成分股数}}

    每天用"该日或之前最近一次"的成分股快照; 只保留 活跃且已精选 的概念
    (这是概念库边界, 与相关性阈值无关)。
    成分股数 = 该快照里属于该概念的全部股票数(不限于当日涨停股), 去重统计。
    """
    if not dates:
        return {}, {}
    snaps = {}
    for d in dates:
        snap = _snapshot_for(d)
        if snap:
            snaps[d] = snap
    uniq_snaps = sorted(set(snaps.values()))
    if not uniq_snaps:
        return {}, {}

    rows = execute_query(
        """
        SELECT t.trade_date, t.stock_code, m.concept_name
        FROM concept_stock_tag t
        JOIN concept_meta m ON t.concept_code = m.concept_code
        WHERE t.trade_date IN %s
          AND m.is_active = TRUE AND m.is_curated = TRUE
        """,
        (tuple(uniq_snaps),),
    )
    by_snap: Dict[str, Dict[str, List[str]]] = defaultdict(lambda: defaultdict(list))
    members: Dict[str, Dict[str, Set[str]]] = defaultdict(lambda: defaultdict(set))
    for r in rows:
        snap = str(r["trade_date"])
        code = str(r["stock_code"])
        name = r["concept_name"]
        by_snap[snap][code].append(name)
        members[snap][name].add(code)

    by_stock = {d: dict(by_snap.get(snap, {})) for d, snap in snaps.items()}
    member_counts = {
        d: {name: len(codes) for name, codes in members.get(snap, {}).items()}
        for d, snap in snaps.items()
    }
    return by_stock, member_counts


# ============================================================
# 量比
# ============================================================

def _load_volume_ratio(dates: List[str]) -> Dict[Tuple[str, str], Optional[float]]:
    """{(trade_date, stock_code): 量比}; 样本不足返回 None."""
    if not dates:
        return {}
    start, end = min(dates), max(dates)
    y, m, d = (int(x) for x in start.split("-"))
    lookback_start = (_date(y, m, d) - timedelta(days=VOLUME_LOOKBACK_DAYS)).isoformat()

    rows = execute_query(
        """
        SELECT t.trade_date, t.stock_code, t.volume
        FROM trade_stock_daily t
        WHERE t.trade_date >= %s AND t.trade_date <= %s
          AND t.volume IS NOT NULL
          AND t.stock_code IN (
              SELECT DISTINCT stock_code FROM dragon_limit_up_daily
              WHERE trade_date >= %s AND trade_date <= %s
          )
        ORDER BY t.stock_code, t.trade_date ASC
        """,
        (lookback_start, end, start, end),
    )

    series: Dict[str, List[Tuple[str, float]]] = defaultdict(list)
    for r in rows:
        v = _to_float(r["volume"])
        if v is not None:
            series[r["stock_code"]].append((str(r["trade_date"]), v))

    out: Dict[Tuple[str, str], Optional[float]] = {}
    date_set = set(dates)
    for code, points in series.items():
        points.sort(key=lambda x: x[0])
        vols = [v for _, v in points]
        for i, (dt, _v) in enumerate(points):
            if dt not in date_set:
                continue
            prev = vols[max(0, i - VOLUME_RATIO_WINDOW):i]
            if len(prev) < VOLUME_RATIO_WINDOW:
                out[(dt, code)] = None
                continue
            avg = sum(prev) / len(prev)
            out[(dt, code)] = round(vols[i] / avg, 2) if avg > 0 else None
    return out


def _load_stock_extras(
    dates: List[str],
) -> Dict[Tuple[str, str], Dict[str, Optional[float]]]:
    """{(trade_date, stock_code): {"amount": 成交额, "turnover_rate": 换手率}}.

    只取区间内严格涨停股的当日成交额与换手率, 供"块内个股强度"排序使用
    (与量比一起构成量能三维; 涨停板型需要日内数据, 暂未接入)。
    """
    if not dates:
        return {}
    rows = execute_query(
        """
        SELECT t.trade_date, t.stock_code, t.amount, t.turnover_rate
        FROM trade_stock_daily t
        WHERE t.trade_date >= %s AND t.trade_date <= %s
          AND t.stock_code IN (
              SELECT DISTINCT stock_code FROM dragon_limit_up_daily
              WHERE trade_date >= %s AND trade_date <= %s
                AND is_strict_limit_up = TRUE
          )
        """,
        (min(dates), max(dates), min(dates), max(dates)),
    )
    out: Dict[Tuple[str, str], Dict[str, Optional[float]]] = {}
    for r in rows:
        out[(str(r["trade_date"]), str(r["stock_code"]))] = {
            "amount": _to_float(r["amount"]),
            "turnover_rate": _to_float(r["turnover_rate"]),
        }
    return out


def _load_hotspot_topics(dates: List[str]) -> Tuple[
        Dict[Tuple[str, str], List[Dict[str, Any]]],
        Dict[str, Dict[str, Dict[str, Any]]],
        Set[str]]:
    """读取题材识别结果 (多归属).

    返回:
        rels: {(trade_date, stock_code): [{topic, sub_direction, confidence, is_primary}, ...]}
        meta: {trade_date: {topic_name: {rank, stock_count, max_board, score}}}
        result_dates: 有题材识别结果的日期集合
    """
    if not dates:
        return {}, {}, set()
    topic_rows = execute_query(
        """
        SELECT trade_date, topic_id, topic_name, rank, stock_count, max_board, weighted_score
        FROM dragon_daily_hotspot
        WHERE trade_date IN %s
        """,
        (tuple(dates),),
    )
    stock_rows = execute_query(
        """
        SELECT trade_date, topic_id, stock_code, sub_direction, confidence, is_primary
        FROM dragon_daily_hotspot_stock
        WHERE trade_date IN %s
        """,
        (tuple(dates),),
    )

    meta: Dict[str, Dict[str, Dict[str, Any]]] = defaultdict(dict)
    name_by_id: Dict[Tuple[str, str], str] = {}
    result_dates: Set[str] = set()
    for r in topic_rows:
        d = str(r["trade_date"])
        result_dates.add(d)
        name = r["topic_name"]
        name_by_id[(d, r["topic_id"])] = name
        meta[d][name] = {
            "rank": int(r["rank"] or 0),
            "stock_count": int(r["stock_count"] or 0),
            "max_board": int(r["max_board"] or 0),
            "score": _to_float(r["weighted_score"]) or 0.0,
        }

    rels: Dict[Tuple[str, str], List[Dict[str, Any]]] = defaultdict(list)
    for r in stock_rows:
        d = str(r["trade_date"])
        name = name_by_id.get((d, r["topic_id"]))
        if not name:
            continue
        rels[(d, str(r["stock_code"]))].append({
            "topic": name,
            "sub_direction": str(r["sub_direction"] or "").strip(),
            "confidence": _to_float(r["confidence"]) or 0.0,
            "is_primary": bool(r["is_primary"]),
        })
    return dict(rels), dict(meta), result_dates


def _topic_attributions(stock: Dict[str, Any],
                        rels: List[Dict[str, Any]],
                        meta: Dict[str, Dict[str, Any]],
                        multi_k: int) -> List[Dict[str, Any]]:
    """题材归属分区: 按题材强弱取前 K 个 (与概念多归属同一套语义).

    题材强弱用库里已有的板数加权分(同概念页 limit_up 口径), 并列比家数、最高板。
    没有题材归属时归入"无题材"。
    """
    if not rels:
        return [{"name": NO_TOPIC_LABEL, "type": "none",
                 "strength": 0, "sort_value": 0.0, "sub_direction": ""}]
    ordered = sorted(
        rels,
        key=lambda r: (-(meta.get(r["topic"]) or {}).get("score", 0.0),
                       -(meta.get(r["topic"]) or {}).get("max_board", 0),
                       -(meta.get(r["topic"]) or {}).get("stock_count", 0),
                       r["topic"]),
    )
    picked = ordered[:multi_k]
    out: List[Dict[str, Any]] = []
    for r in picked:
        m = meta.get(r["topic"]) or {}
        out.append({
            "name": r["topic"],
            "type": "topic",
            "strength": int(m.get("stock_count") or 0),
            "sort_value": float(m.get("score") or 0.0),
            "sub_direction": r["sub_direction"],
        })
    return out


def _concept_core(name: str) -> str:
    """去掉"概念/板块/指数/行业"后缀, 得到概念名的核心词 (用于同义判断)."""
    for suffix in ("概念", "板块", "指数", "行业"):
        if name.endswith(suffix) and len(name) > len(suffix):
            return name[:-len(suffix)]
    return name


def _concept_names_related(a: str, b: str) -> bool:
    """两个概念名是否同义/包含 (如 机器人概念 vs 人形机器人 -> 相关).

    只做名称包含判断, 不做语义推断: "减速器"与"机器人概念"不算相关,
    这类细分题材需要 L1 别名表或 L2 大模型来归并。
    """
    ca, cb = _concept_core(a), _concept_core(b)
    return ca in cb or cb in ca


def _cluster_concepts(
    stocks: List[Dict[str, Any]],
) -> Tuple[Dict[str, str], Dict[str, List[str]]]:
    """把同义概念合并成概念簇 (L0: 名称相关 + 当日涨停股共现验证).

    合并条件 (全部满足):
        - 两个概念当日涨停家数 >= CONCEPT_CLUSTER_MIN_SIZE
        - 名称有包含关系 (_concept_names_related)
        - 交集 >= CONCEPT_CLUSTER_MIN_INTERSECT
        - Jaccard >= 0.5 或 重叠系数(交集/较小集合) >= 0.7

    返回:
        mapping  概念名 -> 簇头名 (未参与聚类的概念不在字典里, 调用方按原名保留)
        members  簇头名 -> 簇内全部概念名 (含簇头自己, 升序)
    簇头取簇内当日涨停家数最多的概念 (并列按名称)。
    """
    member: Dict[str, Set[str]] = defaultdict(set)
    for s in stocks:
        for c in s["clusters"]:
            member[c].add(s["code"])

    names = [c for c, codes in member.items() if len(codes) >= CONCEPT_CLUSTER_MIN_SIZE]
    parent = {c: c for c in names}

    def find(x: str) -> str:
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    for i, a in enumerate(names):
        for b in names[i + 1:]:
            if not _concept_names_related(a, b):
                continue
            inter = len(member[a] & member[b])
            if inter < CONCEPT_CLUSTER_MIN_INTERSECT:
                continue
            smaller = min(len(member[a]), len(member[b]))
            union_n = len(member[a] | member[b])
            jaccard = inter / union_n if union_n else 0.0
            overlap = inter / smaller if smaller else 0.0
            if jaccard < CONCEPT_CLUSTER_JACCARD and overlap < CONCEPT_CLUSTER_OVERLAP:
                continue
            ra, rb = find(a), find(b)
            if ra != rb:
                parent[rb] = ra

    clusters: Dict[str, List[str]] = defaultdict(list)
    for c in names:
        clusters[find(c)].append(c)

    mapping: Dict[str, str] = {}
    members: Dict[str, List[str]] = {}
    for cs in clusters.values():
        head = max(cs, key=lambda c: (len(member[c]), c))
        members[head] = sorted(cs)
        for c in cs:
            mapping[c] = head
    return mapping, members


# ============================================================
# 主入口: 天梯矩阵
# ============================================================

def _build_stock(r: Dict[str, Any], concepts: List[str],
                 vol_map: Dict[Tuple[str, str], Optional[float]]) -> Dict[str, Any]:
    """把一行涨停记录转成前端消费的股票对象."""
    d = str(r["trade_date"])
    code = r["stock_code"]
    return {
        "code": code,
        "name": r["stock_name"] or code,
        "change_pct": _to_float(r["change_pct"]),
        "board": int(r["strict_consecutive_days"] or 1),
        "sector_1": r["sector_1"] or "",
        "sector_2": r["sector_2"] or "",
        "concepts": concepts,   # 原始概念标签 (悬停提示/个股详情展示用)
        "clusters": concepts,   # 概念簇头 (归属/排序/高亮用, 聚类后在 build_ladder 里替换)
        "volume_ratio": vol_map.get((d, code)),
    }


def _concept_limitup_counts(stocks: List[Dict[str, Any]]) -> Dict[str, int]:
    """当日各概念簇的涨停家数 (簇头 -> 当日涨停且归入该簇的股票数)."""
    counts: Dict[str, int] = defaultdict(int)
    for s in stocks:
        for c in s["clusters"]:
            counts[c] += 1
    return counts


def _sector_limitup_counts(stocks: List[Dict[str, Any]]) -> Dict[str, int]:
    """当日各二级板块(申万)的涨停家数 (板块名 -> 当日涨停家数)."""
    counts: Dict[str, int] = defaultdict(int)
    for s in stocks:
        sec = s["sector_2"]
        if sec:
            counts[sec] += 1
    return counts


def _qualified_concepts(stock: Dict[str, Any],
                        member_counts: Dict[str, int],
                        limitup_counts: Dict[str, int]) -> List[str]:
    """一只股票所属概念中"合格"的那些.

    合格 = 概念成分股数 >= MIN_CONCEPT_MEMBER 且 该概念当日涨停家数 >= MIN_CONCEPT_LIMIT_UP.
    """
    return [
        c for c in stock["clusters"]
        if member_counts.get(c, 0) >= MIN_CONCEPT_MEMBER
        and limitup_counts.get(c, 0) >= MIN_CONCEPT_LIMIT_UP
    ]


def _load_rotation_scores(dates: List[str],
                          mode: str) -> Dict[str, Dict[str, Dict[str, float]]]:
    """取板块/概念轮动页面的强度得分与综合得分，供排序口径使用。

    返回 {日期: {名称: {"score": ..., "composite": ...}}}
        mode='sector'  取 trade_sector_rotation_daily.sector_name(仅 sector_level=2)
        mode='concept' 取生产轮动表（rotation_table，默认 v3）的 concept_name
    取不到的日期/名称不在字典里，调用方按缺失(0)处理。
    """
    if not dates:
        return {}
    if mode == "sector":
        rows = execute_query(
            """
            SELECT trade_date, sector_name AS name, score, composite_score
            FROM trade_sector_rotation_daily
            WHERE trade_date IN %s AND sector_level = 2
            """,
            (tuple(dates),))
    else:
        # M3: 概念天梯走生产口径; 板块仍用旧口径直到 P3
        rows = execute_query(
            f"""
            SELECT trade_date, concept_name AS name,
                   strength_score, unified_score, unified_rank
            FROM {rotation_table()}
            WHERE trade_date IN %s
            """,
            (tuple(dates),))
    out: Dict[str, Dict[str, Dict[str, float]]] = defaultdict(dict)
    for r in rows:
        if mode == "sector":
            out[str(r["trade_date"])][r["name"]] = {
                "score": _to_float(r["score"]),
                "composite": _to_float(r["composite_score"]),
            }
        else:
            out[str(r["trade_date"])][r["name"]] = {
                "score": _to_float(r["strength_score"]),
                "composite": _to_float(r["unified_score"]),
                "unified_rank": _to_float(r["unified_rank"]),
            }
    return out


def _board_weight(board: int) -> int:
    """单只涨停股的板数价值: round(board^1.4), 5 板=10 分."""
    return int(round(board ** BOARD_WEIGHT_EXPONENT))


def _concept_sort_values(stocks: List[Dict[str, Any]]) -> Dict[str, float]:
    """概念排序值: 该概念内每只涨停股的"板数价值"之和.

    板数价值 = round(board^1.4), 即 1板=1 / 2板=3 / 3板=5 / 4板=7 / 5板=10。
    例: 13 只全 1 板 = 13; 6 只板数 3/2/1/1/1/1 = 5+3+1+1+1+1 = 12。
    """
    out: Dict[str, float] = defaultdict(float)
    for s in stocks:
        weight = _board_weight(s["board"])
        for c in s["clusters"]:
            out[c] += weight
    return dict(out)


def _sector_sort_values(stocks: List[Dict[str, Any]]) -> Dict[str, float]:
    """板块排序值: 同概念的"板数价值之和"口径."""
    out: Dict[str, float] = defaultdict(float)
    for s in stocks:
        if s["sector_2"]:
            out[s["sector_2"]] += _board_weight(s["board"])
    return dict(out)


def _sort_value(name: str, sort_mode: str, limitup_counts: Dict[str, int],
                rotation: Dict[str, Dict[str, float]],
                sort_values: Optional[Dict[str, float]] = None) -> float:
    """按当前排序口径取某个板块/概念的排序值(取不到按 0).

    limit_up 口径下, 传了 sort_values(家数 + 2×连板加成) 就用它;
    sort_values 里没有的名字(如"其他""无概念")按 0。
    """
    if sort_mode == "limit_up":
        if sort_values is not None:
            return float(sort_values.get(name, 0.0))
        return float(limitup_counts.get(name, 0))
    rec = rotation.get(name) or {}
    v = rec.get("score" if sort_mode == "score" else "composite")
    return float(v) if v is not None else 0.0


def _concept_order(qualified: List[str],
                   member_counts: Dict[str, int],
                   limitup_counts: Dict[str, int],
                   rotation: Dict[str, Dict[str, float]],
                   sort_mode: str,
                   sort_values: Optional[Dict[str, float]] = None) -> List[str]:
    """合格概念按当前排序口径降序；并列时按 当日涨停家数 -> 成分股数 -> 名称."""
    def key(c: str):
        if sort_mode == "limit_up":
            primary = -_sort_value(c, sort_mode, limitup_counts, rotation, sort_values)
        else:
            primary = -_sort_value(c, sort_mode, limitup_counts, rotation)
        return (primary, -limitup_counts.get(c, 0), member_counts.get(c, 0), c)
    return sorted(qualified, key=key)


def _attributions(stock: Dict[str, Any],
                  qualified: List[str],
                  member_counts: Dict[str, int],
                  limitup_counts: Dict[str, int],
                  sector_counts: Dict[str, int],
                  rotation: Dict[str, Dict[str, float]],
                  sort_mode: str,
                  mode: str,
                  multi_k: int,
                  sort_values: Optional[Dict[str, float]] = None) -> List[Dict[str, Any]]:
    """一只涨停股的归属分区列表(可能多个).

    mode='concept': 取合格概念里按排序口径最强的 multi_k 个，各成一个分区，
                    所以同一只股票会在多个概念分区里重复出现；
                    一个合格概念都没有时归入"无概念"分区(不回退到板块)。
    mode='sector':  只按申万二级板块归属，恒为一个分区；sector_2 为空则"未分类"。

    分区字段:
        name      分区名
        type      concept / sector / none
        strength  当日涨停家数(用于方块上的展示)
        sort_value 当前排序口径的取值(用于分区排序)
    """
    if mode == "sector":
        name = stock["sector_2"]
        if not name:
            return [{"name": NO_SECTOR_LABEL, "type": "none",
                     "strength": 0, "sort_value": 0.0}]
        return [{"name": name, "type": "sector",
                 "strength": sector_counts.get(name, 0),
                 "sort_value": _sort_value(name, sort_mode, sector_counts, rotation,
                                           sort_values)}]

    ordered = _concept_order(qualified, member_counts, limitup_counts, rotation,
                             sort_mode, sort_values)
    picked = ordered[:multi_k]
    if not picked:
        return [{"name": NO_CONCEPT_LABEL, "type": "none",
                 "strength": 0, "sort_value": 0.0}]
    return [{"name": c, "type": "concept",
             "strength": limitup_counts.get(c, 0),
             "sort_value": _sort_value(c, sort_mode, limitup_counts, rotation, sort_values)}
            for c in picked]


def _top_tags(stock: Dict[str, Any],
              qualified: List[str],
              member_counts: Dict[str, int],
              limitup_counts: Dict[str, int],
              rotation: Optional[Dict[str, Dict[str, float]]] = None,
              sort_mode: str = "limit_up",
              sort_values: Optional[Dict[str, float]] = None) -> List[str]:
    """方块上显示的概念标签: 合格概念按当前排序口径取前 2 个.

    与归属分区使用同一排序口径, 避免"标签写的是 A, 实际归到 B"。
    特例: 一个合格概念都没有但有概念标签时, 取第 1 个概念(保住"新题材独苗"信号);
    连概念都没有则返回空列表。
    """
    if qualified:
        rot = rotation or {}
        ranked = sorted(
            qualified,
            key=lambda c: (-_sort_value(c, sort_mode, limitup_counts, rot, sort_values),
                           -limitup_counts.get(c, 0), member_counts.get(c, 0), c),
        )
        return ranked[:2]
    if stock["clusters"]:
        return [stock["clusters"][0]]
    return []


def _group_row_stocks(
    entries: List[Tuple[Dict[str, Any], Dict[str, Any]]],
) -> List[Dict[str, Any]]:
    """把同一行的股票按归属分区聚簇.

    同一只股票可能带多个分区(概念页多归属 top-K)，会在多个簇里各出现一次。
    簇间按 (-sort_value, -簇内股票数, name) 排序; 簇内按 (-board, -volume_ratio, code)
    排序 (volume_ratio 为 None 时按 -1 参与排序)。
    """
    bucket: Dict[Tuple[str, str, str], Dict[str, Any]] = {}
    for stock, attr in entries:
        # 题材模式按「题材 + 子题材」两级聚簇; 概念/板块模式 sub_direction 恒为空
        key = (attr["name"], attr["type"], attr.get("sub_direction") or "")
        if key not in bucket:
            bucket[key] = {"name": attr["name"], "type": attr["type"],
                           "sub_direction": attr.get("sub_direction") or "",
                           "strength": attr["strength"],
                           "sort_value": attr["sort_value"], "stocks": []}
        bucket[key]["stocks"].append(stock)

    groups: List[Dict[str, Any]] = []
    for g in bucket.values():
        lst = sorted(
            g["stocks"],
            key=lambda s: (-s["board"],
                           -(s["volume_ratio"] if s["volume_ratio"] is not None else -1),
                           s["code"]),
        )
        groups.append({"name": g["name"], "type": g["type"],
                       "sub_direction": g["sub_direction"],
                       "strength": g["strength"],
                       "sort_value": round(g["sort_value"], 4),
                       "count": len(lst), "stocks": lst})
    groups.sort(key=lambda g: (-g["sort_value"], -g["count"], g["name"],
                               g["sub_direction"]))
    return groups


def _pct_rank(values: List[Optional[float]]) -> List[Optional[float]]:
    """百分位打分(0~1, 越大越好), 用平均秩法; 缺失值返回 None."""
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


def _strength_map(stocks: List[Dict[str, Any]],
                  extra_map: Dict[Tuple[str, str], Dict[str, Optional[float]]],
                  trade_date: str) -> Dict[str, float]:
    """块内个股强度: 成交额 / 量比 / 换手率 三项块内百分位的等权平均 (0~1).

    参考龙头复盘的"量能 + 换手"思路, 只用当日可得的量能指标:
      - 成交额: 反映资金体量与接力承载力
      - 量比:   反映放量幅度(相对前 5 日均量)
      - 换手率: 反映筹码交换充分度
    单项缺失不参与平均, 三项全缺失记 0。涨停板型需要日内数据, 暂未纳入。
    """
    amounts: List[Optional[float]] = []
    ratios: List[Optional[float]] = []
    turns: List[Optional[float]] = []
    for s in stocks:
        rec = extra_map.get((trade_date, s["code"])) or {}
        amounts.append(rec.get("amount"))
        ratios.append(s["volume_ratio"])
        turns.append(rec.get("turnover_rate"))
    pa, pr, pt = _pct_rank(amounts), _pct_rank(ratios), _pct_rank(turns)
    out: Dict[str, float] = {}
    for i, s in enumerate(stocks):
        vals = [x for x in (pa[i], pr[i], pt[i]) if x is not None]
        out[s["code"]] = sum(vals) / len(vals) if vals else 0.0
    return out


def _entity_group(name: str, typ: str, stocks: List[Dict[str, Any]],
                  strength: int, sort_value: float,
                  extra_map: Dict[Tuple[str, str], Dict[str, Optional[float]]],
                  trade_date: str,
                  members: Optional[List[str]] = None) -> Dict[str, Any]:
    """一个父级块: 块内按板数从高到低分层, 只保留有股票的层, 层内按个股强度降序.

    members 是概念簇内的全部概念名 (含簇头), 供块头展示"含 XX/YY"; 板块块为空。
    """
    smap = _strength_map(stocks, extra_map, trade_date)
    rows: List[Dict[str, Any]] = []
    for lv in range(CAP_BOARD, 0, -1):
        layer = [s for s in stocks if min(s["board"], CAP_BOARD) == lv]
        if not layer:
            continue
        layer.sort(key=lambda s: (-smap.get(s["code"], 0.0), -s["board"], s["code"]))
        rows.append({
            "level": lv,
            "label": "6+" if lv == CAP_BOARD else f"{lv}板",
            "cap": lv == CAP_BOARD,
            "count": len(layer),
            "stocks": layer,
        })
    return {
        "name": name,
        "type": typ,
        "strength": strength,
        "sort_value": round(sort_value, 4),
        "count": len({s["code"] for s in stocks}),
        "highest_board": max((s["board"] for s in stocks), default=0),
        "members": members or [],
        "rows": rows,
    }


def _sub_core(name: str) -> str:
    """子题材归并口径: 取第一个分隔符前的主词.

    模型给的子题材常写成「减速器/灵巧手」「机器视觉/工业自动化」这种复合名,
    直接按原文分会把一个子题材拆成一堆单只股票的小条目; 归并后同一主词落到一起。
    只做显示层归并, 不改库里的原始 sub_direction。
    """
    s = (name or "").strip()
    for sep in ("/", "·", "|", "、", "（", "("):
        idx = s.find(sep)
        if idx > 0:
            s = s[:idx]
            break
    return s.strip() or (name or "").strip()


def _topic_sub_directions(stocks: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """把一个题材块内的股票按子题材聚合 (家数 / 最高板 / 板数加权分).

    子题材直接来自个股归属的 sub_direction (按 _sub_core 归并),
    不足 SUB_MIN_SIZE 只的并入「其他子题材」, 避免索引条全是单只股票的小条目。
    """
    buckets: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    for s in stocks:
        buckets[_sub_core(s.get("sub_direction") or "")].append(s)
    out: List[Dict[str, Any]] = []
    rest: List[Dict[str, Any]] = []
    for name, lst in buckets.items():
        if not name:
            rest.extend(lst)
            continue
        if len({s["code"] for s in lst}) < SUB_MIN_SIZE:
            rest.extend(lst)
            continue
        out.append({
            "name": name,
            "count": len({s["code"] for s in lst}),
            "max_board": max((s["board"] for s in lst), default=0),
            "score": sum(_board_weight(int(s["board"])) for s in lst),
            "codes": [s["code"] for s in lst],
        })
    if rest:
        out.append({
            "name": SUB_OTHER_LABEL,
            "count": len({s["code"] for s in rest}),
            "max_board": max((s["board"] for s in rest), default=0),
            "score": sum(_board_weight(int(s["board"])) for s in rest),
            "codes": [s["code"] for s in rest],
        })
    out.sort(key=lambda x: (x["name"] == SUB_OTHER_LABEL, -x["score"], -x["count"], x["name"]))
    return out


def _topic_sub_groups(stocks: List[Dict[str, Any]],
                      extra_map: Dict[Tuple[str, str], Dict[str, Optional[float]]],
                      trade_date: str) -> List[Dict[str, Any]]:
    """题材块内按子题材拆分成独立小节 (各自带板数分层), 供"拆分式"展示."""
    buckets: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    for s in stocks:
        buckets[_sub_core(s.get("sub_direction") or "")].append(s)
    out: List[Dict[str, Any]] = []
    rest: List[Dict[str, Any]] = []
    for name, lst in buckets.items():
        if not name or len({s["code"] for s in lst}) < SUB_MIN_SIZE:
            rest.extend(lst)
            continue
        out.append(_entity_group(
            name, "sub", lst,
            len({s["code"] for s in lst}),
            float(sum(_board_weight(int(s["board"])) for s in lst)),
            extra_map, trade_date))
    if rest:
        out.append(_entity_group(
            SUB_OTHER_LABEL, "sub", rest,
            len({s["code"] for s in rest}),
            float(sum(_board_weight(int(s["board"])) for s in rest)),
            extra_map, trade_date))
    out.sort(key=lambda g: (g["name"] == SUB_OTHER_LABEL, -g["sort_value"], -g["count"], g["name"]))
    return out


def _build_entity_groups(
    entries: List[Tuple[Dict[str, Any], Dict[str, Any]]],
    mode: str,
    group_min_size: int,
    extra_map: Dict[Tuple[str, str], Dict[str, Optional[float]]],
    trade_date: str,
    cluster_members: Optional[Dict[str, List[str]]] = None,
) -> List[Dict[str, Any]]:
    """父级聚合视图: 概念/板块为块头, 块内按板数分层.

    - entries 是按"多归属K"算出的 (股票, 分区), 同一只股票最多进入它最强的 K 个概念块
    - 块内股票数 < group_min_size 的父级不独立成块, 统一并入"其他概念/其他板块"块
    - 完全没有归属的股票进入"无概念/未分类"块, 排在最后
    - 主块按当前排序口径(涨停家数+连板加成/强度得分/综合得分)降序, 块内只输出非空板数层
    """
    buckets: Dict[Tuple[str, str], List[Tuple[Dict[str, Any], Dict[str, Any]]]] = defaultdict(list)
    for s, attr in entries:
        buckets[(attr["type"], attr["name"])].append((s, attr))

    groups: List[Dict[str, Any]] = []
    other_stocks: List[Dict[str, Any]] = []
    none_stocks: List[Dict[str, Any]] = []
    for (typ, name), lst in buckets.items():
        stocks = [s for s, _a in lst]
        if typ == "none":
            none_stocks.extend(stocks)
        elif len({s["code"] for s in stocks}) < group_min_size:
            other_stocks.extend(stocks)
        else:
            # 分区强度/排序值沿用 _attributions 的口径 (同一分区内各股票的这份值相同)
            attr0 = lst[0][1]
            group = _entity_group(name, typ, stocks, attr0["strength"],
                                  attr0["sort_value"], extra_map, trade_date,
                                  (cluster_members or {}).get(name))
            if mode == "topic":
                subs = _topic_sub_directions(stocks)
                # 给每只股打上最终子题材桶名 (含"其他子题材"), 供前端悬停高亮精确匹配
                bucket_of = {code: sub["name"] for sub in subs for code in sub["codes"]}
                for s in stocks:
                    s["sub_bucket"] = bucket_of.get(s["code"], "")
                group["sub_directions"] = subs
                group["sub_groups"] = _topic_sub_groups(stocks, extra_map, trade_date)
            groups.append(group)

    # 并列时高板块优先 (同为 13 分时, 3/2/1 结构的核电排在 13 只全一板的机器人概念前)
    groups.sort(key=lambda g: (-g["sort_value"], -g["highest_board"], -g["count"], g["name"]))

    # 多归属下同一只股票可能有多个小概念都落进"其他"块, 按代码去重 (保留首次出现顺序)
    other_stocks = list({s["code"]: s for s in other_stocks}.values())
    none_stocks = list({s["code"]: s for s in none_stocks}.values())

    if other_stocks:
        label = (OTHER_SECTOR_LABEL if mode == "sector"
                 else (OTHER_TOPIC_LABEL if mode == "topic" else OTHER_CONCEPT_LABEL))
        group = _entity_group(label, "other", other_stocks,
                              len({s["code"] for s in other_stocks}), 0.0,
                              extra_map, trade_date)
        if mode == "topic":
            subs = _topic_sub_directions(other_stocks)
            bucket_of = {code: sub["name"] for sub in subs for code in sub["codes"]}
            for s in other_stocks:
                s["sub_bucket"] = bucket_of.get(s["code"], "")
            group["sub_directions"] = subs
            group["sub_groups"] = _topic_sub_groups(other_stocks, extra_map, trade_date)
        groups.append(group)
    if none_stocks:
        label = (NO_SECTOR_LABEL if mode == "sector"
                 else (NO_TOPIC_LABEL if mode == "topic" else NO_CONCEPT_LABEL))
        groups.append(_entity_group(label, "none", none_stocks,
                                    len({s["code"] for s in none_stocks}), 0.0,
                                    extra_map, trade_date))
    return groups


def build_ladder(days: int = DEFAULT_DAYS,
                 end_date: Optional[str] = None,
                 concept_source: str = "loose",
                 mode: str = "concept",
                 sort_mode: str = "limit_up",
                 multi_k: int = DEFAULT_MULTI_K,
                 group_min_size: int = DEFAULT_GROUP_MIN_SIZE) -> Dict[str, Any]:
    """构建涨停天梯: 一天一列, 列内固定 6 行(6板及以上..1板), 行内按归属分区聚簇.

    mode:           concept(只用概念, 不回退板块) / sector(只用申万二级板块), 两者不混用
    sort_mode:      limit_up(当日涨停家数) / score(轮动强度得分) / composite(轮动综合得分)
    multi_k:        概念页每只股票最多进入最强的 K 个概念分区(K=1 等价于单归属)
    group_min_size: 父级聚合视图里, 块内股票数 >= N 才独立成块, 不足的并入"其他"块
    """
    src = concept_source if concept_source in ("loose", "strict") else "loose"
    md = mode if mode in MODES else "concept"
    sm = sort_mode if sort_mode in SORT_MODES else "limit_up"
    try:
        mk = int(multi_k)
    except (TypeError, ValueError):
        mk = DEFAULT_MULTI_K
    mk = max(1, min(mk, MAX_MULTI_K))
    try:
        gmin = int(group_min_size)
    except (TypeError, ValueError):
        gmin = DEFAULT_GROUP_MIN_SIZE
    gmin = max(1, min(gmin, MAX_GROUP_MIN_SIZE))

    display_dates = _pick_dates(days, end_date)
    if not display_dates:
        return {"ok": True, "has_data": False, "columns": [],
                "message": "dragon_limit_up_daily 暂无数据, 请先运行「数据采集 -> 龙头数据准备」"}

    # 多取一个交易日作为"昨日"参照, 用于 晋级率 / 断板 / 首板判定
    prev_pool = get_available_dates(days=len(display_dates) + 30)
    before = [d for d in prev_pool if d < display_dates[0]]
    fetch_dates = ([before[-1]] if before else []) + display_dates

    raw = _load_limit_up(fetch_dates)
    if not raw:
        return {"ok": True, "has_data": False, "columns": [], "message": "所选区间内没有涨停记录"}

    # 概念: loose 用原始标签快照, strict 用 dragon_limit_up_daily.concepts。
    # 两种口径的"概念成分股数"都取自 concept_stock_tag 快照, 故同一次查询一并取出。
    loose_by_stock, member_counts = _load_loose_concepts(display_dates)
    vol_map = _load_volume_ratio(display_dates)
    # 成交额 / 换手率: 父级聚合视图里做"块内个股强度"排序用
    extra_map = _load_stock_extras(display_dates)
    # 轮动得分: 只在按得分排序时才查，避免无谓开销 (题材没有轮动口径, 直接跳过)
    rotation_all = (_load_rotation_scores(display_dates, md)
                    if sm != "limit_up" and md in ("concept", "sector") else {})
    # 题材归属: 只在题材模式读取, 概念/板块模式不加载
    topic_rels, topic_meta_all, topic_result_dates = (
        _load_hotspot_topics(display_dates) if md == "topic" else ({}, {}, set()))

    by_date: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    for r in raw:
        d = str(r["trade_date"])
        if src == "loose":
            concepts = list(loose_by_stock.get(d, {}).get(r["stock_code"], []))
        else:
            concepts = _split_concepts(r["concepts"])
        by_date[d].append(_build_stock(r, concepts, vol_map))

    columns: List[Dict[str, Any]] = []
    for d in display_dates:
        stocks = by_date.get(d, [])
        idx = fetch_dates.index(d)
        prev_date = fetch_dates[idx - 1] if idx > 0 else None
        prev_stocks = by_date.get(prev_date, []) if prev_date else []

        # 概念簇: 只对概念页做 (板块页保持原有的申万二级口径不变)
        # 把当日涨停股上高度重叠的概念合并成簇, 股票归属/排序/标签统一用簇头
        day_member = member_counts.get(d, {})
        cluster_members: Dict[str, List[str]] = {}
        if md == "concept":
            mapping, cluster_members = _cluster_concepts(stocks)
            for s in stocks:
                s["clusters"] = sorted({mapping.get(c, c) for c in s["concepts"]})
            # 簇的成分股数取簇内各概念的最大值 (用于合格门槛)
            day_member = dict(day_member)
            for head, cs in cluster_members.items():
                day_member[head] = max(day_member.get(c, 0) for c in cs)

        day_rotation = rotation_all.get(d, {})
        limitup_counts = _concept_limitup_counts(stocks)
        sector_counts = _sector_limitup_counts(stocks)
        # limit_up 排序口径: 板数价值之和 (题材模式的排序值直接取库里的加权分)
        if md == "concept":
            sort_values = _concept_sort_values(stocks)
        elif md == "sector":
            sort_values = _sector_sort_values(stocks)
        else:
            sort_values = {}

        # 逐股: 计算归属分区(可能多个) + 方块概念标签
        # entries 同时供"按板数"视图(行内分区聚簇)与"按概念/按板块"视图(父级块)使用
        entries: List[Tuple[Dict[str, Any], Dict[str, Any]]] = []
        if md == "topic":
            day_meta = topic_meta_all.get(d, {})
            for s in stocks:
                attrs = _topic_attributions(
                    s, topic_rels.get((d, s["code"])) or [], day_meta, mk)
                s["top_tags"] = [a["name"] for a in attrs if a["type"] == "topic"][:2]
                for attr in attrs:
                    # 子题材是"股票-题材"这条关系的属性, 按关系复制一份股票, 避免多归属互相污染
                    stock_copy = dict(s)
                    stock_copy["sub_direction"] = attr.get("sub_direction") or ""
                    stock_copy["sub_group"] = _sub_core(attr.get("sub_direction") or "")
                    entries.append((stock_copy, attr))
        else:
            for s in stocks:
                qualified = _qualified_concepts(s, day_member, limitup_counts)
                s["top_tags"] = _top_tags(s, qualified, day_member, limitup_counts,
                                          day_rotation, sm, sort_values)
                for attr in _attributions(s, qualified, day_member, limitup_counts,
                                          sector_counts, day_rotation, sm, md, mk, sort_values):
                    entries.append((s, attr))

        # 固定 6 行: level 6(封顶)..1, 空行也保留(count=0, groups=[]), 前端画断层
        rows: List[Dict[str, Any]] = []
        for lv in range(CAP_BOARD, 0, -1):
            row_entries = [(s, a) for s, a in entries if min(s["board"], CAP_BOARD) == lv]
            rows.append({
                "level": lv,
                "label": "6+" if lv == CAP_BOARD else f"{lv}板",
                "cap": lv == CAP_BOARD,
                "count": len({s["code"] for s, _a in row_entries}),
                "groups": _group_row_stocks(row_entries),
            })

        # 断板: 昨日 >= BREAK_MIN_PREV_BOARD 板, 今日不在涨停列表
        today_codes = {s["code"] for s in stocks}
        breaks = [
            {"code": p["code"], "name": p["name"], "prev_board": p["board"],
             "sector_2": p["sector_2"], "concepts": p["concepts"]}
            for p in sorted(prev_stocks, key=lambda x: -x["board"])
            if p["board"] >= BREAK_MIN_PREV_BOARD and p["code"] not in today_codes
        ]

        prev_limit_up = len(prev_stocks)
        lianban_count = sum(1 for s in stocks if s["board"] >= 2)
        promotion_rate = round(lianban_count / prev_limit_up, 4) if prev_limit_up else None

        columns.append({
            "date": d,
            "prev_date": prev_date,
            "total_limit_up": len(stocks),
            "highest_board": max((s["board"] for s in stocks), default=0),
            "lianban_count": lianban_count,
            "prev_limit_up": prev_limit_up,
            "promotion_rate": promotion_rate,
            "break_count": len(breaks),
            "rows": rows,
            "entity_groups": _build_entity_groups(
                entries, md, gmin, extra_map, d, cluster_members),
            "break_stocks": breaks,
            # 题材模式: 该日是否跑过题材识别 (没跑过时前端提示, 而不是把全部股票塞进"无题材")
            "has_topic_result": (d in topic_result_dates) if md == "topic" else True,
        })

    return {
        "ok": True,
        "has_data": True,
        "dates": display_dates,
        "columns": columns,
        "params": {"days": len(display_dates), "concept_source": src,
                   "mode": md, "sort_mode": sm, "multi_k": mk,
                   "group_min_size": gmin,
                   "cap_board": CAP_BOARD, "min_concept_member": MIN_CONCEPT_MEMBER,
                   "min_concept_limit_up": MIN_CONCEPT_LIMIT_UP},
    }


# ============================================================
# 板块 / 概念 的涨停家数近期走势 (详情面板用)
# ============================================================

def entity_history(kind: str, name: str,
                   days: int = DEFAULT_HISTORY_DAYS,
                   concept_source: str = "loose") -> Dict[str, Any]:
    """某个板块 / 概念 / 题材 近 N 个交易日的涨停家数与最高板走势.

    kind: sector / concept / topic
    """
    if not name:
        return {"ok": False, "message": "缺少名称"}
    kind = kind if kind in ("sector", "concept", "topic") else "sector"
    src = concept_source if concept_source in ("loose", "strict") else "loose"
    days = max(5, min(int(days or DEFAULT_HISTORY_DAYS), MAX_HISTORY_DAYS))

    dates = get_available_dates(days=days)
    if not dates:
        return {"ok": True, "has_data": False, "dates": [], "count": [], "max_board": []}

    rows = _load_limit_up(dates) if kind != "topic" else []

    # 每个日期 -> 该板块/概念的涨停家数 + 最高板
    counts: Dict[str, int] = defaultdict(int)
    max_boards: Dict[str, int] = defaultdict(int)

    if kind == "topic":
        # 题材直接取题材识别结果表的当日家数与最高板
        date_set = set(dates)
        trows = execute_query(
            """
            SELECT trade_date, stock_count, max_board
            FROM dragon_daily_hotspot
            WHERE topic_name = %s AND trade_date >= %s AND trade_date <= %s
            ORDER BY trade_date
            """,
            (name, dates[0], dates[-1]),
        )
        for r in trows:
            d = str(r["trade_date"])
            if d not in date_set:
                continue
            counts[d] = int(r["stock_count"] or 0)
            max_boards[d] = int(r["max_board"] or 0)
    elif kind == "sector":
        for r in rows:
            if (r["sector_2"] or "") != name:
                continue
            d = str(r["trade_date"])
            counts[d] += 1
            max_boards[d] = max(max_boards[d], int(r["strict_consecutive_days"] or 1))
    else:
        # 概念: 宽松口径需要按日解析成分股标签; 严格口径直接看 concepts 列
        if src == "loose":
            snaps: Dict[str, Optional[str]] = {d: _snapshot_for(d) for d in dates}
            uniq = sorted({s for s in snaps.values() if s})
            members: Dict[str, Set[str]] = defaultdict(set)
            if uniq:
                mrows = execute_query(
                    """
                    SELECT t.trade_date, t.stock_code
                    FROM concept_stock_tag t
                    JOIN concept_meta m ON t.concept_code = m.concept_code
                    WHERE t.trade_date IN %s AND m.concept_name = %s
                      AND m.is_active = TRUE AND m.is_curated = TRUE
                    """,
                    (tuple(uniq), name),
                )
                for r in mrows:
                    members[str(r["trade_date"])].add(str(r["stock_code"]))
            for r in rows:
                d = str(r["trade_date"])
                snap = snaps.get(d)
                if snap and r["stock_code"] in members.get(snap, set()):
                    counts[d] += 1
                    max_boards[d] = max(max_boards[d], int(r["strict_consecutive_days"] or 1))
        else:
            for r in rows:
                if name not in _split_concepts(r["concepts"]):
                    continue
                d = str(r["trade_date"])
                counts[d] += 1
                max_boards[d] = max(max_boards[d], int(r["strict_consecutive_days"] or 1))

    out_dates = [d for d in dates if counts.get(d, 0) > 0]
    return {
        "ok": True,
        "has_data": bool(out_dates),
        "name": name,
        "kind": kind,
        "dates": out_dates,
        "count": [counts[d] for d in out_dates],
        "max_board": [max_boards[d] for d in out_dates],
    }
