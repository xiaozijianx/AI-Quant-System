# -*- coding: utf-8 -*-
"""
lib/factor_rl/output_norm.py -- 批量输出标准化

对齐多因子 B1 的截面处理流程：
  1. 3 倍 MAD 去极值
  2. 中位数填充缺失值
  3. 可选中性化
  4. 截面 z-score

单股票（N=1）时保持原 RL 滚动时序 z-score，本次不调整。
"""
from __future__ import annotations

import torch


class BatchOutputNormalizer:
    def __init__(self, neutralize: str | None = None, neutralizer_data: dict | None = None,
                 mad_n: float = 3.0):
        self.neutralize = neutralize
        self.neutralizer_data = neutralizer_data or {}
        self.mad_n = mad_n

    def _normalize_single_stock(self, x: torch.Tensor) -> torch.Tensor:
        """N=1 时保持原 RL 输出标准化：滚动时序 z-score（窗口 500）"""
        # x: [B, N, T] 或 [B, T]
        if x.dim() == 3 and x.shape[1] == 1:
            x = x[:, 0, :]  # [B,T]
        B, T = x.shape
        _ROLL_WINDOW = 500
        if T < _ROLL_WINDOW:
            cnt = torch.arange(1, T + 1, dtype=x.dtype, device=x.device).view(1, T)
            mean = x.cumsum(dim=1) / cnt
            sq = (x * x).cumsum(dim=1) / cnt
            var = (sq - mean * mean).clamp_min(0.0)
            std = var.sqrt().clamp_min(1e-8)
            z = torch.clamp((x - mean) / std, -3.0, 3.0)
            return z.unsqueeze(1) if x.dim() == 2 else z
        pad = torch.zeros(B, _ROLL_WINDOW - 1, dtype=x.dtype, device=x.device)
        padded = torch.cat([pad, x], dim=1)
        windows = padded.unfold(1, _ROLL_WINDOW, 1)
        ts_mean = windows.mean(dim=2)
        ts_std = windows.std(dim=2).clamp_min(1e-8)
        z = (x - ts_mean) / ts_std
        warmup_mask = torch.arange(T, device=x.device) < (_ROLL_WINDOW - 1)
        z[:, warmup_mask] = 0.0
        z = torch.clamp(z, -3.0, 3.0)
        return z.unsqueeze(1) if x.dim() == 2 else z

    def _mad_winsorize(self, x: torch.Tensor) -> torch.Tensor:
        """逐截面（跨股票）3 倍 MAD 去极值"""
        median = x.nanmedian(dim=1, keepdim=True).values
        mad = (x - median).abs().nanmedian(dim=1, keepdim=True).values + 1e-6
        lower = median - self.mad_n * 1.4826 * mad
        upper = median + self.mad_n * 1.4826 * mad
        return x.clamp(lower, upper)

    def _median_fill(self, x: torch.Tensor) -> torch.Tensor:
        """逐截面（跨股票）中位数填充缺失值"""
        x = torch.where(torch.isinf(x), torch.full_like(x, float("nan")), x)
        median = x.nanmedian(dim=1, keepdim=True).values
        # 全 NaN 截面用 0 兜底
        median = torch.where(torch.isnan(median), torch.zeros_like(median), median)
        return torch.where(torch.isnan(x), median.expand_as(x), x)

    def _zscore(self, x: torch.Tensor) -> torch.Tensor:
        mean = x.mean(dim=1, keepdim=True)
        std = x.std(dim=1, keepdim=True).clamp_min(1e-8)
        return (x - mean) / std

    def _neutralize(self, x: torch.Tensor) -> torch.Tensor:
        if not self.neutralize or self.neutralize == "none":
            return x
        from .neutralizer import batch_neutralize
        return batch_neutralize(x, method=self.neutralize, data=self.neutralizer_data)

    def normalize(self, x: torch.Tensor) -> torch.Tensor:
        """
        x: [B, N, T] 或 [N, T]
        返回同形状标准化结果。
        """
        if x.dim() == 2:
            x = x.unsqueeze(0)  # [1,N,T]
        was_2d = False
        if x.dim() == 3 and x.shape[0] == 1 and x.shape[1] == 1:
            # 单股票单公式
            pass
        N = x.shape[1]
        if N == 1:
            out = self._normalize_single_stock(x)
        else:
            x = self._median_fill(x)
            x = self._mad_winsorize(x)
            if self.neutralize and self.neutralize != "none":
                x = self._neutralize(x)
            out = self._zscore(x)
        if was_2d:
            return out.squeeze(0)
        return out
