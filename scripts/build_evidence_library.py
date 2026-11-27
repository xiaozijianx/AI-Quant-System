# -*- coding: utf-8 -*-
"""第一层证据字典构建入口; 只读."""
import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from services.rotation_eval.evidence_library import build  # noqa: E402


def main() -> None:
    parser = argparse.ArgumentParser(description="状态条件证据字典")
    parser.add_argument("--start", default="2026-01-26")
    parser.add_argument("--end", default="2026-11-16")
    parser.add_argument("--report", default="data/evidence_library.json")
    args = parser.parse_args()

    res = build(args.start, args.end)
    path = ROOT / args.report
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(res, ensure_ascii=False, indent=2, default=str),
                    encoding="utf-8")

    print(f"证据字典: {args.start} ~ {args.end}, rows={res.get('rows')}")
    for key, row in (res.get("registry") or {}).items():
        if not isinstance(row, dict):
            continue
        print(f"\n[{key}] {row.get('target')} base={row.get('base_rate')} "
              f"adopted={row.get('adopted_count')} "
              f"stages_with_evidence={row.get('stages_with_evidence')}")
        for stage, item in (row.get("stages") or {}).items():
            if not item.get("adopted"):
                continue
            for f in item["adopted"]:
                s = item["features"][f]
                print(f"  {stage:<10}{f:<20} rows={s['rows']:<6}"
                      f" base={s['base_rate']:<7} best={s['best']:<7}"
                      f" lift={s['lift']:<5} {s['direction']} "
                      f"mono={s['monotonic']} halves={s['halves']}")
    val = res.get("composite_validation") or {}
    for key, item in val.items():
        print(f"\n[组合验证] {key} base={item.get('base_rate')} "
              f"top={item.get('top_rate')} lift={item.get('top_lift')} "
              f"halves={item.get('halves')}")


if __name__ == "__main__":
    main()
