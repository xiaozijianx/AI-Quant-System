"""GPU-friendly fitness functions for QuantGplearn factor mining."""
from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Callable, Dict, Optional

import torch

EPS = 1e-12


@dataclass
class TensorFitness:
    """Callable fitness wrapper used by GPU GP programs.

    除原版计分外支持"样本密度门槛" (仅均值类目标 ic/rank_ic 生效; 均为 None/0 时完全保持原行为):
      - 横截面密度: 每日有效股票数须 >= max(min_daily_obs, min_daily_frac*当日可评数), 否则该日 IC 不计入均值
      - 时间密度:   通过横截面门槛的有效天数须 >= max(min_valid_days, min_valid_days_frac*可评天数), 否则整体记 0
    """

    function: Callable
    name: str
    greater_is_better: bool = True
    min_daily_obs: Optional[int] = None
    min_daily_frac: float = 0.0
    min_valid_days: Optional[int] = None
    min_valid_days_frac: float = 0.0
    # 最近一次打分的密度统计 (供候选展示: 日均有效/有效天数/覆盖率)
    last_density: Optional[Dict[str, float]] = None

    @property
    def sign(self) -> int:
        return 1 if self.greater_is_better else -1

    def __call__(self, y, y_pred, sample_weight=None, data=None) -> float:
        if data is not None and self.name in ("ic", "rank_ic") and (self.min_daily_obs or self.min_valid_days):
            return float(self._dense_call(y, y_pred, data))
        return float(self.function(y, y_pred, sample_weight=sample_weight, data=data))

    def _dense_call(self, y, y_pred, data) -> float:
        """带样本密度门槛的均值类打分: 稀疏日 IC 置无效, 有效天数不足整体归 0"""
        mask = data.mask if data.mask is not None else torch.isfinite(y) & torch.isfinite(y_pred)
        if self.name == "rank_ic":
            ic = batch_spearmanr(y_pred, y, mask)
        else:
            ic = batch_pearsonr(y_pred, y, mask)
        n_today = mask.sum(dim=1)
        daily = (mask & torch.isfinite(y_pred)).sum(dim=1)
        cs_abs = max(int(self.min_daily_obs or 0), 0)
        n_float = n_today.to(torch.float32)
        need = torch.maximum(torch.full_like(n_float, float(cs_abs)),
                             torch.full_like(n_float, float(self.min_daily_frac or 0.0)) * n_float)
        ic = torch.where(daily >= need, ic, torch.full_like(ic, float("nan")))
        eligible = int((n_today >= max(cs_abs, 2)).sum())
        valid_days = int(torch.isfinite(ic).sum())
        time_abs = int(self.min_valid_days or 0)
        need_days = max(float(time_abs), float(self.min_valid_days_frac or 0.0) * float(eligible))
        avg = float(daily[daily > 0].float().mean()) if bool((daily > 0).any()) else 0.0
        if valid_days < need_days:
            self.last_density = {"avg_daily_obs": avg, "valid_days": valid_days,
                                 "eligible_days": eligible, "coverage": 0.0}
            return 0.0
        out = torch.nanmean(ic)
        self.last_density = {"avg_daily_obs": avg, "valid_days": valid_days,
                             "eligible_days": eligible,
                             "coverage": float(valid_days) / float(eligible) if eligible else 0.0}
        return 0.0 if not torch.isfinite(out) else float(out.item())


def finite_mask(*xs: torch.Tensor, base_mask: Optional[torch.Tensor] = None) -> torch.Tensor:
    mask = None if base_mask is None else base_mask.bool().clone()
    for x in xs:
        m = torch.isfinite(x)
        mask = m if mask is None else (mask & m)
    if mask is None:
        raise ValueError("at least one tensor is required")
    return mask


def masked_mean(x: torch.Tensor, mask: torch.Tensor, dim=None, keepdim=False):
    safe = torch.where(mask, x, torch.zeros_like(x))
    count = mask.sum(dim=dim, keepdim=keepdim).clamp_min(1)
    return safe.sum(dim=dim, keepdim=keepdim) / count


