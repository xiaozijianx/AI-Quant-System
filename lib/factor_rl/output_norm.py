# -*- coding: utf-8 -*-
"""
lib/factor_rl/output_norm.py -- 批量输出标准化（与 StackVM 逐位一致）

本模块只做一件事：把 [B, N, T] 的批量因子张量，按与 `StackVM._normalize_output`
**完全相同**的口径做输出标准化，使批量路径与逐条路径的因子值、奖励、挖掘结果可比。

口径（复刻原版 AlphaMaster model_core/vm.py 的 _normalize_output）：
  - 全局常数（std < 1e-6）：直接返回原值，交给 engine 的常数拦截负责
  - N > 1：逐时间步截面 zscore（跨股票），clip 到 [-3, 3]
  - N = 1：窗口 500 的因果滚动时序 zscore，warm-up 期输出 0，clip 到 [-3, 3]

说明：本模块不含中性化。中性化不属于原版挖掘流程，因子按原始值挖掘与打分，
中性化统一留给下游评价 / 多因子环节（factor_gpu_evaluator / factor_engine 已支持）。
"""
from __future__ import annotations

import torch

_ROLL_WINDOW = 500


class BatchOutputNormalizer:
    def normalize(self, x: torch.Tensor) -> torch.Tensor:
        """x: [B, N, T]（也接受 [N, T]），返回同形状标准化结果"""
        squeeze = False
        if x.dim() == 2:
            x = x.unsqueeze(0)
            squeeze = True
        B, N, T = x.shape
        if N > 1:
            # 截面 zscore（跨股票，每时间步）；std 用 torch 默认无偏 (unbiased=True)
            cs_mean = x.mean(dim=1, keepdim=True)
            cs_std = x.std(dim=1, keepdim=True).clamp_min(1e-8)
            out = torch.clamp((x - cs_mean) / cs_std, -3.0, 3.0)
        else:
            out = self._rolling_ts_zscore(x)
        # 全局常数：保持原值（engine 侧用 std < 1e-4 拦截为常数因子）
        const_mask = x.reshape(B, -1).std(dim=1) < 1e-6
        if bool(const_mask.any()):
            out[const_mask] = x[const_mask]
        return out.squeeze(0) if squeeze else out

    def _rolling_ts_zscore(self, x: torch.Tensor) -> torch.Tensor:
        """N=1：窗口 500 的因果滚动时序 zscore（T < 窗口时退化为 expanding，仍因果）"""
        B, _, T = x.shape
        v = x[:, 0, :]
        if T < _ROLL_WINDOW:
            cnt = torch.arange(1, T + 1, dtype=v.dtype, device=v.device).view(1, T)
            mean = v.cumsum(dim=1) / cnt
            var = ((v * v).cumsum(dim=1) / cnt - mean * mean).clamp_min(0.0)
            z = (v - mean) / var.sqrt().clamp_min(1e-8)
            return torch.clamp(z, -3.0, 3.0).unsqueeze(1)
        pad = torch.zeros(B, _ROLL_WINDOW - 1, dtype=v.dtype, device=v.device)
        windows = torch.cat([pad, v], dim=1).unfold(1, _ROLL_WINDOW, 1)
        ts_mean = windows.mean(dim=2)
        ts_std = windows.std(dim=2).clamp_min(1e-8)
        z = (v - ts_mean) / ts_std
        warmup_mask = torch.arange(T, device=v.device) < (_ROLL_WINDOW - 1)
        z[:, warmup_mask] = 0.0
        return torch.clamp(z, -3.0, 3.0).unsqueeze(1)
