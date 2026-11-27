# -*- coding: utf-8 -*-
"""记录内的 K 线快照（回看用「当时那一帧」，不依赖当日重算）。

每次分析落盘后，把**喂给模型的那一帧**额外存成旁车文件
``records/frames/<record_id>.json``：K 线（含涨跌停/停牌状态）、帧摘要
（来源、复权、缺口、质检）、涨跌停参考价。

为什么单独存而不塞进记录 JSON：
- 记录由上游 ``pa_agent`` 写入，字段结构被回放/续跑/对账脚本共用，
  加字段会污染上游契约；旁车文件与记录同生共死，读不到就回落到
  按 ``as_of`` 当日重算（旧记录的兼容路径）。
- 记录单条可达 1MB，快照约几十 KB，分开存也便于按需清理。

只影响「回看」的展示：分析本身仍然只读最新已收盘 K 线。
"""
from __future__ import annotations

import json
import logging
import os
from datetime import datetime
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

VERSION = 1
DIR_NAME = "frames"


def snapshot_path(records_dir: Path | str, record_id: str) -> Path:
    """旁车文件位置；``record_id`` 为空时抛 ValueError（由调用方兜住）。"""
    rid = str(record_id or "").strip()
    if not rid:
        raise ValueError("record_id 为空")
    return Path(records_dir) / DIR_NAME / f"{rid}.json"


def save(
    records_dir: Path | str,
    record_id: str,
    frame: Any,
    *,
    as_of: str = "",
    snapshot_id: str = "",
    backfilled: bool = False,
) -> Path | None:
    """把一帧行情写成旁车快照；任何异常都只记日志，不影响分析结果。

    ``backfilled=True`` 表示这不是「分析当时的原帧」，而是事后按 ``as_of``
    用当前数据源重建后固化的——页面必须把这两种来源说清楚，不能误导回看。
    """
    rid = str(record_id or "").strip()
    if not rid or frame is None:
        return None
    try:
        from .web_frame import candles_payload, frame_limits, frame_summary

        summary = frame_summary(frame)
        payload = {
            "version": VERSION,
            "record_id": rid,
            "symbol": summary.get("symbol") or getattr(frame, "symbol", ""),
            "timeframe": summary.get("timeframe") or getattr(frame, "timeframe", ""),
            "bars": summary.get("bar_count") or len(getattr(frame, "bars", []) or []),
            "as_of": str(as_of or "").strip()[:10],
            "snapshot_id": str(snapshot_id or ""),
            "saved_at": datetime.now().astimezone().isoformat(timespec="seconds"),
            "backfilled": bool(backfilled),
            "summary": summary,
            "limits": frame_limits(frame),
            "candles": candles_payload(frame),
        }
        if not payload["candles"]:
            # 没有 K 线的「快照」对回看没有意义，宁可让前端回落 as_of 重算
            logger.debug("K 线快照跳过：%s 的帧没有任何 K 线", rid)
            return None
        path = snapshot_path(records_dir, rid)
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(path.name + ".tmp")
        tmp.write_text(
            json.dumps(payload, ensure_ascii=False, separators=(",", ":")),
            encoding="utf-8",
        )
        os.replace(tmp, path)
        return path
    except Exception as exc:  # noqa: BLE001 —— 快照只是加速回看，不能阻断分析
        logger.warning("K 线快照写入失败（回看会退回按 as_of 重算）：%s", exc)
        return None


def load(records_dir: Path | str, record_id: str) -> dict[str, Any] | None:
    """读旁车快照；不存在/损坏返回 None（调用方走兼容路径）。"""
    try:
        path = snapshot_path(records_dir, record_id)
    except ValueError:
        return None
    if not path.exists():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except Exception as exc:  # noqa: BLE001
        logger.warning("K 线快照读取失败，改为按 as_of 重算：%s", exc)
        return None
    if not isinstance(data, dict) or not data.get("candles"):
        return None
    return data


def loads(records_dir: Path | str, record_id: str, *, with_candles: bool = True) -> dict[str, Any] | None:
    """同 :func:`load`，可用于只要摘要不要 K 线列表的场景。"""
    data = load(records_dir, record_id)
    if data is None or with_candles:
        return data
    meta = {k: v for k, v in data.items() if k != "candles"}
    meta["candle_count"] = len(data.get("candles") or [])
    return meta