def masked_std(x: torch.Tensor, mask: torch.Tensor, dim=None, keepdim=False, unbiased=False):
    mean = masked_mean(x, mask, dim=dim, keepdim=True)
    diff2 = torch.where(mask, (x - mean) ** 2, torch.zeros_like(x))
    count = mask.sum(dim=dim, keepdim=True).clamp_min(1)
    denom = (count - 1).clamp_min(1) if unbiased else count
    out = torch.sqrt(torch.clamp(diff2.sum(dim=dim, keepdim=True) / denom, min=0.0))
    if not keepdim and dim is not None:
        out = out.squeeze(dim)
    return out


def clean_factor(x: torch.Tensor, mask: Optional[torch.Tensor] = None, clip: float = 1e6) -> torch.Tensor:
    x = torch.where(torch.isfinite(x), x, torch.full_like(x, float("nan")))
    if mask is not None:
        x = torch.where(mask, x, torch.full_like(x, float("nan")))
    return torch.clamp(x, -clip, clip)


def normalize_by_day(x: torch.Tensor, mask: Optional[torch.Tensor] = None, eps: float = 1e-12) -> torch.Tensor:
    if mask is None:
        mask = torch.isfinite(x)
    else:
        mask = mask & torch.isfinite(x)
    mean = masked_mean(x, mask, dim=1, keepdim=True)
    std = masked_std(x, mask, dim=1, keepdim=True, unbiased=False)
    out = torch.where(std > eps, (x - mean) / std, torch.zeros_like(x))
    return torch.where(mask, out, torch.full_like(out, float("nan")))


def batch_pearsonr(x: torch.Tensor, y: torch.Tensor, mask: Optional[torch.Tensor] = None) -> torch.Tensor:
    """Compute cross-sectional Pearson correlation for each time row."""
    mask = finite_mask(x, y, base_mask=mask)
    mx = masked_mean(x, mask, dim=1, keepdim=True)
    my = masked_mean(y, mask, dim=1, keepdim=True)
    cx = torch.where(mask, x - mx, torch.zeros_like(x))
    cy = torch.where(mask, y - my, torch.zeros_like(y))
    n = mask.sum(dim=1).clamp_min(1).to(x.dtype)
    cov = (cx * cy).sum(dim=1) / n
    vx = (cx * cx).sum(dim=1) / n
    vy = (cy * cy).sum(dim=1) / n
    corr = cov / torch.sqrt(vx * vy + EPS)
    corr = torch.where(mask.sum(dim=1) >= 2, corr, torch.full_like(corr, float("nan")))
    return corr


def rank_2d(x: torch.Tensor, mask: Optional[torch.Tensor] = None, dim: int = 1) -> torch.Tensor:
    if mask is None:
        mask = torch.isfinite(x)
    else:
        mask = mask & torch.isfinite(x)
    x_fill = torch.where(mask, x, torch.full_like(x, float("inf")))
    order = torch.argsort(x_fill, dim=dim, stable=True)
    ranks = torch.argsort(order, dim=dim, stable=True).to(x.dtype) + 1.0
    return torch.where(mask, ranks, torch.full_like(ranks, float("nan")))


def batch_spearmanr(x: torch.Tensor, y: torch.Tensor, mask: Optional[torch.Tensor] = None) -> torch.Tensor:
    mask = finite_mask(x, y, base_mask=mask)
    rx = rank_2d(x, mask, dim=1)
    ry = rank_2d(y, mask, dim=1)
    return batch_pearsonr(rx, ry, mask)


def mean_ic(y: torch.Tensor, pred: torch.Tensor, sample_weight=None, data=None) -> float:
    mask = None if data is None else data.mask
    ic = batch_pearsonr(pred, y, mask)
    out = torch.nanmean(ic)
    return 0.0 if not torch.isfinite(out) else float(out.item())


def mean_rank_ic(y: torch.Tensor, pred: torch.Tensor, sample_weight=None, data=None) -> float:
    mask = None if data is None else data.mask
    ic = batch_spearmanr(pred, y, mask)
    out = torch.nanmean(ic)
    return 0.0 if not torch.isfinite(out) else float(out.item())


