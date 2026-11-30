# -*- coding: utf-8 -*-
"""离线检验：把历史记录的模型输出重新过一遍校验器，比较 coherence 开 / 关。

为什么要这一步：在线 A/B 里，如果 coherence 一次都没触发重试，那两次的差异只是
模型抽样噪声，量不出「严格校验的代价」。这里做的是**确定性**测量——
同一批真实输出，分别用两套校验规则判定，看有多少条会从「通过」变成「不通过」。
不通过的条数 × 重试成本 = 开严格校验的真实代价。

用法：
    python scripts/pa_coherence_audit.py [--limit 200]
"""
from __future__ import annotations

import argparse
import json
import sys
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

RECORDS = ROOT / "services" / "pa_analysis" / "records"
OUT = ROOT / "outputs" / "pa_coherence" / "audit.json"


def _settings(coherence: bool):
    from services.pa_analysis.provider import build_settings

    s = build_settings(None, coherence_checks=coherence)
    return s


def _frame(raw: dict):
    from pa_agent.data.base import KlineBar  # type: ignore[import-not-found]
    from pa_agent.data.snapshot import build_analysis_frame  # type: ignore[import-not-found]

    meta = raw.get("meta") or {}
    bars = []
    for row in raw.get("kline_data") or []:
        bars.append(
            KlineBar(
                seq=int(row.get("seq", 0)),
                ts_open=int(row.get("ts_open", 0)),
                open=float(row.get("open", 0)),
                high=float(row.get("high", 0)),
                low=float(row.get("low", 0)),
                close=float(row.get("close", 0)),
                volume=float(row.get("volume", 0) or 0),
                amount=float(row.get("amount", 0) or 0),
                pct_chg=row.get("pct_chg"),
                closed=bool(row.get("closed", True)),
            )
        )
    return build_analysis_frame(
        bars,
        len(bars),
        str(meta.get("symbol", "")),
        str(meta.get("timeframe", "1d")),
    )


def _judge(validator, stage, raw_text, *, frame, stage1_json, stance):
    res = validator.validate(
        stage,
        raw_text,
        decision_stance=stance,
        kline_frame=frame,
        stage1_json=stage1_json,
        incremental_new_bar_count=0,
    )
    ok = getattr(res, "ok", None)
    if ok is None:
        ok = res.__class__.__name__ == "Ok"
    if ok:
        return True, []
    errs = getattr(res, "errors", None) or []
    msgs = [str(e)[:120] for e in errs] if isinstance(errs, list) else [str(errs)[:120]]
    if not msgs:
        msgs = [str(getattr(res, "message", res))[:120]]
    return False, msgs


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--limit", type=int, default=300)
    args = ap.parse_args()

    import services.pa_analysis  # noqa: F401  —— 导入即把 vendor 塞进 sys.path

    from pa_agent.ai.json_validator import JsonValidator  # type: ignore[import-not-found]

    files = sorted(RECORDS.glob("*.json"), key=lambda p: p.stat().st_mtime, reverse=True)[: args.limit]
    rows = []
    for path in files:
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001
            continue
        s1_resp = ((raw.get("stage1_response") or {}).get("content") or "").strip()
        s2_resp = ((raw.get("stage2_response") or {}).get("content") or "").strip()
        if not s1_resp or not (raw.get("kline_data") or []):
            continue
        rec = {"record": path.stem, "stage1": {}, "stage2": {}}
        try:
            frame = _frame(raw)
        except Exception as exc:  # noqa: BLE001
            rec["error"] = f"帧复原失败: {exc}"
            rows.append(rec)
            continue
        stance = str((raw.get("meta") or {}).get("decision_stance") or "balanced")
        stage1_json = raw.get("stage1_diagnosis") or {}

        for label, coherence in (("off", False), ("on", True)):
            v = JsonValidator(_settings(coherence).validation)
            ok1, err1 = _judge(v, "stage1", s1_resp, frame=frame, stage1_json=None, stance=stance)
            rec["stage1"][label] = {"ok": ok1, "errs": err1}
            if s2_resp and stage1_json:
                ok2, err2 = _judge(
                    v, "stage2", s2_resp, frame=frame, stage1_json=stage1_json, stance=stance
                )
                rec["stage2"][label] = {"ok": ok2, "errs": err2}
        rows.append(rec)

    # 汇总
    only_on_fail = Counter()
    total = 0
    both_pass = 0
    fails_off = 0
    fails_on = 0
    for rec in rows:
        for stage in ("stage1", "stage2"):
            d = rec.get(stage) or {}
            if not d:
                continue
            total += 1
            off = d.get("off", {}).get("ok")
            on = d.get("on", {}).get("ok")
            if off is None or on is None:
                continue
            if off and on:
                both_pass += 1
            if not off:
                fails_off += 1
            if not on:
                fails_on += 1
            if off and not on:
                for msg in d["on"].get("errs", []):
                    only_on_fail[msg.split(":")[0][:40]] += 1

    summary = {
        "records": len(rows),
        "stage_outputs": total,
        "both_pass": both_pass,
        "fail_off": fails_off,
        "fail_on": fails_on,
        "fail_only_because_strict": sum(only_on_fail.values()),
        "by_prefix": dict(only_on_fail),
    }
    OUT.parent.mkdir(parents=True, exist_ok=True)
    OUT.write_text(json.dumps({"summary": summary, "rows": rows}, ensure_ascii=False, indent=2), encoding="utf-8")

    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
