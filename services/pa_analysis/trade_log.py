"""下单机会落盘（P2-2）：CSV + K 线 PNG，可选自动通知。

上游在 GUI 的 ``_spawn_post_order_followup`` 里做两件事：
1. ``save_trade_record`` 写 ``trade_records/<symbol>_<tf>.csv`` 与最近 ≤50 根 K 线 PNG；
2. 若 ``has_order_opportunity``（限价/突破/市价且 confidence ≥ 阈值）则自动推飞书 / PushPlus。

本地复刻：
- 落盘默认开启（与上游一致），目录固定为项目根 ``trade_records/``；
- 自动通知默认关闭（本页原有“显式按钮触发”的安全口径不变），需要在
  ``agent_config/pa_trade_log.json`` 里显式打开 ``notify_enabled``；
- ``save_trade_record`` 仍复用 vendored ``pa_agent.records.trade_logger``，不重写逻辑；
- 6.16 也有 ``trade_logger``，但签名少 ``structure_flip_cooldown_bars``；这里按签名过滤，
  不把 6.24 的参数硬塞给 6.16。真正缺少模块时才返回 ``{ok: false, error: ...}``。
"""
from __future__ import annotations

import inspect
import json
import logging
from typing import Any

from . import data_paths

logger = logging.getLogger(__name__)

TRADE_DIR = data_paths.TRADE_RECORDS_DIR
CONFIG_PATH = data_paths.CONFIG_DIR / "pa_trade_log.json"

_ORDER_TYPES = {"限价单", "突破单", "市价单"}
_DEFAULTS: dict[str, Any] = {
    "enabled": True,
    "min_confidence": 40,
    "notify_enabled": False,
    "notify_channels": ["feishu"],
}


def load_config() -> dict[str, Any]:
    cfg = dict(_DEFAULTS)
    if not CONFIG_PATH.is_file():
        return cfg
    try:
        raw = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
    except Exception as exc:  # noqa: BLE001
        logger.warning("读取 %s 失败：%s", CONFIG_PATH, exc)
        return cfg
    if isinstance(raw, dict):
        for key in cfg:
            if key in raw:
                cfg[key] = raw[key]
    return cfg


def save_config(**updates: Any) -> dict[str, Any]:
    """更新交易记录/自动通知配置；只接受已知字段，原子落盘。"""
    cfg = load_config()
    for key in _DEFAULTS:
        if key in updates and updates[key] is not None:
            cfg[key] = updates[key]
    cfg["enabled"] = bool(cfg.get("enabled"))
    cfg["notify_enabled"] = bool(cfg.get("notify_enabled"))
    try:
        cfg["min_confidence"] = max(0, min(100, int(cfg.get("min_confidence") or 40)))
    except (TypeError, ValueError):
        cfg["min_confidence"] = 40
    channels = cfg.get("notify_channels") or ["feishu"]
    if isinstance(channels, str):
        channels = [channels]
    cfg["notify_channels"] = [str(c) for c in channels if str(c) in {"feishu", "pushplus"}] or ["feishu"]
    CONFIG_PATH.parent.mkdir(parents=True, exist_ok=True)
    tmp = CONFIG_PATH.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(CONFIG_PATH)
    return cfg


def _num(value: Any, default: float = 0.0) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _safe(text: str) -> str:
    return str(text or "").replace("/", "-").replace("\\", "-")


def _notify(raw: dict[str, Any], cfg: dict[str, Any]) -> list[dict[str, Any]]:
    if not cfg.get("notify_enabled"):
        return []
    channels = cfg.get("notify_channels") or ["feishu"]
    if isinstance(channels, str):
        channels = [channels]
    out: list[dict[str, Any]] = []
    try:
        from . import notify
    except Exception as exc:  # noqa: BLE001
        logger.warning("通知模块不可用：%s", exc)
        return [{"ok": False, "message": str(exc)}]
    for channel in channels:
        try:
            out.append(notify.send(raw, str(channel)))
        except Exception as exc:  # noqa: BLE001
            logger.warning("自动通知失败（%s）：%s", channel, exc)
            out.append({"ok": False, "channel": channel, "message": str(exc)})
    return out


