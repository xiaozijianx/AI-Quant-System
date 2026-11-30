# -*- coding: utf-8 -*-
"""
lib/factor_rl/batch_vm.py -- BatchStackVM（批量执行 StackVM）

目标：
  - 在保持原 StackVM 语义不变的前提下，把多条公式批量执行；
  - 通过“按 token 步 + 按算子分组 + reshape”的方式，尽量复用原 ops.py 的实现；
  - 输出标准化交给 BatchOutputNormalizer，其口径与 StackVM._normalize_output 逐位一致。

实测（192 条 x 8 token，feat[80,65,500]）：批量执行 CPU 约 0.95s vs 逐条 CPU 约 1.29s；
GPU 约 9.4s（明显更慢，与 AlphaMaster 原版“小张量下 GPU 反而慢”的结论一致），
故批量执行固定走 CPU（见 trainer.AlphaEngine.batch_device）。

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
    def __init__(self):
        self.vm = StackVM()
        self.feat_offset = self.vm.feat_offset
        self.op_map = self.vm.op_map
        self.arity_map = self.vm.arity_map
        self.token_names = FORMULA_VOCAB.token_names
        self.output_norm = BatchOutputNormalizer()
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
        """截面算子：逐公式单独调用（张量形状保持 [N, T]，与逐条路径逐位一致）

        注意：不能把 num 条公式拼成 [N, num*T] 一次性计算 —— torch 对不同列数的
        tensor 会选择不同的约简内核，产生 ~1e-7 的浮点差异；该差异会被后续离散
        算子（ts_ArgMin/ts_ArgMax/ts_Rank 的并列比较）放大成名次跳变（实测可达 2.3）。
        逐公式调用可完全消除这一差异，代价仅是 num 次小张量调用。
        """
        num = tensors[0].shape[0]
        outs = [fn(*[t[i] for t in tensors]) for i in range(num)]
        return torch.stack(outs, dim=0)

    def _apply_single(self, tid: int, tensors, N, T):
        fn = self.op_map[tid]
        cat = self._category(tid)
        if cat == "ts":
            res = self._apply_ts(fn, tensors, N, T)
        elif cat == "cs":
            res = self._apply_cs(fn, tensors, N, T)
        else:
            res = fn(*tensors)
        # 与 StackVM.execute 完全一致的兜底网：算子自身未清理的 NaN/±inf 在此统一兜底。
        # 逐条路径有这道网、批量路径原先没有，会导致「算子不设哨兵时两条路径分叉」，
        # 必须补齐才能保证批量与逐条逐位一致。
        if torch.isnan(res).any() or torch.isinf(res).any():
            res = torch.nan_to_num(res, nan=0.0, posinf=1.0, neginf=-1.0)
        return res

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
