# -*- coding: utf-8 -*-
"""
lib/factor_rl/backtest.py -- RL 因子挖掘多目标奖励 (适配本系统截面 RankIC 系)

奖励口径 (见 RL 因子挖掘引擎实施方案.md 5.4):
    reward = w_ic     * (mean_rank_ic   / ic_ref)
           + w_ir     * (rank_ic_ir     / icir_ref)
           + w_layered* (分层单调性     / layered_ref)
           + w_spread * (多空价差幅度   / spread_ref)

分量 (各除以自己的"量纲参考尺度", 使权重恢复直观语义):
  - mean_rank_ic: 截面 RankIC 均值 (主指标: 强度)
  - rank_ic_ir:   IC 均值 / IC 标准差 (稳定性)
  - 分层单调性:   分层回测"层序号 vs 层均收益"的秩相关 (形状: 是否单调)
  - 多空价差幅度: 顶层/底层"收益中位数"之差, 再除以逐日截面收益标准差
                  (幅度: 分层到底有没有价差; 无量纲, 见 layered_quality)

退化拦截: 因子值在截面上高度聚集、无法分出完整的 n_layers 层时, 分层相关指标均为伪结果,
         整体记 0 (与样本密度门槛同一处理方式), 并标记 degenerate。

辅助机制 (复刻 AlphaMaster):
  - IC 门控: |IC| < 阈值奖励打折; IC < 0 不判死 (方向由 direction 表达)
  - 重复惩罚: 相邻重复 token 惩罚 (内容相关的复杂度压力, 原版唯一在用的那一项)
  - 相关性惩罚: 与因子池已有因子相关 > 阈值乘 0.8

复杂度说明 (2026-10-19): 原先实现里有一条 `parsimony * 公式长度` 惩罚, 经溯源确认
  **原版 AlphaMaster 没有 parsimony**(grep 第三方目录零匹配) —— 它是从 QuantGplearn(GP)
  的 parsimony_coefficient 惯例搬来的。GP 里长度是进化产物(可变), 长度惩罚是真实压力;
  RL 的约束采样器把长度固定为 max_formula_len(恒 8) -> 惩罚恒为常数 0.008, 被
  advantage 减均值后**对梯度零影响**(数学上恒等于不存在)。按用户裁决(3A 方案 A)删除。
  复杂度压力不复存在真空: 内容相关的重复惩罚(+0.3/相邻重复)仍在, 长度上限也在。
"""
from __future__ import annotations

import math

import numpy as np
import torch


def _spearman_rank(x: torch.Tensor, dim: int = 0) -> torch.Tensor:
    """逐列 (dim=0) 计算排名 (用于截面 RankIC)"""
    sorted_idx = x.argsort(dim=dim)
    ranks = torch.empty_like(sorted_idx, dtype=torch.float)
    if x.dim() == 1:
        # 1D 输入: 直接排名
        arange = torch.arange(x.shape[0], device=x.device).float()
        ranks.scatter_(0, sorted_idx, arange)
    else:
        arange = torch.arange(x.shape[dim], device=x.device).float().unsqueeze(1)
        ranks.scatter_(dim, sorted_idx, arange)
    return ranks


def _rank_masked(x: torch.Tensor, valid: torch.Tensor) -> torch.Tensor:
    """逐列 (每时间步) 只对 valid 元素排名, 返回 [N, T] 秩 (0..N-1)

    invalid 位置填入 -inf 参与 argsort (排到末位, 不影响有效元素的名次),
    返回秩后由调用方按 valid 掩码做均值/协方差的加权聚合。
    """
    x_safe = torch.where(valid, x, torch.tensor(float("-inf"), device=x.device))
    sorted_idx = torch.argsort(x_safe, dim=0)  # [N, T]
    ranks = torch.empty_like(sorted_idx, dtype=torch.float)
    arange = torch.arange(x.shape[0], device=x.device).float().unsqueeze(1)
    ranks.scatter_(0, sorted_idx, arange.expand_as(sorted_idx))
    return ranks


def group_demean(x: torch.Tensor, gid: torch.Tensor, n_groups: int) -> torch.Tensor:
    """按组逐日去均值 (板块/行业中性化)

    x:   [N, T] 或 [B, N, T]
    gid: [N] long, 每个截面对应元素所属组号 (0..n_groups-1)
    返回同形状张量; NaN 位置保持 NaN, 组内无有效值的时点原样返回。

    口径说明: 只做"去组均值", 不在组内排序, 也不改变未来的收益标签。
    组内只有 1 只时, 去均值即把该股置 0 (组均值等于自身), 因此调用方应把
    单只成员的组在分组阶段合并成一个 OTHER 组 (见 pipeline 的分组构建)。

    实现说明: 用 index_add (scatter-add) 一次算完所有时点, 不做逐日 Python 循环。
    实测 [60, 900] + 16 组约 0.08 ms/次, 相对 argsort (2.47 ms) 可忽略。
    """
    squeeze = x.dim() == 2
    if squeeze:
        x = x.unsqueeze(0)
    B, N, T = x.shape
    valid = torch.isfinite(x)
    xz = torch.where(valid, x, torch.zeros_like(x))
    idx = gid.view(1, N, 1).expand(B, N, T)
    sums = torch.zeros(B, n_groups, T, dtype=x.dtype, device=x.device)
    sums.scatter_add_(1, idx, xz)
    cnts = torch.zeros(B, n_groups, T, dtype=x.dtype, device=x.device)
    cnts.scatter_add_(1, idx, valid.to(x.dtype))
    means = sums / cnts.clamp_min(1.0)
    out = torch.where(valid, x - means.gather(1, idx), x)
    return out.squeeze(0) if squeeze else out


# ============================================================
# 奖励三分量的"量纲参考尺度" (随持仓期解析给定, 不做运行时标定)
# ============================================================
# 为什么需要: 三个分量的原始量纲差一个数量级 ——
#   RankIC ~ 0.02 量级, ICIR ~ 0.10 量级, 分层单调性 ∈[-1,1] 且 std ~0.57。
#   直接加权会让"权重数字"与"实际影响力"相反（分层 0.2 的加权方差是 RankIC 1.0 的 ~7 倍）。
#   归一化后, 权重才恢复"设计意图"的语义, 前端调参才有直观效果。
#
# 锚点与指数的依据 (2026-10-15 实测 + 理论, 见 docs/RL主线-AlphaMaster忠实度审计与还原路线.md 2.1b/2.1f):
#   - 参照群体 = **库内 technical 类因子为主, 向"RL 自产策略公式"方向小幅修正** (75% : 25%):
#     库内 technical 是人工设计过、含真实信号的技术因子, 代表 RL 训练后期应当达到的水平;
#     但 RL 当前产出还较弱, 故按 25% 权重向它拉一点 (用户裁决 2026-10-15)。
#     不用库内全体: 形态类(离散信号 0/±100) 73 个因子 **100% 分层塌缩**、财务类需财报滞后、
#     微观结构类需订单流 —— 都不是 RL 能挖出的类型。
#   - 8 个持仓期 (1/2/3/5/10/20/40/60) 全段实测, 四分量 std 如下 (库内technical / 策略公式):
#       h :  1        2        3        5        10       20       40       60
#       IC: .0254/.0123 .0289/.0127 .0304/.0141 .0337/.0158 .0358/.0183 .0401/.0232 .0540/.0276 .0619/.0298
#       IR: .0988/.0629 .1112/.0675 .1174/.0765 .1297/.0861 .1413/.1024 .1661/.1337 .2318/.1634 .2758/.1745
#       分层:.5105/.4622 .5058/.4945 .5174/.5310 .5052/.4986 .5037/.5179 .5744/.5850 .5870/.6214 .5817/.5660
#       价差:.0938/.0476 .1041/.0497 .1109/.0543 .1199/.0627 .1238/.0639 .1349/.0788 .1729/.0947 .1902/.1016
#   - 指数: 单点幂律拟合不足 (只用 h=5/20 两点会得到 0.377, 因为该段恰好最陡)。
#     改为对 **8 个持仓期全段做 ln-log 最小二乘**: IC/ICIR 全局斜率 0.205~0.236、
#     价差 0.162~0.193 -> 取 0.20 共用 (全段最大相对偏差 10~15%, 与这批量测本身的抽样噪声同量级);
#     分层 0.040~0.059 (近似与 h 无关) -> 用常量并取 8 个点的中位, 偏差 <=11%。
#     h=36 / 60 这类"非标周期"由此覆盖, 不再依赖两点外推。
_REF_IC_AT_5 = 0.0292
_REF_IR_AT_5 = 0.1188
_REF_LAYERED = 0.54
_REF_SPREAD_AT_5 = 0.1056
_REF_H_EXPONENT = 0.20

# 截面收益标准差的数值下限 (防除零; 真实截面收益离散度约 0.5%~3%, 该地板实际不触发)
_SPREAD_SIGMA_FLOOR = 1e-6


