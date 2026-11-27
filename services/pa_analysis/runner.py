# -*- coding: utf-8 -*-
"""Headless 跑一次两阶段价格行为分析。

上游的编排器是纯 Python（无 GUI 依赖），本模块只做三件事：

1. 用 provider.build_settings() 的配置装配 client / assembler / validator / writer
2. 调 ``TwoStageOrchestrator.submit()``，把各阶段事件转成前端可推的 dict
3. 把 AnalysisRecord 压成页面需要的视图（诊断 / 决策 / 用量 / 过期原因）

之所以不复用上游 gui/main_window.py 的装配，是因为那里绑了 Qt 线程与信号；
装配逻辑本身只有 20 行，照抄一遍比抽出来更稳。
"""
from __future__ import annotations

import inspect
import json
import logging
import statistics
import threading
import time
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from . import EXPERIENCE_DIR, PROMPT_DIR, RECORDS_DIR
from .provider import api_key_configured, build_settings, load_provider
from .runner_reports import (  # noqa: E402
    _is_historical,
    _load_record_by_id,
    _record_ids,
    _record_meta,
    _record_s1,
    _validation_path,
    _warn,
    compute_gate_saving,
    load_validation_sidecar,
    stage2_benchmark,
)

logger = logging.getLogger(__name__)

#: 事件中文名，前端直接展示
EVENT_LABELS = {
    "Stage1Started": "阶段一：市场诊断开始",
    "Stage1Retry": "阶段一：校验未通过，定向重试",
    "Stage1Done": "阶段一：诊断完成",
    "Stage1Failed": "阶段一：诊断失败",
    "Stage2Started": "阶段二：交易决策开始",
    "Stage2Retry": "阶段二：校验未通过，定向重试",
    "Stage2Done": "阶段二：决策完成",
    "Stage2Failed": "阶段二：决策失败",
    "RecordSaved": "分析记录已落盘",
    "Cancelled": "分析已取消",
    "InsufficientData": "K 线数据不足，未进入模型",
}


class AnalysisNotConfigured(RuntimeError):
    """没有配置 API Key，无法调用模型。"""


#: 自动增量阈值默认值，取上游 ``GeneralSettings.incremental_max_new_bars`` 的默认 10；
#: 0 表示关闭自动增量（此时只有「增量分析」按钮能走增量）。
DEFAULT_INCREMENTAL_THRESHOLD = 10

_MODES = ("auto", "force", "full")

#: 增量基线（最近一条成功记录）的缓存。审核项 P0-3：``find_latest_successful_record``
#: 会逐条 ``json.loads`` + pydantic 校验全部记录（228 条实测：命中 59ms、无匹配
#: 标的 1318ms），而首屏、换股、切周期、改阈值都会打 /incremental。这里按「目录
#: 签名」缓存结果（None 也缓存）：文件数 + 最新/最旧 mtime，新增或原地改写都会变。
_LATEST_CACHE: dict[tuple[str, str, str, int, float, float], Any] = {}
_LATEST_CACHE_LOCK = threading.Lock()
_LATEST_CACHE_MAX = 64


def _records_signature(directory: Any) -> tuple[int, float, float]:
    """记录目录签名：文件数 + 最新 mtime + 最旧 mtime。"""
    try:
        files = list(Path(directory).glob("*.json"))
    except OSError:
        return (0, 0.0, 0.0)
    newest = 0.0
    oldest = 0.0
    for path in files:
        try:
            stamp = path.stat().st_mtime
        except OSError:
            continue
        if stamp > newest:
            newest = stamp
        if oldest == 0.0 or stamp < oldest:
            oldest = stamp
    return (len(files), newest, oldest)


