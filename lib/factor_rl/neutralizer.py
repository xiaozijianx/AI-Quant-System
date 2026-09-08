# -*- coding: utf-8 -*-
"""
lib/factor_rl/neutralizer.py -- 批量中性化

支持：
  - marketcap：市值中性化
  - industry / sector / concept：分组（行业/板块/概念）中性化
  - style：Barra 风格中性化

所有实现均为批量张量计算，适合 GPU。
"""
from __future__ import annotations

import torch


def _build_design_matrix_from_groups(code_ids, n_groups, device=None, dtype=None):
    """根据每只股票的组 id 构建设计矩阵 [N, 1+G]（含截距 + 哑变量）"""
    N = len(code_ids)
    X = torch.zeros(N, 1 + n_groups, dtype=dtype, device=device)
    X[:, 0] = 1.0
    for n, gid in enumerate(code_ids):
        if gid is not None and 0 <= gid < n_groups:
            X[n, 1 + gid] = 1.0
    return X


def _prepare_marketcap_X(data, T, N, device, dtype):
    """市值中性化设计矩阵 [T,N,2]：截距 + log(mc)"""
    mc = data.get("mc")
    if mc is None:
        raise ValueError("marketcap 中性化需要 data['mc']，形状 [T,N]")
    mc = torch.as_tensor(mc, dtype=dtype, device=device)
    if mc.dim() == 2 and mc.shape == (T, N):
        log_mc = mc.clamp_min(1e-8).log()
    elif mc.dim() == 2 and mc.shape == (N, T):
        log_mc = mc.T.clamp_min(1e-8).log()
    else:
        raise ValueError(f"mc 形状应为 [T,N] 或 [N,T]，当前 {tuple(mc.shape)}")
    ones = torch.ones(T, N, 1, dtype=dtype, device=device)
    return torch.cat([ones, log_mc.unsqueeze(-1)], dim=-1)


def _prepare_group_X(data, T, N, device, dtype, key):
    """分组中性化设计矩阵 [T,N,1+G]"""
    group_ids = data.get(key)
    if group_ids is None:
        raise ValueError(f"{key} 中性化需要 data['{key}']，长度为 N 的组 id 列表")
    n_groups = data.get(key + "_n", 0)
    if n_groups <= 0:
        n_groups = max(group_ids) + 1 if group_ids else 1
    X0 = _build_design_matrix_from_groups(group_ids, n_groups, device, dtype)  # [N,1+G]
    return X0.unsqueeze(0).expand(T, -1, -1).contiguous()


def _prepare_style_X(data, T, N, device, dtype):
    style = data.get("style")
    if style is None:
        raise ValueError("style 中性化需要 data['style']，形状 [T,N,K]")
    style = torch.as_tensor(style, dtype=dtype, device=device)
    if style.dim() != 3:
        raise ValueError(f"style 形状应为 [T,N,K]，当前 {tuple(style.shape)}")
    ones = torch.ones(T, N, 1, dtype=dtype, device=device)
    return torch.cat([ones, style], dim=-1)


def _residualize(x: torch.Tensor, X: torch.Tensor, XtX_inv: torch.Tensor) -> torch.Tensor:
    """x: [B,N,T], X: [T,N,K], XtX_inv: [T,K,K] -> residual [B,N,T]"""
    XtF = torch.einsum("tnk,bnt->btk", X, x)
    beta = torch.einsum("tkl,btl->btk", XtX_inv, XtF)
    pred = torch.einsum("tnk,btk->bnt", X, beta)
    return x - pred


def batch_neutralize(x: torch.Tensor, method: str, data: dict) -> torch.Tensor:
    """
    对批量因子张量 [B,N,T] 做中性化。

    data 约定：
      marketcap: data['mc']  [T,N] 或 [N,T]
      industry/sector/concept:
          data['industry'] 等为长度为 N 的组 id 列表
          data['industry_n'] 为组数
      style: data['style'] [T,N,K]
      可选预计算：data['XtX_inv'] [T,K,K]
    """
    B, N, T = x.shape
    device, dtype = x.device, x.dtype

    if method == "marketcap":
        X = _prepare_marketcap_X(data, T, N, device, dtype)
    elif method in ("industry", "sector", "concept"):
        X = _prepare_group_X(data, T, N, device, dtype, method)
    elif method == "style":
        X = _prepare_style_X(data, T, N, device, dtype)
    elif method is None or method == "none":
        return x
    else:
        raise ValueError(f"未知中性化方式: {method}")

    K = X.shape[-1]
    # 预计算 XtX_inv 或即时计算
    XtX_inv = data.get("XtX_inv")
    if XtX_inv is None:
        I = torch.eye(K, dtype=dtype, device=device).unsqueeze(0).expand(T, -1, -1)
        XtX = torch.einsum("tnk,tnl->tkl", X, X) + 1e-6 * I
        XtX_inv = torch.linalg.inv(XtX)
    else:
        XtX_inv = torch.as_tensor(XtX_inv, dtype=dtype, device=device)
    return _residualize(x, X, XtX_inv)