def reward_ref_scales(rebal_period: int):
    """返回 (ic_ref, icir_ref, layered_ref, spread_ref) —— 奖励四分量的量纲参考尺度

    随持仓期 rebal_period 解析变化: IC / ICIR / 多空价差幅度 共享一个指数(0.20);
    分层单调性(秩相关)近似与 h 无关 -> 常量。
    换持仓期即换目标周期, 尺度自动跟随; 不需要任何运行时标定。
    指数由 8 个持仓期(1~60)全段 ln-log 最小二乘拟合, 不是两点外推 (见文件头注释)。
    """
    h = max(int(rebal_period or 5), 1)
    k = (h / 5.0) ** _REF_H_EXPONENT
    return _REF_IC_AT_5 * k, _REF_IR_AT_5 * k, _REF_LAYERED, _REF_SPREAD_AT_5 * k


def oos_gate(val_ic: float, n_stocks: int, n_val_days: int) -> float:
    """OOS 门控: 把验证段 RankIC 换算成 t 值后, 套用原版门控形状

    原版自变量是 val Sortino (信噪比), 常数 0.1 / 0.5 / 0.4 / 1.0 / 0.1 / 1.2 都按该标度设定。
    RankIC 的同性质量是 **t = val_ic / SE**, 其中 SE 为 RankIC 估计的标准误:
        SE = 1 / sqrt(N - 1) / sqrt(T_val)
    SE 只依赖股票数 N 与验证天数, **不随策略变强而漂移**。
    (若改用"被评群体 sigma"归一, 训练越久 sigma 越大 -> 门控会自动变松, 与"门"的语义相反。)

    形状与原版一致:
        t <= 0 : max(0.1, 0.5 + 0.4 t)   # t=0 -> 0.5 (减半); t=-1 -> 0.1 (地板)
        t >  0 : min(1.2, 1.0 + 0.1 t)   # t=0 -> 1.0;        t=+2 -> 1.2 (上限)

    量测依据 (2026-10-15, 60 股 x 205 验证日 x 365 个有效因子 x 2 折; train_ratio=0.7/val_ratio=0.15):
      - val_ic 分布 mean -0.023 / std 0.025, **85% 为负**, 中位 -0.024;
      - 旧实现把 val_ic 直接当 Sortino 用 -> gate 塌缩到 [0.451, 1.008],
        负/正两侧的内部跨度都只有 0.05 / 0.008 (等价于只看符号), 0.1 地板触发率 0%;
      - SE 理论值 0.0091, 由"训练-验证 IC 相关 0.689"反推 0.0137
        (差值来自 h 日收益重叠造成的自相关) -> 取运行时理论值;
      - 换算后约 65% 落到 0.1 地板 (它们的 OOS IC <= -1 SE)、约 10% 触到 1.2 上限;
      - 精英子集 (训练段 IC 前 20) val_ic 均值 +0.017, 其中 17.5% 仍落地板。
    """
    se = 1.0 / math.sqrt(max(int(n_stocks) - 1, 1)) / math.sqrt(max(int(n_val_days), 1))
    t = float(val_ic) / se
    if t != t:  # NaN 防御: 验证段数据不可用时不额外惩罚
        return 1.0
    if t <= 0.0:
        return max(0.1, 0.5 + 0.4 * t)
    return min(1.2, 1.0 + 0.1 * t)


def _cs_rank(x: torch.Tensor) -> torch.Tensor:
    """逐日截面秩 -> [-1, 1]; NaN 保留 (argsort 把 NaN 排到末尾, 事后按有效数归一)"""
    if x.dim() != 2:
        return x
    valid = ~torch.isnan(x)
    o1 = torch.argsort(x, dim=0, stable=True)
    r = torch.argsort(o1, dim=0, stable=True).float()
    cnt = valid.sum(dim=0).clamp_min(2).float()
    r = r / (cnt - 1.0).clamp_min(1.0)
    r = torch.where(valid, r, torch.full_like(r, float("nan")))
    return r * 2.0 - 1.0


def _pooled_r2(cand: torch.Tensor, libs) -> float:
    """候选被因子库多元解释的程度 R² (截面秩空间, pooled OLS)

    只看两两相关会漏掉"多因子联合解释"的冗余: 候选与库中每一条都只 0.6 相关,
    但整体已被库张成的空间完全解释。R² 直接度量这一情形, 用于多样性惩罚。
    """
    if not libs:
        return 0.0
    y = _cs_rank(cand)
    valid = ~torch.isnan(y)
    xs = []
    for l in libs:
        xr = _cs_rank(l)
        valid = valid & ~torch.isnan(xr)
        xs.append(xr)
    m = int(valid.sum())
    if m < 50 or len(xs) < 1:
        return 0.0
    yv = y[valid]
    A = torch.stack([torch.ones_like(yv)] + [x[valid] for x in xs], dim=1)
    try:
        coef = torch.linalg.lstsq(A, yv.unsqueeze(1)).solution
        pred = (A @ coef).squeeze(1)
    except Exception:
        return 0.0
    ss_res = float(((yv - pred) ** 2).sum().item())
    ss_tot = float(((yv - yv.mean()) ** 2).sum().item())
    if ss_tot <= 1e-12:
        return 0.0
    return max(0.0, min(1.0, 1.0 - ss_res / ss_tot))


def rank_pack(x: torch.Tensor):
    """把一个 [N, T] 因子打包成 (逐日截面秩, 有效掩码), 供库成员复用

    库成员在一次挖掘内只会被反复当作解释变量, 每次调用都重新 argsort
    (98x480 约 1~2 ms) 在小库上尚可, 库扩到 4 条时单窗会多花数分钟,
    因此在库刷新时预秩化, 候选侧只排自己一次。
    """
    r = _cs_rank(x)
    return r, ~torch.isnan(r)


def mean_daily_corr_ranked(pack_a, pack_b):
    """两个"已预秩化"因子之间的逐日截面相关均值 (向量化, 不做逐日 Python 循环)

    pack_*: (rank, valid), 由 rank_pack 生成。
    只统计两者都有效的格子; 截面有效数 < 10 的交易日跳过。
    """
    ra, va = pack_a
    rb, vb = pack_b
    m = va & vb
    n = m.sum(dim=0).float()
    ok = n >= 10
    if int(ok.sum()) == 0:
        return None
    x = torch.where(m, ra, torch.zeros_like(ra))
    y = torch.where(m, rb, torch.zeros_like(rb))
    nn = n.clamp_min(1.0)
    xc = torch.where(m, x - (x.sum(dim=0) / nn), torch.zeros_like(x))
    yc = torch.where(m, y - (y.sum(dim=0) / nn), torch.zeros_like(y))
    cov = (xc * yc).sum(dim=0)
    sx = (xc * xc).sum(dim=0).sqrt()
    sy = (yc * yc).sum(dim=0).sqrt()
    c = cov / (sx * sy).clamp_min(1e-8)
    c = c[ok]
    return float(c.mean()) if c.numel() else None


def _pooled_r2_ranked(cand: torch.Tensor, packs) -> float:
    """候选被"已预秩化的库"解释的程度 R² (口径与 _pooled_r2 完全一致)

    cand:  [N, T] 原始因子张量 (内部现场秩化)
    packs: [(rank, valid), ...], 由 rank_pack 生成
    """
    if not packs:
        return 0.0
    y = _cs_rank(cand)
    valid = ~torch.isnan(y)
    for _, v in packs:
        valid = valid & v
    m = int(valid.sum())
    if m < 50:
        return 0.0
    yv = y[valid]
    A = torch.stack([torch.ones_like(yv)] + [r[valid] for r, _ in packs], dim=1)
    try:
        coef = torch.linalg.lstsq(A, yv.unsqueeze(1)).solution
        pred = (A @ coef).squeeze(1)
    except Exception:
        return 0.0
    ss_res = float(((yv - pred) ** 2).sum().item())
    ss_tot = float(((yv - yv.mean()) ** 2).sum().item())
    if ss_tot <= 1e-12:
        return 0.0
    return max(0.0, min(1.0, 1.0 - ss_res / ss_tot))


