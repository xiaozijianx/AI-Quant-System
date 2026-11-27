# -*- coding: utf-8 -*-
"""把本系统的模型配置翻译成上游 PA_Agent 的 Settings。

本系统的模型配置在 ``agent_config/providers.yaml``，由 ``agent.provider_settings``
管理、``agent.default_provider`` 记录"当前默认 alias"。这里做三件事：

1. 读默认 alias 对应的 ProviderConfig（model / base_url / api_key / context_window）
2. 映射成上游 ``AIProviderSettings``（含 reasoning_effort 档位）
3. 组装完整 ``Settings``（prompt / validation 用上游默认值 + 少量收敛）

页面层不需要知道 yaml 的存在，只要拿到 ``build_settings()`` 的返回值。
"""
from __future__ import annotations

import inspect
import logging
from dataclasses import dataclass
from typing import Any

logger = logging.getLogger(__name__)

DEFAULT_MODEL = "deepseek-v4-flash"
DEFAULT_BASE_URL = "https://api.deepseek.com"
DEFAULT_CONTEXT_WINDOW = 2_000_000

#: 本系统 thinking_level（low/medium/high）→ 上游 reasoning_effort
_EFFORT_MAP = {"low": "low", "medium": "medium", "high": "high", "max": "max"}


class ProviderNotConfigured(RuntimeError):
    """本系统没有可用的模型配置（providers.yaml 为空或未设默认 alias）。"""


@dataclass(frozen=True)
class ProviderSnapshot:
    """当前生效的模型连接信息（不含明文 key 的展示副本另行拼接）。"""

    alias: str
    provider_id: str
    model: str
    base_url: str
    api_key: str
    context_window: int
    effort: str
    max_tokens: int = 8192
    extra_headers: dict[str, str] | None = None

    def headers(self) -> dict[str, str]:
        """网关需要的附加请求头（目前只有 OpenCode Go 需要）。"""
        return dict(self.extra_headers or {})

    def public(self) -> dict[str, Any]:
        """给前端看的脱敏摘要。"""
        key = self.api_key or ""
        masked = f"{key[:4]}…{key[-4:]}" if len(key) > 10 else ("已配置" if key else "未配置")
        return {
            "alias": self.alias,
            "provider_id": self.provider_id,
            "model": self.model,
            "base_url": self.base_url,
            "api_key": masked,
            "context_window": self.context_window,
            "reasoning_effort": self.effort,
        }


def _iter_candidate_aliases(preferred: str) -> list[str]:
    """默认 alias 缺失时的兜底顺序：默认 → deepseek* → 第一个有 key 的。"""
    try:
        from agent.provider_settings import get_provider_settings_store

        store = get_provider_settings_store()
        providers = store.list_providers()
    except Exception as exc:  # noqa: BLE001 —— 配置读不到就当作未配置
        logger.warning("读取 providers.yaml 失败: %s", exc)
        return [preferred] if preferred else []

    names = [preferred] if preferred else []
    names += [p.alias for p in providers if "deepseek" in (p.alias + p.provider_id).lower()]
    names += [p.alias for p in providers if p.api_key]
    names += [p.alias for p in providers]
    seen: set[str] = set()
    ordered: list[str] = []
    for n in names:
        if n and n not in seen:
            seen.add(n)
            ordered.append(n)
    return ordered


def load_provider(alias: str | None = None) -> ProviderSnapshot:
    """读取本系统模型配置；任何一项缺失都回落到安全的默认值。"""
    preferred = alias or ""
    if not preferred:
        try:
            from agent.default_provider import get_default_alias

            preferred = get_default_alias()
        except Exception as exc:  # noqa: BLE001
            logger.warning("读取默认 provider alias 失败: %s", exc)

    try:
        from agent.provider_settings import get_provider_settings_store

        store = get_provider_settings_store()
    except Exception as exc:  # noqa: BLE001
        raise ProviderNotConfigured(f"无法读取 providers.yaml: {exc}") from exc

    for candidate in _iter_candidate_aliases(preferred):
        cfg = store.get_provider(candidate)
        if cfg is None:
            continue
        model = (cfg.model_id or "").strip() or DEFAULT_MODEL
        base_url = (cfg.base_url or "").strip() or DEFAULT_BASE_URL
        effort = _EFFORT_MAP.get((cfg.thinking_level or "").strip().lower(), "high")
        headers: dict[str, str] = {}
        if (cfg.provider_id or "").strip().lower() == "opencode":
            # OpenCode Go 要求每个会话带稳定的 x-opencode-session 头，否则 400
            headers["x-opencode-session"] = "ai-quant-pa-analysis"
        return ProviderSnapshot(
            alias=cfg.alias,
            provider_id=cfg.provider_id or "",
            model=model,
            base_url=base_url,
            api_key=(cfg.api_key or "").strip(),
            context_window=int(cfg.context_window or DEFAULT_CONTEXT_WINDOW),
            effort=effort,
            max_tokens=int(cfg.max_tokens or 8192),
            extra_headers=headers,
        )

    raise ProviderNotConfigured(
        "providers.yaml 里没有可用的模型配置，请先在「设置 → 模型」里添加一个 Provider"
    )


