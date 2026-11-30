# -*- coding: utf-8 -*-
# CASE-AI 量化系统: 定时调度器（数据增量 + 晨会分析 + 实盘时段启停）
"""
TradingScheduler -- A 股交易日自动运行: 数据增量 / 晨会简报 / 模拟盘启停

单独进程的原因:
    - Web (app.py) 与调度解耦：浏览器关了不影响调度，调度挂了不影响 Web。
    - APScheduler + cron。

4 个 cron job（周一到周五，时区 Asia/Shanghai）:
    08:30   job_data_refresh   -> .env 中 CASE_A_BOARD_DATA_PREP_DIR/run_daily.py
    09:00   job_morning_brief  -> 自动生成并推送投资晨会简报
    09:30   job_start_engine   -> 启动模拟盘 LiveSimRunner
    14:55   job_stop_engine    -> 停止主循环

每个任务都可以通过 Web「系统状态」页面独立开关, 配置保存在 data/scheduler_config.json。
主循环状态在 outputs/live/live_state.json，进程重启可从最近一次 state 恢复。

用法:
    python scheduler.py
    python scheduler.py --simulate
    python scheduler.py --job data | morning | engine | all
"""
from __future__ import annotations

import argparse
import atexit
import logging
import os
import subprocess
import sys
import threading
import time
from datetime import datetime
from pathlib import Path

if sys.platform == "win32":
    os.environ.setdefault("PYTHONUTF8", "1")
    os.environ.setdefault("PYTHONIOENCODING", "utf-8")

from apscheduler.schedulers.blocking import BlockingScheduler
from apscheduler.triggers.cron import CronTrigger

THIS_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(THIS_DIR))

from dotenv import load_dotenv
from lib.paths import ENV_FILE, PROJECT_ROOT, setup_sys_path

load_dotenv(ENV_FILE)

setup_sys_path()

from lib.live_simulator import LiveSimRunner, merge_watch_codes
from lib.scheduler_config import (
    load_scheduler_config,
    is_job_enabled,
    write_heartbeat,
    refresh_heartbeat,
    set_boot_time,
)


logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
log = logging.getLogger("trading-scheduler")


def _case_a_prep_dir() -> Path | None:
    """CASE-A「板块数据准备」目录（内含 run_daily.py），由 .env CASE_A_BOARD_DATA_PREP_DIR 指定."""
    raw = (os.environ.get("CASE_A_BOARD_DATA_PREP_DIR") or "").strip()
    if not raw:
        return None
    return Path(raw).expanduser()


_CASE_A_DIR = _case_a_prep_dir()
CASE_A_RUN_DAILY = (_CASE_A_DIR / "run_daily.py") if _CASE_A_DIR else None


# ============================================================
# 任务
# ============================================================

def job_data_refresh():
    """08:30: 在项目目录下运行 run_daily.py（若未配置 CASE_A_BOARD_DATA_PREP_DIR 则跳过并打日志）"""
    log.info("[JOB] 数据增量 - 触发")
    if not is_job_enabled("data_refresh"):
        log.info("[JOB] 数据增量 - 已禁用, 跳过")
        return
    if not _CASE_A_DIR:
        log.error(
            "未配置环境变量 CASE_A_BOARD_DATA_PREP_DIR（指向内含 run_daily.py 的目录）；已跳过。"
        )
        return
    if not CASE_A_RUN_DAILY or not CASE_A_RUN_DAILY.exists():
        log.error("找不到 run_daily.py: %s", CASE_A_RUN_DAILY)
        return
    ret = subprocess.run([sys.executable, str(CASE_A_RUN_DAILY)], cwd=str(_CASE_A_DIR))
    log.info("[JOB] 数据增量 - 完成 (returncode=%s)", ret.returncode)


def job_pa_scan():
    """15:25（可配）: 价格行为批量扫描 —— 收盘后按股票池跑一遍两阶段分析并落盘."""
    log.info("[JOB] PA 批量扫描 - 触发")
    try:
        from services.pa_analysis import scan as pa_scan
    except Exception as e:  # noqa: BLE001
        log.exception("[JOB] PA 批量扫描 - 模块加载失败: %s", e)
        return
    try:
        cfg = pa_scan.load_config()
        if not cfg.get("enabled"):
            log.info("[JOB] PA 批量扫描 - 配置为禁用, 跳过")
            return
        payload = pa_scan.run_scan_sync(auto=True)
        stats = payload.get("stats") or {}
        log.info(
            "[JOB] PA 批量扫描 - 完成 scan=%s ok=%s/%s 信号=%s 闸门=%s 输入token=%s 耗时=%ss",
            payload.get("scan_id"), stats.get("ok"), stats.get("total"),
            stats.get("trades"), stats.get("gated"),
            stats.get("input_tokens"), stats.get("elapsed"),
        )
    except Exception as e:  # noqa: BLE001
        log.exception("[JOB] PA 批量扫描 - 失败: %s", e)


