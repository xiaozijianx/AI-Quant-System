# -*- coding: utf-8 -*-
"""One-off real dual-profile (616 + 624) compare through worker SSE."""
from __future__ import annotations

import asyncio
import json
import sys
import time
from pathlib import Path

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from services.pa_analysis import compare


def parse(chunk: str) -> tuple[str, dict]:
    event = ""
    data = ""
    for block in chunk.strip().split("\n\n"):
        for line in block.splitlines():
            if line.startswith("event:"):
                event = line[6:].strip()
            elif line.startswith("data:"):
                data = line[5:].strip()
    try:
        payload = json.loads(data) if data else {}
    except Exception:
        payload = {"raw": data}
    return event, payload


async def main() -> None:
    started = time.time()
    session = compare.create_session(
        "000001.SZ",
        "1d",
        bars=20,
        stance="balanced",
        alignment="native",
        profile_ids=["616", "624"],
    )
    print("SESSION", session.compare_id, "alignment", session.alignment, flush=True)
    counts: dict[str, int] = {}
    async for chunk in compare.stream(session):
        event, payload = parse(chunk)
        if event in ("reasoning", "content"):
            counts[event] = counts.get(event, 0) + 1
            continue
        if event == "event":
            print("EVENT", payload.get("profile"), payload.get("name"), flush=True)
            continue
        if event == "result":
            view = payload.get("view") or {}
            s1 = view.get("stage1") or {}
            s2 = view.get("stage2") or {}
            print(
                "RESULT", payload.get("profile"),
                "cycle", s1.get("cycle_position"), "dir", s1.get("direction"),
                "gate", s1.get("gate_result"),
                "order", s2.get("order_type"), "terminal", (s2.get("terminal") or {}).get("outcome"),
                flush=True,
            )
            continue
        if event == "error":
            print("ERROR", payload, flush=True)
            continue
        if event == "profile":
            print("PROFILE_DONE", payload.get("profile"), payload.get("status"), flush=True)
            continue
        if event == "done":
            print("DONE", json.dumps(payload, ensure_ascii=False)[:4000], flush=True)
            continue
        if event == "start":
            print("START", payload.get("compare_id"), payload.get("frame_id"), flush=True)
    print("STREAM_COUNTS", counts, "elapsed", round(time.time() - started, 1), flush=True)


if __name__ == "__main__":
    asyncio.run(main())