def _cached_latest_record(directory: Any, symbol: str, timeframe: str) -> Any:
    """带缓存的最成功记录查找（None 也缓存，miss 才是慢的那条路径）。"""
    from pa_agent.records.analysis_history import (  # type: ignore[import-not-found]
        find_latest_successful_record,
    )

    count, newest, oldest = _records_signature(directory)
    key = (str(directory), symbol, timeframe, count, newest, oldest)
    with _LATEST_CACHE_LOCK:
        if key in _LATEST_CACHE:
            return _LATEST_CACHE[key]
    latest = find_latest_successful_record(
        symbol=symbol, timeframe=timeframe, directory=directory
    )
    with _LATEST_CACHE_LOCK:
        if len(_LATEST_CACHE) >= _LATEST_CACHE_MAX:
            _LATEST_CACHE.clear()
        _LATEST_CACHE[key] = latest
    return latest


def _experience_enabled() -> bool:
    """经验库注入开关（页面偏好）。读不到就当没开，不能让页面因为读配置白屏。"""
    try:
        from . import prefs

        return bool(prefs.experience_enabled())
    except Exception:  # noqa: BLE001
        return False


def _experience_entries() -> int:
    """开注入时给阶段二 3 条案例；关着时 0（= 上游默认）。"""
    return 3 if _experience_enabled() else 0


def normalize_mode(value: Any) -> str:
    """把页面/接口传来的模式收敛成 auto / force / full。

    兼容早期前端传的 ``incremental``（当时只有手动开关）→ 视为 force。
    """
    text = str(value or "").strip().lower()
    if text in ("incremental", "force", "forced"):
        return "force"
    if text in ("auto", "automatic"):
        return "auto"
    return "full"


class IncrementalUnavailable(RuntimeError):
    """请求了增量分析，但找不到可复用的历史记录 / 没有新增 K 线。"""

    def __init__(self, message: str, *, reason: str = "") -> None:
        super().__init__(message)
        self.reason = reason or message


@dataclass
class AnalysisResult:
    """一次分析的完整结果。"""

    record: Any
    record_path: Path | None = None
    events: list[str] = field(default_factory=list)
    view: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "record_id": self.record_path.stem if self.record_path else "",
            "record_path": str(self.record_path) if self.record_path else "",
            "events": self.events,
            "view": self.view,
        }