def _pa_scan_schedule():
    """读取 PA 扫描配置，返回 (hour, minute) 或 None（未启用/时间非法）。"""
    try:
        from services.pa_analysis import scan as pa_scan

        cfg = pa_scan.load_config()
    except Exception as e:  # noqa: BLE001
        log.warning("[REG] PA 批量扫描 - 读取配置失败: %s", e)
        return None
    if not cfg.get("enabled"):
        return None
    raw = str(cfg.get("time") or "").strip()
    try:
        hh, mm = (int(x) for x in raw.split(":", 1))
    except Exception:  # noqa: BLE001
        log.warning("[REG] PA 批量扫描 - 时间格式非法: %r（应为 HH:MM）", raw)
        return None
    if not (0 <= hh <= 23 and 0 <= mm <= 59):
        log.warning("[REG] PA 批量扫描 - 时间越界: %r", raw)
        return None
    return hh, mm


def _run_member_quality():
    """每日补齐 M3 成员节点; 已完成周节点缺失视为失败."""
    from services.rotation.rotation_core import execute_query
    from services.rotation_eval.member_quality import (
        M3_VERSION, build_member_quality_snapshots)
    rows = execute_query("SELECT MAX(trade_date) AS d FROM trade_stock_daily")
    end = str(rows[0]["d"])[:10] if rows and rows[0]["d"] else None
    if not end:
        raise RuntimeError("无行情数据, 无法构建成员快照")
    before = execute_query(
        "SELECT MAX(trade_date) AS d FROM concept_member_quality WHERE version = %s",
        (M3_VERSION,))[0]["d"]
    before_s = str(before)[:10] if before else ""
    res = build_member_quality_snapshots(
        end=end, only_missing=True, refresh_last=True)
    after = execute_query(
        "SELECT MAX(trade_date) AS d FROM concept_member_quality WHERE version = %s",
        (M3_VERSION,))[0]["d"]
    after_s = str(after)[:10] if after else ""
    if not res.get("ok") or not after_s or res.get("stale"):
        raise RuntimeError(
            f"成员快照未更新: end={end} after={after_s} "
            f"expected={res.get('expected_node')}")
    return {"ok": True, "end": end, "before": before_s,
            "after": after_s, "expected": res.get("expected_node"),
            "nodes": len(res.get("nodes") or []),
            "existing_skipped": res.get("existing_skipped")}


def job_rotation_close():
    """15:10: 收盘刷新链 -- 成员快照 / 状态(state_v2) / 事件(evt_v6) / 启动确认 / ML 信号 / 三分 / P5 退潮 / 阶段转移."""
    log.info("[JOB] 轮动收盘刷新 - 触发")
    if not is_job_enabled("data_refresh"):
        log.info("[JOB] 轮动收盘刷新 - 数据任务已禁用, 跳过")
        return

    try:
        detail = _run_member_quality()
        log.info("[JOB] 轮动收盘刷新 - member_quality 完成: %s", detail)
    except Exception as e:
        log.exception("[JOB] 轮动收盘刷新 - 成员快照失败, 中止后续计算: %s", e)
        return

    try:
        from services.collection import dragon_micro, dragon_snapshot
        tasks = {
            "attempt": dragon_micro.daily,
            "intraday": dragon_micro.daily_intraday,
            "seal": dragon_micro.daily_seal_amount,
            "lhb": dragon_snapshot.daily_lhb,
            "margin": dragon_snapshot.daily_margin,
            "block": dragon_snapshot.daily_block_trade,
            "northbound": dragon_snapshot.daily_northbound,
        }
        detail = {}
        for name, fn in tasks.items():
            try:
                detail[name] = fn()
            except Exception as e:
                detail[name] = f"ERR {str(e)[:120]}"
        log.info("[JOB] 轮动收盘刷新 - dragon_micro 完成: %s", detail)
    except Exception as e:
        log.exception("[JOB] 轮动收盘刷新 - dragon_micro 失败(继续主链): %s", e)

    steps = [
        ("micro_features", lambda: _run_micro_features()),
        ("chain", lambda: _run_chain()),
        ("hmm_state", lambda: _run_hmm_state()),
        ("hmm_stage", lambda: _run_hmm_stage()),
        ("event_label", lambda: _run_event_labels()),
        ("ignition", lambda: _run_ignition()),
        ("event_bridge", lambda: _run_event_bridge()),
        ("row_evidence", lambda: _run_row_evidence()),
        ("market_xsec", lambda: _run_market_xsec()),
        ("three_axis", lambda: _run_three_axis()),
        ("state_card", lambda: _run_state_card()),
        ("hmm_card", lambda: _run_hmm_card()),
        ("q7x", lambda: _run_q7x()),
        ("burst_quality", lambda: _run_burst_quality()),
        ("q5c_shadow", lambda: _run_q5c_shadow()),
        ("q5c_primary", lambda: _run_q5c_primary()),
        ("observation", lambda: _run_observation()),
        ("state_prior", lambda: _run_state_prior()),
        ("acceptance", lambda: _run_acceptance()),
    ]
    for name, fn in steps:
        try:
            detail = fn()
            log.info("[JOB] 轮动收盘刷新 - %s 完成: %s", name, detail)
        except Exception as e:
            log.exception("[JOB] 轮动收盘刷新 - %s 失败: %s", name, e)


