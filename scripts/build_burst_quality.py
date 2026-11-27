# -*- coding: utf-8 -*-
"""Q5b 爆发质量影子信号构建入口."""
import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from services.rotation_hub.burst_quality import build, ensure_registry  # noqa: E402


def main() -> None:
    parser = argparse.ArgumentParser(description="Q5b 爆发质量")
    parser.add_argument("--start", default="2026-04-22")
    parser.add_argument("--end", default="2026-11-16")
    args = parser.parse_args()

    ensure_registry()
    res = build(args.start, args.end)
    print(json.dumps(res, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
