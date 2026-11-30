# -*- coding: utf-8 -*-
"""手动轮动收盘刷新: v3 链路 + 事件/点火/ML/三分/P5/阶段转移.

用于数据采集页「基础数据一键采集」的最后一步, 不依赖 scheduler 自动任务。
默认刷新最近 5 个交易日; 若中间漏跑, 自动从共同最新日期补齐(默认最多 30 个
交易日), 缺失交易日的成员快照沿用不晚于当日的最近周节点。
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SCRIPTS = Path(__file__).resolve().parent
for p in (ROOT, SCRIPTS):
    if str(p) not in sys.path:
        sys.path.insert(0, str(p))

if sys.platform == "win32":
    os.environ.setdefault("PYTHONUTF8", "1")
    os.environ.setdefault("PYTHONIOENCODING", "utf-8")

from dotenv import load_dotenv

from lib.paths import ENV_FILE
from services.rotation.rotation_core import execute_query
from services.rotation.table_router import state_table
from services.rotation.chain_rebuild import rebuild
from services.rotation_state.versions import STATE_MAIN

load_dotenv(ENV_FILE)


def _trading_dates(end: str, days: int) -> list:
    rows = execute_query(
        "SELECT DISTINCT trade_date FROM trade_stock_daily "
        "WHERE trade_date <= %s ORDER BY trade_date DESC LIMIT %s",
        (end, days))
    return sorted(str(r["trade_date"])[:10] for r in rows)


def _latest_trade_date() -> str:
    rows = execute_query("SELECT MAX(trade_date) AS d FROM trade_stock_daily")
    return str(rows[0]["d"])[:10] if rows and rows[0]["d"] else ""


def _latest_table_date(table: str) -> str:
    rows = execute_query(f"SELECT MAX(trade_date) AS d FROM {table}")
    return str(rows[0]["d"])[:10] if rows and rows[0]["d"] else ""


def _last_complete_date() -> str:
    """概念链路三张表的共同最新日期; 任一为空时返回空, 触发整窗补齐."""
    from services.rotation.rotation_core import concept_index_table
    from services.rotation.table_router import rotation_table
    tables = (concept_index_table(), rotation_table(), state_table())
    vals = [_latest_table_date(t) for t in tables]
    if not all(vals):
        return ""
    return min(vals)


def _catchup_plan(end: str, refresh_days: int, catchup_days: int) -> dict:
    """计算链路起点与缺失派生日期; 缺口超过窗口时截断并提示.

    缺日不需要补成员快照: E(t) 取不晚于当日的最近周节点, 自然沿用上周节点。
    """
    days = max(int(catchup_days), int(refresh_days), 1)
    win = _trading_dates(end, days)
    if not win:
        return {"chain_start": end, "derived_dates": [], "truncated": False}
    refresh_start = _trading_dates(end, max(int(refresh_days), 1))[0]
    last_done = _last_complete_date()
    truncated = bool(last_done and last_done < win[0])
    if last_done:
        gap = [d for d in win if d > last_done]
        gap_start = gap[0] if gap else end
    else:
        gap_start = win[0]
    chain_start = max(win[0], min(refresh_start, gap_start))

    missing = set()
    for table in ("rotation_state_card_daily", "rotation_score_daily"):
        rows = execute_query(
            f"SELECT DISTINCT trade_date FROM {table} "
            "WHERE trade_date BETWEEN %s AND %s", (win[0], end))
        have = {str(r["trade_date"])[:10] for r in rows}
        missing |= {d for d in win if d not in have}
    if last_done:
        missing |= {d for d in win if d > last_done}
    missing.discard(end)
    return {"chain_start": chain_start,
            "derived_dates": sorted(missing),
            "truncated": truncated}


def _latest_member_node(version: str = "m3_v1") -> str:
    rows = execute_query(
        "SELECT MAX(trade_date) AS d FROM concept_member_quality WHERE version = %s",
        (version,))
    return str(rows[0]["d"])[:10] if rows and rows[0]["d"] else ""


def _ensure_member_snapshot(end: str) -> dict:
    """补齐缺失的 M3 成员节点; 已完成周节点缺失则中止后续计算.

    周节点只在每周最后一个交易日生成, 周内沿用上周节点, 保持周内静态;
    历史日期仍按 <= 目标日的最近节点取值, 不产生前视。
    """
    from services.rotation_eval.member_quality import (
        M3_VERSION, build_member_quality_snapshots)

    before = _latest_member_node(M3_VERSION)
    res = build_member_quality_snapshots(
        end=end, only_missing=True, refresh_last=True)
    after = _latest_member_node(M3_VERSION)
    ok = bool(res.get("ok")) and bool(after) and not res.get("stale")
    return {
        "ok": ok,
        "before": before,
        "after": after,
        "expected": res.get("expected_node"),
        "stale": bool(res.get("stale")),
        "result": res,
    }


def _ensure_dragon_micro(end: str) -> dict:
    """轮动链路自检: 当日 attempt 缺失时先补齐结构/质量依赖的龙虎数据.

    15:10 调度会在轮动前采集龙虎微观; 手动一键采集若顺序颠倒或当天只跑了
    轮动, 这里兜底补一次, 避免 structure 因 attempt 缺日直接失败。
    """
    rows = execute_query(
        "SELECT 1 FROM dragon_limit_attempt_daily "
        "WHERE trade_date = %s LIMIT 1", (end,))
    if rows:
        return {"ok": True, "skipped": True, "message": "attempt 已覆盖"}
    from services.collection import dragon_micro, dragon_snapshot
    detail = {}
    for name, fn in (
        ("attempt", dragon_micro.daily),
        ("intraday", dragon_micro.daily_intraday),
        ("lhb", dragon_snapshot.daily_lhb),
        ("margin", dragon_snapshot.daily_margin),
    ):
        try:
            detail[name] = fn()
        except Exception as e:
            detail[name] = f"ERR {str(e)[:160]}"
    return {"ok": True, "detail": detail}


def _catchup_derived(dates: list) -> dict:
    """按日更顺序补齐缺失交易日的派生表.

    顺序与日更一致: 点火 -> ML -> 三分 -> P5 -> 阶段 -> 状态卡 -> 观察。
    成员快照不在这里构建: E(t) 取不晚于当日的最近周节点。
    """
    from services.rotation_eval.micro_features import build as build_micro_features
    from services.rotation_eval.micro_features import previous_trade_date
    from services.rotation_eval.observation import OBS_START, record_day
    from services.rotation_eval.three_axis import compute_day as axis_day
    from services.rotation_eval.three_axis import save_rows as axis_save
    from services.rotation_hub.event_bridge import build_day as build_event_bridge
    from services.rotation_hub.ignition import build_ignition_observation
    from services.rotation_hub.row_evidence import build_day as build_row_evidence
    from services.rotation_hub.burst_quality import build_daily as build_burst_quality
    from services.rotation_hub.state_card import build_prior_series
    from services.rotation_hub.state_card import compute_day as card_day
    from services.rotation_hub.state_card import save_day as card_save
    from services.rotation_hub.structure import build as build_structure
    from services.rotation_ml.q5c_model import predict_day as predict_q5c
    from services.rotation_ml.state_model import predict_range

    out = {"ok": True, "dates": dates, "failed": [], "rows": {}}
    # Q5b 结构先于状态卡: 当日涨停结构按 E(t) 重建后再判档
    struct_res = build_structure(dates[0], dates[-1])
    out["structure"] = struct_res
    # 微观特征先于状态卡: Q5b 质量与后续结构证据都依赖它。
    # 两融用 T-1 变化与 T-1 成交额, 区间首日需要再往前一天取上下文。
    micro_start = previous_trade_date(dates[0]) or dates[0]
    micro_start = previous_trade_date(micro_start) or micro_start
    try:
        out["micro_features"] = build_micro_features(micro_start, dates[-1])
    except Exception as e:
        out["micro_features"] = {"ok": False, "error": str(e)}
    priors = build_prior_series("2026-01-26", dates[-1])
    for d in dates:
        try:
            build_ignition_observation(d)
            # Q7/Q8 事件桥: 必须在点火之后、三分之前写
            build_event_bridge(d)
            # P1 事实证据: Q1 结构冲突 / Q4a 微观脆弱 / Q6 事件质量
            build_row_evidence(d)
            # Q5c 爆发分先写入长表, 状态卡下方会读它做佐证/校准
            q5c = predict_q5c(d)
            if not q5c.get("ok"):
                raise RuntimeError(f"Q5c: {q5c.get('message')}")
            axis_rows = axis_day(d)
            if axis_rows:
                axis_save(axis_rows, d, d)
            prior = priors.get(d)
            if not prior:
                raise RuntimeError("状态先验缺失")
            m1 = predict_range(d, d, 1)
            m3 = predict_range(d, d, 3)
            if not m1.get("ok") or not m3.get("ok"):
                raise RuntimeError(
                    f"状态模型: {m1.get('message') or m3.get('message')}")
            card_rows = card_day(d, prior, m1, m3)
            if card_rows:
                out["rows"][d] = card_save(card_rows, d)
            # Q5b 质量是下游影子: 失败只记录, 不把当日核心状态卡判为失败
            try:
                out.setdefault("burst_quality", {})[d] = build_burst_quality(d)
            except Exception as e:
                out.setdefault("burst_quality_errors", []).append(
                    {"date": d, "error": str(e)})
            if d >= OBS_START:
                record_day(d)
            print(f"[CATCHUP] {d} ok", flush=True)
        except Exception as e:
            out["ok"] = False
            out["failed"].append({"date": d, "error": str(e)})
            print(f"[CATCHUP] {d} fail: {e}", flush=True)
    return out


def run_steps(start: str, end: str, event_start: str,
              steps: set, catchup_dates: list | None = None) -> dict:
    out: dict = {"start": start, "end": end, "event_start": event_start,
                 "steps": {}}

    def _do(name: str, fn):
        print(f"[START] {name}", flush=True)
        t0 = time.time()
        try:
            detail = fn()
            ok = not (isinstance(detail, dict) and detail.get("ok") is False)
            out["steps"][name] = {"ok": ok, "detail": detail,
                                  "sec": round(time.time() - t0, 1)}
            print(f"[{'OK' if ok else 'FAIL'}] {name}: {detail}", flush=True)
        except Exception as e:
            out["steps"][name] = {"ok": False, "error": str(e),
                                  "sec": round(time.time() - t0, 1)}
            print(f"[FAIL] {name}: {e}", flush=True)

    if "members" in steps:
        _do("members", lambda: _ensure_member_snapshot(end))
        if not out["steps"]["members"].get("ok"):
            out["ok"] = False
            out["aborted"] = "成员快照未更新或滞后, 停止后续计算"
            print("[ABORT] 成员快照未更新或滞后, 停止后续计算", flush=True)
            return out
        # 板块成员快照(共享基础设施, 供板块广度等子系统读)之前没人写, 停在 11-11。
        # 它只允许快照最新交易日(历史成员不可回填), 所以补算时失败不算错。
        from services.rotation_state.membership import snapshot_sector_members
        _do("sector_members", lambda: snapshot_sector_members(end))

    if "micro_features" in steps:
        # 结构/质量依赖 attempt 与龙虎微观; attempt 缺日时先兜底补齐
        _do("dragon_micro", lambda: _ensure_dragon_micro(end))
        from services.rotation_eval.micro_features import build_daily
        _do("micro_features", lambda: build_daily(end))

    if "chain" in steps:
        _do("chain", lambda: rebuild(start=start, end=end, warmup=60))

    if "hmm" in steps:
        # HMM 11 档: 补缺口/日常因果推断 -> stage_v2 投影 -> 转移统计 -> 状态卡影子列
        # -> Q2 的 11 档 ML 预测(主口径列 p_next1_hmm/p_next3_hmm)
        from services.rotation_state import hmm_state, stage_hmm, stage_stats
        from services.rotation_hub.state_card import sync_hmm_card, sync_q2_hmm
        from services.rotation_ml.state_model import predict_range
        # 单一口径: 每次推理都写 11 档主口径列, 不存在"影子模式"

        def _hmm():
            gap = hmm_state.catch_up(end)
            if gap.get("skipped"):
                # 无缺口: 常规日更(写当日 + settle 昨日)
                pred = hmm_state.predict_day(end)
                if not pred.get("ok"):
                    return
                dates = pred.get("dates") or [end]
                written = pred.get("written")
            else:
                dates = gap.get("dates") or [end]
                written = gap.get("rows")
            stg = stage_hmm.run(dates[0], end)
            st = stage_stats.run(hmm_state.SAMPLE_START, end)
            # P0-1 settle 会把昨日重算一遍, 卡也要同步那几天, 否则卡上留的是
            # "待确认"时的旧档(与 stage 表不一致)。
            card = {"updated": 0}
            for d in dates:
                cr = sync_hmm_card(d)
                card["updated"] += int(cr.get("updated") or 0)
            q2 = {"updated": 0}
            # 模型推理要覆盖写到卡上的每日, 且窗口需向前多取几日供路径特征
            m1 = predict_range(hmm_state.SAMPLE_START, end, 1)
            m3 = predict_range(hmm_state.SAMPLE_START, end, 3)
            if m1.get("ok") and m3.get("ok"):
                for d in dates:
                    r = sync_q2_hmm(d, m1, m3)
                    q2["updated"] += int(r.get("updated") or 0)
            else:
                q2 = {"updated": 0,
                      "message": m1.get("message") or m3.get("message")}
            return {"dates": dates, "written": written,
                    "stage": stg.get("rows"),
                    "trans": st.get("rows_transition"),
                    "card": card.get("updated"),
                    "q2_pred": q2.get("updated"),
                    **({"q2_msg": q2["message"]} if q2.get("message") else {})}

        _do("hmm", _hmm)

    if "events" in steps:
        # 事件口径唯一: evt_v7（evt_v6 为六档时代的靶子定义，已随旧口径删除）
        # persist_events 返回扁平 dict(ok/version/rows/counts), 不能再按版本名取子键
        from services.rotation_state.events_v2 import EVT_V7, persist_events
        _do("events", lambda: persist_events(
            "2025-01-13", end, version=EVT_V7))

    if "ignition" in steps:
        from services.rotation_hub.ignition import build_ignition_observation
        _do("ignition", lambda: build_ignition_observation(end))

    if "event_bridge" in steps:
        from services.rotation_hub.event_bridge import build_day as build_event_bridge
        _do("event_bridge", lambda: build_event_bridge(end))

    if "row_evidence" in steps:
        from services.rotation_hub.row_evidence import build_day as build_row_evidence
        _do("row_evidence", lambda: build_row_evidence(end))

    # Q0 市场环境(q0_xsec_market_regime)原来只由 manual 脚本 run_row_healthcheck.py
    # 写, 不进每日链路 → 2026-11-16 之后停更。这里补进默认步骤。
    if "market_xsec" in steps:
        from services.rotation_hub.market_xsec import persist as persist_xsec
        _do("market_xsec", lambda: persist_xsec(end, end))

    if "three_axis" in steps:
        from services.rotation_eval.three_axis import compute_day, save_rows
        def _axis():
            rows = compute_day(end)
            written = save_rows(rows, end, end) if rows else 0
            return {"ok": bool(rows), "rows": written, "date": end,
                    "message": None if rows else "当日无轮动数据"}
        _do("three_axis", _axis)

    if "state_card" in steps:
        from services.rotation_hub.state_card import (
            build_prior_series, compute_day, save_day)
        from services.rotation_hub.structure import build as build_structure
        from services.rotation_ml.state_model import predict_range
        # Q5b 结构先于状态卡: 当日涨停结构按 E(t) 重建后再判档
        _do("structure", lambda: build_structure(end, end))
        def _state_card():
            # 必须用逐日先验: build_prior 不含 Q4c/Q5c 校准, 会导致两行 unavailable
            prior = build_prior_series("2026-01-26", end).get(end)
            if not prior:
                return {"ok": False, "message": "状态先验缺失"}
            m1 = predict_range(end, end, 1)
            m3 = predict_range(end, end, 3)
            rows = compute_day(end, prior, m1, m3)
            written = save_day(rows, end)
            return {"ok": bool(rows), "rows": written, "date": end,
                    "model1": m1.get("gate"), "model3": m3.get("gate")}
        _do("state_card", _state_card)
        # hmm 步骤在状态卡之前跑, 当天卡片还不存在 -> current_state_hmm / p_next1_hmm /
        # p_next3_hmm / 转移先验(node三列为空) 全部没落上, 当天详情缺 11 档概率,
        # 要等次日 hmm 再补。卡片写完后补一次同步(2026-11-30 踩过: acceptance 报
        # "卡片Q1Q2: [当天]", overview 因 prior3 为空走到 NameError 分支)。
        from services.rotation_hub.card_hmm import sync_hmm_card, sync_q2_hmm
        _do("hmm_card", lambda: {"card": sync_hmm_card(end), "q2": sync_q2_hmm(end)})

    if "q7x" in steps:
        from services.rotation_state.q7x import score_day as q7x_score
        _do("q7x", lambda: q7x_score(end))

    if "burst_quality" in steps:
        from services.rotation_hub.burst_quality import build_daily as build_burst_quality
        _do("burst_quality", lambda: build_burst_quality(end))

    if "q5c_shadow" in steps:
        # P3 M3: Q5c 影子模型, 只写 shadow 信号, 不进主口径
        from services.rotation_ml.q5c_model import predict_day as predict_q5c
        _do("q5c_shadow", lambda: predict_q5c(end))

    if "q5c_primary" in steps:
        # P3 M3 切换: 把当日 ML 影子预测提升为 Q5c 主口径并同步状态卡
        from services.rotation_ml.q5c_model import sync_primary
        _do("q5c_primary", lambda: sync_primary(end))

    if "catchup" in steps:
        pending = [d for d in (catchup_dates or []) if d != end]
        if not pending:
            _do("catchup", lambda: {"ok": True, "dates": [],
                                    "message": "无缺失交易日"})
        else:
            _do("catchup", lambda: _catchup_derived(pending))

    if "observation" in steps:
        from services.rotation_eval.observation import record_day, status
        def _observation():
            rec = record_day(end)
            st = status()
            return {"ok": bool(rec.get("ok")), "record": rec, "status": st}
        _do("observation", _observation)

    if "state_prior" in steps:
        # 转移先验卡读 data/r5_2_state_prior_eval.json(离线快照)。生成只要 10 秒左右,
        # 放进日更链路, 免得这张卡的数字停在最后一次手动重算的日期。
        from services.rotation_eval import state_prior_eval
        def _state_prior():
            payload = state_prior_eval.evaluate(end=end)
            path = state_prior_eval.save_report(payload)
            return {"ok": True, "rows": payload.get("rows"), "path": path}
        _do("state_prior", _state_prior)

    if "acceptance" in steps:
        # 每日验收快照: 20 日滚动窗口的 A/B/C/D 四段指标 + 本次链路耗时/步骤状态。
        # 单独落一张表, 页面读它看趋势; 失败不影响主链路成败。
        from services.rotation_eval import acceptance
        def _acceptance():
            summary = {k: {"ok": v.get("ok"), "sec": v.get("sec")}
                       for k, v in out["steps"].items()}
            return acceptance.build_and_save(
                end, steps_summary=summary,
                elapsed=round(sum(v.get("sec") or 0
                                  for v in out["steps"].values()), 1))
        _do("acceptance", _acceptance)
        # 三轴验收也每天算一次并落 history 表(页面看最近 30 天 gate 轨迹);
        # 口径是"每个交易日一个结论", 因此必须逐日写, 不能只在有人打开页面时才写。
        from services.rotation_eval import axis_validation
        def _axis_validation():
            val = axis_validation.load(end, refresh=True)
            return {"ok": bool(val.get("ok")), "version": val.get("version"),
                    "gate": val.get("gate"), "pass_count": val.get("pass_count")}
        _do("axis_validation", _axis_validation)
        # 步骤本身耗时只有跑完才知道: 补写一次 steps/总时长
        try:
            total = round(sum(v.get("sec") or 0
                              for v in out["steps"].values()), 1)
            acceptance.patch_run(end, {k: {"ok": v.get("ok"),
                                           "sec": v.get("sec")}
                                       for k, v in out["steps"].items()}, total)
        except Exception:
            pass

    out["ok"] = all(v.get("ok") for v in out["steps"].values())
    return out


def main():
    parser = argparse.ArgumentParser(description="手动轮动收盘刷新")
    parser.add_argument("--end", default=None, help="结束日期, 默认最新交易日")
    parser.add_argument("--days", type=int, default=5, help="链路常规刷新交易日数")
    parser.add_argument("--catchup-days", type=int, default=30,
                        help="漏跑后自动补齐的最大交易日数")
    parser.add_argument("--event-days", type=int, default=30, help="事件重算交易日数")
    parser.add_argument("--steps", default="members,micro_features,chain,hmm,events,ignition,event_bridge,row_evidence,market_xsec,three_axis,state_card,hmm_card,q7x,burst_quality,q5c_shadow,q5c_primary,catchup,observation,state_prior,acceptance",
                        help="逗号分隔, 可选 members/micro_features/chain/hmm/events/ignition/event_bridge/row_evidence/market_xsec/three_axis/structure/state_card/hmm_card/q7x/burst_quality/q5c_shadow/q5c_primary/catchup/observation/state_prior/acceptance")
    args = parser.parse_args()

    end = args.end or _latest_trade_date()
    if not end:
        print("[FAIL] 无 trade_stock_daily 数据", flush=True)
        return 1
    plan = _catchup_plan(end, args.days, args.catchup_days)
    start = plan["chain_start"]
    if plan["truncated"]:
        print(f"[WARN] 数据缺口超过 {args.catchup_days} 个交易日, "
              f"本次只补齐最近 {args.catchup_days} 个交易日", flush=True)
    print(f"[PLAN] chain {start} ~ {end}, 待补派生日期 "
          f"{len(plan['derived_dates'])} 个", flush=True)
    event_dates = _trading_dates(end, max(args.event_days, args.days))
    event_start = event_dates[0] if event_dates else end
    steps = {s.strip() for s in args.steps.split(",") if s.strip()}

    result = run_steps(start, end, event_start, steps,
                       plan["derived_dates"])
    result["plan"] = plan
    print(json.dumps(result, ensure_ascii=False, indent=2, default=str))
    return 0 if result.get("ok") else 1


if __name__ == "__main__":
    sys.exit(main())