def job_dragon_gap_fill():
    """17:30: 龙虎数据缺口回补, 只补缺失日期, 限速执行."""
    log.info("[JOB] 龙虎数据缺口回补 - 触发")
    if not is_job_enabled("data_refresh"):
        log.info("[JOB] 龙虎数据缺口回补 - 数据任务已禁用, 跳过")
        return
    try:
        from services.collection import dragon_snapshot
        detail = dragon_snapshot.retry_gaps(20)
        log.info("[JOB] 龙虎数据缺口回补 - 完成: %s", detail)
    except Exception as e:
        log.exception("[JOB] 龙虎数据缺口回补 - 失败: %s", e)


def _run_chain():
    """收盘主链: 修正指数 -> 轮动 -> 状态; 最近 5 个交易日, 带 60 日预热."""
    from services.rotation.chain_rebuild import rebuild
    from services.rotation.rotation_core import execute_query
    rows = execute_query(
        "SELECT DISTINCT trade_date FROM trade_stock_daily "
        "ORDER BY trade_date DESC LIMIT 5")
    dates = sorted(str(r["trade_date"])[:10] for r in rows)
    if not dates:
        return {"ok": False, "message": "原始日线为空, 无法重建"}
    res = rebuild(start=dates[0], end=dates[-1], warmup=60)
    return {"ok": res.get("ok", False), "start": dates[0], "end": dates[-1],
            "steps": list((res.get("steps") or {}).keys())}


def _run_micro_features():
    """构建最新交易日微观结构特征; 依赖龙虎每日采集, 失败不阻塞主链."""
    from services.rotation.rotation_core import execute_query
    from services.rotation_eval.micro_features import build_daily
    rows = execute_query("SELECT MAX(trade_date) AS d FROM trade_stock_daily")
    end = str(rows[0]["d"])[:10] if rows and rows[0].get("d") else None
    if not end:
        return {"ok": False, "message": "原始日线为空"}
    return build_daily(end)


def _latest_card_end() -> str | None:
    from services.rotation.rotation_core import execute_query
    rows = execute_query("SELECT MAX(trade_date) AS d FROM rotation_state_card_daily")
    return str(rows[0]["d"])[:10] if rows and rows[0].get("d") else None


def _run_market_xsec():
    """Q0 市场环境(截面); 幂等, 按当日快照重算."""
    end = _latest_card_end()
    if not end:
        return {"ok": False, "message": "状态卡为空"}
    from services.rotation_hub.market_xsec import persist
    return persist(end, end)


def _run_hmm_card():
    """状态卡写完后补 HMM 概率列(否则当天卡片缺 11 档概率与转移先验)."""
    end = _latest_card_end()
    if not end:
        return {"ok": False, "message": "状态卡为空"}
    from services.rotation_hub.card_hmm import sync_hmm_card, sync_q2_hmm
    return {"card": sync_hmm_card(end), "q2": sync_q2_hmm(end)}


def _run_q7x():
    """Q7 截面增量影子分; 必须在状态卡写入之后跑(依赖卡片概率列)."""
    end = _latest_card_end()
    if not end:
        return {"ok": False, "message": "状态卡为空"}
    from services.rotation_state.q7x import score_day
    return score_day(end)


def _run_observation():
    """预测观察期记录(逐日滚动 log-loss / top1)."""
    end = _latest_card_end()
    if not end:
        return {"ok": False, "message": "状态卡为空"}
    from services.rotation_eval.observation import record_day
    return record_day(end)


def _run_state_prior():
    """转移先验卡的离线快照(约 10 秒), 跟着日更刷新, 免得页面停在旧日期."""
    end = _latest_card_end()
    if not end:
        return {"ok": False, "message": "状态卡为空"}
    from services.rotation_eval import state_prior_eval
    payload = state_prior_eval.evaluate(end=end)
    path = state_prior_eval.save_report(payload)
    return {"ok": True, "rows": payload.get("rows"), "path": path}


def _run_acceptance():
    """P5 验收快照 + 三轴验收 history; 两者都是"每个交易日一个结论"."""
    end = _latest_card_end()
    if not end:
        return {"ok": False, "message": "状态卡为空"}
    from services.rotation_eval import acceptance, axis_validation
    acc = acceptance.build_and_save(end)
    val = axis_validation.load(end, refresh=True)
    return {"ok": bool(acc.get("ok")) and bool(val.get("ok")),
            "acceptance": acc.get("ok"), "axis_gate": val.get("gate"),
            "version": val.get("version")}


