# -*- coding: utf-8 -*-
"""轮动中心评估 API (M4).

只返回诊断报告, 不触发任何写库或线上参数变更。
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Optional

from fastapi import APIRouter, Query

from services.dragon_review.query import _clean_nan
from services.rotation.rotation_core import execute_query, member_set_eval_start
from services.rotation.table_router import state_table
from services.rotation_ml.serving import load_ml_signals, signal_mode
from services.rotation_ml.regime import build_regime_report
from services.rotation_eval.display_groups import load_display_groups
from services.rotation_eval.ebb_risk_report import build_ebb_risk_report
from services.rotation_eval.event_report import build_event_report
from services.rotation_eval.event_live import build_event_live
from services.rotation_eval.ebb_pipeline import LABEL_VERSION_V2
from services.rotation_eval.member_filter import build_member_filter_compare
from services.rotation_eval.member_quality import build_member_quality_report
from services.rotation_eval.model_ops import list_models, promote, retrain, rollback
from services.rotation_eval.report import build_report
from services.rotation_eval.risk_score_report import build_risk_score_report
from services.rotation_eval.state_consistency import build_state_report
from services.rotation_eval.weights import build_calibration
from services.rotation_hub.ignition import load_observations
from services.rotation_hub.state_card import load_state_card
from services.rotation_hub.three_axis_view import load_three_axis

router = APIRouter()

ROW_ORDER = ("Q0", "Q1", "Q2", "Q3a", "Q3b", "Q4a", "Q4b", "Q4c",
             "Q5a", "Q5b", "Q5c", "Q6", "Q7", "Q8")
DEPENDS = {
    "Q0": [], "Q1": [], "Q2": ["Q1"], "Q3a": ["Q1", "Q6"],
    "Q3b": ["Q2"], "Q4a": ["Q1", "Q2"], "Q4b": ["Q2"],
    "Q4c": ["Q4a"], "Q5a": [], "Q5b": [], "Q5c": ["Q1", "Q5b"],
    "Q6": [], "Q7": ["Q3a", "Q3b", "Q5a", "Q4a"],
    "Q8": ["Q7", "Q5a", "Q4a"],
}


@router.get("/evaluation/row-health")
def evaluation_row_health():
    """P5-2 行级体检: 只读 data/p0_row_healthcheck.json, 不重算."""
    path = (Path(__file__).resolve().parents[2]
            / "data" / "p0_row_healthcheck.json")
    if not path.exists():
        return {"ok": False, "message": "尚未生成行级体检报告"}
    data = json.loads(path.read_text(encoding="utf-8"))
    full = data.get("full") or {}
    src = full.get("rows") or {}
    rows = []
    for q in ROW_ORDER:
        r = src.get(q)
        if not r:
            continue
        # 描述型行没有 AUC/顶部; 用覆盖、稳定性、分布给出可读结论
        if q == "Q0":
            cov = r.get("coverage") or {}
            st = r.get("stability") or {}
            rows.append({"question": q, "signal": "q0_xsec_market_regime",
                         "rows": cov.get("dates"), "days": cov.get("dates"),
                         "verdict": (f"平均段长 {st.get('avg_run')} 天 / "
                                     f"{cov.get('dates')} 日")})
            continue
        if q == "Q1":
            cov = r.get("coverage") or {}
            st = r.get("stability") or {}
            rows.append({"question": q, "signal": "q1_state_v2",
                         "rows": cov.get("rows"), "days": cov.get("dates"),
                         "verdict": (f"平均持续 {st.get('mean')} 天 / "
                                     f"切换 {st.get('per_10d')} 次/10日")})
            continue
        if q == "Q5b":
            cov = r.get("coverage") or {}
            ratio = cov.get("ratio") or {}
            rows.append({"question": q, "signal": "q5b_rule_day_strength",
                         "rows": cov.get("rows"), "days": cov.get("days"),
                         "verdict": (f"burst {round(float(ratio.get('burst') or 0) * 100, 1)}% / "
                                     f"五档{'单调' if r.get('monotonic') else '非单调'}")})
            continue
        if q == "Q6":
            sp = r.get("sparsity") or {}
            rows.append({"question": q, "signal": r.get("version") or "evt_v6",
                         "rows": sp.get("rows"), "days": None,
                         "verdict": f"{sp.get('per_day')} 行/日"})
            continue
        monthly = r.get("monthly") or {}
        rows.append({
            "question": q,
            "signal": r.get("signal"),
            "target": r.get("target"),
            "rows": r.get("rows") if r.get("rows") is not None
            else r.get("events"),
            "days": r.get("days") if r.get("days") is not None
            else r.get("event_days"),
            "base_rate": r.get("base_rate"),
            "auc": r.get("auc"),
            "top_precision": r.get("top_precision")
            if r.get("top_precision") is not None else r.get("precision"),
            "top_lift": r.get("top_lift")
            if r.get("top_lift") is not None else r.get("lift"),
            "monthly_min": monthly.get("min"),
            "verdict": r.get("verdict"),
        })
    return {"ok": True, "as_of": data.get("end"), "rows": [
        {**row, "depends_on": DEPENDS.get(row["question"], [])}
        for row in rows
    ], "summary": full.get("summary") or {}}


@router.get("/evaluation/members")
def evaluation_members(
    start: Optional[str] = Query(None, description="成员快照起始日 YYYY-MM-DD"),
    end: Optional[str] = Query(None, description="成员快照截止日 YYYY-MM-DD"),
    hot_p: float = Query(0.10, ge=0.01, le=0.30, description="概念热度二项尾概率阈值"),
    force: bool = Query(False, description="忽略缓存重新计算"),
):
    """成员质量: 输出概念-股票对证据与影子对比, 不改生产表."""
    try:
        return _clean_nan(build_member_quality_report(
            start=start, end=end, hot_p=hot_p, force=force))
    except Exception as e:
        return _clean_nan({"ok": False, "message": f"{type(e).__name__}: {e}"})


@router.get("/evaluation/display-groups")
def evaluation_display_groups(
    version: str = Query("m4_v1"),
    include_candidates: bool = Query(False, description="是否包含候选组"),
):
    """概念展示层归组映射; 只影响展示, 不进入计算."""
    try:
        return _clean_nan(load_display_groups(
            version=version, include_candidates=include_candidates))
    except Exception as e:
        return _clean_nan({"ok": False, "message": f"{type(e).__name__}: {e}"})


@router.get("/evaluation/member-filter")
def evaluation_member_filter(
    start: Optional[str] = Query(None),
    end: Optional[str] = Query(None),
    thresholds: Optional[str] = Query(None, description="逗号分隔阈值, 默认 0.25,0.35,0.5"),
):
    """硬过滤对照: 只统计剔除后的成员变化与误删风险, 不改标签表.

    研究诊断接口, 页面未展示; 保留用于复现 R4.7 成员口径对照。
    """
    try:
        th = (tuple(float(x) for x in thresholds.split(","))
              if thresholds else (0.25, 0.35, 0.50))
        return _clean_nan(build_member_filter_compare(
            start=start, end=end, thresholds=th))
    except Exception as e:
        return _clean_nan({"ok": False, "message": f"{type(e).__name__}: {e}"})


@router.get("/evaluation/state")
def evaluation_state(
    start: Optional[str] = Query(None, description="信号起始日 YYYY-MM-DD"),
    end: Optional[str] = Query(None, description="信号截止日 YYYY-MM-DD"),
    days: int = Query(60, ge=10, le=250, description="日序列展示天数"),
    min_members: int = Query(10, ge=1, le=200, description="排名池最小成员数"),
    top_n: int = Query(20, ge=5, le=100, description="TopN"),
    topn_min_members: int = Query(20, ge=1, le=200, description="TopN 最小成员数"),
    member_weight: bool = Query(False, description="输出成员软权重对照"),
    force: bool = Query(False, description="忽略缓存重新计算"),
):
    """状态一致性: 只评估同期描述, 不改评分/权重/阈值."""
    try:
        return _clean_nan(build_state_report(
            start=start, end=end, min_members=min_members, top_n=top_n,
            topn_min_members=topn_min_members, days=days,
            member_weight=member_weight, force=force))
    except Exception as e:
        return _clean_nan({"ok": False, "message": f"{type(e).__name__}: {e}"})


@router.get("/evaluation/events")
def evaluation_events():
    """M5 事件评估: 事件数、双窗区分度、H1/H2、退潮回撤与 P4 结论."""
    try:
        return _clean_nan(build_event_report())
    except Exception as e:
        return _clean_nan({"ok": False, "message": f"{type(e).__name__}: {e}"})


@router.get("/evaluation/events-live")
def evaluation_events_live(
    start: Optional[str] = Query(None, description="起始日 YYYY-MM-DD, 为空取最近 N 日"),
    end: Optional[str] = Query(None, description="结束日, 为空取最新"),
    days: int = Query(60, ge=10, le=250),
):
    """事件实时评估: 直接用当前口径的状态+事件现算, 不读 data/*.json 离线产物.

    与 /evaluation/events 的区别: 那条读的是 2026-11-06 的离线指标表(六档 + evt_v5 时代),
    这条按当前 `ROTATION_STATE` 口径实时计算, 窗口可指定。
    """
    try:
        return _clean_nan(build_event_live(start=start or "", end=end or "", days=days))
    except Exception as e:
        return _clean_nan({"ok": False, "message": f"{type(e).__name__}: {e}"})


@router.get("/evaluation/ebb-risk")
def evaluation_ebb_risk(
    date: Optional[str] = Query(None, description="日期 YYYY-MM-DD, 为空取最新"),
    top_n: int = Query(15, ge=5, le=50),
):
    """退潮风险排序: 只展示分位/排名, 不展示概率含义."""
    try:
        return _clean_nan(build_ebb_risk_report(date=date, top_n=top_n))
    except Exception as e:
        return _clean_nan({"ok": False, "message": f"{type(e).__name__}: {e}"})


@router.get("/evaluation/risk-score")
def evaluation_risk_score(
    date: Optional[str] = Query(None, description="日期 YYYY-MM-DD, 为空取最新"),
    top_n: int = Query(15, ge=5, le=50),
):
    """M8 退潮风险排序: 只读规则分, 不写生产表."""
    try:
        return _clean_nan(build_risk_score_report(date=date, top_n=top_n))
    except Exception as e:
        return _clean_nan({"ok": False, "message": f"{type(e).__name__}: {e}"})


@router.get("/evaluation/ignition")
def evaluation_ignition(
    date: Optional[str] = Query(None, description="日期 YYYY-MM-DD, 为空取观察表最新"),
):
    """R4-C 启动确认观察名单: T1/T2 展示, T3 只计数."""
    try:
        res = load_observations(date)
        return _clean_nan({"ok": True, **res})
    except Exception as e:
        return _clean_nan({"ok": False, "message": f"{type(e).__name__}: {e}"})


@router.get("/evaluation/model-status")
def evaluation_model_status():
    """模型注册表状态."""
    try:
        return {"ok": True, "models": list_models()}
    except Exception as e:
        return _clean_nan({"ok": False, "message": f"{type(e).__name__}: {e}"})


@router.get("/evaluation/three-axis")
def evaluation_three_axis(
    date: Optional[str] = Query(None, description="日期 YYYY-MM-DD, 为空取最新"),
):
    """R4.7 C5: 三轴展示与验收摘要; 只读, 不合成. """
    try:
        d = date
        if not d:
            rows = execute_query(f"SELECT MAX(trade_date) AS d FROM {state_table()}")
            d = str(rows[0]["d"])[:10] if rows and rows[0]["d"] else None
        payload = load_three_axis(d) if d else {"ok": False, "message": "无三分数据"}
        from services.rotation_state.versions import is_hmm
        val_path = (Path(__file__).resolve().parent.parent.parent
                    / "data" / "r4_7_c5_axis_validation.json")
        validation = None
        if val_path.exists() and not is_hmm():
            validation = json.loads(val_path.read_text(encoding="utf-8"))
        # 该快照是六档时代(样本外/矩阵)的验收数字, 11 档下不再展示,
        # 改用每日验收快照与事件实时评估; 这里给出说明而不是让旧数字混进来。
        note = None
        if is_hmm():
            note = ("三轴验收快照（样本外共动/矩阵/Opportunity 命中）是六档时代产物，"
                    "11 档下不参与判断；请以「每日验收快照」与「事件实时评估」为准。"
                    "三轴自身的口径见上方各轴说明。")
        return _clean_nan({**payload, "validation": validation,
                           "validation_note": note})
    except Exception as e:
        return _clean_nan({"ok": False, "message": f"{type(e).__name__}: {e}"})


@router.get("/evaluation/state-card")
def evaluation_state_card(
    date: Optional[str] = Query(None, description="日期 YYYY-MM-DD, 为空取最新"),
    top_n: int = Query(20, ge=1, le=200, description="返回前 N 个概念"),
):
    """R5.1 状态卡: 每个概念每天的状态、转移概率、启动与风险; 只读."""
    try:
        d = date
        if not d:
            rows = execute_query(f"SELECT MAX(trade_date) AS d FROM {state_table()}")
            d = str(rows[0]["d"])[:10] if rows and rows[0]["d"] else None
        return _clean_nan(load_state_card(d, top_n) if d
                          else {"ok": False, "message": "无状态日期"})
    except Exception as e:
        return _clean_nan({"ok": False, "message": f"{type(e).__name__}: {e}"})


@router.get("/evaluation/state-model")
def evaluation_state_model():
    """状态分布模型评估报告; 按当前口径给数.

    11 档: 直接读 `rotation_model_registry` 里 hmm11 的 active 模型(含 holdout/gate);
    六档: 沿用 R5.3 离线报告。之前不分口径统一读旧 json, 11 档下会把六类模型
    的数字当作当前模型展示。
    """
    try:
        from services.rotation_state.versions import is_hmm, MAIN as STATE_VERSION
        if is_hmm():
            rows = execute_query(
                """
                SELECT model_version, label_version, horizon, train_start,
                       train_end, metrics, created_at
                FROM rotation_model_registry
                WHERE model_type = 'state_dist' AND status = 'active'
                  AND model_version LIKE 'hmm11%'
                ORDER BY horizon
                """)
            if not rows:
                return {"ok": False, "message": "缺少 11 档状态模型注册记录"}
            horizons: Dict[str, Any] = {}
            for r in rows:
                m = r.get("metrics") or {}
                ho = m.get("holdout") or {}
                horizons[str(r["horizon"])] = {
                    "version": r["model_version"],
                    "label_version": r.get("label_version"),
                    "train": m.get("train"),
                    "test": m.get("test"),
                    "model": ho.get("model"),
                    "prior": ho.get("prior"),
                    "persistence": ho.get("persistence"),
                    "flip": ho.get("flip"),
                    "gate": m.get("gate"),
                    "gate_criteria": m.get("gate_criteria"),
                    "cv": m.get("cv"),
                    "calibration_temperature": m.get("calibration_temperature"),
                    "created_at": str(r.get("created_at") or "")[:19],
                }
            return _clean_nan({"ok": True, "state_version": STATE_VERSION,
                               "source": "registry", "horizons": horizons})
        path = (Path(__file__).resolve().parent.parent.parent
                / "data" / "r5_3_state_model.json")
        if not path.exists():
            return {"ok": False, "message": "状态模型报告不存在"}
        return _clean_nan(json.loads(path.read_text(encoding="utf-8")))
    except Exception as e:
        return _clean_nan({"ok": False, "message": f"{type(e).__name__}: {e}"})


@router.get("/evaluation/observation")
def evaluation_observation():
    """R5.7 观察期进度与样本外评估; 只读."""
    try:
        from services.rotation_eval.observation import evaluate, status
        st = status()
        ev = evaluate()
        return _clean_nan({**st, "evaluation": ev})
    except Exception as e:
        return _clean_nan({"ok": False, "message": f"{type(e).__name__}: {e}"})


@router.get("/evaluation/risk-breakdown")
def evaluation_risk_breakdown():
    """高潮/退潮/断板风险分解; 按当前口径实时算, 离线 json 仅作兜底."""
    try:
        from services.rotation_eval.risk_breakdown import evaluate as _evaluate
        payload = _evaluate()
        if payload.get("ok"):
            payload["source"] = "live"
            return _clean_nan(payload)
        path = (Path(__file__).resolve().parent.parent.parent
                / "data" / "r5_5_risk_breakdown.json")
        if path.exists():
            data = json.loads(path.read_text(encoding="utf-8"))
            data["source"] = "offline_snapshot"
            data["offline_reason"] = payload.get("message")
            return _clean_nan(data)
        return _clean_nan({"ok": False,
                           "message": payload.get("message") or "风险分解不可用"})
    except Exception as e:
        return _clean_nan({"ok": False, "message": f"{type(e).__name__}: {e}"})


@router.get("/evaluation/start")
def evaluation_start():
    """R5.4 启动/疑似启动组合评估; 按当前口径实时算, 离线 json 仅作兜底."""
    try:
        from services.rotation_eval.start_eval import evaluate as _evaluate
        payload = _evaluate()
        if payload.get("ok"):
            payload["source"] = "live"
            return _clean_nan(payload)
        # 实时算不出来(比如状态卡还没生成)才退回离线快照, 并标明来源与截止日。
        path = (Path(__file__).resolve().parent.parent.parent
                / "data" / "r5_4_start_eval.json")
        if path.exists():
            data = json.loads(path.read_text(encoding="utf-8"))
            data["source"] = "offline_snapshot"
            data["offline_reason"] = payload.get("message")
            return _clean_nan(data)
        return _clean_nan({"ok": False, "message": payload.get("message") or "启动评估不可用"})
    except Exception as e:
        return _clean_nan({"ok": False, "message": f"{type(e).__name__}: {e}"})


@router.get("/evaluation/state-prior")
def evaluation_state_prior():
    """R5.2 转移先验评估报告; 只读."""
    try:
        path = (Path(__file__).resolve().parent.parent.parent
                / "data" / "r5_2_state_prior_eval.json")
        if not path.exists():
            return {"ok": False, "message": "先验评估报告不存在"}
        return _clean_nan(json.loads(path.read_text(encoding="utf-8")))
    except Exception as e:
        return _clean_nan({"ok": False, "message": f"{type(e).__name__}: {e}"})


@router.get("/evaluation/ml")
def evaluation_ml(
    date: Optional[str] = Query(None, description="日期 YYYY-MM-DD, 为空取最新"),
    signal_type: str = Query("start", description="信号类型: start / ebb"),
):
    """R4.5 ML 可选信号: 只读展示, 默认 shadow, 不参与排序."""
    try:
        d = date
        if not d:
            rows = execute_query(f"SELECT MAX(trade_date) AS d FROM {state_table()}")
            d = str(rows[0]["d"])[:10] if rows and rows[0]["d"] else None
        payload = load_ml_signals(d, signal_type)
        from services.rotation_state.versions import is_hmm
        # 11 档下启动/退潮由 Q3b/Q4b 的状态分布投影给出, 没有独立的 start/ebb
        # 分类模型; 这里若不过滤, 列表会把六档时代的 logit_start/hgb_start 当成
        # "可用的第二信号源"展示, 属于旧口径残留。
        models = [m for m in list_models()
                  if "start" in str(m.get("model_type") or "")]
        hmm = is_hmm()
        if hmm:
            models = [m for m in models
                      if str(m.get("model_version") or "").startswith("hmm11")]
        note = ("ML 信号为可选第二信号源; 只读展示, 不进入统一分与排序; "
                "环境标签只提示近期参考价值, 不改变分数")
        if hmm:
            note += ("; 11 档下没有独立的 start/ebb 分类模型 —— 启动/退潮由 "
                     "Q3b/Q4b 的状态分布投影给出, 此处仅列出 hmm11 模型")
        return _clean_nan({
            "ok": True, "mode": signal_mode(), "date": d,
            "signal_type": signal_type, "signal": payload, "models": models,
            "regime": build_regime_report(d),
            "note": note,
        })
    except Exception as e:
        return _clean_nan({"ok": False, "message": f"{type(e).__name__}: {e}"})


@router.post("/evaluation/model-retrain")
def evaluation_model_retrain(
    version: str = Query(..., description="新模型版本号"),
    start: str = Query(member_set_eval_start(), description="训练起始日, 默认口径生效起点"),
    end: Optional[str] = Query(None, description="训练截止日, 默认最新交易日"),
    label_version: str = Query(LABEL_VERSION_V2, description="标签版本, 默认当前统一口径"),
):
    """重训: 只生成 candidate, 不覆盖 active.

    属于 M7 退潮模型(e1/e2)的历史运维入口; 生产退潮概率已切 P5(e_v3_10/20)。
    """
    try:
        if not end:
            rows = execute_query(f"SELECT MAX(trade_date) AS d FROM {state_table()}")
            end = str(rows[0]["d"])[:10] if rows and rows[0]["d"] else None
        if not end:
            return {"ok": False, "message": "无可用交易日"}
        return _clean_nan(retrain(version=version, start=start, end=end,
                                  label_version=label_version))
    except Exception as e:
        return _clean_nan({"ok": False, "message": f"{type(e).__name__}: {e}"})


@router.post("/evaluation/model-promote")
def evaluation_model_promote(version: str = Query(...)):
    """激活模型: 必须 gate=true."""
    try:
        return _clean_nan(promote(version=version))
    except Exception as e:
        return _clean_nan({"ok": False, "message": f"{type(e).__name__}: {e}"})


@router.post("/evaluation/model-rollback")
def evaluation_model_rollback(version: str = Query(...)):
    """回滚到指定版本."""
    try:
        return _clean_nan(rollback(version=version))
    except Exception as e:
        return _clean_nan({"ok": False, "message": f"{type(e).__name__}: {e}"})


@router.get("/evaluation")
def evaluation(
    entity_type: str = Query("concept", description="实体类型: concept"),
    horizon: int = Query(5, description="前瞻窗口: 5/10/20"),
    start: Optional[str] = Query(None, description="信号起始日 YYYY-MM-DD"),
    end: Optional[str] = Query(None, description="信号截止日 YYYY-MM-DD"),
    top_n: int = Query(20, ge=5, le=100, description="TopN 组合"),
    min_n: int = Query(30, ge=10, le=200, description="每日最少概念数"),
    force: bool = Query(False, description="忽略缓存重新计算"),
):
    try:
        return _clean_nan(build_report(entity_type=entity_type, horizon=horizon,
                                       start=start, end=end, top_n=top_n,
                                       min_n=min_n, force=force))
    except Exception as e:
        return _clean_nan({"ok": False, "message": f"{type(e).__name__}: {e}"})


@router.get("/evaluation/weights")
def evaluation_weights(
    start: Optional[str] = Query(None, description="信号起始日 YYYY-MM-DD"),
    end: Optional[str] = Query(None, description="信号截止日 YYYY-MM-DD"),
    top_n: int = Query(20, ge=5, le=100, description="换手约束用 TopN"),
    min_n: int = Query(30, ge=10, le=200, description="每日最少概念数"),
    train_ratio: float = Query(0.7, ge=0.5, le=0.9, description="训练段占比"),
    force: bool = Query(False, description="忽略缓存重新计算"),
):
    """权重校准建议: 只返回候选与采用判断, 不写库."""
    try:
        return _clean_nan(build_calibration(start=start, end=end, top_n=top_n,
                                            min_n=min_n,
                                            train_ratio=train_ratio, force=force))
    except Exception as e:
        return _clean_nan({"ok": False, "message": f"{type(e).__name__}: {e}"})
