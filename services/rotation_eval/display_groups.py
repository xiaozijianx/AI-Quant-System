# -*- coding: utf-8 -*-
"""M4 概念展示层归组映射: 只服务展示, 不进入 M1/M2/M3 计算."""
from __future__ import annotations

from typing import Any, Dict, List, Optional

from psycopg2.extras import Json, execute_values

from services.rotation.rotation_core import execute_query, get_connection
from .alias_audit import _find_groups

M4_VERSION = "m4_v1"

_INSERT_SQL = """
INSERT INTO concept_display_group
    (version, concept_code, display_head, head_name, layer, enabled, evidence)
VALUES %s
ON CONFLICT (version, concept_code) DO NOTHING
"""


def apply_confirmations(audit: Dict[str, Any],
                        confirmed_pairs: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """把人工确认的候选对与现有正式组融合, 重新生成星型组."""
    names: Dict[str, str] = {}
    sizes: Dict[str, int] = {}
    edges: List[Dict[str, Any]] = []
    for g in audit.get("groups", []):
        cs = g["concepts"]
        for c in cs:
            names[c["code"]] = c["name"]
            sizes[c["code"]] = c["members"]
        for i in range(len(cs)):
            for j in range(i + 1, len(cs)):
                a, b = cs[i], cs[j]
                edges.append({
                    "concept_a": a["code"], "concept_b": b["code"],
                    "name_a": a["name"], "name_b": b["name"],
                    "members_a": a["members"], "members_b": b["members"],
                    "jaccard": 0.5, "overlap": 0.8, "corr60": 0.95,
                    "limitup_cooccur_days": 5, "score": 1.0,
                    "layer": g["layer"],
                })
    for p in confirmed_pairs:
        edges.append({**p, "layer": "family"})
        names[p["concept_a"]] = p["name_a"]
        names[p["concept_b"]] = p["name_b"]
        sizes[p["concept_a"]] = p["members_a"]
        sizes[p["concept_b"]] = p["members_b"]
    return _find_groups(edges, names, sizes)


def save_display_groups(audit: Dict[str, Any], version: str = M4_VERSION,
                        include_candidates: bool = False) -> int:
    """把审计得到的正式组(和可选候选对)写入映射表."""
    rows: List[tuple] = []
    existing = set()
    for g in audit.get("groups", []):
        for c in g["concepts"]:
            existing.add(c["code"])
            rows.append((version, c["code"], g["head"]["code"], g["head"]["name"],
                         g["layer"], True, Json(g["evidence"])))

    if not include_candidates:
        candidates = []
    else:
        candidates = audit.get("candidates", [])
    for p in candidates:
        a, b = p["concept_a"], p["concept_b"]
        if a in existing or b in existing:
            continue
        head, head_name = ((a, p["name_a"]) if p["members_a"] >= p["members_b"]
                           else (b, p["name_b"]))
        evidence = {
            "jaccard": p["jaccard"], "overlap": p["overlap"],
            "corr60": p["corr60"], "cooccur_days": p["limitup_cooccur_days"],
        }
        rows.append((version, a, head, head_name, "candidate", False, Json(evidence)))
        rows.append((version, b, head, head_name, "candidate", False, Json(evidence)))

    if not rows:
        return 0
    conn = get_connection()
    try:
        with conn.cursor() as cur:
            execute_values(cur, _INSERT_SQL, rows, page_size=1000)
        conn.commit()
    finally:
        conn.close()
    return len(rows)


def load_display_groups(version: str = M4_VERSION,
                        include_candidates: bool = False) -> Dict[str, Any]:
    """读取展示组映射, 默认只返回正式组."""
    rows = execute_query(
        """
        SELECT version, concept_code, display_head, head_name, layer, enabled
        FROM concept_display_group
        WHERE version = %s
        """,
        (version,),
    )
    if not rows:
        return {"ok": False, "message": f"无展示组数据: {version}"}

    groups: Dict[str, Dict[str, Any]] = {}
    mapping: Dict[str, str] = {}
    for r in rows:
        layer = str(r["layer"])
        if layer == "candidate" and not include_candidates:
            continue
        if not bool(r["enabled"]) and not include_candidates:
            continue
        head = str(r["display_head"])
        code = str(r["concept_code"])
        mapping[code] = head
        groups.setdefault(head, {
            "head": head,
            "head_name": r["head_name"] or head,
            "layer": layer,
            "concepts": [],
        })
        groups[head]["concepts"].append({"code": code})

    return {
        "ok": True,
        "version": version,
        "include_candidates": include_candidates,
        "mapping": mapping,
        "groups": [
            g for g in groups.values() if len(g["concepts"]) > 1
        ],
    }