def _run_burst_quality():
    """Q5b 爆发质量; 必须在状态卡写入 Q5b 档位之后执行."""
    from services.rotation.rotation_core import execute_query
    from services.rotation_hub.burst_quality import build_daily
    rows = execute_query(
        "SELECT MAX(trade_date) AS d FROM rotation_state_card_daily")
    end = str(rows[0]["d"])[:10] if rows and rows[0].get("d") else None
    if not end:
        return {"ok": False, "message": "状态卡为空"}
    return build_daily(end)


def _run_q5c_shadow():
    """P3 M3: Q5c 影子模型; 依赖状态卡写入 Q5b 档位与微观特征."""
    from services.rotation.rotation_core import execute_query
    from services.rotation_ml.q5c_model import predict_day
    rows = execute_query(
        "SELECT MAX(trade_date) AS d FROM rotation_state_card_daily")
    end = str(rows[0]["d"])[:10] if rows and rows[0].get("d") else None
    if not end:
        return {"ok": False, "message": "状态卡为空"}
    return predict_day(end)


def _run_q5c_primary():
    """P3 M3 切换: 把当日 ML 影子预测提升为 Q5c 主口径."""
    from services.rotation.rotation_core import execute_query
    from services.rotation_ml.q5c_model import sync_primary
    rows = execute_query(
        "SELECT MAX(trade_date) AS d FROM rotation_state_card_daily")
    end = str(rows[0]["d"])[:10] if rows and rows[0].get("d") else None
    if not end:
        return {"ok": False, "message": "状态卡为空"}
    return sync_primary(end)


def _run_state_card():
    """刷新最新交易日的状态卡与信号长表 (依赖前面的 ML/P5/三分/点火)."""
    from services.rotation.rotation_core import execute_query
    from services.rotation_hub.state_card import (
        build_prior_series, compute_day, save_day)
    from services.rotation_ml.state_model import predict_range
    rows = execute_query(
        "SELECT DISTINCT trade_date FROM trade_stock_daily "
        "ORDER BY trade_date DESC LIMIT 1")
    if not rows:
        return {"ok": False, "message": "原始日线为空"}
    end = str(rows[0]["trade_date"])[:10]
    # 逐日先验包含 Q4c/Q5c 校准; build_prior 会让这两行变成 unavailable
    prior = build_prior_series("2026-01-26", end).get(end)
    if not prior:
        return {"ok": False, "message": "状态先验缺失"}
    m1 = predict_range(end, end, 1)
    m3 = predict_range(end, end, 3)
    card_rows = compute_day(end, prior, m1, m3)
    written = save_day(card_rows, end)
    return {"ok": bool(card_rows), "rows": written, "date": end,
            "model1": m1.get("gate"), "model3": m3.get("gate")}


def _run_hmm_state():
    """每日增量 HMM 11 档: 因果前向滤波, 写当日并 settle 昨日."""
    from services.rotation.rotation_core import execute_query
    from services.rotation_state.hmm_state import predict_day
    rows = execute_query("SELECT MAX(trade_date) AS d FROM trade_stock_daily")
    end = str(rows[0]["d"])[:10] if rows and rows[0].get("d") else None
    if not end:
        return "skipped: 无行情数据"
    res = predict_day(end)
    if not res.get("ok"):
        return f"skipped: {res.get('message')}"
    return (f"rows={res.get('rows')} written={res.get('written')} "
            f"dates={res.get('dates')}")


def _run_hmm_stage():
    """HMM 11 档投影进 stage_v2(hmm11) 并刷新转移/停留统计."""
    from services.rotation.rotation_core import execute_query
    from services.rotation_state import hmm_state, stage_hmm, stage_stats
    rows = execute_query("SELECT MAX(trade_date) AS d FROM trade_stock_daily")
    end = str(rows[0]["d"])[:10] if rows and rows[0].get("d") else None
    if not end:
        return "skipped: 无行情数据"
    prev = execute_query(
        "SELECT MAX(trade_date)::text AS d FROM trade_stock_daily "
        "WHERE trade_date < %s", (end,))[0]["d"][:10]
    stg = stage_hmm.run(prev, end)
    st = stage_stats.run(hmm_state.SAMPLE_START, end)
    return f"stage={stg.get('rows')} trans={st.get('rows_transition')}"


def _run_event_labels():
    """每日全量重算 evt_v7; 事件 episode 与冷却需要长窗口."""
    from services.rotation.rotation_core import execute_query
    from services.rotation_state.events_v2 import EVT_V7, persist_events
    rows = execute_query("SELECT MAX(trade_date) AS d FROM trade_stock_daily")
    end = str(rows[0]["d"])[:10] if rows and rows[0].get("d") else None
    if not end:
        return "skipped: 无行情数据"
    res = persist_events("2025-01-13", end, version=EVT_V7)
    return f"rows={res.get('rows')} end={res.get('end')}"


def _run_ignition():
    from services.rotation_hub.ignition import build_ignition_observation
    res = build_ignition_observation()
    return f"written={res.get('written')} date={res.get('date')}"


