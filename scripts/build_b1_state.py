# -*- coding: utf-8 -*-
"""回填 B1 复合状态表.

用法:
    python scripts/build_b1_state.py --start 2026-01-26 --end 2026-11-17
"""
from __future__ import annotations

import argparse
import json
import sys
from datetime import date
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from services.rotation_state.define_b1 import persist_b1


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--start", default="2026-01-26")
    ap.add_argument("--end", default=date.today().isoformat())
    args = ap.parse_args()
    out = persist_b1(args.start, args.end)
    print(json.dumps(out, ensure_ascii=False, indent=1))


if __name__ == "__main__":
    main()