def mean_rank_ic(factor: torch.Tensor, future_ret: torch.Tensor,
                 rebal_period: int = 5,
                 min_daily_obs: int = 0, min_daily_frac: float = 0.0,
                 min_valid_days: int = 0, min_valid_days_frac: float = 0.0,
                 day_w=None) -> dict:
    """计算截面 RankIC 系 (向量化: 全时间步一次排秩, 避免逐日 Python 循环)

    factor:     [N, T] 因子张量
    future_ret: [N, T] 未来 rebal_period 日收益张量 (已对齐)
    rebal_period: 调仓周期
    返回: {rank_ic_mean, rank_ic_ir, ic_series, density_gated, density}

    样本密度门槛 (与因子评分侧同判据/同默认值, 阈值由调用方传入的
    min_daily_obs / min_daily_frac / min_valid_days / min_valid_days_frac 控制):
      - 横截面: 每日有效股票数 >= max(min_daily_obs, min_daily_frac*当日可评股票数) 才计入 IC
      - 时间:   有效天数 >= max(min_valid_days, min_valid_days_frac*可评天数) 才计分, 否则整体记 0
    注意 RL 张量布局为 [N, T] (股票x日期), GP 为 [T, N], 故此处逐日截面统计沿
    股票维 dim=0 做归约, 与 GP 的 dim=1 方向相反。四个门槛均为 0 时完全保持原行为。
    """
    N, T = factor.shape
    if N < 3 or T < 5:
        return {"rank_ic_mean": 0.0, "rank_ic_ir": 0.0, "ic_series": [],
                "density_gated": False, "density": None}

    valid = ~(torch.isnan(factor) | torch.isnan(future_ret))  # [N, T]
    count = valid.sum(dim=0).float()  # [T] 每日有效股票数
    f_r = _rank_masked(factor, valid)     # [N, T] 秩
    r_r = _rank_masked(future_ret, valid)  # [N, T] 秩

    # 只对有效元素做中心化 (无效位置先映射为均值 -> 中心化后为 0, 不贡献任何统计量)
    mf = (torch.where(valid, f_r, torch.zeros_like(f_r)).sum(dim=0)) / count  # [T]
    mr = (torch.where(valid, r_r, torch.zeros_like(r_r)).sum(dim=0)) / count
    Fc = torch.where(valid, f_r, mf.unsqueeze(0)) - mf.unsqueeze(0)
    Rc = torch.where(valid, r_r, mr.unsqueeze(0)) - mr.unsqueeze(0)

    # 总体 Pearson (与逐日循环口径完全一致: 除以 count 而非 count-1)
    cov = (Fc * Rc * valid).sum(dim=0) / count
    sx = ((Fc * Fc * valid).sum(dim=0) / count).clamp_min(1e-12).sqrt()
    sy = ((Rc * Rc * valid).sum(dim=0) / count).clamp_min(1e-12).sqrt()

    # 横截面密度门槛: 在既有 count>=3 日级下限之上, 再要求达到密度门槛才计入 IC
    gate_ok = count >= 3
    density_enabled = bool(min_daily_obs or min_daily_frac or min_valid_days or min_valid_days_frac)
    cs_abs = max(int(min_daily_obs or 0), 0)
    n_today = None
    if density_enabled:
        # 当日可评股票数 = 未来收益可算的股票数 (对应 GP 侧 mask.sum(dim=1))
        n_today = (~torch.isnan(future_ret)).sum(dim=0).float()  # [T]
        need = torch.maximum(torch.full_like(n_today, float(cs_abs)),
                             torch.full_like(n_today, float(min_daily_frac or 0.0)) * n_today)
        gate_ok = gate_ok & (count >= need)
    ic_t = torch.where(gate_ok, cov / (sx * sy + 1e-12), torch.full_like(cov, float("nan")))

    ic_list = ic_t.tolist()
    finite_ic = torch.isfinite(ic_t)
    density = None
    if density_enabled:
        cs_min = max(cs_abs, 2)
        eligible = int((n_today >= cs_min).sum())
        valid_days = int(finite_ic.sum())
        need_days = max(float(min_valid_days or 0), float(min_valid_days_frac or 0.0) * float(eligible))
        density = {"valid_days": valid_days, "eligible_days": eligible}
        if valid_days < need_days:
            # 时间密度不足: 整体记 0 (与 GP 侧一致)
            return {"rank_ic_mean": 0.0, "rank_ic_ir": 0.0, "ic_series": ic_list,
                    "density_gated": True, "density": density}
    if int(finite_ic.sum()) == 0:
        return {"rank_ic_mean": 0.0, "rank_ic_ir": 0.0, "ic_series": ic_list,
                "density_gated": False, "density": density}
    valid_ic = ic_t[finite_ic]
    if day_w is not None:
        # 天级时间衰减: 按天的权重加权日度 IC (age 由调用方按"距数据末端天数"给出),
        # 权重与 IC 序列对齐取有效日; 不加权时与原来逐位一致。
        _w = torch.as_tensor(day_w, dtype=torch.float32, device=ic_t.device).flatten()
        if _w.numel() == ic_t.numel():
            _w = _w[finite_ic].clamp_min(0.0)
            _sw = _w.sum().clamp_min(1e-12)
            ic_mean = float((valid_ic * _w).sum().item() / _sw.item())
            _var = float((((valid_ic - ic_mean) ** 2) * _w).sum().item() / _sw.item())
            ic_std = math.sqrt(max(_var, 0.0))
        else:
            day_w = None
    if day_w is None:
        ic_mean = float(valid_ic.mean().item())
        ic_std = float(valid_ic.std(unbiased=True).item()) if valid_ic.numel() > 1 else 0.0
    ic_ir = ic_mean / ic_std if ic_std > 1e-8 else 0.0
    return {
        "rank_ic_mean": ic_mean,
        "rank_ic_ir": ic_ir,
        "ic_series": ic_list,
        "density_gated": False,
        "density": density,
    }


def _batch_rank_masked(x: torch.Tensor, valid: torch.Tensor) -> torch.Tensor:
    """批量逐列排名：x [B,N,T], valid [B,N,T]，沿 N 维排名"""
    B, N, T = x.shape
    x_safe = torch.where(valid, x, torch.full_like(x, float("-inf")))
    sorted_idx = torch.argsort(x_safe, dim=1)  # [B,N,T]
    ranks = torch.empty_like(sorted_idx, dtype=torch.float)
    arange = torch.arange(N, device=x.device).float().view(1, N, 1)
    ranks.scatter_(1, sorted_idx, arange.expand_as(sorted_idx))
    return ranks


def batch_mean_rank_ic(factors: torch.Tensor, future_ret: torch.Tensor,
                       rebal_period: int = 5,
                       min_daily_obs: int = 0, min_daily_frac: float = 0.0,
                       min_valid_days: int = 0, min_valid_days_frac: float = 0.0) -> dict:
    """批量计算截面 RankIC 系：factors [B,N,T], future_ret [N,T] 或 [B,N,T]

    返回 {rank_ic_mean: [B], rank_ic_ir: [B], ic_series: [B,T] or None,
          density_gated: [B] bool}

    样本密度门槛与 mean_rank_ic 完全同判据 (见其说明), 逐日截面统计沿股票维
    dim=1 (布局 [B,N,T]) 归约。四个门槛均为 0 时完全保持原行为。
    """
    B, N, T = factors.shape
    if B == 0 or N < 3 or T < 5:
        return {
            "rank_ic_mean": torch.zeros(B, device=factors.device),
            "rank_ic_ir": torch.zeros(B, device=factors.device),
            "ic_series": None,
            "density_gated": torch.zeros(B, dtype=torch.bool, device=factors.device),
        }
    if future_ret.dim() == 2:
        ret = future_ret.unsqueeze(0).expand(B, -1, -1)
    else:
        ret = future_ret
    valid = ~(torch.isnan(factors) | torch.isnan(ret))  # [B,N,T]
    count = valid.sum(dim=1).float().clamp_min(1.0)  # [B,T] 每日有效股票数
    f_r = _batch_rank_masked(factors, valid)   # [B,N,T]
    r_r = _batch_rank_masked(ret, valid)       # [B,N,T]

    mf = (torch.where(valid, f_r, torch.zeros_like(f_r)).sum(dim=1)) / count
    mr = (torch.where(valid, r_r, torch.zeros_like(r_r)).sum(dim=1)) / count
    Fc = torch.where(valid, f_r, mf.unsqueeze(1)) - mf.unsqueeze(1)
    Rc = torch.where(valid, r_r, mr.unsqueeze(1)) - mr.unsqueeze(1)

    cov = (Fc * Rc * valid).sum(dim=1) / count
    sx = ((Fc * Fc * valid).sum(dim=1) / count).clamp_min(1e-12).sqrt()
    sy = ((Rc * Rc * valid).sum(dim=1) / count).clamp_min(1e-12).sqrt()

    # 横截面密度门槛 (与 mean_rank_ic / GP 侧同判据)
    gate_ok = count >= 3
    density_enabled = bool(min_daily_obs or min_daily_frac or min_valid_days or min_valid_days_frac)
    cs_abs = max(int(min_daily_obs or 0), 0)
    n_today = None
    if density_enabled:
        n_today = (~torch.isnan(ret)).sum(dim=1).float()  # [B,T] 当日可评股票数
        need = torch.maximum(torch.full_like(n_today, float(cs_abs)),
                             torch.full_like(n_today, float(min_daily_frac or 0.0)) * n_today)
        gate_ok = gate_ok & (count >= need)
    ic_t = torch.where(gate_ok, cov / (sx * sy + 1e-12), torch.full_like(cov, float("nan")))  # [B,T]

    finite_ic = torch.isfinite(ic_t)
    valid_count = finite_ic.sum(dim=1).float().clamp_min(1.0)
    ic_centered = torch.where(finite_ic, ic_t, torch.zeros_like(ic_t))
    ic_mean = ic_centered.sum(dim=1) / valid_count  # [B]
    # 样本数>1 时用 ddof=1
    ic_sq_sum = (ic_centered * ic_centered).sum(dim=1)
    ic_std = torch.sqrt((ic_sq_sum - valid_count * ic_mean * ic_mean) / (valid_count - 1).clamp_min(1.0))
    ic_ir = torch.where(ic_std > 1e-8, ic_mean / ic_std.clamp_min(1e-8), torch.zeros_like(ic_mean))
    gated = torch.zeros(B, dtype=torch.bool, device=factors.device)
    if density_enabled:
        cs_min = max(cs_abs, 2)
        eligible = (n_today >= cs_min).sum(dim=1).float()  # [B] 可评天数
        valid_days = finite_ic.sum(dim=1).float()           # [B] 有效天数
        need_days = torch.maximum(torch.full_like(eligible, float(min_valid_days or 0)),
                                  torch.full_like(eligible, float(min_valid_days_frac or 0.0)) * eligible)
        gated = valid_days < need_days
        ic_mean = torch.where(gated, torch.zeros_like(ic_mean), ic_mean)
        ic_ir = torch.where(gated, torch.zeros_like(ic_ir), ic_ir)
    return {
        "rank_ic_mean": ic_mean,
        "rank_ic_ir": ic_ir,
        "ic_series": ic_t if T <= 500 else None,
        "density_gated": gated,
    }