def _run_event_bridge():
    """把 evt_v6 事件与点火写成 Q7/Q8 的事件信号; 必须在点火之后."""
    from services.rotation.rotation_core import execute_query
    from services.rotation_hub.event_bridge import build_day
    rows = execute_query("SELECT MAX(trade_date) AS d FROM trade_stock_daily")
    end = str(rows[0]["d"])[:10] if rows and rows[0].get("d") else None
    if not end:
        return {"ok": False, "message": "原始日线为空"}
    return build_day(end)


def _run_row_evidence():
    """P1 事实层影子证据: Q1 结构冲突 / Q4a 微观脆弱 / Q6 事件质量."""
    from services.rotation.rotation_core import execute_query
    from services.rotation_hub.row_evidence import build_day
    rows = execute_query("SELECT MAX(trade_date) AS d FROM trade_stock_daily")
    end = str(rows[0]["d"])[:10] if rows and rows[0].get("d") else None
    if not end:
        return {"ok": False, "message": "原始日线为空"}
    return build_day(end)


def _run_three_axis():
    from services.rotation_eval.three_axis import compute_day, save_rows
    from services.rotation.rotation_core import execute_query
    from services.rotation.table_router import state_table
    rows = execute_query(f"SELECT MAX(trade_date) AS d FROM {state_table()}")
    if not rows or not rows[0].get("d"):
        return "skipped: no state date"
    d = str(rows[0]["d"])[:10]
    data = compute_day(d)
    written = save_rows(data, d, d)
    return f"written={written} date={d}"


def job_start_engine():
    log.info("[JOB] 启动主循环 - 触发")
    if not is_job_enabled("live_engine"):
        log.info("[JOB] 启动主循环 - 已禁用, 跳过")
        return
    sim = LiveSimRunner()
    if sim.status().get("running"):
        log.info("[JOB] 主循环已在运行, 跳过")
        return
    watch = merge_watch_codes([])
    if not watch:
        log.warning("[JOB] 监控池为空, 不启动")
        return
    msg = sim.start(watch_stocks=watch, dry_run=True, cycle_seconds=60)
    log.info(f"[JOB] 启动主循环 - 完成: {msg.splitlines()[0] if msg else 'OK'}")


def job_stop_engine():
    log.info("[JOB] 停止主循环 - 触发")
    if not is_job_enabled("live_engine"):
        log.info("[JOB] 停止主循环 - 已禁用, 跳过")
        return
    sim = LiveSimRunner()
    if not sim.status().get("running"):
        log.info("[JOB] 主循环未在运行, 跳过")
        return
    msg = sim.stop()
    log.info("[JOB] 停止主循环 - 完成: %s", msg or "OK")


def job_morning_brief():
    """09:00: 自动运行投资晨会工作流并推送简报."""
    log.info("[JOB] 晨会分析 - 触发")
    if not is_job_enabled("morning_brief"):
        log.info("[JOB] 晨会分析 - 已禁用, 跳过")
        return
    try:
        from services.morning.brief.graph import build_graph
        graph = build_graph()
        result = graph.invoke({
            "trigger_time":     datetime.now().isoformat(timespec="seconds"),
            "industry_level":   2,
            "top_n_industries": 5,
            "top_n_stocks":     10,
            "lookback_days":    90,
            "sample_stocks":    20,
            "messages":         [],
        })
        push_result = result.get("push_result", {})
        log.info("[JOB] 晨会分析 - 完成, 推送结果: %s", push_result)
    except Exception as e:
        log.exception("[JOB] 晨会分析 - 执行失败: %s", e)


# ============================================================
# Stage 8.7 (Z11): file-based cron spec 加载 — 对标 Cline cron spec
# ============================================================
# 设计说明（对标 Cline sdk/packages/core/src/cron/specs/）:
#     Cline 通过 cron spec 文件（yaml）定义定时任务，含 name / schedule / command 等字段，
#     由 CronReconciler 同步到 DB，CronWatcher 监听变更，CronMaterializer 物化队列，
#     CronRunner claim + execute + report。
#
# 本系统不引入 Cline 五组件架构，仅借鉴"file-based spec"理念：
#     - 扫描 agent_config/cron/ 目录下 *.yaml / *.yml 文件
#     - 每个文件定义一个 cron job（name / description / schedule / timezone / command / enabled）
#     - 解析 schedule 字段（标准 cron 表达式 "分 时 日 月 周"）为 APScheduler CronTrigger
#     - 注册到 BlockingScheduler（replace_existing=True 允许覆盖同名硬编码 job）
#
# 与现有 4 个硬编码 job 的关系:
#     - 硬编码 job 继续保留（用户规则：不要修改已正确运行的功能）
#     - yaml spec 可覆盖同名硬编码 job（如 spec name="data_refresh" 覆盖硬编码 data_refresh）
#     - yaml spec 也可新增硬编码之外的 job
#     - agent_config/cron/ 目录不存在时跳过 yaml 加载，不影响硬编码 job
#
# spec 文件示例（agent_config/cron/daily_data_refresh.yaml）:
#     ---
#     name: daily_data_refresh
#     description: 每日盘前数据刷新
#     schedule: "30 8 * * 1-5"     # 周一到周五 08:30
#     timezone: "Asia/Shanghai"
#     command: "python run_daily.py"
#     enabled: true