def record_trade(
    view: dict[str, Any],
    frame: Any,
    settings: Any,
    *,
    profile: str = "624",
    as_of: str = "",
) -> dict[str, Any] | None:
    """把一条分析结果写成交易记录；非下单机会/历史回放/关闭时返回 None。"""
    if as_of:
        return None
    cfg = load_config()
    if not cfg.get("enabled", True):
        return None

    raw = view.get("raw") or {}
    stage2 = raw.get("stage2_decision") or {}
    decision = stage2.get("decision") or {}
    stage1 = raw.get("stage1_diagnosis") or {}
    order_type = str(decision.get("order_type") or stage2.get("order_type") or "").strip()
    if order_type not in _ORDER_TYPES:
        return None
    confidence = _num(decision.get("trade_confidence", stage2.get("trade_confidence")), 0.0)
    if confidence < _num(cfg.get("min_confidence"), 40.0):
        return None

    meta = raw.get("meta") or {}
    symbol = str(meta.get("symbol") or view.get("symbol") or "")
    timeframe = str(meta.get("timeframe") or view.get("timeframe") or "")
    stance = str(meta.get("decision_stance") or view.get("stance") or "")
    provider = meta.get("ai_provider") or {}
    model_name = str(provider.get("model") or getattr(getattr(settings, "provider", None), "model", "") or "")

    try:
        from pa_agent.records import trade_logger  # type: ignore[import-not-found]
    except Exception as exc:  # noqa: BLE001 —— 该版本确实没有模块
        logger.info("trade_logger 不可用（profile=%s）：%s", profile, exc)
        return {"ok": False, "error": f"trade_logger unavailable: {exc}"}

    try:
        TRADE_DIR.mkdir(parents=True, exist_ok=True)
        # vendored 模块用模块级常量决定写入目录；本系统统一落到项目根 trade_records/
        trade_logger._TRADE_RECORDS_DIR = TRADE_DIR  # type: ignore[attr-defined]
        kwargs: dict[str, Any] = {
            "decision_inner": decision,
            "stage2_full": stage2,
            "stage1_diagnosis": stage1,
            "frame": frame,
            "meta_symbol": symbol,
            "meta_timeframe": timeframe,
            "decision_stance": stance,
            "model_name": model_name,
        }
        # 6.16 的 save_trade_record 没有 structure_flip_cooldown_bars；
        # 按签名过滤，避免 TypeError 被吞成“落盘失败”。
        try:
            params = inspect.signature(trade_logger.save_trade_record).parameters
        except (TypeError, ValueError):  # pragma: no cover
            params = {}
        if "structure_flip_cooldown_bars" in params:
            kwargs["structure_flip_cooldown_bars"] = int(
                getattr(getattr(settings, "general", None), "structure_flip_cooldown_bars", 3) or 3
            )
        trade_logger.save_trade_record(**kwargs)
    except Exception as exc:  # noqa: BLE001 —— 落盘失败不影响分析
        logger.warning("交易记录落盘失败：%s", exc, exc_info=True)
        return {"ok": False, "error": str(exc)}

    safe_symbol = _safe(symbol)
    safe_tf = _safe(timeframe)
    csv_path = TRADE_DIR / f"{safe_symbol}_{safe_tf}.csv"
    images = sorted(
        TRADE_DIR.glob(f"{safe_symbol}_{safe_tf}_*.png"),
        key=lambda p: p.stat().st_mtime,
        reverse=True,
    )
    image_path = images[0] if images else None
    notifications = _notify(raw, cfg)
    return {
        "ok": True,
        "csv": str(csv_path) if csv_path.is_file() else "",
        "image": str(image_path) if image_path else "",
        "notifications": notifications,
    }