def icir(y: torch.Tensor, pred: torch.Tensor, sample_weight=None, data=None) -> float:
    mask = None if data is None else data.mask
    ic = batch_pearsonr(pred, y, mask)
    mean = torch.nanmean(ic)
    std = torch.sqrt(torch.nanmean((ic - mean) ** 2))
    out = torch.clamp(mean / (std + EPS), -100.0, 100.0)
    return 0.0 if not torch.isfinite(out) else float(out.item())


def rank_icir(y: torch.Tensor, pred: torch.Tensor, sample_weight=None, data=None) -> float:
    mask = None if data is None else data.mask
    ic = batch_spearmanr(pred, y, mask)
    mean = torch.nanmean(ic)
    std = torch.sqrt(torch.nanmean((ic - mean) ** 2))
    out = torch.clamp(mean / (std + EPS), -100.0, 100.0)
    return 0.0 if not torch.isfinite(out) else float(out.item())


def long_short_sharpe(
    y: torch.Tensor,
    pred: torch.Tensor,
    sample_weight=None,
    data=None,
    quantile: float = 0.3,
    fee: float = 3e-4,
    annualization: float = 365 * 24,
) -> float:
    """GPU proxy objective for long-short factor portfolios.

    This is a fast training proxy, not a replacement for the final Pandas
    backtest. Positions are dollar-neutral each time step: +0.5 gross long and
    -0.5 gross short across selected instruments.
    """
    mask = finite_mask(pred, y, base_mask=None if data is None else data.mask)
    T, N = pred.shape
    valid_per_row = mask.sum(dim=1)
    k = max(1, int(round(N * float(quantile))))
    k = min(k, max(1, N // 2))

    long_scores = torch.where(mask, pred, torch.full_like(pred, -float("inf")))
    short_scores = torch.where(mask, pred, torch.full_like(pred, float("inf")))
    long_idx = torch.topk(long_scores, k=k, dim=1).indices
    short_idx = torch.topk(-short_scores, k=k, dim=1).indices

    weights = torch.zeros_like(pred)
    weights.scatter_(1, long_idx, 0.5 / k)
    weights.scatter_(1, short_idx, -0.5 / k)
    weights = torch.where(mask & (valid_per_row[:, None] >= 2 * k), weights, torch.zeros_like(weights))

    gross_ret = (weights * torch.where(torch.isfinite(y), y, torch.zeros_like(y))).sum(dim=1)
    turnover = torch.zeros(T, device=pred.device, dtype=pred.dtype)
    if T > 1:
        turnover[0] = torch.abs(weights[0]).sum()
        turnover[1:] = torch.abs(weights[1:] - weights[:-1]).sum(dim=1)
    net_ret = gross_ret - turnover * float(fee)
    valid = torch.isfinite(net_ret)
    if valid.sum() < 3:
        return 0.0
    r = net_ret[valid]
    out = r.mean() / (r.std(unbiased=False) + EPS) * math.sqrt(float(annualization))
    return 0.0 if not torch.isfinite(out) else float(out.item())


_FITNESS_MAP = {
    "ic": TensorFitness(mean_ic, "ic", True),
    "pearson": TensorFitness(mean_ic, "ic", True),
    "rank_ic": TensorFitness(mean_rank_ic, "rank_ic", True),
    "spearman": TensorFitness(mean_rank_ic, "rank_ic", True),
    "icir": TensorFitness(icir, "icir", True),
    "rank_icir": TensorFitness(rank_icir, "rank_icir", True),
    "long_short_sharpe": TensorFitness(long_short_sharpe, "long_short_sharpe", True),
    "sharpe": TensorFitness(long_short_sharpe, "long_short_sharpe", True),
}


def get_tensor_fitness(name_or_obj) -> TensorFitness:
    if isinstance(name_or_obj, TensorFitness):
        return name_or_obj
    if name_or_obj not in _FITNESS_MAP:
        raise ValueError(f"Unsupported GPU objective {name_or_obj!r}. Valid: {sorted(_FITNESS_MAP)}")
    return _FITNESS_MAP[name_or_obj]
