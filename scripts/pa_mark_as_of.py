"""给「历史视角」记录补打 as_of 标记（隐性债清理，2026-11-09）。

背景
----
回放 / 稳定性对照 / coherence A/B 这些脚本会用 ``build_frame(..., as_of=某交易日)``
重建「那一天收盘时」的帧跑分析，产出的记录照样落在 ``services/pa_analysis/records/``。
问题：上游 ``find_latest_successful_record`` 只按 symbol+timeframe 取最新一条做增量
基线——这类记录一旦成为最新，下一次增量就会拿到几个月前的锚点，把「当时的判断」
当成「当下的判断」复用。

本脚本做的事
------------
按「记录创建日期」与「K1 开盘日期」之间**隔了几个交易日**判断：正常分析永远用
最新收盘的那根 K 线，中间不该有交易日；隔了 ≥2 个交易日，就是按历史帧跑的。
命中者写旁车 ``records/validation/<record_id>.json`` 的 ``as_of`` 字段
（与运行时写入的标记同一位置，``runner._is_historical`` 读的就是它）。

用法
----
    python scripts/pa_mark_as_of.py            # 只报告，不写文件（默认）
    python scripts/pa_mark_as_of.py --apply    # 真正写旁车

不调用任何大模型。
"""
from __future__ import annotations

import argparse
import json
import sys
from datetime import date, datetime, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from services.pa_analysis import trading_calendar  # noqa: E402

RECORDS_DIR = ROOT / "services" / "pa_analysis" / "records"
MIN_GAP_DAYS = 2  # 中间隔了 ≥2 个交易日 → 判为历史视角


def _k1_date(raw: dict) -> date | None:
    """记录里**最新**一根 K 线的日期。

    落盘的 ``kline_data`` 是「新 → 旧」顺序（[0] 就是 K1），这里取 ``max(ts_open)``
    只是不依赖顺序假设——两种写法等价。
    """
    bars = raw.get("kline_data") or []
    stamps: list[float] = []
    for bar in bars:
        try:
            stamps.append(float(bar["ts_open"]))
        except (KeyError, TypeError, ValueError):
            continue
    if not stamps:
        return None
    return datetime.utcfromtimestamp(max(stamps) / 1000.0).date()


def _record_date(raw: dict) -> date | None:
    iso = str((raw.get("meta") or {}).get("timestamp_local_iso") or "")
    if len(iso) >= 10:
        try:
            return date.fromisoformat(iso[:10])
        except ValueError:
            pass
    try:
        ts = float((raw.get("meta") or {}).get("timestamp_local_ms") or 0)
    except (TypeError, ValueError):
        return None
    if ts <= 0:
        return None
    return datetime.utcfromtimestamp(ts / 1000.0).date()


def _gap_days(k1: date, created: date) -> int:
    """K1 之后、创建日之前（不含两端）有几个交易日。"""
    if created <= k1:
        return 0
    try:
        days = trading_calendar.trading_days(k1 + timedelta(days=1), created)
    except Exception:  # noqa: BLE001  数据库不可用时不猜
        return 0
    return len(days)


def main() -> int:
    ap = argparse.ArgumentParser(description="给历史视角(as_of)记录补标记")
    ap.add_argument("--apply", action="store_true", help="真正写旁车（默认只报告）")
    ap.add_argument("--limit", type=int, default=0, help="只处理最近 N 条（0=全部）")
    args = ap.parse_args()

    files = sorted(
        RECORDS_DIR.glob("*.json"), key=lambda p: p.stat().st_mtime, reverse=True
    )
    if args.limit:
        files = files[: args.limit]

    total = marked = already = 0
    examples: list[tuple[str, str, str, int]] = []
    for path in files:
        total += 1
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001
            continue
        if raw.get("_as_of") or (raw.get("meta") or {}).get("as_of"):
            already += 1
            continue
        sidecar = RECORDS_DIR / "validation" / f"{path.stem}.json"
        if sidecar.exists():
            try:
                existing = json.loads(sidecar.read_text(encoding="utf-8"))
            except Exception:  # noqa: BLE001
                existing = {}
            if isinstance(existing, dict) and str(existing.get("as_of") or "").strip():
                already += 1
                continue
        else:
            existing = {}

        k1 = _k1_date(raw)
        created = _record_date(raw)
        if k1 is None or created is None:
            continue
        gap = _gap_days(k1, created)
        if gap < MIN_GAP_DAYS:
            continue

        marked += 1
        if len(examples) < 12:
            examples.append((path.stem, k1.isoformat(), created.isoformat(), gap))
        if args.apply:
            payload = dict(existing)
            payload["as_of"] = k1.isoformat()
            payload["backfilled"] = True
            payload["as_of_source"] = "pa_mark_as_of.py"
            payload.setdefault("passed", raw.get("exception") is None)
            sidecar.parent.mkdir(parents=True, exist_ok=True)
            sidecar.write_text(
                json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8"
            )

    print(f"扫描 {total} 条记录；已是历史视角 {already} 条；本应标记 {marked} 条")
    for rid, k1, created, gap in examples:
        print(f"  - {rid}: K1={k1} 创建={created} 间隔 {gap} 个交易日")
    if not args.apply:
        print("（默认只报告；加 --apply 才会写旁车）")
    else:
        print("已写入旁车 as_of 标记")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
