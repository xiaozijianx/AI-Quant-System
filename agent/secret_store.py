# -*- coding: utf-8 -*-
"""API Key 静态加密 — P2-4

上游用 Windows DPAPI 的 ``SecretStore`` 加密 api_key；本系统原先直接明文写
``agent_config/providers.yaml``。这里补一个最小可用的 DPAPI 封装：

- Windows：``win32crypt.CryptProtectData``，密文前缀 ``dpapi:`` + base64；
- 非 Windows / pywin32 不可用：原样返回（调用方仍可工作，但明确不是加密）；
- 解密失败返回空串并记录 warning，绝不把密文当明文使用。

只加密静态存储；ProviderConfig 在内存里仍是明文，供模型客户端使用。
"""
from __future__ import annotations

import base64
import logging
import sys

logger = logging.getLogger(__name__)

PREFIX = "dpapi:"
_DESCRIPTION = "ai-quant providers.yaml"


def _win32crypt():
    if sys.platform != "win32":
        return None
    try:
        import win32crypt  # type: ignore[import-not-found]
    except Exception:  # noqa: BLE001
        return None
    return win32crypt


def is_encrypted(value: str) -> bool:
    return isinstance(value, str) and value.startswith(PREFIX)


def can_encrypt() -> bool:
    """当前环境是否真的能走 DPAPI（非 Windows / 缺 pywin32 时为 False）。"""
    return _win32crypt() is not None


def protect(secret: str) -> str:
    """把明文 api_key 变成 ``dpapi:<base64>``；不可用时原样返回。"""
    secret = str(secret or "")
    if not secret or is_encrypted(secret):
        return secret
    win32crypt = _win32crypt()
    if win32crypt is None:
        logger.warning("当前平台无 DPAPI，api_key 将保持明文存储")
        return secret
    try:
        blob = win32crypt.CryptProtectData(
            secret.encode("utf-8"), _DESCRIPTION, None, None, None, 0
        )
        return PREFIX + base64.b64encode(blob).decode("ascii")
    except Exception as exc:  # noqa: BLE001
        logger.warning("DPAPI 加密失败，api_key 将保持明文存储：%s", exc)
        return secret


def unprotect(value: str) -> str:
    """解密 ``dpapi:<base64>``；非密文原样返回；失败返回空串。"""
    value = str(value or "")
    if not value:
        return ""
    if not is_encrypted(value):
        return value
    win32crypt = _win32crypt()
    if win32crypt is None:
        logger.warning("当前平台无 DPAPI，无法解密 providers.yaml 中的 api_key")
        return ""
    try:
        blob = base64.b64decode(value[len(PREFIX):])
        _description, plain = win32crypt.CryptUnprotectData(
            blob, None, None, None, 0
        )
        return plain.decode("utf-8")
    except Exception as exc:  # noqa: BLE001
        logger.warning("DPAPI 解密失败（api_key 置空）：%s", exc)
        return ""
