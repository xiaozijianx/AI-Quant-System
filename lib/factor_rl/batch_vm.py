# -*- coding: utf-8 -*-
"""
lib/factor_rl/batch_vm.py -- BatchStackVM 原型（优化版）

目标：
  - 在保持原 StackVM 语义不变的前提下，把多条公式批量放到 GPU 上执行；
  - 通过“按 token 步 + 按算子分组 + reshape”的方式，尽量复用原 ops.py 的实现；
  - 当前为实验原型，不接入默认训练路径。

实现思路：
  - 维护一个 [B, max_stack, N, T] 的栈张量；
  - 对每个 token 步：
      feature token：把对应特征压栈；
      operator token：按 arity 和具体 token 分组，从栈中取操作数；
  - 根据算子类型选择不同的批量适配方式：
      elementwise       -> 直接对 [num,N,T] 调用原算子
      time-series       -> reshape 成 [num*N, T] 调用原算子，再还原
      cross-sectional   -> reshape 成 [N, num*T] 调用原算子，再还原
  - 输出标准化也做批量向量化，避免逐条公式循环。
"""
from __future__ import annotations

import torch

from .vocab import FORMULA_VOCAB
from .vm import StackVM
from .ops import OPERATOR_REGISTRY
from .output_norm import BatchOutputNormalizer

# 元素级算子：可直接在 [*, N, T] 上执行
_ELEMENTWISE_OPS = {
    "add", "sub", "mul", "div", "neg", "abs", "sign",
    "gate", "if_gt", "max", "min", "power", "signed_log",
    "sqrt", "clip", "sigmoid", "tanh_squash",
}


