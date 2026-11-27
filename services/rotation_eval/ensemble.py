# -*- coding: utf-8 -*-
"""综合层: 同口径成员的筛选、误差倒数加权与最差状态约束.

约束(与实施计划 2 / 7 一致):
1. 只允许合并同 target、同视野、同 scale 的成员;
2. 成员相关性过高时不综合, 避免虚假增益;
3. 只有 Brier 接近最优的成员才进入综合, 明显更差的成员直接排除;
4. 综合状态不高于最差输入, 由 contract.worst_status 统一约束。

分布型成员(如 Q2 六阶段分布)按阶段拆列后逐行调用 weighted_mean;
二分类成员直接传一列。
"""
from __future__ import annotations

from typing import Any, Dict, Mapping, Optional, Sequence

import numpy as np

# 相关性上限: 两两 Pearson 绝对值达到该值即视为重复成员, 拒绝综合
CORR_GATE = 0.95
# 成员筛选容忍度: Brier 比最优成员差 5% 以上即排除, 不参与加权
BRIER_TOLERANCE = 0.05


def select_members(brier: Mapping[str, Optional[float]],
                   tolerance: float = BRIER_TOLERANCE) -> Dict[str, float]:
    """只保留 Brier 接近最优的成员; 返回成员 -> Brier."""
    valid = {str(k): float(v) for k, v in brier.items()
             if v is not None and np.isfinite(v) and float(v) > 0}
    if not valid:
        return {}
    best = min(valid.values())
    return {k: v for k, v in valid.items() if v <= best * (1.0 + tolerance)}


def inverse_brier_weights(brier: Mapping[str, Optional[float]],
                          floor: float = 1e-4) -> Dict[str, float]:
    """误差倒数权重: Brier 越低权重越大; 无有效成员时返回空字典."""
    inv = {str(k): 1.0 / max(float(v), floor)
           for k, v in brier.items()
           if v is not None and np.isfinite(v) and float(v) > 0}
    total = sum(inv.values())
    if total <= 0:
        return {}
    return {k: round(v / total, 6) for k, v in inv.items()}


def correlation_gate(columns: Mapping[str, Sequence[float]],
                     threshold: float = CORR_GATE) -> Dict[str, Any]:
    """两两相关性检查; 任一对超阈值即不通过."""
    names = [k for k in columns if columns[k] is not None]
    pairs = []
    for i in range(len(names)):
        for j in range(i + 1, len(names)):
            a = np.asarray(columns[names[i]], dtype=float)
            b = np.asarray(columns[names[j]], dtype=float)
            mask = np.isfinite(a) & np.isfinite(b)
            if mask.sum() < 30:
                continue
            if np.std(a[mask]) == 0 or np.std(b[mask]) == 0:
                continue
            r = float(np.corrcoef(a[mask], b[mask])[0, 1])
            pairs.append({"a": names[i], "b": names[j], "corr": round(r, 4)})
    max_corr = max((abs(p["corr"]) for p in pairs), default=None)
    return {
        "pairs": pairs,
        "max_abs_corr": max_corr,
        "pass": bool(max_corr is None or max_corr < threshold),
        "threshold": threshold,
    }


def weighted_mean(columns: Mapping[str, Sequence[float]],
                  weights: Mapping[str, float]) -> np.ndarray:
    """逐行加权平均; 某成员当日缺失时按剩余权重归一, 全缺失返回 NaN."""
    names = [k for k in columns if k in weights and weights[k] > 0]
    if not names:
        return np.array([], dtype=float)
    mat = np.vstack([np.asarray(columns[k], dtype=float) for k in names])
    w = np.array([float(weights[k]) for k in names], dtype=float)
    valid = np.isfinite(mat)
    wsum = (valid.astype(float) * w[:, None]).sum(axis=0)
    num = np.nansum(np.where(valid, mat * w[:, None], 0.0), axis=0)
    return np.where(wsum > 0, num / np.where(wsum > 0, wsum, 1.0), np.nan)


def brier_score(y: Sequence[float], p: Sequence[float]) -> Optional[float]:
    """二分类或多分类的 Brier: 先逐行按类求和, 再对行取均值."""
    yy = np.asarray(y, dtype=float)
    pp = np.asarray(p, dtype=float)
    if yy.shape != pp.shape:
        return None
    mask = np.isfinite(yy) & np.isfinite(pp)
    if mask.sum() == 0:
        return None
    if yy.ndim == 1:
        return float(((pp[mask] - yy[mask]) ** 2).mean())
    rows = mask.all(axis=1)
    if rows.sum() == 0:
        return None
    return float(((pp[rows] - yy[rows]) ** 2).sum(axis=1).mean())
