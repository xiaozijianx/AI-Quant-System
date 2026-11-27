# -*- coding: utf-8 -*-
"""R4.7 A7: 口径路由静态审计.

扫描生产/评估代码中的旧口径表名硬编码, 区分“必须改”与“有意保留”。
"""
from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Dict, List

ROOT = Path(__file__).resolve().parent.parent
SCAN_DIRS = ("services", "routes", "scripts", "agent_config/skills/concept-rotation/scripts")

PATTERNS = {
    "rotation_v2": re.compile(r"trade_concept_rotation_daily(?![_a-zA-Z])"),
    "state_v2": re.compile(r"trade_rotation_state_daily(?![_a-zA-Z])"),
    "index_v2": re.compile(r"concept_daily_corrected_v2(?![_a-zA-Z])"),
    "event_v3": re.compile(r"evt_v3(?![_a-zA-Z])"),
}
# 有意保留旧口径的文件与原因
ALLOW = {
    "services/rotation/table_router.py": "路由定义与回滚分支",
    "services/rotation_hub/shadow_v3.py": "v2/v3 影子对照",
    "services/rotation_state/state_v2.py": "v2 状态影子表",
    "services/rotation_state/store.py": "内部 replace 回滚",
    "services/rotation_state/concept_snapshot.py": "内部 replace 回滚",
    "services/rotation/rotation_store.py": "内部 replace 回滚",
    "services/rotation/dimension.py": "维度默认表名, 由 worker 覆盖",
    "services/rotation/rotation_core.py": "指数表名映射定义",
    "scripts/audit_table_routing.py": "审计规则自身",
    "scripts/run_m6_projection_eval.py": "历史评估脚本",
    "scripts/build_state_v2_shadow.py": "v2 影子构建",
    "scripts/run_event_validation.py": "事件版本参数说明",
    "scripts/build_concept_index_corrected.py": "civ2 schema 选择",
}
# 注释/docstring 中的旧表述不算代码问题, 但需要更新; 单独标记
OUT = ROOT / "data" / "r4_7_table_routing_audit.json"


def _skip_line(text: str, pattern_key: str) -> bool:
    stripped = text.strip()
    if pattern_key == "event_v3" and ("evt_v3_approx" in stripped or "version" in stripped):
        return True
    return False


def main() -> None:
    items: List[Dict[str, object]] = []
    for d in SCAN_DIRS:
        base = ROOT / d
        if not base.exists():
            continue
        for p in sorted(base.rglob("*.py")):
            rel = str(p.relative_to(ROOT)).replace("\\", "/")
            if "__pycache__" in rel:
                continue
            for i, line in enumerate(p.read_text(encoding="utf-8", errors="ignore").splitlines(), 1):
                for key, pat in PATTERNS.items():
                    if not pat.search(line):
                        continue
                    if _skip_line(line, key):
                        continue
                    reason = ALLOW.get(rel)
                    items.append({
                        "file": rel, "line": i, "kind": key,
                        "text": line.strip()[:160],
                        "status": "allow" if reason else "review",
                        "reason": reason,
                    })
    review = [x for x in items if x["status"] == "review"]
    allow = [x for x in items if x["status"] == "allow"]
    OUT.parent.mkdir(parents=True, exist_ok=True)
    OUT.write_text(json.dumps({
        "version": "r4_7_a7_table_routing_audit",
        "scanned_dirs": list(SCAN_DIRS),
        "review_count": len(review),
        "allow_count": len(allow),
        "review": review,
        "allow": allow,
    }, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps({"review": len(review), "allow": len(allow), "report": str(OUT)},
                     ensure_ascii=False, indent=2))
    for x in review:
        print(f"[review] {x['file']}:{x['line']} {x['text']}")


if __name__ == "__main__":
    main()
