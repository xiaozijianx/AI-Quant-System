# -*- coding: utf-8 -*-
"""P0 隔离 spike：同一帧分别喂给 6.16 / 6.24 的 worker，验证互不污染。

运行：
    python scripts/pa_profile_spike.py

验收（对应 docs/PA双版本并排-阶段计划.md 第 2 节）：
- 两个 worker 都返回 ok=true；
- package_file 分别落在各自 vendor 树；
- 两者 frame_sha256 相同；
- 两者 prompt_sha256 不同；
- 616 has_extra_gate=false，624=true；
- 616 prompt_dir 指向 6.16 的 prompt_engineering，624 指向 services/pa_analysis/prompts。

说明：6.16 已落位到 `services/pa_analysis/vendor_616/pa_agent`，prompts 在同级
`prompts_616/`；本脚本验证两套同名包在各自子进程里互不污染。
"""
from __future__ import annotations

import json
import math
import os
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path

_HERE = Path(__file__).resolve().parent
_SERVICE = _HERE.parent / "services" / "pa_analysis"
_CASE_ROOT = _HERE.parent

# 让 `import profiles` 命中 services/pa_analysis，而不是执行包的 __init__。
sys.path.insert(0, str(_SERVICE))
import profiles  # noqa: E402

WORKER = _SERVICE / "profile_worker.py"
BAR_COUNT = 120
BASE_TS = 1_735_689_600_000  # 2025-01-01T00:00:00Z
DAY_MS = 86_400_000


def _canonical(obj: object) -> str:
    return json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def build_synthetic_frame() -> dict:
    """构造 120 根日线，bars[0]=最新（seq=1），与上游 frame 约定一致。"""
    chronological: list[dict] = []
    for i in range(BAR_COUNT):
        close = 100.0 + i * 0.15 + math.sin(i / 7.0) * 2.0
        open_ = close - 0.35 + math.sin(i / 3.0) * 0.25
        high = max(open_, close) + 0.55
        low = min(open_, close) - 0.55
        volume = 1_000_000 + i * 1_500
        chronological.append(
            {
                "ts_open": BASE_TS + i * DAY_MS,
                "open": round(open_, 3),
                "high": round(high, 3),
                "low": round(low, 3),
                "close": round(close, 3),
                "volume": float(volume),
                "amount": float(volume * close),
                "pct_chg": round((close - open_) / open_ * 100.0, 3),
                "closed": True,
            }
        )

    bars: list[dict] = []
    ema20: list[float] = []
    atr14: list[float] = []
    for seq, bar in enumerate(reversed(chronological), start=1):
        bars.append({"seq": seq, **bar})
        ema20.append(round(bar["close"] * 0.985, 3))
        atr14.append(round(1.0 + (seq % 7) * 0.12, 3))

    return {
        "symbol": "000001.SZ",
        "timeframe": "1d",
        "bars": bars,
        "indicators": {"ema20": ema20, "atr14": atr14},
        "snapshot_ts_local_ms": BASE_TS + BAR_COUNT * DAY_MS,
    }


def _run_worker(spec: profiles.ProfileSpec, frame: dict, timeout: int = 240) -> dict:
    request = {
        "request_id": f"spike-{spec.id}-{int(time.time() * 1000)}",
        "profile": spec.id,
        "frame": frame,
        "options": {"build_prompts": True},
    }
    payload = json.dumps(request, ensure_ascii=False)
    cmd = [
        sys.executable,
        "-X",
        "utf8",
        str(WORKER),
        "--vendor",
        str(spec.vendor_dir),
        "--prompts",
        str(spec.prompt_dir),
        "--profile",
        spec.id,
    ]
    env = os.environ.copy()
    env.pop("PYTHONPATH", None)
    env["PYTHONIOENCODING"] = "utf-8"
    started = time.perf_counter()

    try:
        proc = subprocess.run(
            cmd,
            input=payload,
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=timeout,
            cwd=str(_CASE_ROOT),
            env=env,
        )
        stdout, stderr, code = proc.stdout, proc.stderr, proc.returncode
    except OSError:
        # 沙箱禁止匿名管道时，退回临时文件（Windows 下更稳）。
        tmp = Path(tempfile.mkdtemp(prefix=f"pa_spike_{spec.id}_"))
        req_file = tmp / "request.json"
        out_file = tmp / "stdout.txt"
        err_file = tmp / "stderr.txt"
        req_file.write_text(payload, encoding="utf-8")
        with req_file.open("r", encoding="utf-8") as fin, out_file.open("w", encoding="utf-8") as fout, err_file.open("w", encoding="utf-8") as ferr:
            proc = subprocess.run(cmd, stdin=fin, stdout=fout, stderr=ferr, timeout=timeout, cwd=str(_CASE_ROOT), env=env)
        stdout = out_file.read_text(encoding="utf-8", errors="replace")
        stderr = err_file.read_text(encoding="utf-8", errors="replace")
        code = proc.returncode

    elapsed_ms = round((time.perf_counter() - started) * 1000, 1)
    last_line = ""
    for line in reversed(stdout.splitlines()):
        if line.strip():
            last_line = line.strip()
            break
    try:
        response = json.loads(last_line) if last_line else {}
    except json.JSONDecodeError as exc:
        response = {"ok": False, "error": f"stdout 不是 JSON: {exc}", "raw": stdout[-2000:]}

    response["_returncode"] = code
    response["_elapsed_ms"] = elapsed_ms
    response["_stderr_tail"] = stderr[-2000:]
    response["_stdout_tail"] = stdout[-2000:]
    return response