def _cron_specs_dir() -> Path:
    """返回 cron spec 文件目录 — Stage 8.7 新增

    目录路径: <PROJECT_ROOT>/agent_config/cron/
    """
    return PROJECT_ROOT / "agent_config" / "cron"


def load_cron_specs(specs_dir: Path | None = None) -> list[dict]:
    """加载 cron spec 文件 — Stage 8.7 新增，对标 Cline cron-reconciler

    扫描 specs_dir 下所有 *.yaml / *.yml 文件，解析为 spec 字典列表。
    单个文件解析失败时记录 warning 并跳过该文件（不影响其他文件加载）。

    Args:
        specs_dir: spec 目录路径，None 时使用默认路径 _cron_specs_dir()

    Returns:
        spec 字典列表，每个字典含 name / description / schedule / timezone /
        command / enabled 字段。目录不存在时返回空列表
    """
    specs_path = specs_dir if specs_dir is not None else _cron_specs_dir()
    if not specs_path.exists() or not specs_path.is_dir():
        return []

    try:
        import yaml
    except ImportError:
        log.warning("[CRON-SPEC] PyYAML 未安装，跳过 yaml spec 加载")
        return []

    specs: list[dict] = []
    for spec_file in sorted(specs_path.glob("*.y*ml")):
        try:
            content = spec_file.read_text(encoding="utf-8")
            data = yaml.safe_load(content)
            if not isinstance(data, dict):
                log.warning("[CRON-SPEC] %s 顶层非 dict，跳过", spec_file.name)
                continue
            # 校验必填字段
            name = data.get("name")
            schedule = data.get("schedule")
            command = data.get("command")
            if not name or not schedule or not command:
                log.warning(
                    "[CRON-SPEC] %s 缺少必填字段（name/schedule/command），跳过",
                    spec_file.name,
                )
                continue
            spec = {
                "name": str(name),
                "description": str(data.get("description", "")),
                "schedule": str(schedule),
                "timezone": str(data.get("timezone", "Asia/Shanghai")),
                "command": str(command),
                "enabled": bool(data.get("enabled", True)),
                "source_file": spec_file.name,
            }
            specs.append(spec)
            log.info(
                "[CRON-SPEC] 加载 %s: name=%s schedule=%s",
                spec_file.name, spec["name"], spec["schedule"],
            )
        except Exception as e:
            log.warning("[CRON-SPEC] 解析 %s 失败: %s", spec_file.name, e)
            continue

    return specs


def _parse_cron_schedule(schedule: str) -> CronTrigger | None:
    """解析 cron 表达式为 CronTrigger — Stage 8.7 新增

    支持标准 5 字段 cron 表达式 "分 时 日 月 周"（如 "30 8 * * 1-5"）。
    解析失败时返回 None（调用方决定是否跳过该 job）。

    Args:
        schedule: 标准 cron 表达式

    Returns:
        CronTrigger 实例，解析失败时返回 None
    """
    fields = schedule.strip().split()
    if len(fields) != 5:
        log.warning("[CRON-SPEC] schedule 字段数不为 5: %s", schedule)
        return None
    try:
        return CronTrigger(
            minute=fields[0],
            hour=fields[1],
            day=fields[2],
            month=fields[3],
            day_of_week=fields[4],
        )
    except Exception as e:
        log.warning("[CRON-SPEC] schedule 解析失败 %s: %s", schedule, e)
        return None


def _make_spec_job_executor(command: str, spec_name: str):
    """构造 spec job 的执行函数 — Stage 8.7 新增

    返回一个无参函数，执行时通过 subprocess 运行 command。
    command 默认在 PROJECT_ROOT 下执行。

    Args:
        command: 要执行的命令（如 "python run_daily.py"）
        spec_name: spec 名称（用于日志标识）

    Returns:
        无参可调用函数，供 sched.add_job 注册
    """
    def _execute():
        log.info("[CRON-SPEC] %s - 触发, command=%s", spec_name, command)
        # 用 shell=True 支持复杂命令（含管道 / 重定向）
        ret = subprocess.run(
            command,
            shell=True,
            cwd=str(PROJECT_ROOT),
            env=os.environ.copy(),
        )
        log.info(
            "[CRON-SPEC] %s - 完成 (returncode=%s)",
            spec_name, ret.returncode,
        )
    return _execute