def layered_monotonicity(factor: torch.Tensor, future_ret: torch.Tensor,
                         n_layers: int = 5) -> float:
    """分层单调性得分: Q5-Q1 分层收益的单调性 (向量化)

    按因子值的分位数把每个时间步的截面分成 n_layers 层, 计算各层平均未来收益,
    汇总所有时间步后, 求"层序号 vs 层平均收益"的 Spearman 相关 (单调性)。

    向量化做法:
      - torch.nanquantile 一次性求每列 (每时间步) 的 n_layers+1 个分位边界
      - 广播比较得到每个元素所属层 -> 逐层掩码聚合平均收益 (仅 n_layers 次小循环)
      - 只保留"所有层非空 且 有效样本 >= n_layers*2"的时间步
    与原逐日循环实现对稠密数据结果一致 (每期各层均非空时), 且无逐日 Python 循环。
    """
    N, T = factor.shape
    if N < n_layers * 2 or T < 5:
        return 0.0

    device = factor.device
    valid = ~(torch.isnan(factor) | torch.isnan(future_ret))
    count = valid.sum(dim=0).float()  # [T]
    # 无效位置填 NaN (供 nanquantile 忽略), 参与比较时自动落入低层 (后被 valid 门控排除)
    f_masked = torch.where(valid, factor, torch.tensor(float("nan"), device=device))
    qvec = torch.linspace(0.0, 1.0, n_layers + 1, device=device)
    qvals = torch.nanquantile(f_masked, qvec, dim=0)  # [n_layers+1, T]

    # 层归属: f >= 第 li 个下界 (累加) - 1, clamp 到 [0, n_layers-1]
    lb = qvals[:-1].unsqueeze(0)  # [1, n_layers, T]
    bins = (factor.unsqueeze(1) >= lb).sum(dim=1) - 1  # [N, T]
    bins = bins.clamp(0, n_layers - 1)

    layer_means = torch.zeros(n_layers, T, dtype=torch.float32, device=device)
    cnt_layer = torch.zeros(n_layers, T, dtype=torch.float32, device=device)
    for li in range(n_layers):
        m = (bins == li) & valid
        cnt_layer[li] = m.sum(dim=0).float()
        layer_means[li] = torch.where(m, future_ret, torch.zeros_like(future_ret)).sum(dim=0) \
            / cnt_layer[li].clamp_min(1.0)

    # 保留"所有层均非空 且 有效样本 >= n_layers*2"的时间步
    keep_t = (cnt_layer.min(dim=0).values >= 1.0) & (count >= n_layers * 2)
    if keep_t.sum().item() == 0:
        return 0.0
    mean_layers = layer_means[:, keep_t].mean(dim=1)  # [n_layers]
    # Spearman: 层序号 vs 层平均收益 (用秩相关, 与 scipy spearmanr 语义一致)
    xr = torch.arange(n_layers, dtype=torch.float32, device=device)
    rr = _spearman_rank(mean_layers).float()
    xc = xr - xr.mean()
    rc = rr - rr.mean()
    denom = (xc.norm() * rc.norm()).clamp_min(1e-8)
    corr = float(((xc * rc).sum() / denom).item())
    if corr != corr:  # NaN 防御
        return 0.0
    return corr


