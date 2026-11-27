"""通知（上游 C10）：飞书自定义机器人 / PushPlus。

上游 `pa_agent/notify/`（两个模块，共 22KB）原样 vendored，未改逻辑；本文件只做三件事：

1. **配置来源**：上游从 `config/settings.json` 的 `feishu` / `pushplus` 段读，本系统改读
   `agent_config/pa_notify.json`（与宿主其它配置放一起），并把同名字段喂给上游模块。
2. **触发时机**：上游在「下单决策」产生后由 GUI 调 `send_order_signal`；这里由页面按钮显式
   触发（分析完成后点「推送飞书 / 推送微信」），不做自动推送——避免静默外发。
3. **入参整理**：把落盘记录里的 `stage2_decision` 拆成上游要的 `decision_inner` + `stage2_full`。

配置文件不存在时全部视为「未配置」，页面不显示推送按钮。
"""
from __future__ import annotations

import json
import logging
from types import SimpleNamespace
from typing import Any

from . import data_paths

logger = logging.getLogger(__name__)

CONFIG_PATH = data_paths.CONFIG_DIR / "pa_notify.json"

_DEFAULTS: dict[str, dict[str, Any]] = {
    "feishu": {
        "enabled": False,
        "webhook_url": "",
        "secret": "",
        "app_id": "",
        "app_secret": "",
        "at_all": False,
    },
    "pushplus": {
        "enabled": False,
        "token": "",
        "topic": "",
        "channel": "wechat",
    },
}

CHANNELS = {"feishu": "飞书", "pushplus": "PushPlus"}


class NotifyUnavailable(RuntimeError):
    """通道未配置或发送失败。"""


def load_config() -> dict[str, Any]:
    cfg = {name: dict(values) for name, values in _DEFAULTS.items()}
    if not CONFIG_PATH.is_file():
        return cfg
    try:
        raw = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
    except Exception as exc:  # noqa: BLE001
        logger.warning("读取 %s 失败：%s", CONFIG_PATH, exc)
        return cfg
    if not isinstance(raw, dict):
        return cfg
    for name, values in cfg.items():
        section = raw.get(name)
        if isinstance(section, dict):
            for key in list(values):
                if key in section:
                    values[key] = section[key]
    return cfg


def _shim(cfg: dict[str, Any]) -> Any:
    """喂给上游模块的最小 Settings 形状（它们只调 `settings.feishu.model_dump()`）。"""

    def _section(name: str) -> Any:
        data = dict(cfg.get(name) or {})
        return SimpleNamespace(model_dump=lambda _d=data: dict(_d))

    return SimpleNamespace(feishu=_section("feishu"), pushplus=_section("pushplus"))


def _usable(name: str, section: dict[str, Any]) -> bool:
    if not section.get("enabled"):
        return False
    if name == "feishu":
        return bool(str(section.get("webhook_url") or "").strip())
    return bool(str(section.get("token") or "").strip())


def config_status() -> dict[str, Any]:
    """页面用：哪些通道可用 + 配置文件位置（不返回 webhook/token 明文）。"""
    cfg = load_config()
    return {
        "config_path": str(CONFIG_PATH),
        "channels": [
            {
                "name": name,
                "label": label,
                "configured": _usable(name, cfg.get(name) or {}),
                "enabled": bool((cfg.get(name) or {}).get("enabled")),
            }
            for name, label in CHANNELS.items()
        ],
    }


def _split(record: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any], str, str]:
    stage2 = record.get("stage2_decision") or {}
    inner = stage2.get("decision") or {}
    meta = record.get("meta") or {}
    symbol = str(meta.get("symbol") or "")
    timeframe = str(meta.get("timeframe") or "")
    return inner, stage2, symbol, timeframe


def preview_card(record: dict[str, Any]) -> dict[str, Any]:
    """离线构建飞书卡片 JSON（不发送）——用于自检与文档示例。"""
    from pa_agent.notify.feishu_notifier import _build_card  # type: ignore[import-not-found]

    inner, stage2, symbol, timeframe = _split(record)
    return _build_card(inner, stage2, symbol, timeframe, None)


def send(record: dict[str, Any], channel: str = "feishu") -> dict[str, Any]:
    """把一条分析记录推送到指定通道；返回 {ok, channel, message}。"""
    name = (channel or "feishu").strip().lower()
    if name not in CHANNELS:
        raise NotifyUnavailable(f"未知通道 {channel}，可选：{'/'.join(CHANNELS)}")

    cfg = load_config()
    section = cfg.get(name) or {}
    if not _usable(name, section):
        raise NotifyUnavailable(
            f"{CHANNELS[name]} 未启用或缺少凭据，请在 {CONFIG_PATH} 里填好 {name} 段"
        )

    inner, stage2, symbol, timeframe = _split(record)
    if not inner and not stage2:
        raise NotifyUnavailable("这条记录没有决策结果，无法推送")

    settings = _shim(cfg)
    try:
        if name == "feishu":
            from pa_agent.notify.feishu_notifier import send_order_signal  # type: ignore[import-not-found]

            ok = send_order_signal(
                decision_inner=inner,
                stage2_full=stage2,
                symbol=symbol,
                timeframe=timeframe,
                settings=settings,
            )
        else:
            from pa_agent.notify.pushplus_notifier import send_order_signal  # type: ignore[import-not-found]

            ok = send_order_signal(
                decision_inner=inner,
                stage2_full=stage2,
                symbol=symbol,
                timeframe=timeframe,
                settings=settings,
            )
    except Exception as exc:  # noqa: BLE001
        logger.exception("通知发送失败（%s）", name)
        return {"ok": False, "channel": name, "message": f"发送失败：{exc}"}

    if ok:
        return {"ok": True, "channel": name, "message": f"已推送到{CHANNELS[name]}"}
    return {
        "ok": False,
        "channel": name,
        "message": f"{CHANNELS[name]} 返回失败，检查 webhook/token 是否有效（日志里有响应体）",
    }