def register_cron_specs(sched: BlockingScheduler, specs: list[dict]) -> int:
    """将 yaml spec 注册到 BlockingScheduler — Stage 8.7 新增

    对每个 spec:
        1. 跳过 enabled=False 的 spec
        2. 解析 schedule 为 CronTrigger，解析失败跳过
        3. 构造执行函数
        4. 调用 sched.add_job 注册（replace_existing=True 允许覆盖同名硬编码 job）

    Args:
        sched: BlockingScheduler 实例
        specs: load_cron_specs 返回的 spec 字典列表

    Returns:
        成功注册的 spec 数量
    """
    registered = 0
    for spec in specs:
        if not spec["enabled"]:
            log.info("[CRON-SPEC] %s 已禁用，跳过注册", spec["name"])
            continue

        trigger = _parse_cron_schedule(spec["schedule"])
        if trigger is None:
            continue

        executor = _make_spec_job_executor(spec["command"], spec["name"])
        try:
            sched.add_job(
                executor,
                id=spec["name"],
                name=spec.get("description") or spec["name"],
                trigger=trigger,
                timezone=spec["timezone"],
                replace_existing=True,
            )
            log.info(
                "[CRON-SPEC] 注册 job: id=%s schedule=%s tz=%s",
                spec["name"], spec["schedule"], spec["timezone"],
            )
            registered += 1
        except Exception as e:
            log.warning("[CRON-SPEC] 注册 %s 失败: %s", spec["name"], e)
            continue

    return registered


# ============================================================
# 主入口
# ============================================================

def _start_heartbeat_thread():
    """启动后台心跳刷新线程, 每 30 秒更新一次 scheduler_heartbeat.json."""
    set_boot_time()
    write_heartbeat(running=True)

    def _loop():
        while True:
            time.sleep(30)
            try:
                refresh_heartbeat()
            except Exception as e:
                log.warning("[HEARTBEAT] 刷新心跳失败: %s", e)

    t = threading.Thread(target=_loop, daemon=True, name="scheduler-heartbeat")
    t.start()
    return t


def _on_exit():
    """正常退出时标记 scheduler 离线."""
    try:
        write_heartbeat(running=False)
        log.info("[EXIT] 心跳已标记为离线")
    except Exception as e:
        log.warning("[EXIT] 标记离线失败: %s", e)


def main():
    parser = argparse.ArgumentParser(
        description="实盘工作台调度器（与 app.py 共用 .env）",
        formatter_class=argparse.RawTextHelpFormatter,
    )
    parser.add_argument(
        "--simulate", action="store_true",
        help="模拟模式: 立刻把每个 job 跑一次然后退出",
    )
    parser.add_argument(
        "--job",
        choices=["data", "morning", "engine", "pa-scan", "all"],
        default="all",
        help="只注册某一组 job: data | morning | engine | pa-scan | all（默认）",
    )
    args = parser.parse_args()

    # 读取并打印当前开关配置
    cfg = load_scheduler_config()

    if args.simulate:
        log.info("=" * 60)
        log.info("[SIMULATE] 模拟模式")
        log.info("[SIMULATE] 配置: data_refresh=%s morning_brief=%s live_engine=%s",
                 cfg["data_refresh"], cfg["morning_brief"], cfg["live_engine"])
        log.info("=" * 60)
        if args.job in ("data", "all"):
            job_data_refresh()
        if args.job in ("data", "all"):
            job_rotation_close()
        if args.job in ("morning", "all"):
            job_morning_brief()
        if args.job in ("engine", "all"):
            job_start_engine()
            job_stop_engine()
        # PA 批量扫描会真实调用模型（一只票约 16 万输入 token），
        # 所以只在显式 --job pa-scan 时才模拟执行，避免 --job all 误触发一整池分析。
        if args.job == "pa-scan":
            job_pa_scan()
        else:
            log.info("[SIMULATE] PA 批量扫描需显式 --job pa-scan 才执行，本次跳过")
        return

    sched = BlockingScheduler(timezone="Asia/Shanghai")

    if args.job in ("data", "all"):
        sched.add_job(
            job_data_refresh,
            id="data_refresh",
            name="08:30 数据增量",
            trigger=CronTrigger(hour=8, minute=30, day_of_week="mon-fri",
                                timezone="Asia/Shanghai"),
        )
        log.info("[REG] 08:30 CASE_A_BOARD_DATA_PREP_DIR -> run_daily.py")
        sched.add_job(
            job_rotation_close,
            id="rotation_close",
            name="15:10 轮动收盘刷新",
            trigger=CronTrigger(hour=15, minute=10, day_of_week="mon-fri",
                                timezone="Asia/Shanghai"),
        )
        log.info("[REG] 15:10 v2 状态 / evt_v3 事件 / 启动确认观察 / ML 信号")
        sched.add_job(
            job_dragon_gap_fill,
            id="dragon_gap_fill",
            name="17:30 龙虎缺口回补",
            trigger=CronTrigger(hour=17, minute=30, day_of_week="mon-fri",
                                timezone="Asia/Shanghai"),
        )
        log.info("[REG] 17:30 龙虎数据缺口回补")

    if args.job in ("morning", "all"):
        sched.add_job(
            job_morning_brief,
            id="morning_brief",
            name="09:00 晨会分析",
            trigger=CronTrigger(hour=9, minute=0, day_of_week="mon-fri",
                                timezone="Asia/Shanghai"),
        )
        log.info("[REG] 09:00 晨会分析")

    if args.job in ("engine", "all"):
        sched.add_job(
            job_start_engine,
            id="start_engine",
            name="09:30 启动主循环",
            trigger=CronTrigger(hour=9, minute=30, day_of_week="mon-fri",
                                timezone="Asia/Shanghai"),
        )
        sched.add_job(
            job_stop_engine,
            id="stop_engine",
            name="14:55 停止主循环",
            trigger=CronTrigger(hour=14, minute=55, day_of_week="mon-fri",
                                timezone="Asia/Shanghai"),
        )
        log.info("[REG] 09:30 / 14:55 引擎启停")

    if args.job in ("pa-scan", "data", "all"):
        schedule = _pa_scan_schedule()
        if schedule:
            hh, mm = schedule
            sched.add_job(
                job_pa_scan,
                id="pa_scan",
                name=f"{hh:02d}:{mm:02d} 价格行为批量扫描",
                trigger=CronTrigger(hour=hh, minute=mm, day_of_week="mon-fri",
                                    timezone="Asia/Shanghai"),
            )
            log.info("[REG] %02d:%02d 价格行为批量扫描（agent_config/pa_scan.json）", hh, mm)
        else:
            log.info("[REG] 价格行为批量扫描未启用（agent_config/pa_scan.json 的 enabled=false），跳过")

    # Stage 8.7 (Z11): 加载并注册 yaml cron spec — 对标 Cline file-based cron spec
    # agent_config/cron/ 目录不存在时返回空列表，不影响硬编码 job
    # yaml spec 可覆盖同名硬编码 job（replace_existing=True）
    if args.job == "all":
        specs = load_cron_specs()
        if specs:
            registered_count = register_cron_specs(sched, specs)
            log.info("[REG] yaml cron spec: 加载 %d 个, 注册 %d 个", len(specs), registered_count)
        else:
            log.info("[REG] agent_config/cron/ 无 yaml spec 或目录不存在, 跳过")

    # 启动心跳并注册退出清理
    _start_heartbeat_thread()
    atexit.register(_on_exit)

    log.info("=" * 60)
    log.info("[BOOT] 调度器前台运行（Ctrl+C 退出） cwd=%s", PROJECT_ROOT)
    log.info("       当前时间 %s", datetime.now().strftime("%Y-%m-%d %H:%M:%S"))
    log.info("       配置: data_refresh=%s morning_brief=%s live_engine=%s",
             cfg["data_refresh"], cfg["morning_brief"], cfg["live_engine"])
    log.info("=" * 60)

    try:
        sched.start()
    except (KeyboardInterrupt, SystemExit):
        log.info("[EXIT] 调度器已退出")