class PARunner:
    """装配并执行两阶段分析。一次实例可复用（内部无状态）。"""

    def __init__(
        self,
        *,
        settings: Any = None,
        records_dir: Path | None = None,
        provider_alias: str | None = None,
        bar_count: int = 100,
        stance: str = "balanced",
        prompt_dir: Path | None = None,
        experience_dir: Path | None = None,
        profile: str = "624",
        alignment: str = "system",
        experience_max_entries: int | None = None,
        reasoning_effort: str | None = None,
        thinking: bool | None = None,
    ) -> None:
        from .alignment import normalize_alignment

        self.profile = str(profile or "624")
        self.alignment = normalize_alignment(alignment)
        exp_override = experience_max_entries
        if exp_override is None and self.alignment != "native":
            exp_override = _experience_entries()
        self.settings = settings or build_settings(
            provider_alias,
            bar_count=bar_count,
            stance=stance,
            experience_max_entries=exp_override,
            profile=self.profile,
            alignment=self.alignment,
            reasoning_effort=reasoning_effort,
            thinking=thinking,
        )
        self.records_dir = Path(records_dir or RECORDS_DIR)
        self.records_dir.mkdir(parents=True, exist_ok=True)
        # prompts/experience 由调用方显式传入；616 与 624 各用各的目录。
        self.prompt_dir = Path(prompt_dir or PROMPT_DIR)
        self.experience_dir = Path(experience_dir or EXPERIENCE_DIR)
        self._orchestrator = None
        self._writer = None

    # ── 装配 ────────────────────────────────────────────────────────────────

    def _build(self) -> Any:
        if self._orchestrator is not None:
            return self._orchestrator

        from pa_agent.ai.deepseek_client import DeepSeekClient  # type: ignore[import-not-found]
        from pa_agent.ai.json_validator import JsonValidator  # type: ignore[import-not-found]
        from pa_agent.ai.prompt_assembler import PromptAssembler  # type: ignore[import-not-found]
        from pa_agent.ai.router import route_strategy_files  # type: ignore[import-not-found]
        from pa_agent.orchestrator.two_stage import TwoStageOrchestrator  # type: ignore[import-not-found]
        from pa_agent.records.experience_reader import ExperienceReader  # type: ignore[import-not-found]
        from pa_agent.records.pending_writer import PendingWriter  # type: ignore[import-not-found]

        exp_reader = ExperienceReader(experience_dir=self.experience_dir, logger=logger)
        from .experience import GatedExperienceReader  # 本地补丁：样本量不足不下发

        if _experience_enabled():
            exp_reader = GatedExperienceReader(exp_reader)
        elif self.alignment != "native":
            # 关掉时把条目数压到 0，等价于上游默认行为（读到的也进不了提示词）。
            # native 口径例外：6.16 原生默认 experience=3，不能被页面开关抹掉。
            try:
                self.settings.prompt.experience_max_entries = 0
            except Exception:  # noqa: BLE001
                pass
        assembler = PromptAssembler(
            prompt_dir=self.prompt_dir,
            experience_reader=exp_reader,
            prompt_settings=self.settings.prompt,
        )
        client = DeepSeekClient(self.settings.provider, logger_=logger)
        validator = JsonValidator(self.settings.validation)
        self._writer = PendingWriter(
            pending_dir=self.records_dir,
            logger=logger,
            api_key=self.settings.provider.api_key,
        )
        orchestrator_kwargs: dict[str, Any] = {}
        # 6.16 的 TwoStageOrchestrator 没有 extra_gate 参数；执行层闸门只在
        # 支持它的版本（6.24）注入，避免为了“统一”去改 third_party 源码。
        if "extra_gate" in inspect.signature(TwoStageOrchestrator.__init__).parameters:
            orchestrator_kwargs["extra_gate"] = self._build_extra_gate()
        self._orchestrator = TwoStageOrchestrator(
            client=client,
            assembler=assembler,
            router=route_strategy_files,
            validator=validator,
            pending_writer=self._writer,
            exp_reader=exp_reader,
            settings=self.settings,
            **orchestrator_kwargs,
        )
        return self._orchestrator

    def _build_extra_gate(self) -> Any:
        """执行层闸门（本地补丁）：见 services/pa_analysis/policy.py。

        只在页面开关打开时注入；关掉则编排器收到的 extra_gate=None，
        行为与上游逐字一致。
        """
        try:
            from . import policy

            return policy.build_gate()
        except Exception as exc:  # noqa: BLE001
            logger.warning("执行层闸门装配失败（按关闭处理）: %s", exc)
            return None

    # ── 执行 ────────────────────────────────────────────────────────────────

    def chat_parts(self) -> dict[str, Any]:
        """取出自由追问需要的装配件（C7）。

        上游 FreeChatSession 由 GUI 用 app_context 里的 client/assembler/
        pending_writer/ledger 构造；Web 侧没有 app_context，因此复用编排器里
        已经建好的那几个实例，保证提示词目录、记录目录、模型配置完全一致。
        """
        self._build()
        from pa_agent.ai.session_ledger import SessionTokenLedger  # type: ignore[import-not-found]

        orchestrator = self._orchestrator
        context_window = int(getattr(self.settings.provider, "context_window", 0) or 0)
        return {
            "client": getattr(orchestrator, "_client", None) or getattr(orchestrator, "client", None),
            "assembler": getattr(orchestrator, "_assembler", None)
            or getattr(orchestrator, "assembler", None),
            "pending_writer": self._writer,
            "ledger": SessionTokenLedger(context_window=context_window or 1_000_000),
            "settings": self.settings,
        }

    def analyze(
        self,
        frame: Any,
        *,
        on_event: Callable[[str, str], None] | None = None,
        on_reasoning: Callable[[str, str], None] | None = None,
        on_content: Callable[[str, str], None] | None = None,
        cancel_token: Any = None,
        mode: str = "auto",
        incremental_threshold: int = DEFAULT_INCREMENTAL_THRESHOLD,
        on_warn: Callable[[str, str], None] | None = None,
        as_of: str = "",
        log_trade: bool = True,
    ) -> AnalysisResult:
        """同步执行一次两阶段分析（页面层放到线程池里跑）。

        on_event(name, label)          —— 阶段里程碑
        on_reasoning(stage, text)      —— 思考流增量（stage = "stage1"/"stage2"）
        on_content(stage, text)        —— 正文流增量
        mode                           —— "auto"（新增 ≤ 阈值时自动增量，上游默认语义）
                                          /"force"（强制增量，无视阈值）/"full"（强制全量）
        incremental_threshold          —— 自动增量阈值（上游 general.incremental_max_new_bars，
                                          默认 10，0 表示关闭自动增量）
        on_warn(text, kind)            —— 降级提示（例如增量不可用、自动回落全量）
        as_of                          —— 非空表示这是「历史视角」分析（用回放/对照脚本
                                          按某个交易日重建的帧）。这类记录会打上
                                          ``as_of`` 标记，**不作为后续增量分析的基线**，
                                          否则会把「当时的判断」当成「当下的判断」复用。
        """
        if not api_key_configured(self.settings):
            raise AnalysisNotConfigured(
                "当前模型没有配置 API Key，请先在「设置 → 模型」里补全后再分析"
            )

        from pa_agent.util.threading import CancelToken  # type: ignore[import-not-found]

        orchestrator = self._build()
        token = cancel_token or CancelToken()
        events: list[str] = []

        def _emit(event: Any) -> None:
            name = getattr(event, "name", str(event))
            events.append(name)
            if on_event is not None:
                on_event(name, EVENT_LABELS.get(name, name))

        def _reason(stage: str):
            return (lambda text: on_reasoning(stage, text)) if on_reasoning else None

        def _content(stage: str):
            return (lambda text: on_content(stage, text)) if on_content else None

        previous_record = None
        new_bar_count = 0
        mode_value = normalize_mode(mode)
        if mode_value != "full":
            previous_record, new_bar_count = self._resolve_incremental(
                frame, mode_value, incremental_threshold, on_warn
            )

        from . import concurrency  # 本地补丁：全局并发闸（P3-2）

        def _queue_notice(snap: dict[str, Any]) -> None:
            if on_warn is None:
                return
            on_warn(
                "前面已有 {} 路分析在跑（上限 {} 路），已进入排队，最多等 {:.0f} 秒".format(
                    snap.get("in_use", 0),
                    snap.get("limit", 0),
                    float(snap.get("queue_timeout_sec", 0) or 0),
                ),
                "queue",
            )

        with concurrency.slot(f"analyze:{getattr(frame, 'symbol', '')}", on_wait=_queue_notice):
            record = orchestrator.submit(
                frame=frame,
                cancel_token=token,
                on_event=_emit,
                on_stage1_reasoning=_reason("stage1"),
                on_stage1_content=_content("stage1"),
                on_stage2_reasoning=_reason("stage2"),
                on_stage2_content=_content("stage2"),
                previous_record=previous_record,
                incremental_new_bar_count=(new_bar_count if previous_record is not None else None),
            )

        path = self._find_record_path(record)
        # 记录旁车 K 线快照：回看时用「当时喂给模型的这一帧」，不再按 as_of 当日重算。
        # 失败只记日志——快照只服务回看展示，不能影响分析结果的落盘。
        if path is not None:
            try:
                from .frame_snapshot import save as save_frame_snapshot
                from .web_frame import _snapshot_id as _frame_snapshot_id

                save_frame_snapshot(
                    self.records_dir,
                    path.stem,
                    frame,
                    as_of=as_of,
                    snapshot_id=_frame_snapshot_id(frame),
                )
            except Exception as exc:  # noqa: BLE001
                logger.warning("记录 K 线快照保存失败（回看将按 as_of 重算）：%s", exc)
        view = record_to_view(record)
        self._note_extra_gate(record, view, on_warn)
        self._note_gate_saving(record, view, on_warn)
        self._note_validation(events, record, view, path, as_of=as_of)
        view["incremental"] = {
            "requested": mode_value != "full",
            "mode": mode_value,
            "applied": previous_record is not None,
            "new_bars": new_bar_count if previous_record is not None else 0,
            "base_record_id": _record_id(previous_record) if previous_record is not None else "",
        }
        # P2-2：下单机会落 CSV/PNG（可选自动通知）。对比 worker 传 log_trade=False，
        # 避免两版并排时把“对手版本”的决策写进同一本交易账。
        if log_trade:
            try:
                from . import trade_log

                info = trade_log.record_trade(
                    view, frame, self.settings, profile=self.profile, as_of=as_of
                )
                if info is not None:
                    view["trade_log"] = info
            except Exception as exc:  # noqa: BLE001 —— 交易日志绝不影响分析结果
                logger.warning("交易日志处理失败：%s", exc)
        try:
            from pa_agent.records.analysis_history import (  # type: ignore[import-not-found]
                invalidate_latest_record_cache,
            )

            invalidate_latest_record_cache()
        except Exception:  # noqa: BLE001
            pass
        return AnalysisResult(record=record, record_path=path, events=events, view=view)

    def _note_validation(
        self,
        events: list[str],
        record: Any,
        view: dict[str, Any],
        path: Any,
        *,
        as_of: str = "",
    ) -> None:
        """把「校验重试」次数暴露出来（P1-5）。

        重试次数只能从事件流里数：上游记录只存最后一次响应，不记第几次才通过。
        分析时数进 ``view``，同时写一份 ``<记录>.validation.json`` 旁车，
        这样回看历史记录也能看到「当时校验了几轮」。

        本地补丁：旁车同时记录 ``as_of``（历史视角分析），增量基线选择时会跳过
        带该标记的记录（见 ``_find_previous``）。
        """
        try:
            s1 = events.count("Stage1Retry")
            s2 = events.count("Stage2Retry")
            stage2_skipped = not (getattr(record, "stage2_messages", None) or [])
            info: dict[str, Any] = {
                "stage1_retries": s1,
                "stage2_retries": s2,
                "total_retries": s1 + s2,
                "stage2_skipped": stage2_skipped,
                "passed": getattr(record, "exception", None) is None,
            }
            if as_of:
                info["as_of"] = str(as_of)
            view["validation"] = info
            view["historical"] = bool(as_of)
            if path is not None:
                _validation_path(Path(path).parent, Path(path).stem).write_text(
                    json.dumps(info, ensure_ascii=False, indent=2), encoding="utf-8"
                )
        except Exception as exc:  # noqa: BLE001
            logger.debug("记录校验重试次数失败: %s", exc)

    def _note_gate_saving(
        self,
        record: Any,
        view: dict[str, Any],
        on_warn: Callable[[str, str], None] | None,
    ) -> None:
        """阶段二被短路时，估算「省下多少 token」（P1-3）。

        上游的闸门短路只说明「跳过了阶段二」，不告诉你省了多少。这里用同周期
        最近若干条完整两阶段分析里阶段二的用量中位数做基准，属于**估算**：
        每次阶段二的输入取决于当时路由到几份策略文件，波动不小，所以文案里
        写清依据条数，不假装是精确值。
        """
        try:
            data = record.model_dump() if hasattr(record, "model_dump") else record
            policy_info = view.get("policy") or {}
            info = compute_gate_saving(
                data,
                self.records_dir,
                policy_reason=str(policy_info.get("reason") or ""),
            )
            view["gate_saving"] = info
            if info.get("skipped") and info.get("estimated"):
                _warn(
                    on_warn,
                    f"{info['label']}短路：阶段二未调用，省下约 "
                    f"{info['est_stage2_input'] / 10000:.1f} 万输入 / "
                    f"{info['est_stage2_output'] / 1000:.1f}K 输出 token"
                    f"（按最近 {info['benchmark_n']} 条"
                    f"{info['benchmark_timeframe']}完整分析的中位数估算）",
                    "gate",
                )
        except Exception as exc:  # noqa: BLE001
            logger.debug("估算闸门省下 token 失败: %s", exc)

    # ── 增量分析 ────────────────────────────────────────────────────────────

    def _note_extra_gate(
        self,
        record: Any,
        view: dict[str, Any],
        on_warn: Callable[[str, str], None] | None,
    ) -> None:
        """标记「执行层闸门」是否命中，供页面提示（不是模型判断，是程序规则）。"""
        try:
            from . import policy

            stage1 = getattr(record, "stage1_diagnosis", None) or {}
            reason = policy.range_neutral_gate(stage1) if policy.enabled() else None
            stage2_messages = getattr(record, "stage2_messages", None) or []
            hit = bool(reason) and not stage2_messages
            view["policy"] = {
                "gate": "range_neutral_gate" if hit else "",
                "reason": reason if hit else "",
                "enabled": policy.enabled(),
            }
            if hit and on_warn is not None:
                on_warn(f"执行层闸门：{reason}（未调用阶段二模型）", "policy")
        except Exception as exc:  # noqa: BLE001
            logger.debug("标记执行层闸门失败: %s", exc)

    def _find_previous(self, symbol: str, timeframe: str) -> Any:
        """找增量基线：最近一条**同标的同周期**的完整成功记录。

        本地补丁：跳过 ``as_of`` 标记的「历史视角」记录。回放/对照脚本按某个
        交易日重建帧跑出来的记录，锚点是几个月前的 K 线；拿它当增量基线会
        算出「新增 N 根」并复用当时的诊断，等于把历史判断当成当下判断。
        """
        latest = _cached_latest_record(self.records_dir, symbol, timeframe)
        if latest is None:
            return None
        latest_id = _record_id(latest)
        if not _is_historical(self.records_dir, latest_id):
            return latest
        # 最近一条是历史视角记录：往上找第一条「真·实时」记录。
        for record_id in _record_ids(self.records_dir, symbol=symbol, timeframe=timeframe):
            if record_id == latest_id or _is_historical(self.records_dir, record_id):
                continue
            record = _load_record_by_id(self.records_dir, record_id)
            if record is None:
                continue
            if getattr(record, "exception", None) is not None:
                continue
            if not getattr(record, "stage1_diagnosis", None) or not getattr(
                record, "stage2_decision", None
            ):
                continue
            if not getattr(record, "kline_data", None):
                continue
            logger.info("增量基线跳过历史视角记录 %s，改用 %s", latest_id, record_id)
            return record
        return None

    def _resolve_incremental(
        self,
        frame: Any,
        mode: str,
        threshold: int,
        on_warn: Callable[[str, str], None] | None,
    ) -> tuple[Any, int]:
        """按上游语义决定这次用不用增量。

        上游（PA_Agent使用文档 §5）：新增已收盘 K 线 ≤ 阈值时自动走增量；
        「增量分析」按钮强制增量、无视阈值；阈值 0 = 关闭自动增量。
        找不到记录 / 对不齐 / 没有新增 K 线时回落全量——只有 force 模式才提示，
        auto 模式下这是预期行为，不该刷告警。
        """
        from pa_agent.records.analysis_history import (  # type: ignore[import-not-found]
            compute_incremental_bar_delta,
        )

        force = mode == "force"
        if mode == "full":
            return None, 0
        symbol = str(getattr(frame, "symbol", "") or "")
        timeframe = str(getattr(frame, "timeframe", "") or "")

        previous = self._find_previous(symbol, timeframe)
        if previous is None:
            if force:
                _warn(on_warn, "没有找到这只票（该周期）的历史成功记录，本次按全量分析执行", "incremental")
            return None, 0

        delta = compute_incremental_bar_delta(frame, previous)
        if delta is None:
            if force:
                _warn(
                    on_warn,
                    "上次记录的最新 K 线已经不在当前窗口里（窗口滑过去了或数据源变更），本次按全量分析执行",
                    "incremental",
                )
            return None, 0
        if delta.new_count <= 0:
            if force:
                _warn(
                    on_warn,
                    "自上次分析以来没有新增已收盘 K 线，增量分析没有新信息可用，本次按全量分析执行",
                    "incremental",
                )
            return None, 0
        if not force:
            # auto：阈值 0 = 关闭自动增量；超过阈值 = 上游语义下的正常全量，不告警
            if threshold <= 0 or delta.new_count > threshold:
                return None, 0
        return previous, int(delta.new_count)

    def incremental_status(
        self,
        frame: Any,
        threshold: int = DEFAULT_INCREMENTAL_THRESHOLD,
    ) -> dict[str, Any]:
        """给页面用的「能不能增量」预检，不调用模型。"""
        from pa_agent.records.analysis_history import (  # type: ignore[import-not-found]
            compute_incremental_bar_delta,
        )

        symbol = str(getattr(frame, "symbol", "") or "")
        timeframe = str(getattr(frame, "timeframe", "") or "")
        previous = self._find_previous(symbol, timeframe)
        if previous is None:
            return {"available": False, "new_bars": 0, "reason": "没有同标的同周期的历史成功记录"}

        delta = compute_incremental_bar_delta(frame, previous)
        if delta is None:
            return {
                "available": False,
                "new_bars": 0,
                "reason": "上次记录的最新 K 线已不在当前窗口",
            }
        base = {
            "record_id": _record_id(previous),
            "timestamp": _record_meta(previous, "timestamp_local_iso"),
            "cycle_position": _record_s1(previous, "cycle_position"),
            "direction": _record_s1(previous, "direction"),
        }
        if delta.new_count <= 0:
            return {
                "available": False,
                "new_bars": 0,
                "base": base,
                "reason": "自上次分析以来没有新增已收盘 K 线",
            }
        return {
            "available": True,
            "new_bars": int(delta.new_count),
            "threshold": int(threshold),
            # 上游语义：新增 ≤ 阈值才自动增量；「增量分析」按钮无视阈值
            "auto": bool(threshold > 0 and delta.new_count <= threshold),
            "base": base,
            "reason": "",
        }

    # ── 断点续跑（P3-4） ────────────────────────────────────────────────────

    def resume_plan(self, record_id: str) -> dict[str, Any]:
        """这条记录能不能续跑、从哪一阶段续（只读，不花 token）。"""
        from . import resume as resume_mod

        return resume_mod.resume_plan(self.records_dir, record_id)

    def resume(
        self,
        record_id: str,
        *,
        on_event: Any = None,
        on_reasoning: Any = None,
        on_content: Any = None,
        cancel_token: Any = None,
        on_warn: Any = None,
    ) -> dict[str, Any]:
        """只重跑阶段二并原地补全记录（见 ``resume.run_resume``）。"""
        from . import resume as resume_mod

        return resume_mod.run_resume(
            self,
            record_id,
            on_event=on_event,
            on_reasoning=on_reasoning,
            on_content=on_content,
            cancel_token=cancel_token,
            on_warn=on_warn,
        )

    # ── 记录 ────────────────────────────────────────────────────────────────

    def _find_record_path(self, record: Any) -> Path | None:
        from .runner_records import find_record_path

        return find_record_path(self.records_dir, record)

    def list_records(self, limit: int = 30) -> list[dict[str, Any]]:
        from .runner_records import list_records

        return list_records(self.records_dir, limit)

    def search_records(
        self,
        limit: int = 30,
        *,
        offset: int = 0,
        symbol: str = "",
        timeframe: str = "",
        order_type: str = "",
        direction: str = "",
        cycle_position: str = "",
        date_from: str = "",
        date_to: str = "",
        keyword: str = "",
        include_historical: bool = True,
    ) -> dict[str, Any]:
        from .runner_records import search_records

        return search_records(
            self.records_dir,
            limit=limit,
            offset=offset,
            symbol=symbol,
            timeframe=timeframe,
            order_type=order_type,
            direction=direction,
            cycle_position=cycle_position,
            date_from=date_from,
            date_to=date_to,
            keyword=keyword,
            include_historical=include_historical,
        )

    def load_record(self, record_id: str) -> dict[str, Any] | None:
        from .runner_records import load_record

        return load_record(self.records_dir, record_id)


from .record_view import (  # noqa: E402
    _prompt_files,
    _record_id,
    _trader_equation,
    prompt_composition,
    record_to_view,
)
