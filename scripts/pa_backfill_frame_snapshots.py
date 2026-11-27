# -*- coding: utf-8 -*-
"""为已有记录补一份 K 线旁车快照（``records/frames/<record_id>.json``）。

新记录在分析落盘时自动写快照；这个脚本只处理**存量**记录：按记录里的
``symbol / timeframe / bar_count`` + 交易日（``as_of`` 或记录时间戳的日期）
重建一帧并固化，之后页面打开记录就从「按 as_of 重算」升级为「读固化的快照」。

诚实性约束：这类快照是**事后重建**的，不是分析当时的内存帧，所以写
``backfilled=true``，页面会明确标注「事后按某日重建并固化，不是当时的内存帧」。
复权口径没变的前提下，它与当时的图应当一致；口径变了则以快照里的来源为准。

用法::

    python -B scripts/pa_backfill_frame_snapshots.py --profile 624 --limit 20
    python -B scripts/pa_backfill_frame_snapshots.py --record-id 2026-11-12_19-46-06_601869.SH_1d
    python -B scripts/pa_backfill_frame_snapshots.py --dry-run --limit 5
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from services.pa_analysis import datafeed, frame_snapshot, profiles  # noqa: E402
from services.pa_analysis.runner_reports import load_validation_sidecar  # noqa: E402


def _record_axis(data: dict, record_id: str, records_dir: Path) -> tuple[str, str, int, str]:
    """从记录里取 (symbol, timeframe, bars, as_of)；缺字段就返回空串让调用方跳过。"""
    meta = data.get("meta") or {}
    s1 = data.get("stage1_diagnosis") or {}
    kline = data.get("kline_data") or []
    symbol = str(meta.get("symbol") or data.get("symbol") or "")
    timeframe = str(meta.get("timeframe") or s1.get("timeframe") or "1d")
    try:
        bars = int(meta.get("bar_count") or len(kline) or 0)
    except (TypeError, ValueError):
        bars = len(kline)
    as_of = str(data.get("_as_of") or "").strip()[:10]
    if not as_of:
        sidecar = load_validation_sidecar(records_dir, record_id) or {}
        as_of = str(sidecar.get("as_of") or "").strip()[:10]
    if not as_of:
        stamp = str(meta.get("timestamp_local_iso") or "")
        as_of = stamp[:10]
    return symbol, timeframe, bars, as_of


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="为已有分析记录补 K 线旁车快照")
    ap.add_argument("--profile", default="624", help="分析版本（决定记录目录），默认 624")
    ap.add_argument("--record-id", action="append", default=[], help="只处理指定记录，可重复")
    ap.add_argument("--limit", type=int, default=0, help="最多处理多少条（0 = 全部）")
    ap.add_argument("--force", action="store_true", help="已有快照也重建覆盖")
    ap.add_argument("--dry-run", action="store_true", help="只打印计划，不写文件")
    ap.add_argument(
        "--no-qmt",
        action="store_true",
        help="只走 PostgreSQL（分钟线因此会直接失败而不是卡在 miniQMT 连接上）",
    )
    args = ap.parse_args(argv)

    if args.no_qmt:
        def _no_qmt(*_a, **_k):
            raise datafeed.DataFeedError("回填跳过 miniQMT（--no-qmt）")

        datafeed.load_bars_from_qmt = _no_qmt  # type: ignore[assignment]

    spec = profiles.get_profile(args.profile)
    records_dir = Path(spec.records_dir)
    if not records_dir.exists():
        print(f"记录目录不存在：{records_dir}")
        return 2

    if args.record_id:
        paths = [records_dir / f"{rid}.json" for rid in args.record_id]
    else:
        paths = sorted(records_dir.glob("*.json"), key=lambda p: p.stat().st_mtime, reverse=True)
    if args.limit and args.limit > 0:
        paths = paths[: args.limit]

    done = skipped = failed = reused = 0
    # 同一 (symbol, timeframe, bars, as_of) 只建一次：存量记录里同一标的同一日会重复分析多次，
    # 逐条重建既慢又会把同一帧重复算 N 遍
    by_axis: dict[tuple[str, str, int, str], dict] = {}
    for path in paths:
        if not path.exists():
            print(f"[缺文件] {path.name}")
            failed += 1
            continue
        rid = path.stem
        already = frame_snapshot.snapshot_path(records_dir, rid).exists()
        if already and not args.force:
            skipped += 1
            continue
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except Exception as exc:  # noqa: BLE001
            print(f"[坏记录] {rid}: {exc}")
            failed += 1
            continue
        symbol, timeframe, bars, as_of = _record_axis(data, rid, records_dir)
        if not symbol or not as_of or bars <= 0:
            print(f"[跳过] {rid}: symbol={symbol or '-'} as_of={as_of or '-'} bars={bars}")
            skipped += 1
            continue
        print(f"[重建] {rid}  {symbol} {timeframe} {bars} 根  as_of={as_of}")
        if args.dry_run:
            done += 1
            continue
        axis = (symbol, timeframe, bars, as_of)
        cached = by_axis.get(axis)
        if cached is not None:
            # 同轴复用已建好的那一帧：只改 record_id 落盘
            payload = dict(cached)
            payload["record_id"] = rid
            target = frame_snapshot.snapshot_path(records_dir, rid)
            try:
                tmp = target.with_suffix(".json.tmp")
                tmp.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
                tmp.replace(target)
            except Exception as exc:  # noqa: BLE001
                print(f"  [失败] 复用写盘：{exc}")
                failed += 1
                continue
            done += 1
            reused += 1
            print(f"  [复用] {target.relative_to(records_dir)}")
            continue
        try:
            frame = datafeed.build_frame(symbol, timeframe, bars, as_of=as_of, enforce_block=False)
        except Exception as exc:  # noqa: BLE001 —— 单条失败不阻断整批
            print(f"  [失败] {type(exc).__name__}: {exc}")
            failed += 1
            continue
        saved = frame_snapshot.save(
            records_dir,
            rid,
            frame,
            as_of=as_of,
            backfilled=True,
        )
        if saved is None:
            failed += 1
            print("  [失败] 快照未写入（帧里没有 K 线？）")
        else:
            done += 1
            payload = frame_snapshot.load(records_dir, rid)
            if payload:
                by_axis[axis] = payload
            print(f"  [完成] {saved.relative_to(records_dir)}")

    print(
        f"\n完成 {done} 条（其中复用同轴 {reused} 条），跳过 {skipped} 条，失败 {failed} 条"
        + ("（dry-run，未写文件）" if args.dry_run else "")
    )
    return 0 if failed == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