def layered_quality(factor: torch.Tensor, future_ret: torch.Tensor,
                    n_layers: int = 5, min_layer_size: int = 1,
                    day_w=None) -> dict:
    """分层质量: 单调性 + 多空价差幅度 + 退化检测 (向量化, 与 layered_monotonicity 同分层口径)

    相对只有"单调性"的做法, 这里补齐两件事:

      1. 多空价差幅度 (spread)
         只保留秩相关会丢掉幅度信息: 一个因子可能分层单调但每层收益都挤在一起
         (即"分得了层、但没有价差"), 这类因子在下游分层回测里毫无意义。
         原版奖励含组合收益水平, 本系统此前把它丢了 -> 此处补回幅度。
         定义为"截面标准化收益上的层中位数差"(无量纲, 对单股极值稳健), 详见下方实现注释。

      2. 退化检测 (degenerate)
         因子值若在截面上高度聚集 (例如几乎取常数、或只取极少几个离散值), 分位分层
         会塌缩 (样本挤在少数几档)。此时"分层单调性/价差"都是伪结果: 空层的层均收益被
         填 0, 会让 顶层收益 - 0 冒充成一个大价差; 且"顶层"可能装了 90% 的样本。
         判据: 中位日能分出的非空层数 < n_layers -> 视为"有问题的计算值", 奖励侧整体归零。

    返回:
      monotonicity: float  Spearman(层序号, 层均收益) ∈[-1,1] (与 layered_monotonicity 同口径)
      spread:       float  多空价差幅度 = mean_t((顶层收益中位数 - 底层收益中位数)/σ_截面)
      layers_eff:   float  有效层数 (可分层时间步上"非空层数"的中位数, 0..n_layers)
      degenerate:   bool   有效层数 < n_layers -> 分不出完整分层, 结果不可信

    分层口径与 layered_monotonicity 完全一致 (分位边界 -> 层归属 -> 逐层均值),
    故 monotonicity 与此前 layered 值逐位相同, 不改变既有奖励行为, 仅新增两个字段。
    """
    N, T = factor.shape
    if N < n_layers * 2 or T < 5:
        # 截面太小, 本就无法分层: 不判退化 (不是因子的问题), 各维度记 0 不参与奖励
        return {"monotonicity": 0.0, "spread": 0.0, "layers_eff": 0.0, "degenerate": False}

    device = factor.device
    valid = ~(torch.isnan(factor) | torch.isnan(future_ret))
    count = valid.sum(dim=0).float()  # [T]
    f_masked = torch.where(valid, factor, torch.tensor(float("nan"), device=device))
    qvec = torch.linspace(0.0, 1.0, n_layers + 1, device=device)
    qvals = torch.nanquantile(f_masked, qvec, dim=0)  # [n_layers+1, T]

    lb = qvals[:-1].unsqueeze(0)  # [1, n_layers, T]
    bins = (factor.unsqueeze(1) >= lb).sum(dim=1) - 1  # [N, T]
    bins = bins.clamp(0, n_layers - 1)

    layer_means = torch.zeros(n_layers, T, dtype=torch.float32, device=device)
    cnt_layer = torch.zeros(n_layers, T, dtype=torch.float32, device=device)
    for li in range(n_layers):
        m = (bins == li) & valid
        cnt_layer[li] = m.sum(dim=0).float()
        layer_means[li] = torch.where(m, future_ret, torch.zeros_like(future_ret)).sum(dim=0) \
            / cnt_layer[li].clamp_min(1.0)

    # --- 退化检测: 在有资格分层的时间步 (有效股票数 >= n_layers) 上取"非空层数"的中位数 ---
    # 判据 (2026-10-15 收紧): 必须在"中位日"能分出**完整的 n_layers 层**。
    # 原判据 <2 太宽, 会漏掉真正的问题因子: 实测截面只有 1~2 个不同值的因子
    # layers_eff=2 -> 不被判退化, 但它的"顶层/底层"其实是"多数派 39~58/60 只 vs 少数派",
    # 价差是伪结果 (实测这类因子把价差的 |max|/std 抬到 11.4, 收紧后降到 3.6, 与 IC 同量级)。
    n_ok = (cnt_layer >= float(min_layer_size)).sum(dim=0).float()  # [T]
    elig = count >= float(n_layers)  # [T]
    if bool(elig.any()):
        layers_eff = float(n_ok[elig].median().item())
    else:
        layers_eff = 0.0
    if layers_eff != layers_eff:  # NaN 防御
        layers_eff = 0.0
    degenerate = layers_eff < float(n_layers)

    # --- 单调性: 要求所有层均非空 (原 layered_monotonicity 判据) ---
    keep_t = (cnt_layer.min(dim=0).values >= 1.0) & (count >= n_layers * 2)
    monotonicity = 0.0
    if bool(keep_t.any()):
        # 天级时间衰减 (可选): 层均收益按天加权后再算单调性; 不传权重时与原实现一致
        _kw = None
        if day_w is not None:
            _w = torch.as_tensor(day_w, dtype=torch.float32, device=device).flatten()
            if _w.numel() == T:
                _kw = _w[keep_t].clamp_min(0.0)
                if float(_kw.sum().item()) <= 0:
                    _kw = None
        if _kw is None:
            mean_layers = layer_means[:, keep_t].mean(dim=1)  # [n_layers]
        else:
            mean_layers = (layer_means[:, keep_t] * _kw.unsqueeze(0)).sum(dim=1) / _kw.sum()
        xr = torch.arange(n_layers, dtype=torch.float32, device=device)
        rr = _spearman_rank(mean_layers).float()
        xc = xr - xr.mean()
        rc = rr - rr.mean()
        denom = (xc.norm() * rc.norm()).clamp_min(1e-8)
        corr = float(((xc * rc).sum() / denom).item())
        monotonicity = 0.0 if corr != corr else corr

    # --- 多空价差幅度 ---
    # 定义: mean_t( (顶层收益中位数 - 底层收益中位数) / σ_截面(收益) )
    # 为什么不用"层均值差" (2026-10-15 实测后改):
    #   1. 无量纲: 分子分母同为收益量纲 -> 与 IC/ICIR/分层 同为纯数, 权重才真正可比。
    #      对 h 的标度: 8 个持仓期全段拟合斜率 0.162(库内technical)/0.193(策略公式),
    #      比原始收益版(0.663~0.862)平缓得多, 但**并非完全无关** -> 仍随 0.20 共用指数缩放。
    #   2. 稳健: "中位数"是序统计量 (与 IC/ICIR 用秩是同一类保护); 对抗测试 (注入单只 +60%
    #      收益, 3975 次) 显示 |Δ|/群体σ 中位数 0.027 -> 0.000, 约 10 倍更抗单股污染;
    #      除以 σ_截面 再降一半 (0.014)。原始版层均值是"n 只股票收益的算术平均", 一只极端
    #      收益股即可主导整层 -> 尾部随样本浮动 (实测 |max|/std 在 4~23 之间跳)。
    #   注: 输入的未来收益**不做**预处理, 每步只在此处用当步截面 std 归一, 故不改变量纲语义。
    r0 = torch.where(valid, future_ret, torch.zeros_like(future_ret))
    mu_cs = r0.sum(dim=0) / count.clamp_min(1.0)
    var_cs = (torch.where(valid, (future_ret - mu_cs.unsqueeze(0)) ** 2,
                          torch.zeros_like(future_ret))).sum(dim=0) / count.clamp_min(1.0)
    sd_cs = var_cs.clamp_min(0.0).sqrt().clamp_min(_SPREAD_SIGMA_FLOOR)  # [T]

    layer_meds = torch.zeros(2, T, dtype=torch.float32, device=device)  # 0=底层, 1=顶层
    for k, li in enumerate((0, n_layers - 1)):
        m = (bins == li) & valid
        r_masked = torch.where(m, future_ret, torch.tensor(float("nan"), device=device))
        med = torch.nanmedian(r_masked, dim=0).values
        layer_meds[k] = torch.where(torch.isfinite(med), med, torch.zeros_like(med))

    # 只要求顶层与底层非空 (中层塌缩不影响首末两档的正确性)
    keep_ls_t = ((cnt_layer[0] >= 1.0) & (cnt_layer[n_layers - 1] >= 1.0)
                 & (count >= float(n_layers)))
    spread = 0.0
    if bool(keep_ls_t.any()):
        ls = (layer_meds[1, keep_ls_t] - layer_meds[0, keep_ls_t]) / sd_cs[keep_ls_t]
        _sw = None
        if day_w is not None:
            _w2 = torch.as_tensor(day_w, dtype=torch.float32, device=device).flatten()
            if _w2.numel() == T:
                _sw = _w2[keep_ls_t].clamp_min(0.0)
                if float(_sw.sum().item()) <= 0:
                    _sw = None
        spread = (float((ls * _sw).sum().item() / _sw.sum().item())
                  if _sw is not None else float(ls.mean().item()))
        if spread != spread:  # NaN 防御
            spread = 0.0

    # --- 多头超额 (long_only 口径; 默认不参与奖励) ---
    # 定义: mean_t( (顶层收益**均值** - 全池截面**均值**) / σ_截面 ) = 等权顶层 20% vs 等权全池,
    # 即 A 股真的能拿到的超额。9.84 实测: 交付因子的多空价差里 67.8% 来自空头腿,
    # A 股无法获取, 故 long_only 模式用它替换 spread。
    # **两侧必须同为均值** (2026-11-17 修正): 此前顶层用中位数、全池用均值, 而截面收益均值
    # 被少数暴涨股拉高 (实测某窗 全池 mean +29bp vs median -35bp), 于是顶层中位数天然低于
    # 全池均值 -> 18 窗全为负 (-0.04~-0.21), 与多空价差 (同为中位数) 符号相反。
    # spread 仍保留中位数口径 (稳健性优先, 且两侧同口径), 不改动。
    long_excess = 0.0
    if bool(keep_ls_t.any()):
        le = (layer_means[n_layers - 1, keep_ls_t] - mu_cs[keep_ls_t]) / sd_cs[keep_ls_t]
        _lw = None
        if day_w is not None:
            _w3 = torch.as_tensor(day_w, dtype=torch.float32, device=device).flatten()
            if _w3.numel() == T:
                _lw = _w3[keep_ls_t].clamp_min(0.0)
                if float(_lw.sum().item()) <= 0:
                    _lw = None
        long_excess = (float((le * _lw).sum().item() / _lw.sum().item())
                       if _lw is not None else float(le.mean().item()))
        if long_excess != long_excess:
            long_excess = 0.0

    return {
        "monotonicity": monotonicity,
        "spread": spread,
        "long_excess": long_excess,
        "layers_eff": layers_eff,
        "degenerate": bool(degenerate),
    }


