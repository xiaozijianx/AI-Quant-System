# -*- coding: utf-8 -*-
"""概念近重复审计与展示归组技能入口.

动作:
- audit: 只读输出正式组与候选对
- confirm: 按确认清单融合候选对并重建映射表
- build: 只按规则生成正式组并写表
- verify: 输出 TopN 重复占位与覆盖率审计
"""
import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[4]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from services.rotation.rotation_core import get_connection
from services.rotation_eval.alias_audit import build_alias_audit, build_topn_overlap_audit
from services.rotation_eval.display_groups import (
    M4_VERSION, apply_confirmations, save_display_groups,
)


def _find_pair(a_name: str, b_name: str, audit: dict) -> dict:
    target = {a_name, b_name}
    for p in list(audit.get("candidates", [])) + list(audit.get("top_pairs", [])):
        if {p["name_a"], p["name_b"]} == target:
            return p
    return {}


def _clear_version(version: str) -> None:
    conn = get_connection()
    try:
        with conn.cursor() as cur:
            cur.execute(
                "DELETE FROM concept_display_group WHERE version = %s", (version,))
        conn.commit()
    finally:
        conn.close()


def _summary(groups: list) -> dict:
    return {
        "groups": len(groups),
        "concepts": sum(g["size"] for g in groups),
        "largest_group": groups[0]["size"] if groups else 0,
        "groups_detail": [
            {"head": g["head"]["name"], "size": g["size"],
             "names": [c["name"] for c in g["concepts"]]}
            for g in groups
        ],
    }


def main():
    parser = argparse.ArgumentParser(description="概念近重复审计与展示归组")
    parser.add_argument("action", choices=["audit", "confirm", "build", "verify"])
    parser.add_argument("--version", default=M4_VERSION)
    parser.add_argument(
        "--confirm-file",
        default=str(Path(__file__).resolve().parent.parent / "confirmations.json"),
    )
    args = parser.parse_args()

    if args.action == "audit":
        audit = build_alias_audit()
        print(json.dumps({
            "ok": audit.get("ok"),
            "group_summary": audit.get("group_summary"),
            "groups": audit.get("groups"),
            "candidates": audit.get("candidates"),
        }, ensure_ascii=False, indent=2))
        return

    if args.action == "build":
        _clear_version(args.version)
        audit = build_alias_audit()
        saved = save_display_groups(
            {"groups": audit.get("groups", []), "candidates": []}, args.version)
        print(json.dumps({
            "ok": True, "version": args.version, "saved_rows": saved,
            "summary": _summary(audit.get("groups", [])),
        }, ensure_ascii=False, indent=2))
        return

    if args.action == "confirm":
        conf_path = Path(args.confirm_file)
        conf = json.loads(conf_path.read_text(encoding="utf-8"))
        version = conf.get("version") or args.version
        audit = build_alias_audit()
        confirmed = []
        missing = []
        for a_name, b_name in conf.get("confirmed", []):
            p = _find_pair(a_name, b_name, audit)
            if p:
                confirmed.append(p)
            else:
                missing.append([a_name, b_name])
        groups = apply_confirmations(audit, confirmed)
        _clear_version(version)
        saved = save_display_groups(
            {"groups": groups, "candidates": []}, version)
        print(json.dumps({
            "ok": True, "version": version, "confirmed": len(confirmed),
            "missing": missing, "saved_rows": saved, "summary": _summary(groups),
        }, ensure_ascii=False, indent=2))
        return

    result = build_topn_overlap_audit()
    print(json.dumps({
        "ok": result.get("ok"), "summary": result.get("summary"),
        "by_date": result.get("by_date"),
    }, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