class BatchStackVM:
    def __init__(self, neutralize: str | None = None, neutralizer_data: dict | None = None):
        self.vm = StackVM()
        self.feat_offset = self.vm.feat_offset
        self.op_map = self.vm.op_map
        self.arity_map = self.vm.arity_map
        self.token_names = FORMULA_VOCAB.token_names
        self.output_norm = BatchOutputNormalizer(
            neutralize=neutralize,
            neutralizer_data=neutralizer_data or {},
        )
        # 预计算 arity 数组，避免逐 token 用 Python 查询
        self.arity_array = torch.zeros(FORMULA_VOCAB.size, dtype=torch.long)
        for i, name in enumerate(FORMULA_VOCAB.operator_names):
            self.arity_array[self.feat_offset + i] = self.vm.arity_map[self.feat_offset + i]

    def _category(self, token: int) -> str:
        name = self.token_names[token]
        if name.startswith("cs_"):
            return "cs"
        if name in _ELEMENTWISE_OPS:
            return "elementwise"
        return "ts"

    def _apply_ts(self, fn, tensors, N, T):
        flats = [t.reshape(-1, T) for t in tensors]
        res = fn(*flats)
        return res.reshape(-1, N, T)

    def _apply_cs(self, fn, tensors, N, T):
        # [num,N,T] -> [N, num*T]
        trans = [t.permute(1, 0, 2).reshape(N, -1) for t in tensors]
        res = fn(*trans)
        # [N, num*T] -> [num,N,T]
        return res.reshape(N, -1, T).permute(1, 0, 2)

    def _apply_single(self, tid: int, tensors, N, T):
        fn = self.op_map[tid]
        cat = self._category(tid)
        if cat == "ts":
            return self._apply_ts(fn, tensors, N, T)
        if cat == "cs":
            return self._apply_cs(fn, tensors, N, T)
        return fn(*tensors)

    def _normalize_output_batch(self, out: torch.Tensor) -> torch.Tensor:
        """批量输出标准化，等价于对每条公式分别调用 StackVM._normalize_output。

        out: [B, N, T]
        """
        B, N, T = out.shape
        # 全局常数判断：每条公式的 x.std() < 1e-6 时保留原值
        # 用 [B] 维度的近似判断：先按公式计算全局 std
        global_std = out.reshape(B, -1).std(dim=1)  # [B]
        const_mask = global_std < 1e-6

        if N > 1:
            # 截面 zscore：每条公式独立，按时间步跨股票
            mean = out.mean(dim=1, keepdim=True)          # [B,1,T]
            std = out.std(dim=1, keepdim=True)             # [B,1,T] unbiased=True
            std = std.clamp_min(1e-8)
            z = (out - mean) / std
            z = torch.clamp(z, -3.0, 3.0)
        else:
            # N=1：滚动时序 zscore（窗口 500）
            _ROLL_WINDOW = 500
            x = out[:, 0, :]  # [B,T]
            if T < _ROLL_WINDOW:
                cnt = torch.arange(1, T + 1, device=out.device, dtype=out.dtype).view(1, T)
                mean = x.cumsum(dim=1) / cnt
                sq = (x * x).cumsum(dim=1) / cnt
                var = (sq - mean * mean).clamp_min(0.0)
                std = var.sqrt().clamp_min(1e-8)
                z = (x - mean) / std
                z = torch.clamp(z, -3.0, 3.0).unsqueeze(1)
            else:
                pad = torch.zeros(B, _ROLL_WINDOW - 1, device=out.device, dtype=out.dtype)
                padded = torch.cat([pad, x], dim=1)
                windows = padded.unfold(1, _ROLL_WINDOW, 1)  # [B,T,W]
                ts_mean = windows.mean(dim=2)
                ts_std = windows.std(dim=2).clamp_min(1e-8)
                z = (x - ts_mean) / ts_std
                warmup_mask = torch.arange(T, device=out.device) < (_ROLL_WINDOW - 1)
                z[:, warmup_mask] = 0.0
                z = torch.clamp(z, -3.0, 3.0).unsqueeze(1)
        # 常数公式保持原值
        z[const_mask] = out[const_mask]
        return z

    def execute(self, formulas, feat_tensor):
        """批量执行多条公式。

        formulas: list[list[int]]
        feat_tensor: [N, F, T]
        返回 (out [B,N,T], valid [B] bool)
        """
        B = len(formulas)
        N, F, T = feat_tensor.shape
        if B == 0:
            return torch.zeros(0, N, T, device=feat_tensor.device), torch.zeros(0, dtype=torch.bool, device=feat_tensor.device)
        max_len = max(len(f) for f in formulas)
        stack = torch.zeros(B, max_len + 1, N, T, dtype=feat_tensor.dtype, device=feat_tensor.device)
        sp = torch.zeros(B, dtype=torch.long, device=feat_tensor.device)
        lengths = torch.tensor([len(f) for f in formulas], dtype=torch.long, device=feat_tensor.device)
        arange = torch.arange(B, device=feat_tensor.device)
        arity_array = self.arity_array.to(feat_tensor.device)

        for si in range(max_len):
            active = lengths > si
            if not bool(active.any()):
                break
            tokens = torch.tensor(
                [f[si] if si < len(f) else 0 for f in formulas],
                dtype=torch.long, device=feat_tensor.device,
            )

            # feature tokens
            feat_mask = active & (tokens < self.feat_offset)
            if bool(feat_mask.any()):
                idx = arange[feat_mask]
                toks = tokens[feat_mask]
                vals = feat_tensor[:, toks, :].permute(1, 0, 2)  # [num,N,T]
                stack[idx, sp[idx], :, :] = vals
                sp[idx] += 1

            # operator tokens
            op_mask = active & (tokens >= self.feat_offset)
            if not bool(op_mask.any()):
                continue
            arities = arity_array[tokens]
            for arity in (1, 2, 3):
                arity_mask = op_mask & (arities == arity)
                if not bool(arity_mask.any()):
                    continue
                for tid in torch.unique(tokens[arity_mask]).tolist():
                    m = arity_mask & (tokens == tid)
                    idx = arange[m]
                    if arity == 1:
                        x = stack[idx, sp[idx] - 1, :, :]
                        res = self._apply_single(tid, (x,), N, T)
                        stack[idx, sp[idx] - 1, :, :] = res
                    elif arity == 2:
                        x = stack[idx, sp[idx] - 2, :, :]
                        y = stack[idx, sp[idx] - 1, :, :]
                        res = self._apply_single(tid, (x, y), N, T)
                        stack[idx, sp[idx] - 2, :, :] = res
                        sp[idx] -= 1
                    elif arity == 3:
                        x = stack[idx, sp[idx] - 3, :, :]
                        y = stack[idx, sp[idx] - 2, :, :]
                        z = stack[idx, sp[idx] - 1, :, :]
                        res = self._apply_single(tid, (x, y, z), N, T)
                        stack[idx, sp[idx] - 3, :, :] = res
                        sp[idx] -= 2

        valid = sp == 1
        out = stack[:, 0, :, :].clone()
        out = self.output_norm.normalize(out)
        return out, valid