def batch_layered_quality(factors: torch.Tensor, future_ret: torch.Tensor,
                          n_layers: int = 5, min_layer_size: int = 1) -> dict:
    """批量分层质量: factors [B,N,T], future_ret [N,T] 或 [B,N,T]

    返回 {monotonicity:[B], spread:[B], long_excess:[B], layers_eff:[B], degenerate:[B] bool}
    口径与 layered_quality 逐位一致, 供 trainer 的批量评估路径复用。
    long_excess 为多头口径的第 4 分量 (顶层收益中位数 - 全池截面均值)/σ, 与标量版同定义。
    """
    B, N, T = factors.shape
    dev = factors.device
    if B == 0 or N < n_layers * 2 or T < 5:
        return {
            "monotonicity": torch.zeros(B, device=dev),
            "spread": torch.zeros(B, device=dev),
            "long_excess": torch.zeros(B, device=dev),
            "layers_eff": torch.zeros(B, device=dev),
            "degenerate": torch.zeros(B, dtype=torch.bool, device=dev),
        }
    if future_ret.dim() == 2:
        ret = future_ret.unsqueeze(0).expand(B, -1, -1)
    else:
        ret = future_ret
    valid = ~(torch.isnan(factors) | torch.isnan(ret))
    count = valid.sum(dim=1).float()  # [B,T]
    f_masked = torch.where(valid, factors, torch.full_like(factors, float("nan")))
    qvec = torch.linspace(0.0, 1.0, n_layers + 1, device=dev)
    qvals = torch.nanquantile(f_masked, qvec, dim=1).permute(1, 0, 2)  # [B, L+1, T]
    lb = qvals[:, :-1, :]  # [B,L,T]
    bins = (f_masked.unsqueeze(2) >= lb.unsqueeze(1)).sum(dim=2) - 1  # [B,N,T]
    bins = bins.clamp(0, n_layers - 1)

    layer_means = torch.zeros(n_layers, B, T, dtype=torch.float32, device=dev)
    cnt_layer = torch.zeros(n_layers, B, T, dtype=torch.float32, device=dev)
    for li in range(n_layers):
        m = (bins == li) & valid  # [B,N,T]
        cnt_layer[li] = m.sum(dim=1).float()
        layer_means[li] = torch.where(m, ret, torch.zeros_like(ret)).sum(dim=1) / cnt_layer[li].clamp_min(1.0)

    # --- 退化检测 ---
    n_ok = (cnt_layer >= float(min_layer_size)).sum(dim=0).float()  # [B,T]
    elig = count >= float(n_layers)  # [B,T]
    ne = torch.where(elig, n_ok, torch.full_like(n_ok, float("nan")))
    layers_eff = torch.nanmedian(ne, dim=1).values  # [B]
    layers_eff = torch.where(torch.isfinite(layers_eff), layers_eff, torch.zeros_like(layers_eff))
    degenerate = layers_eff < float(n_layers)

    keep_t = (cnt_layer.min(dim=0).values >= 1.0) & (count >= n_layers * 2)  # [B,T]
    keep_ls_t = ((cnt_layer[0] >= 1.0) & (cnt_layer[n_layers - 1] >= 1.0)
                 & (count >= float(n_layers)))  # [B,T]

    # 多空价差幅度 (口径与标量版 layered_quality 逐位一致):
    # mean_t( (顶层收益中位数 - 底层收益中位数) / σ_截面(收益) ), 无量纲且对单股极值稳健
    r0 = torch.where(valid, ret, torch.zeros_like(ret))
    mu_cs = r0.sum(dim=1) / count.clamp_min(1.0)
    var_cs = (torch.where(valid, (ret - mu_cs.unsqueeze(1)) ** 2,
                          torch.zeros_like(ret))).sum(dim=1) / count.clamp_min(1.0)
    sd_cs = var_cs.clamp_min(0.0).sqrt().clamp_min(_SPREAD_SIGMA_FLOOR)  # [B,T]
    layer_meds = torch.zeros(2, B, T, dtype=torch.float32, device=dev)  # 0=底层, 1=顶层
    for k, li in enumerate((0, n_layers - 1)):
        m = (bins == li) & valid  # [B,N,T]
        r_masked = torch.where(m, ret, torch.full_like(ret, float("nan")))
        med = torch.nanmedian(r_masked, dim=1).values  # [B,T]
        layer_meds[k] = torch.where(torch.isfinite(med), med, torch.zeros_like(med))

    monotonicity = torch.zeros(B, device=dev)
    spread = torch.zeros(B, device=dev)
    # 多头超额 (long_only 口径): 顶层中位数 - 全池均值; 只在归一化层面用到, 不参与打分
    long_excess = torch.zeros(B, device=dev)
    lm = layer_means.permute(1, 0, 2)  # [B,L,T]
    xr = torch.arange(n_layers, dtype=torch.float32, device=dev)
    xc = xr - xr.mean()
    for b in range(B):
        tk = keep_t[b]
        if bool(tk.any()):
            mean_layers = lm[b, :, tk].mean(dim=1)  # [L]
            rr = _spearman_rank(mean_layers).float()
            rc = rr - rr.mean()
            denom = (xc.norm() * rc.norm()).clamp_min(1e-8)
            corr = float(((xc * rc).sum() / denom).item())
            monotonicity[b] = 0.0 if corr != corr else corr
        lk = keep_ls_t[b]
        if bool(lk.any()):
            s = float(((layer_meds[1, b, lk] - layer_meds[0, b, lk]) / sd_cs[b, lk]).mean().item())
            spread[b] = 0.0 if s != s else s
            # 多头超额: 顶层**层均** - 全池**截面均值** (两侧同为均值, 与标量版一致)
            le = float(((layer_means[n_layers - 1, b, lk] - mu_cs[b, lk])
                        / sd_cs[b, lk]).mean().item())
            long_excess[b] = 0.0 if le != le else le
    return {
        "monotonicity": monotonicity,
        "spread": spread,
        "long_excess": long_excess,
        "layers_eff": layers_eff,
        "degenerate": degenerate,
    }


def batch_layered_monotonicity(factors: torch.Tensor, future_ret: torch.Tensor,
                                    n_layers: int = 5) -> torch.Tensor:
    """批量分层单调性：factors [B,N,T], future_ret [N,T] 或 [B,N,T]，返回 [B]"""
    B, N, T = factors.shape
    if B == 0 or N < n_layers * 2 or T < 5:
        return torch.zeros(B, device=factors.device)
    device = factors.device
    if future_ret.dim() == 2:
        ret = future_ret.unsqueeze(0).expand(B, -1, -1)
    else:
        ret = future_ret
    valid = ~(torch.isnan(factors) | torch.isnan(ret))
    count = valid.sum(dim=1).float()  # [B,T]
    f_masked = torch.where(valid, factors, torch.full_like(factors, float("nan")))
    qvec = torch.linspace(0.0, 1.0, n_layers + 1, device=device)
    qvals = torch.nanquantile(f_masked, qvec, dim=1).permute(1, 0, 2)  # [B, L+1, T]
    lb = qvals[:, :-1, :]  # [B,L,T]
    # f_masked: [B,N,T] -> [B,1,N,T]; lb: [B,L,1,T]
    bins = (f_masked.unsqueeze(2) >= lb.unsqueeze(1)).sum(dim=2) - 1  # [B,N,T]
    bins = bins.clamp(0, n_layers - 1)

    layer_means = torch.zeros(n_layers, B, T, dtype=torch.float32, device=device)
    cnt_layer = torch.zeros(n_layers, B, T, dtype=torch.float32, device=device)
    for li in range(n_layers):
        m = (bins == li) & valid  # [B,N,T]
        cnt_layer[li] = m.sum(dim=1).float()
        layer_means[li] = torch.where(m, ret, torch.zeros_like(ret)).sum(dim=1) / cnt_layer[li].clamp_min(1.0)
    # cnt_layer: [L,B,T]
    keep_t = (cnt_layer.min(dim=0).values >= 1.0) & (count >= n_layers * 2)  # [B,T]
    out = torch.zeros(B, device=device)
    if keep_t.any():
        # layer_means [L,B,T] -> [B,L,T]
        lm = layer_means.permute(1, 0, 2)  # [B,L,T]
        good = keep_t.any(dim=1)  # [B]
        for b in range(B):
            if not bool(good[b]):
                continue
            tk = keep_t[b]
            mean_layers = lm[b, :, tk].mean(dim=1)  # [L]
            rr = _spearman_rank(mean_layers).float()
            xr = torch.arange(n_layers, dtype=torch.float32, device=device)
            xc = xr - xr.mean()
            rc = rr - rr.mean()
            denom = (xc.norm() * rc.norm()).clamp_min(1e-8)
            corr = float(((xc * rc).sum() / denom).item())
            out[b] = 0.0 if corr != corr else corr
    return out


def build_walk_forward_folds(T: int, n_folds: int = 4, gap: int = 20,
                             val_days: int = 0):
    """构建 walk-forward 折叠 (复刻原版 engine._build_walk_forward_folds, 修正 gap 恒 0)

    原版逻辑:
      fold_size = T // n_folds
      当 total_required = fold_size*n_folds + gap*(n_folds-1) > T 时,
        把 gap 缩小到 (T - fold_size*n_folds) // n_folds
      然后 k = 1..n_folds-1 生成 n_folds-1 折:
        train = [(k-1)*fold_size, k*fold_size)
        val   = [k*fold_size + gap, min(val_start + fold_size, T))

    本实现的修正 (2026-10-18, 用户裁决):
      原版把 gap 的收缩写成 (T - fold_size*n_folds)//n_folds —— 被除数里没扣 gap,
      而这个商恒为 0 (余数 < n_folds), 于是 gap 永远是 0, 验证段紧贴训练段。
      rebal_period=5 时训练段最后 4 天的标签 (未来 5 日收益) 会跨进验证段前 4 天,
      造成跨段标签重叠。这里改成先扣 gap 再算块长: fold_size = (T - gap)//n_folds
      (布局总跨度 = n_folds*fold_size + gap <= T, 因为各折的 val 只整体后移一个 gap)。
    """
    if n_folds < 2 or T < 2:
        return [(list(range(T)), [])]
    gap = max(0, int(gap))
    # val_days > 0: 验证段长度与训练块解耦 (原版两者都等于 fold_size)。
    #   训练块长度 L 由 "末折 val 恰好落在数据末端" 反推:
    #     (n_folds-1)*L + gap + val_days = T
    #   覆盖率 = (n_folds-1)*L / T, 验证段越短覆盖越高, 但每折选型样本变少。
    val_days = max(0, int(val_days or 0))
    if val_days > 0 and n_folds >= 2:
        L = (T - gap - val_days) // (n_folds - 1)
        if L >= 5:
            folds = []
            for k in range(1, n_folds):
                tr_start = (k - 1) * L
                tr_end = k * L
                val_start = tr_end + gap
                val_end = min(val_start + val_days, T)
                if val_start >= T or val_end - val_start < 3:
                    break
                folds.append((list(range(tr_start, tr_end)),
                              list(range(val_start, val_end))))
            if folds:
                return folds
    fold_size = (T - gap) // n_folds
    if fold_size < 2:
        return [(list(range(T)), [])]
    folds = []
    for k in range(1, n_folds):
        train_start = (k - 1) * fold_size
        train_end = k * fold_size
        val_start = train_end + gap
        val_end = min(val_start + fold_size, T)
        if val_start >= T or val_end <= val_start:
            break
        folds.append((list(range(train_start, train_end)), list(range(val_start, val_end))))
    if not folds:
        return [(list(range(T)), [])]
    return folds


