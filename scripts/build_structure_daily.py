# -*- coding: utf-8 -*-
"""Q5b 涨停结构重建入口: 按 E(t) 重算并校验覆盖."""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from services.rotation_hub.structure import build, validate  # noqa: E402


def main() -> None:
    parser = argparse.ArgumentParser(description="Q5b 涨停结构重建")
    parser.add_argument("--start", default="2026-01-26")
    parser.add_argument("--end", default="2026-11-16")
    parser.add_argument("--report", default="data/q5b_structure_validation.json")
    parser.add_argument("--no-validate", action="store_true",
                        help="只重建不校验")
    args = parser.parse_args()

    res = build(args.start, args.end)
    print(json.dumps(res, ensure_ascii=False, indent=2))
    if args.no_validate or not res.get("ok"):
        return
    rep = validate(args.start, args.end)
    path = ROOT / args.report
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(rep, ensure_ascii=False, indent=2),
                    encoding="utf-8")
    print(json.dumps(rep, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