def list_options(*, selected: str = "") -> list[dict[str, Any]]:
    """列出 providers.yaml 里全部模型配置（供页面下拉选择）。

    与「AI 助手」侧用的是同一份配置（同一个 ``ProviderSettingsStore``），
    只是这里的选中结果**不与会话绑定**：页面选一次就固定用这个模型。
    """
    try:
        from agent.provider_settings import get_provider_settings_store

        store = get_provider_settings_store()
        providers = store.list_providers()
    except Exception as exc:  # noqa: BLE001
        logger.warning("读取 providers.yaml 失败: %s", exc)
        return []

    options: list[dict[str, Any]] = []
    for p in providers:
        model = (getattr(p, "model_id", "") or "").strip() or DEFAULT_MODEL
        provider_id = (getattr(p, "provider_id", "") or "").strip()
        options.append({
            "alias": p.alias,
            "provider_id": provider_id,
            "model": model,
            "label": f"{p.alias} · {model}" + (f"（{provider_id}）" if provider_id else ""),
            "configured": bool((getattr(p, "api_key", "") or "").strip()),
            "context_window": int(getattr(p, "context_window", 0) or 0),
            "selected": bool(selected and p.alias == selected),
        })
    return options


_STANCE_ALIASES = {
    "conservative": "conservative",
    "balanced": "balanced",
    "aggressive": "aggressive",
    "extreme_aggressive": "extreme_aggressive",
    "保守": "conservative",
    "均衡": "balanced",
    "激进": "aggressive",
    "极度激进": "extreme_aggressive",
}


def _normalize_stance_strict(stance: Any) -> str:
    """把交易取向收敛为上游枚举，非法值直接报错。

    上游 ``normalize_stance()`` 对无法识别的取值会静默返回 ``conservative``，
    这正是审核项 A1 的成因：页面传了 ``very_aggressive``，用户以为选了最激进档，
    实际拿到最保守档且无任何提示。这里先查白名单，拼错就抛错。
    """
    raw = (stance or "").strip()
    key = raw.lower() if raw.isascii() else raw
    value = _STANCE_ALIASES.get(key)
    if value is None:
        allowed = "、".join(sorted(set(_STANCE_ALIASES)))
        raise ValueError(f"未知的交易取向 {raw!r}，可选：{allowed}")
    return value


def _filter_kwargs(cls: Any, values: dict[str, Any]) -> dict[str, Any]:
    """只保留目标 Settings 类声明过的字段。

    6.16 与 6.24 的 ``AIProviderSettings`` 差两个字段（``extra_headers`` /
    ``max_output_tokens``），6.16 的 ``Settings`` 也少 pushplus/tushare。用签名
    过滤而不是按版本写 if，新增字段时不会因为构造函数多一个参数就崩。
    """
    try:
        accepted = inspect.signature(cls).parameters
    except (TypeError, ValueError):  # pragma: no cover - pydantic/普通类都应可签名
        return values
    return {k: v for k, v in values.items() if k in accepted}