class RLBacktest:
    """RL 因子挖掘多目标奖励计算器 (适配截面 RankIC 系)"""

    def __init__(self, ic_weight=1.0, ir_weight=0.3, layered_weight=0.6,
                 spread_weight=0.5, ic_gate_thresh=0.01,
                 ic_gate_mult=1.15, ic_neg_mult=0.75, corr_thresh=0.85,
                 corr_penalty=0.8, min_daily_obs=5, min_daily_frac=0.3,
                 min_valid_days=20, min_valid_days_frac=0.2,
                 neutral_gid=None, neutral_n_groups=0, neutral_n_eff=None,
                 diversity_tau=0.0, diversity_lambda=0.0, long_only=False):
        # 多头口径 (默认关): 第 4 分量由"多空价差"换成"顶层 - 全池均值"的超额。
        # A 股只能做多, 而 9.84 实测多空价差里 67.8% 来自空头腿 -> 打开后奖励不再
        # 为空头腿付钱。IC / ICIR / 分层单调性口径不变。
        self.long_only = bool(long_only)
        # 多样性惩罚 (默认关): 候选被"本次大挖掘的临时因子库"解释的程度 R² 超过 tau 时,
        # 奖励/验证分按 (1 - lambda*(R2-tau)) 折算; R2>0.9 视为重复, 直接归零。
        # 该系数同时作用于训练奖励与验证分 (冠军选择), 避免"训练没管住、收尾才排除"的浪费。
        self.diversity_tau = float(diversity_tau or 0.0)
        self.diversity_lambda = float(diversity_lambda or 0.0)
        self.ic_weight = ic_weight
        self.ir_weight = ir_weight
        self.layered_weight = layered_weight
        self.spread_weight = spread_weight
        self.ic_gate_thresh = ic_gate_thresh
        self.ic_gate_mult = ic_gate_mult
        self.ic_neg_mult = ic_neg_mult
        self.corr_thresh = corr_thresh
        self.corr_penalty = corr_penalty
        # 样本密度门槛 (与 GPU 挖掘侧 TensorFitness 同判据/同默认值, 防止稀疏样本伪高分):
        # 门槛命中时该条公式整体记 0。默认值对齐 GpuSymbolicTransformer 的 pca_qd_*。
        self.min_daily_obs = min_daily_obs
        self.min_daily_frac = min_daily_frac
        self.min_valid_days = min_valid_days
        self.min_valid_days_frac = min_valid_days_frac
        # 板块中性化 (可选, 默认关): 评估前先按板块/行业去组均值。
        # neutral_gid: [N] long 组号 (与因子张量的行一一对应); neutral_n_groups: 组数;
        # neutral_n_eff: 有效独立观测数 (N - G + 1), OOS 门控的 SE 用它而不是 N。
        # 约定: 因子池/暴露代理由 trainer 在入库时先中性化, 这里不再重复处理。
        self.neutral_gid = neutral_gid
        self.neutral_n_groups = int(neutral_n_groups or 0)
        self.neutral_n_eff = neutral_n_eff

    def neutralize(self, factor: torch.Tensor) -> torch.Tensor:
        """板块中性化 (未配置时原样返回)"""
        if self.neutral_gid is None:
            return factor
        return group_demean(factor, self.neutral_gid, self.neutral_n_groups)

    def reward_ref_scales(self, rebal_period: int):
        """奖励三分量的量纲参考尺度 (随持仓期解析给定, 不做运行时标定)

        供本类 evaluate 之外的路径 (如 trainer 的批量评估内联实现) 复用同一口径,
        避免"定义了一套、跑的是另一套"。
        """
        return reward_ref_scales(rebal_period)

    def _density_kwargs(self):
        """密度门槛四参数 (供 mean_rank_ic / batch_mean_rank_ic 使用)"""
        return {
            "min_daily_obs": self.min_daily_obs,
            "min_daily_frac": self.min_daily_frac,
            "min_valid_days": self.min_valid_days,
            "min_valid_days_frac": self.min_valid_days_frac,
        }

    def diversity_mult(self, r2: float) -> float:
        """多样性折算系数: 1=不惩罚; 0=与库重复 (极端重复直接归零)"""
        if self.diversity_lambda <= 0 or self.diversity_tau <= 0:
            return 1.0
        if r2 >= 0.90:
            return 0.0
        return max(0.0, 1.0 - self.diversity_lambda * max(0.0, r2 - self.diversity_tau))

    def evaluate(self, factor: torch.Tensor, future_ret: torch.Tensor,
                 formula_len: int, rebal_period: int = 5,
                 factor_pool=None, exposure_pool=None,
                 exposure_thresh: float = 0.5, day_w=None) -> dict:
        """评估单条公式的奖励

        factor:     [N, T] 因子张量 (已由 vm 标准化)
        future_ret: [N, T] 未来收益张量
        formula_len: 公式 token 长度 (仅上报用, 不再参与惩罚 —— 见模块头"复杂度说明")
        factor_pool: 已有因子池 (相关性惩罚用), 元素为 [N, T] 张量
        返回: {reward, rank_ic_mean, rank_ic_ir, layered, spread, layers_eff,
               degenerate, ...}
        """
        # 0. 板块中性化 (可选): 先按板块去组均值, 后续四分量都在中性化后的因子上算。
        #    收益标签不变 (与线上 preprocess_factors 一致: 只中性化因子)。
        factor = self.neutralize(factor)

        # 1. 截面 RankIC 系 (含样本密度门槛: 稀疏样本不再被计入)
        ic_res = mean_rank_ic(factor, future_ret, rebal_period,
                              day_w=day_w, **self._density_kwargs())
        rank_ic = ic_res["rank_ic_mean"]
        rank_ic_ir = ic_res["rank_ic_ir"]
        density_gated = bool(ic_res.get("density_gated", False))

        # 2. 分层质量 (单调性 + 多空价差幅度 + 退化检测)
        lq = layered_quality(factor, future_ret, n_layers=5, day_w=day_w)
        layered = lq["monotonicity"]
        spread = lq["spread"]
        layers_eff = lq["layers_eff"]
        degenerate = bool(lq["degenerate"])

        # 3. 基础奖励 (四分量先按各自参考尺度归一, 再加权; 尺度随持仓期解析给定)
        #    long_only=True 时第 4 分量换成"多头超额"(顶层 - 全池), 不再奖励空头腿;
        #    其参考尺度取 spread 的一半 (顶层-全池 约为 顶层-底层 的一半)。
        ic_ref, ir_ref, lay_ref, spread_ref = reward_ref_scales(rebal_period)
        if self.long_only:
            rw4 = lq["long_excess"]
            ref4 = spread_ref * 0.5
        else:
            rw4 = spread
            ref4 = spread_ref
        reward = (self.ic_weight * (rank_ic / ic_ref)
                  + self.ir_weight * (rank_ic_ir / ir_ref)
                  + self.layered_weight * (layered / lay_ref)
                  + self.spread_weight * (rw4 / ref4))

        # 4. IC 门控 (方向性)
        if abs(rank_ic) > self.ic_gate_thresh:
            if rank_ic > 0:
                reward *= self.ic_gate_mult
            else:
                reward *= self.ic_neg_mult

        # 5. 相关性惩罚 (与因子池已有因子相关 > 阈值则乘 corr_penalty, 默认 0.8)
        # (原第 5 步"复杂度惩罚 parsimony*len"已删除, 见模块头"复杂度说明";
        #  编号不再重排, 避免注释漂移。)
        # 口径对齐原版 (2026-10-19): 原版 _apply_corr_penalty 用 **扁平 Pearson**
        #   (f.reshape(-1) 的中心化内积), 阈值 0.85 即按该口径标定。
        #   本地此前用**扁平 Spearman**(先排序再 Pearson) -> 同一 0.85 的严格程度完全不同
        #   (秩相关更易出现高值), 且需要排序、慢一个量级。差异清单 §3.3 早已把这一列标为
        #   【替换】, 本次即执行该替换。
        corr_penalty_applied = False
        exposure_hit = False
        if factor_pool:
            for pf in factor_pool:
                if pf.shape != factor.shape:
                    continue
                valid = ~(torch.isnan(factor) | torch.isnan(pf))
                if valid.sum() < 3:
                    continue
                fv = factor[valid]
                pv = pf[valid]
                fc = fv - fv.mean()
                pc = pv - pv.mean()
                denom = (fc.norm() * pc.norm()).clamp_min(1e-8)
                corr = float((fc * pc).sum() / denom)
                if abs(corr) > self.corr_thresh:
                    reward *= self.corr_penalty
                    corr_penalty_applied = True
                    break

        # 5b. 暴露惩罚 (3B-6, 可选): 与预置的 Barra 风格代理做**逐日截面**相关,
        # 取 |corr| 的时间中位, 超过 exposure_thresh 则同样打折。
        # 为什么用截面口径而不是扁平 Pearson: "风格暴露"是 Barra 的截面概念
        # (今天选股是否偏向大盘/高波), 扁平口径混入时序漂移, 语义不对。
        # 为什么阈值独立于 corr_thresh: 0.85 是"因子间重复"的语义; 实测 65 个技术特征
        # 与 6 条 Barra 价量风格的逐日截面 |corr| 中位上限仅 0.292、联合 R² 上限 0.384
        # -> 复用 0.85 等于永不触发; 默认 0.5 表示"单一风格解释 25% 以上截面方差"。
        # 已因常规池命中而打折时不再重复乘 (避免 0.8×0.8)。
        if (not corr_penalty_applied) and exposure_pool:
            best_expo = 0.0
            for pf in exposure_pool:
                if pf.shape != factor.shape:
                    continue
                valid = ~(torch.isnan(factor) | torch.isnan(pf))
                cnt = valid.sum(dim=0).float()
                if float(cnt.max()) < 3:
                    continue
                nn = cnt.clamp_min(1.0)
                x = torch.where(valid, factor, torch.zeros_like(factor))
                y = torch.where(valid, pf, torch.zeros_like(pf))
                mx = x.sum(dim=0) / nn
                my = y.sum(dim=0) / nn
                xc = torch.where(valid, factor - mx.unsqueeze(0), torch.zeros_like(factor))
                yc = torch.where(valid, pf - my.unsqueeze(0), torch.zeros_like(pf))
                cov = (xc * yc).sum(dim=0) / nn
                sx = ((xc * xc).sum(dim=0) / nn).clamp_min(1e-12).sqrt()
                sy = ((yc * yc).sum(dim=0) / nn).clamp_min(1e-12).sqrt()
                c = (cov / (sx * sy))[cnt >= 10]
                if c.numel() == 0:
                    continue
                best_expo = max(best_expo, float(c.abs().median()))
            if best_expo > exposure_thresh:
                reward *= self.corr_penalty
                corr_penalty_applied = True
                exposure_hit = True

        # 7. 样本密度门槛: 稀疏样本(有效天数不足)则整体记 0, 与 GP 侧一致。
        # RL 奖励是 IC/IR/分层的复合分, 不似 GP 目标函数本身即为 IC, 故整体归零,
        # 避免"少量有效日算出的伪高秩相关"抬高奖励。
        # 8. 退化门槛: 因子值在截面上高度聚集(分层塌缩到 <2 层)时, "分层单调性/价差"
        # 都是空层填 0 造出来的伪结果 -> 整体归零, 视同"有问题的计算值"。
        if density_gated or degenerate:
            reward = 0.0

        return {
            "reward": reward,
            "rank_ic_mean": rank_ic,
            "rank_ic_ir": rank_ic_ir,
            "layered": layered,
            "spread": spread,
            # 多头口径分量 (诊断用; long_only=True 时它就是第 4 分量的输入)
            "long_excess": lq["long_excess"],
            "layers_eff": layers_eff,
            "degenerate": degenerate,
            "corr_penalty_applied": corr_penalty_applied,
            "exposure_penalty_applied": exposure_hit,
            "density_gated": density_gated,
        }

    def evaluate_fold(self, factor: torch.Tensor, future_ret: torch.Tensor,
                      train_idx, val_idx, formula_len: int, rebal_period: int = 5,
                      factor_pool=None, exposure_pool=None,
                      exposure_thresh: float = 0.5, day_w=None, lib_tensors=None):
        """单折 walk-forward 评估, 返回 (train_score, val_score, train_ic_mean,
        degenerate, corr_hit, train_parts)

        - train_score: 训练段多目标奖励 (进 REINFORCE 梯度)
        - val_score:   验证段奖励 x OOS 门控 (选冠军 / 精英池排序)
        - train_ic_mean: 训练段 RankIC 均值 (供因子池去冗余统计)
        - degenerate:  训练段是否判为退化 (分层塌缩)。折叠路径此前不回传该标记, 导致
                       训练历史里的"退化占比"恒为 0 (奖励本身已被 evaluate 归零, 只是标记丢了)。
        - corr_hit:    相关性惩罚是否命中 (诊断用)。
        - train_parts: 训练段四个奖励分量的**原始值** {rank_ic_mean, rank_ic_ir, layered,
                       spread} (3C 权重再定标量测用; 折叠路径此前不回传分量, 导致训练侧
                       无法统计各分量的实际影响力)。
                       另含 3B-6 的 exposure_hit 与 3B-5 的验证段可用性标记
                       {val_degenerate, val_density_gated, val_layers_eff}。

        【相关性惩罚修复 2026-10-19】因子池里存的是**全长** [N, T_full] 张量
        (见 trainer._update_factor_pool), 而本函数传给 evaluate 的是**切片**
        [N, len(train_idx)]。修复前把全长池直接灌进 evaluate, 其内部
        `pf.shape != factor.shape` 恒成立 -> 惩罚被整段跳过 —— 也就是说**该机制从未生效**。
        现改为只喂**按同一条 train 切片切好的池**, 并把命中结果同时作用于 val 分:
        与原版 `_apply_corr_penalty(reward/val_out, res, train_slice)` 的语义一致
        (原版注释即 "P1-6 修复: 相关性只在 train 切片上计算, 避免含 val 段数据泄漏")。

        OOS 门控复刻原版 MT5Backtest: 原版自变量是 val Sortino(信噪比), 此处换成 RankIC 的
        t 值 (t = val_ic / SE), 形状不变 —— 详见 oos_gate() 的说明与量测依据。
        """
        if len(train_idx) < 5:
            return -5.0, -5.0, 0.0, False, False, None
        # 池张量按同一条 train 切片取; 长度对不上的(异源池)直接跳过
        pool_tr = None
        if factor_pool:
            pool_tr = [pf[:, train_idx] for pf in factor_pool
                       if pf.dim() == 2 and pf.shape[1] == factor.shape[1]]
        # 3B-6: 暴露代理同样只按训练段切片参与判定
        expo_tr = None
        if exposure_pool:
            expo_tr = [pf[:, train_idx] for pf in exposure_pool
                       if pf.dim() == 2 and pf.shape[1] == factor.shape[1]]
        tr = self.evaluate(factor[:, train_idx], future_ret[:, train_idx],
                           formula_len, rebal_period, pool_tr,
                           exposure_pool=expo_tr, exposure_thresh=exposure_thresh,
                           # 天级衰减只作用于训练段 (选型用的验证段保持不加权)
                           day_w=(None if day_w is None else
                                  torch.as_tensor(day_w, dtype=torch.float32)[train_idx]))
        train_score = tr["reward"]
        # 多样性折算上移到 trainer 的公式级聚合 (全训练轴 R² 更稳定)
        train_ic = tr["rank_ic_mean"]
        train_degenerate = bool(tr.get("degenerate", False))
        corr_hit = bool(tr.get("corr_penalty_applied", False))
        train_parts = {k: float(tr[k]) for k in
                       ("rank_ic_mean", "rank_ic_ir", "layered", "spread")}
        # 暴露惩罚命中 (独立于常规 corr 命中, 供 3B-6 验收统计)
        train_parts["exposure_hit"] = bool(tr.get("exposure_penalty_applied", False))
        if not val_idx or len(val_idx) < 5:
            return train_score, train_score, train_ic, train_degenerate, corr_hit, train_parts
        # 验证段不传池: 相关性判定只做一次(在 train 切片上), 见上方修复说明
        va = self.evaluate(factor[:, val_idx], future_ret[:, val_idx],
                           formula_len, rebal_period, None)
        # 3B-5 冠军离散度闸门: 把验证段的"可用性"回传给冠军选择
        #   - val_degenerate: 验证段分层塌缩(截面上分不出完整 n_layers 层)
        #   - val_density_gated: 验证段样本密度不足(有效天数不够)
        # 二者取其一即说明该折的 OOS 评价不是"因子有区分度"的证据。
        # 等价于原版冠军闸门里的 exposure<0.05(仓位过稀疏 -> 不更新最优):
        # 截面因子经 zscore 后其"暴露"只能体现为分层塌缩或覆盖不足。
        train_parts["val_degenerate"] = bool(va.get("degenerate", False))
        train_parts["val_density_gated"] = bool(va.get("density_gated", False))
        train_parts["val_layers_eff"] = float(va.get("layers_eff", 0.0) or 0.0)
        # OOS 门控: val RankIC -> t 值 (除以 IC 估计标准误) -> 原版门控形状
        # 板块中性化后有效独立观测下降 (N_eff = N - G + 1), SE 变宽, 门控必须用 N_eff,
        # 否则中性化后的门控会比原始口径更松 (同一 IC 换到更宽的 SE 下 t 更大)。
        gate = oos_gate(va["rank_ic_mean"],
                        self.neutral_n_eff or factor.shape[0], len(val_idx))
        val_score = va["reward"] * gate
        # 与原版一致: 同一次(训练段)相关性判定, 同时给 val 分打折
        if corr_hit:
            val_score *= self.corr_penalty
        return train_score, val_score, train_ic, train_degenerate, corr_hit, train_parts