# ============================================================
# Stage 14.2 (Z11): Cron 完整架构入口 — 对标 Cline cron 完整模块
# CronReconciler + CronMaterializer + CronRunner 三件套
# ============================================================


def start_scheduler_with_cron(
    specs_dir: Path | None = None,
    store_path: Path | None = None,
    enable_reconcile_loop: bool = True,
) -> BlockingScheduler:
    """启动带完整 cron 架构的 scheduler — Stage 14.2 新增

    相比 main() 的硬编码 job，此入口:
        1. 初始 reconcile yaml spec 到 scheduler
        2. 启动 daemon 线程定期 reconcile（spec 变更自动生效）
        3. spec 和 job 状态持久化到 cron_store.json

    保留原有 load_cron_specs / register_cron_specs 函数（向后兼容），
    此函数作为推荐入口供需要完整 cron 架构的场景使用。

    Args:
        specs_dir: spec 目录路径，None 时使用默认 _cron_specs_dir()
        store_path: 状态持久化文件路径，None 时使用默认 agent_config/cron_store.json
        enable_reconcile_loop: 是否启动定期 reconcile 线程，False 时仅初始 reconcile

    Returns:
        已启动的 BlockingScheduler 实例
    """
    from agent.cron_materializer import CronMaterializer
    from agent.cron_reconciler import CronReconciler

    specs_path = specs_dir if specs_dir is not None else _cron_specs_dir()
    store_file = store_path if store_path is not None else (PROJECT_ROOT / "agent_config" / "cron_store.json")

    sched = BlockingScheduler(timezone="Asia/Shanghai")
    materializer = CronMaterializer(store_file)
    reconciler = CronReconciler(
        sched=sched,
        specs_dir=specs_path,
        materializer=materializer,
    )

    # 初始 reconcile
    result = reconciler.reconcile()
    log.info(
        "[CRON-ARCH] 初始 reconcile: added=%d, removed=%d, updated=%d",
        len(result["added"]), len(result["removed"]), len(result["updated"]),
    )

    # 启动定期 reconcile 线程（daemon）
    if enable_reconcile_loop:
        import asyncio as _asyncio
        t = threading.Thread(
            target=lambda: _asyncio.run(reconciler.start()),
            daemon=True,
            name="cron-reconciler",
        )
        t.start()
        log.info("[CRON-ARCH] reconcile 线程已启动（interval=60s）")

    return sched


if __name__ == "__main__":
    main()