def build_settings(
    alias: str | None = None,
    *,
    bar_count: int = 100,
    stance: str = "balanced",
    experience_max_entries: int | None = None,
    retry_max: int = 3,
    coherence_checks: bool | None = None,
    profile: str = "624",
    alignment: str = "system",
    reasoning_effort: str | None = None,
    thinking: bool | None = None,
) -> Any:
    """组装上游 ``Settings``（pydantic 模型），供 TwoStageOrchestrator 使用。

    参数对齐上游 ``Settings()`` 默认值（``retry_max=3``、``disable_truncation_repair=False``、
    ``experience_max_entries=0``、``enable_next_bar_prediction=False``），
    仅两处有意偏离，均记入 docs/PA复刻一致性-差异登记表.md：

    * ``last_symbol/last_timeframe`` 适配 A 股
    * ``max_output_tokens`` 采用宿主模型配置（上游按网关给 393216，我们给宿主上限）

    ``coherence_checks`` 传 ``None`` 时读页面偏好（``agent_config/pa_analysis.json`` 的
    ``coherence_checks``，默认 False = 上游默认）；传 True/False 可强制本次行为。

    ``alignment`` 决定“版本原生默认值”还是“系统对齐”：

    * ``native``：6.16 = experience 3 / effort max；6.24 = experience 0 / effort high；
    * ``system``：沿用宿主页面设置与宿主模型 effort；
    * ``custom``：在 system 基础上显式覆盖 ``experience_max_entries`` / ``reasoning_effort``。

    ``profile`` 同时用于选择 native 默认值，以及字段兼容：6.16 的
    ``AIProviderSettings`` 没有 ``extra_headers`` / ``max_output_tokens``，构造前会按签名过滤。
    """
    from .alignment import resolve as resolve_alignment

    policy = resolve_alignment(
        profile,
        alignment,
        experience_max_entries=experience_max_entries,
        reasoning_effort=reasoning_effort,
    )
    experience_max_entries = int(policy["experience_max_entries"])
    experience_chars = int(policy["experience_max_chars_per_entry"])
    if coherence_checks is None:
        try:
            from . import prefs

            coherence_checks = prefs.coherence_checks()
        except Exception:  # noqa: BLE001
            coherence_checks = False

    # P1-1 经验库：默认关闭（= 上游 experience_max_entries=0）。
    # 打开时给 3 条、每条 600 字符——上游默认 400 会拦腰截断我们 450 字符左右的案例 JSON，
    # 截断的 JSON 对模型是噪声。native 口径保留上游 400，system/custom 才用 600。
    from pa_agent.config.settings import (  # type: ignore[import-not-found]
        AIProviderSettings,
        GeneralSettings,
        PromptSettings,
        Settings,
        ValidationSettings,
    )

    snap = load_provider(alias)

    # 审核项 A1：非法 stance 曾静默退化为 conservative（"极度激进"被当成"保守"）。
    # 这里显式校验，拼错就直接报错，不允许静默改变交易取向。
    stance_value = _normalize_stance_strict(stance)

    provider = AIProviderSettings(
        **_filter_kwargs(
            AIProviderSettings,
            {
                "model": snap.model,
                "base_url": snap.base_url,
                "api_key": snap.api_key,
                "thinking": True if thinking is None else bool(thinking),
                "reasoning_effort": policy["reasoning_effort"] or snap.effort,
                "context_window": snap.context_window,
                "extra_headers": snap.headers(),
                "max_output_tokens": max(1024, int(snap.max_tokens)),
            },
        )
    )
    general = GeneralSettings(
        **_filter_kwargs(
            GeneralSettings,
            {
                "analysis_bar_count": max(20, min(5000, int(bar_count))),
                "decision_stance": stance_value,
                "enable_next_bar_prediction": False,
                "last_symbol": "000001.SZ",
                "last_timeframe": "1d",
            },
        )
    )
    prompt = PromptSettings(
        **_filter_kwargs(
            PromptSettings,
            {
                "experience_max_entries": experience_max_entries,
                "experience_max_chars_per_entry": experience_chars,
                "stage1_inject_pattern_briefs": True,
                "stage2_load_full_strategy_library": False,
            },
        )
    )
    validation = ValidationSettings(
        **_filter_kwargs(
            ValidationSettings,
            {
                "normalization_mode": "lenient",
                "retry_enabled": True,
                "retry_max": max(0, min(5, retry_max)),
                "retry_max_semantic": 1,
                "retry_stage2": True,
                # 审核项 B2：回滚上游默认（允许阶段一尾部修复），不再主动削弱容错。
                "disable_truncation_repair": False,
                "stage1_coherence_checks": coherence_checks,
                "stage2_coherence_checks": coherence_checks,
                "trace_semantic_checks": coherence_checks,
            },
        )
    )
    return Settings(
        provider=provider,
        general=general,
        prompt=prompt,
        validation=validation,
    )


def api_key_configured(settings: Any) -> bool:
    """上游 ``provider_api_key_configured`` 的薄封装。"""
    try:
        from pa_agent.config.settings import provider_api_key_configured  # type: ignore[import-not-found]

        return provider_api_key_configured(settings)
    except Exception:  # noqa: BLE001
        return bool(getattr(getattr(settings, "provider", None), "api_key", ""))

