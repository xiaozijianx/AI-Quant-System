# -*- coding: utf-8 -*-
"""M5 事件评估结果汇总 (P5 展示层, 只读).

读取 P2/P3/P4 已落盘报告 + 最近事件标签, 不重算、不写库。
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Dict, List, Optional

from services.rotation.rotation_core import execute_query
from services.rotation_state.versions import is_hmm
from .events import PARAM_SET, PRODUCTION_EVENT_VERSION
from .eval_scope import state_version

ROOT = Path(__file__).resolve().parent.parent.parent
DATA = ROOT / "data"

TYPE_LABEL = {
    "E1": "涨停加速", "E2": "阶段启动", "E3": "RRG 改善(观察)",
    "E4": "冷门反转", "E5": "破位反转(11 档预警)",
    "B1a": "阶段退潮(高潮)", "B1b": "退潮延续",
    "B2": "拥挤背离", "B3": "涨停退潮", "B0": "高潮加速",
}
FAMILY_LABEL = {"start": "启动", "ebb": "退潮", "observe": "观察"}


def _load(name: str) -> Optional[Dict[str, Any]]:
    p = DATA / name
    if not p.exists():
        return None
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        return None


def _recent_events(limit: int = 20) -> List[Dict[str, Any]]:
    rows = execute_query(
        """
        SELECT trade_date, concept_name, event_type, event_family, stage
        FROM rotation_event_label
        WHERE event_version = %s AND param_set = %s
        ORDER BY trade_date DESC, event_type ASC
        LIMIT %s
        """,
        (PRODUCTION_EVENT_VERSION, PARAM_SET, limit),
    )
    return [{
        "trade_date": str(r["trade_date"])[:10],
        "concept_name": r["concept_name"],
        "event_type": r["event_type"],
        "family": FAMILY_LABEL.get(r["event_family"], r["event_family"]),
        "stage": r["stage"],
    } for r in rows]


def _baseline_name() -> str:
    """基线产物按口径取: 11 档用 v7 版(2026-11-27 重算), 六档沿用 evt_v5 版。"""
    name = "rotation_event_baseline_v7.json" if is_hmm() else "rotation_event_baseline.json"
    return name if (DATA / name).exists() else "rotation_event_baseline.json"


def _artifact(prefix: str) -> Dict[str, Any]:
    """研究产物按口径取: 11 档读 *_v7.json(2026-11-27 按 evt_v7 + stage_v2 重算),
    没有 v7 版才回落到 evt_v5 时代的旧文件(并会被标成 stale)。"""
    if is_hmm():
        v7 = _load(f"{prefix}_v7.json")
        if v7:
            return v7
    return _load(f"{prefix}.json")


def build_event_report() -> Dict[str, Any]:
    base = _load(_baseline_name())
    hmm = is_hmm()
    # p3 = H1/H2 阶段与广度滞后 + 背离 + 退潮回撤; model = P4 事件模型基线。
    p3 = _artifact("rotation_event_p3")
    model = _artifact("rotation_event_model")
    # 定义审计只做过 evt_v5/v6 那一版, 11 档下不读(见 use_definition_audit)。
    validation = {} if hmm else _load("rotation_event_validation.json")
    # 11 档但 v7 产物缺失时, 才把这四段标成 stale 并隐藏。
    stale = hmm and not (p3 or model)
    if not base or not base.get("ok"):
        return {"ok": False, "message": "事件基线报告不存在, 请先运行 run_rotation_events.py"}
    valid_map = {r["event_type"]: bool(r.get("passed"))
                 for r in (validation or {}).get("types", [])}

    results = [r for r in base.get("results", []) if r.get("horizon") == 10]
    counts = {r["event_type"]: r for r in base.get("event_counts", [])}
    # 双窗一致性: v7 基线自带宽窗结果; 六档旧基线仍在 p3 里。
    split = base.get("split") or {}
    consistency = (split.get("consistency")
                   or (p3 or {}).get("split", {}).get("consistency", []))
    avoid = {r["signal"]: r for r in (p3 or {}).get("ebb_avoidance", {}).get("results", [])}

    types: List[Dict[str, Any]] = []
    full_pass: List[str] = []
    partial: List[str] = []
    definition_pass = 0
    # 事件定义审计(definition audit)只做过 evt_v5/v6 那一版, 产物是 v5 时代的;
    # 11 档下不能拿它判 v7 事件的"定义是否通过", 否则整列会显示 invvalid 误导。
    use_definition_audit = not is_hmm()
    # 只列当前产物里真实存在的类型: 老 evt_v5 基线没有 E5/B0, 强行列会出两行空表。
    present = {r["event_type"] for r in results} | set(counts)
    type_order = [t for t in ("E1", "E2", "E3", "E4", "E5", "B0",
                              "B1a", "B1b", "B2", "B3") if t in present]
    for etype in type_order:
        label_valid = valid_map.get(etype) if use_definition_audit else None
        if label_valid and etype != "E3":
            definition_pass += 1
        rows = [r for r in results if r["event_type"] == etype and r["auc"] is not None]
        rows.sort(key=lambda r: r["auc"], reverse=True)
        best = rows[0] if rows else None
        c = [x for x in consistency
             if x["event_type"] == etype and x["horizon"] == 10]
        c.sort(key=lambda x: (x.get("auc_val") or 0), reverse=True)
        diag = c[0]["auc_diag"] if c else None
        val = c[0]["auc_val"] if c else None
        lead = c[0]["lead_val"] if c else (best.get("lead_median") if best else None)
        pass_diag = bool(c and c[0]["pass_diag"])
        pass_val = bool(c and c[0]["pass_val"])
        family = best["event_family"] if best else "start"
        verdict, label = "fail", "未过门槛"
        if etype == "E3":
            verdict, label = "observe", "观察，不计入门槛"
        elif label_valid is False:
            verdict, label = "invalid", "事件定义未通过，信号仅参考"
        elif pass_diag and pass_val:
            if family == "ebb":
                av = avoid.get(best["signal"]) if best else None
                if av and av.get("pass"):
                    verdict, label = "full", "双窗全过 + 回撤规避达标"
                else:
                    verdict, label = "partial", "双窗区分度过，回撤规避不足"
            else:
                verdict, label = "full", "双窗全过"
        elif pass_diag or pass_val:
            verdict, label = "partial", "单窗通过"
        if best and best["event_family"] == "start" and etype == "E4":
            label = "事件有效，但无信号可预测"
        if not use_definition_audit and verdict not in ("observe",):
            label = label + "（v7 定义未审计）"
        if verdict == "full":
            full_pass.append(etype)
        elif verdict == "partial":
            partial.append(etype)
        types.append({
            "event_type": etype, "name": TYPE_LABEL.get(etype, etype),
            "family": FAMILY_LABEL.get(family, family),
            "episodes": counts.get(etype, {}).get("episodes", 0),
            "concepts": counts.get(etype, {}).get("concepts", 0),
            "best_signal": best["signal"] if best else None,
            "auc": best["auc"] if best else None,
            "auc_ci": best["auc_ci"] if best else None,
            "auc_diag": diag, "auc_val": val, "lead": lead,
            "lift": best.get("lift") if best else None,
            "post_mean": best.get("post_mean") if best else None,
            "success_rate": best.get("success_rate") if best else None,
            "label_valid": label_valid,
            "verdict": verdict, "verdict_label": label,
            "pass_signals": [x["signal"] for x in consistency
                              if x["event_type"] == etype and x["horizon"] == 10
                              and x["pass_diag"] and x["pass_val"]],
        })

    diag = (p3 or {}).get("diagnosis", {})
    model_rows = (model or {}).get("results", [])
    model_10 = next((r for r in model_rows if r.get("horizon") == 10), None)
    return {
        "ok": True, "as_of": base.get("end"), "version": base.get("version"),
        # 口径说明: 指标表(auc/lead/verify)来自 data/*.json 离线产物, 那是六档 + evt_v5 时代
        # 跑出来的快照; 最近事件与行体检已按当前口径实时读库。两者日期不同, 页面上要分开看。
        "scope": {
            "state_version": state_version(),
            "event_version": PRODUCTION_EVENT_VERSION,
            "metrics_artifact_version": base.get("version"),
            "metrics_artifact_as_of": base.get("end"),
            "note": "指标表为离线产物, 最近事件与行体检按当前口径实时计算",
        },
        "summary": {
            "total": sum(t["episodes"] for t in types),
            "start": sum(t["episodes"] for t in types if t["family"] == "启动"),
            "ebb": sum(t["episodes"] for t in types if t["family"] == "退潮"),
            "observe": sum(t["episodes"] for t in types if t["family"] == "观察"),
            "full_pass": len(full_pass), "partial": len(partial),
            "definition_pass": definition_pass if use_definition_audit else None,
            "definition_audited": use_definition_audit,
        },
        "types": types,
        "h1": diag.get("stage_lag", []) if not stale else [],
        "h2": diag.get("breadth_lag", []) if not stale else [],
        "divergence": diag.get("divergence") if not stale else None,
        "ebb_avoidance": ((p3 or {}).get("ebb_avoidance", {}).get("results", [])[:4]
                          if not stale else []),
        "stale_sections": (["h1", "h2", "divergence", "ebb_avoidance", "model"]
                           if stale else []),
        "stale_note": ("H1/H2/背离/退潮回撤/P4 模型这几段还没有按当前口径重算的产物"
                       "(data/rotation_event_p3_v7.json / rotation_event_model_v7.json), "
                       "暂不展示; 请以上方实时评估卡片的数字为准。"
                       if stale else ""),
        "sections_scope": {
            "h1": "stage_v2(%s) 的阶段滞后" % state_version(),
            "h2": "stage_v2(%s) 的广度锚定" % state_version(),
            "divergence": "stage_v2(%s) 的价量背离" % state_version(),
            "ebb_avoidance": "evt_v7 退潮前的回撤规避",
            "model": "evt_v7 事件模型基线(h=10)",
        } if not stale else {},
        "model": {
            "horizon": 10, "gate_pass": bool(model_10 and model_10.get("gate_pass")),
            "full_pr": (model_10 or {}).get("models", {}).get("full", {}).get("pr_auc"),
            "crowding_pr": (model_10 or {}).get("models", {}).get("crowding", {}).get("pr_auc"),
            "const_pr": (model_10 or {}).get("models", {}).get("const", {}).get("pr_auc"),
            "cv_full": (model_10 or {}).get("cv", {}).get("full", {}).get("pr_auc"),
            "cv_crowding": (model_10 or {}).get("cv", {}).get("crowding", {}).get("pr_auc"),
        } if not stale else None,
        "recent_events": _recent_events(),
    }