def _check(name: str, passed: bool, detail: object = "") -> dict:
    return {"name": name, "pass": bool(passed), "detail": detail}


def main() -> int:
    frame = build_synthetic_frame()
    frame_hash = __import__("hashlib").sha256(_canonical(frame).encode("utf-8")).hexdigest()
    results: dict[str, dict] = {}
    checks: list[dict] = []

    for pid in ("616", "624"):
        spec = profiles.get_profile(pid)
        results[pid] = _run_worker(spec, frame)
        checks.append(_check(f"{pid}_ok", results[pid].get("ok") is True, results[pid].get("error", "")))

    r616, r624 = results.get("616", {}), results.get("624", {})
    pkg616 = str(r616.get("package_file", ""))
    pkg624 = str(r624.get("package_file", ""))

    checks += [
        _check("frame_same", r616.get("frame_sha256") == r624.get("frame_sha256") == frame_hash, {"wire": frame_hash, "616": r616.get("frame_sha256"), "624": r624.get("frame_sha256")}),
        _check("prompt_diff", bool(r616.get("prompt_sha256")) and r616.get("prompt_sha256") != r624.get("prompt_sha256"), {"616": r616.get("prompt_sha256"), "624": r624.get("prompt_sha256")}),
        _check("package_616_vendor", "services\\pa_analysis\\vendor_616\\pa_agent" in pkg616, pkg616),
        _check("package_624_vendor", "services\\pa_analysis\\vendor\\pa_agent" in pkg624, pkg624),
        _check("extra_gate_616_false", r616.get("capabilities", {}).get("extra_gate") is False, r616.get("capabilities")),
        _check("extra_gate_624_true", r624.get("capabilities", {}).get("extra_gate") is True, r624.get("capabilities")),
        _check("prompt_dir_616", str(r616.get("prompt_dir", "")).endswith("pa_analysis\\prompts_616"), r616.get("prompt_dir")),
        _check("prompt_dir_624", str(r624.get("prompt_dir", "")).endswith("pa_analysis\\prompts"), r624.get("prompt_dir")),
        _check("experience_616_3", r616.get("settings", {}).get("experience_max_entries") == 3, r616.get("settings")),
        _check("experience_624_0", r624.get("settings", {}).get("experience_max_entries") == 0, r624.get("settings")),
        _check("effort_616_max", r616.get("settings", {}).get("reasoning_effort") == "max", r616.get("settings")),
        _check("effort_624_high", r624.get("settings", {}).get("reasoning_effort") == "high", r624.get("settings")),
        _check("prompt_chars_616", int(r616.get("prompt_chars") or 0) > 10_000, r616.get("prompt_chars")),
        _check("prompt_chars_624", int(r624.get("prompt_chars") or 0) > 10_000, r624.get("prompt_chars")),
    ]

    ok = all(c["pass"] for c in checks)
    report = {
        "ok": ok,
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "frame_sha256": frame_hash,
        "profiles": results,
        "checks": checks,
    }

    # 沙箱内 Python 不能写 %TEMP%（会被 DSH 拒绝）；默认落到会话工作区根目录。
    out_dir = Path(os.environ.get("PA_SPIKE_OUT", r"E:\jikeAI\code\pa_profile_spike_out"))
    out_dir.mkdir(parents=True, exist_ok=True)
    out_file = out_dir / "result.json"
    out_file.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")

    print(json.dumps({"ok": ok, "checks": checks, "result_file": str(out_file)}, ensure_ascii=False, indent=2))
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
