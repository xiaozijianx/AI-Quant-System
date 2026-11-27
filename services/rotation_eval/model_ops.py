# -*- coding: utf-8 -*-
"""M7 模型运维: 状态/重训/激活 (前端受控接口).

约束:
- 重训只生成新版本 candidate, 不覆盖 active;
- 激活必须 metrics.gate=true;
- 旧 active 降为 candidate, 保留回滚。
"""
from __future__ import annotations

from typing import Any, Dict, List

from services.rotation.rotation_core import execute_query, get_connection
from .ebb_pipeline import LABEL_VERSION, build_labels, train_model


def list_models() -> List[Dict[str, Any]]:
    rows = execute_query("""
        SELECT model_version, model_type, label_version, feature_version, horizon,
               train_start, train_end, metrics, artifact_path, status, created_at
        FROM rotation_model_registry
        ORDER BY created_at DESC
    """)
    out = []
    for r in rows:
        m = r["metrics"] or {}
        out.append({
            "model_version": str(r["model_version"]),
            "model_type": r["model_type"],
            "label_version": r["label_version"],
            "feature_version": r["feature_version"],
            "horizon": r["horizon"],
            "train_start": str(r["train_start"])[:10] if r["train_start"] else None,
            "train_end": str(r["train_end"])[:10] if r["train_end"] else None,
            "status": r["status"],
            "created_at": str(r["created_at"])[:19],
            "gate": (m.get("gate") if isinstance(m, dict) else None),
            "pr_auc": ((m.get("holdout") or {}).get("pr_auc")
                       if isinstance(m, dict) else None),
            "brier": ((m.get("holdout") or {}).get("brier")
                      if isinstance(m, dict) else None),
            "cal_error": ((m.get("holdout") or {}).get("cal_error")
                          if isinstance(m, dict) else None),
            "calib_method": ((m.get("calibration") or {}).get("method")
                             if isinstance(m, dict) else None),
            "artifact_path": r["artifact_path"],
        })
    return out


def retrain(version: str, start: str, end: str,
            label_version: str = LABEL_VERSION) -> Dict[str, Any]:
    if not version or not version.strip():
        return {"ok": False, "message": "请填写新模型版本号"}
    rows = execute_query(
        "SELECT status FROM rotation_model_registry WHERE model_version=%s",
        (version,))
    if rows and rows[0]["status"] == "active":
        return {"ok": False, "message": "该版本处于 active, 请用新版本号重训"}
    labels = build_labels(start, end, label_version)
    result = train_model(version, start, end, label_version)
    result["labels"] = labels
    return result


def promote(version: str) -> Dict[str, Any]:
    rows = execute_query(
        "SELECT status, metrics FROM rotation_model_registry WHERE model_version=%s",
        (version,))
    if not rows:
        return {"ok": False, "message": "模型版本不存在"}
    metrics = rows[0]["metrics"] or {}
    if not bool(metrics.get("gate")):
        return {"ok": False, "message": "未通过门槛, 不允许激活"}
    conn = get_connection()
    try:
        with conn.cursor() as cur:
            cur.execute(
                "UPDATE rotation_model_registry SET status='candidate' WHERE status='active'")
            cur.execute(
                "UPDATE rotation_model_registry SET status='active' WHERE model_version=%s",
                (version,))
        conn.commit()
    finally:
        conn.close()
    return {"ok": True, "model_version": version, "status": "active"}


def rollback(version: str) -> Dict[str, Any]:
    rows = execute_query(
        "SELECT status, metrics FROM rotation_model_registry WHERE model_version=%s",
        (version,))
    if not rows:
        return {"ok": False, "message": "模型版本不存在"}
    metrics = rows[0]["metrics"] or {}
    if not bool(metrics.get("gate")):
        return {"ok": False, "message": "未通过门槛, 不允许回滚激活"}
    conn = get_connection()
    try:
        with conn.cursor() as cur:
            cur.execute(
                "UPDATE rotation_model_registry SET status='candidate' WHERE status='active'")
            cur.execute(
                "UPDATE rotation_model_registry SET status='active' WHERE model_version=%s",
                (version,))
        conn.commit()
    finally:
        conn.close()
    return {"ok": True, "model_version": version, "status": "active"}
