# -*- coding: utf-8 -*-
"""
lib/factor_rl/ops.py -- RL 因子挖掘算子库 (深度复刻 AlphaMaster model_core/ops.py)

算子命名采用本系统算子名 (ts_Mean/ts_Stdev/cs_Rank 等), 使 RL 生成的表达式
能被本系统引擎 evaluate_expression 求值, 入库后可直接用于多因子选股。
固定窗口算子 (如 ts_Mean_5) 解码时映射为本系统参数化形式 (ts_Mean(x, 5))。

统一契约:
  - 输入/输出均为 torch.Tensor, 形状 [N, T] (N=股票数, T=时间)
  - 全部因果 (无 look-ahead): 时序算子用 unfold 滑动窗口, 左侧补零
  - 数值安全: DIV 加 1e-6, nan_to_num, clamp 防溢出
  - 出口哨兵按"输出语义"三分类 (不照抄原版的逐算子写法, 理由见各函数 docstring):
      * 默认类 _nan_to_num        : nan / ±inf -> 0   (算术/时序/相关/zscore 等)
      * 比例类 _nan_to_num_unit   : nan / ±inf -> 0.5 (ts_Rank/ts_Quantile/cs_Rank/cs_Scale)
      * 饱和类 _nan_to_num_saturate: nan -> 0, ±inf -> ±1 (sigmoid / tanh_squash)
"""
from __future__ import annotations

import torch
import torch.nn.functional as F

# ============================================================
# 基础工具
# ============================================================

def _ts_delay(x: torch.Tensor, d: int) -> torch.Tensor:
    """因果延迟: 左侧补 d 个 0, 右移 d 位"""
    if d <= 0:
        return x
    pad = torch.zeros(x.shape[0], d, dtype=x.dtype, device=x.device)
    return torch.cat([pad, x[:, :-d]], dim=1)


def _ts_rolling(x: torch.Tensor, d: int) -> torch.Tensor:
    """因果滑动窗口: 返回 [N, T, d], 左侧补零 (无 look-ahead)"""
    if d <= 1:
        return x.unsqueeze(-1)
    pad = torch.zeros(x.shape[0], d - 1, dtype=x.dtype, device=x.device)
    padded = torch.cat([pad, x], dim=1)
    return padded.unfold(1, d, 1)  # [N, T, d]


def _nan_to_num(x: torch.Tensor) -> torch.Tensor:
    """出口哨兵(默认类): nan / ±inf -> 0

    0 是绝大多数算子的中性位置: 算术/差分/动量类 0 表示"无增量/无信号"; 相关类
    (ts_Corr) 0 表示"无相关"; zscore 类 0 表示"与均值重合"。

    这里把"不合法值"(溢出产生的 ±inf、除零产生的 nan)统一归到中性位置, 而不是让
    它们伪装成极端取值。原版对约 33 个算子完全不设哨兵(靠 vm.execute 兜底成 ±1)、
    对约 13 个算子只写 nan=(不拦 ±inf, ±inf 会以 float32 极值 ±3.4e38 传进因子值),
    那是演化遗留而非设计, 故本地不照抄, 统一按输出语义取中性值。
    """
    return torch.nan_to_num(x, nan=0.0, posinf=0.0, neginf=0.0)


def _nan_to_num_unit(x: torch.Tensor) -> torch.Tensor:
    """出口哨兵(比例类): nan / ±inf -> 0.5

    仅用于输出值域为 [0,1] 的比例/分位算子
    (ts_Rank_5/10/20、ts_Quantile_10、cs_Rank、cs_Scale)。
    这类算子的中性位置是 0.5(排在中位), 而不是 0(排在最末)。
    原版 TS_RANK 用 nan=0.0、TS_QUANTILE_10 用 nan=0.5 —— 同一个数学量两种写法,
    是演化遗留的不一致; 本地统一取真正的中性位置 0.5。
    """
    return torch.nan_to_num(x, nan=0.5, posinf=0.5, neginf=0.5)


def _nan_to_num_saturate(x: torch.Tensor) -> torch.Tensor:
    """饱和类算子(sigmoid / tanh)的出口: nan -> 0, ±inf -> ±1

    这里 ±1 不是"哨兵", 而是 sigmoid(+inf)=1 / tanh(+inf)=1 的数学极限, 属于正确函数值。
    对应原版 SIGMOID/TANH_SQUASH 的写法。
    """
    return torch.nan_to_num(x, nan=0.0, posinf=1.0, neginf=-1.0)


# ============================================================
# 基础算术算子 (arity 1/2/3)
# ============================================================

def op_add(a: torch.Tensor, b: torch.Tensor) -> torch.Tensor:
    return _nan_to_num(a + b)


def op_sub(a: torch.Tensor, b: torch.Tensor) -> torch.Tensor:
    return _nan_to_num(a - b)


def op_mul(a: torch.Tensor, b: torch.Tensor) -> torch.Tensor:
    return _nan_to_num(a * b)


def op_div(a: torch.Tensor, b: torch.Tensor) -> torch.Tensor:
    return _nan_to_num(a / (b + 1e-6))


def op_neg(a: torch.Tensor) -> torch.Tensor:
    return _nan_to_num(-a)


def op_abs(a: torch.Tensor) -> torch.Tensor:
    return _nan_to_num(a.abs())


def op_sign(a: torch.Tensor) -> torch.Tensor:
    return _nan_to_num(torch.sign(a))


def op_gate(cond: torch.Tensor, x: torch.Tensor, y: torch.Tensor) -> torch.Tensor:
    """条件门: cond>0 取 x, 否则取 y"""
    mask = (cond > 0).float()
    return _nan_to_num(mask * x + (1.0 - mask) * y)


def op_jump(a: torch.Tensor) -> torch.Tensor:
    """因果 expanding zscore + tanh 软化 (与原版 JUMP 完全一致, 含 warm-up 5)

    NaN 处理同 _ts_scale: 累积均值/方差对单个 NaN 无免疫力, 先视为 0。
    """
    a = torch.nan_to_num(a)
    N, T = a.shape
    cnt = torch.arange(1, T + 1, dtype=a.dtype, device=a.device).view(1, T)
    cumsum = a.cumsum(dim=1)
    mean = cumsum / cnt
    cumsum_sq = (a * a).cumsum(dim=1)
    var = (cumsum_sq / cnt) - mean * mean
    std = var.clamp(min=1e-12).sqrt() + 1e-6
    z = (a - mean) / std
    out = torch.tanh(z - 1.5)
    min_warmup = 5
    if T > min_warmup:
        warmup_mask = torch.arange(T, device=a.device) < min_warmup
        out[:, warmup_mask] = 0.0
    return _nan_to_num(out)


def op_delay1(a: torch.Tensor) -> torch.Tensor:
    return _ts_delay(a, 1)


def op_max3(a: torch.Tensor) -> torch.Tensor:
    """3 期最大值 (含当前及前 2 期)"""
    return _nan_to_num(_ts_rolling(a, 3).max(dim=-1).values)


# ============================================================
# 时序算子 (带窗, arity 1)
# ============================================================

def _ts_mean(x: torch.Tensor, d: int) -> torch.Tensor:
    return _nan_to_num(_ts_rolling(x, d).mean(dim=-1))


def _ts_std(x: torch.Tensor, d: int) -> torch.Tensor:
    """因果滚动标准差 (ddof=0, 与原版 TS_STD 完全一致, 下界 +1e-6)"""
    w = _ts_rolling(x, d)
    m = w.mean(dim=-1, keepdim=True)
    std = ((w - m) ** 2).mean(dim=-1).sqrt() + 1e-6
    return _nan_to_num(std)


def _ts_rank(x: torch.Tensor, d: int) -> torch.Tensor:
    """窗口内当前值的分位数 (严格小于比例, 值域 [0,1), 与原版 TS_RANK 完全一致)

    出口走比例类哨兵: nan / ±inf -> 0.5 (中位, 该算子的中性位置)。
    """
    w = _ts_rolling(x, d)  # [N, T, d]
    cur = w[..., -1:]
    rank = (w < cur).float().mean(dim=-1)
    return _nan_to_num_unit(rank)


def _ts_sum(x: torch.Tensor, d: int) -> torch.Tensor:
    return _nan_to_num(_ts_rolling(x, d).sum(dim=-1))


def _ts_max(x: torch.Tensor, d: int) -> torch.Tensor:
    return _nan_to_num(_ts_rolling(x, d).max(dim=-1).values)


def _ts_min(x: torch.Tensor, d: int) -> torch.Tensor:
    return _nan_to_num(_ts_rolling(x, d).min(dim=-1).values)


def _ts_zscore(x: torch.Tensor, d: int) -> torch.Tensor:
    """因果滚动 z-score (与原版 TS_ZSCORE 完全一致)"""
    w = _ts_rolling(x, d)
    m = w.mean(dim=-1, keepdim=True)
    s = ((w - m) ** 2).mean(dim=-1, keepdim=True).sqrt() + 1e-9
    z = (x - m.squeeze(-1)) / s.squeeze(-1)
    mask = (s.squeeze(-1) < 2e-9)
    z = torch.where(mask, torch.zeros_like(z), z)
    return _nan_to_num(z)


def _ts_corr(x: torch.Tensor, y: torch.Tensor, d: int) -> torch.Tensor:
    """双序列窗口 Pearson 相关 (与 AlphaMaster _ts_corr_10 逐位一致)

    - 常数窗口 (std < 1e-6) 显式输出 0: 窗口内无变异时相关无定义, 用中性值 0
      (若只用 clamp_min 兜底, 近似常数窗口会给出 ±1 的伪相关)。
    - 出口哨兵用 0 (相关类值域 [-1,1], 0 是中性位置)。
    """
    wx = _ts_rolling(x, d)
    wy = _ts_rolling(y, d)
    mx = wx.mean(dim=-1, keepdim=True)
    my = wy.mean(dim=-1, keepdim=True)
    cov = ((wx - mx) * (wy - my)).mean(dim=-1)
    sx = ((wx - mx) ** 2).mean(dim=-1).sqrt()
    sy = ((wy - my) ** 2).mean(dim=-1).sqrt()
    mask = (sx < 1e-6) | (sy < 1e-6)
    corr = cov / (sx * sy + 1e-8)
    corr = torch.where(mask, torch.zeros_like(corr), corr)
    return _nan_to_num(corr)


def _ts_covariance(x: torch.Tensor, y: torch.Tensor, d: int) -> torch.Tensor:
    """双序列窗口协方差 (原版 COVARIANCE_10 语义)"""
    wx = _ts_rolling(x, d)
    wy = _ts_rolling(y, d)
    mx = wx.mean(dim=-1, keepdim=True)
    my = wy.mean(dim=-1, keepdim=True)
    cov = ((wx - mx) * (wy - my)).mean(dim=-1)
    return _nan_to_num(cov)


def _ts_quantile(x: torch.Tensor, d: int) -> torch.Tensor:
    """当前值在过去 d 期的分位数 (0~1), 严格小于比例 (与 _ts_rank 语义统一)

    出口走比例类哨兵: nan / ±inf -> 0.5。
    原版 TS_QUANTILE_10 用 nan=0.5(与本实现一致)、TS_RANK 用 nan=0.0(不一致);
    本地把两者统一到真正的中性位置 0.5。
    """
    w = _ts_rolling(x, d)
    cur = w[..., -1:]
    rank = (w < cur).float().mean(dim=-1)
    return _nan_to_num_unit(rank)


def _ts_skew(x: torch.Tensor, d: int) -> torch.Tensor:
    """d 期偏度 (三阶矩标准化), 与原版 TS_SKEW 完全一致"""
    w = _ts_rolling(x, d)
    m = w.mean(dim=-1, keepdim=True)
    s = ((w - m) ** 2).mean(dim=-1).sqrt() + 1e-6
    skew = ((w - m) ** 3).mean(dim=-1) / (s ** 3)
    return _nan_to_num(skew)


def _ema_simple(x: torch.Tensor, span: int) -> torch.Tensor:
    """指数加权移动平均 (因果精确递推, 首值初始化, 与原版 _ema_simple 语义一致)"""
    alpha = 2.0 / (span + 1.0)
    N, T = x.shape
    out = torch.zeros_like(x)
    if T == 0:
        return out
    out[:, 0] = x[:, 0]
    for t in range(1, T):
        out[:, t] = alpha * x[:, t] + (1.0 - alpha) * out[:, t - 1]
    return _nan_to_num(out)


def _op_wma(x: torch.Tensor) -> torch.Tensor:
    """加权移动平均 (权重 3,2,1), 平滑信号 (原版 WMA 语义)"""
    return _nan_to_num((3.0 * x + 2.0 * _ts_delay(x, 1) + 1.0 * _ts_delay(x, 2)) / 6.0)


def _ts_momentum(x: torch.Tensor, d: int) -> torch.Tensor:
    """短期均线 - 长期均线 (原版 MOMENTUM_5/10 语义: 均线差捕捉趋势方向)"""
    return _nan_to_num(_ts_mean(x, d) - _ts_mean(x, 20))


def _ts_argmax(x: torch.Tensor, d: int) -> torch.Tensor:
    """窗口内最大值位置 (归一化到 [0,1], 0=最早, 1=最近)"""
    w = _ts_rolling(x, d)
    idx = w.argmax(dim=-1).float()
    return _nan_to_num(idx / max(d - 1, 1))


def _ts_argmin(x: torch.Tensor, d: int) -> torch.Tensor:
    w = _ts_rolling(x, d)
    idx = w.argmin(dim=-1).float()
    return _nan_to_num(idx / max(d - 1, 1))


def _ts_decay_linear(x: torch.Tensor, d: int) -> torch.Tensor:
    """线性衰减加权平均 (近期权重高): 权重=[1,2,...,d]/sum"""
    weights = torch.arange(1, d + 1, dtype=x.dtype, device=x.device).float()
    weights = weights / weights.sum()
    w = _ts_rolling(x, d)
    return _nan_to_num((w * weights).sum(dim=-1))


def _op_decay(x: torch.Tensor) -> torch.Tensor:
    """原版 DECAY: 归一化 3 期固定衰减 [1.0, 0.8, 0.6] / 2.4"""
    return _nan_to_num((x + 0.8 * _ts_delay(x, 1) + 0.6 * _ts_delay(x, 2)) / 2.4)


def _ts_decay_exp(x: torch.Tensor, d: int, alpha: float = 0.5) -> torch.Tensor:
    """原版 TS_DECAY_EXP_5: alpha*(1-alpha)^i 指数衰减加权"""
    w = _ts_rolling(x, d)
    weights = torch.tensor([alpha * (1.0 - alpha) ** i for i in range(d)],
                           dtype=x.dtype, device=x.device)
    weights = weights / weights.sum()
    return _nan_to_num((w * weights).sum(dim=-1))


def _ts_scale(x: torch.Tensor) -> torch.Tensor:
    """因果 L1 归一化: x[t]/sum(|x[1..t]|)

    分母地板与原版 _scale 一致: 加 1e-6 (本地原先用 clamp_min(1e-8),
    只在分母极小(整条序列近全零)时才不同, 输出本身已无意义)。

    NaN 处理 (2026-10-20): 累加前先把 NaN 视为 0。这里是**累积**求和,
    单个 NaN 会让其后所有分母变成 NaN, 经 nan_to_num 后整条序列恒为 0。
    训练侧 FeatureEngine 出口已 nan_to_num, 不会触发; 但下游
    factor_engine.evaluate_expression 直接用原始行情列(停牌/新上市为 NaN),
    一旦触发就会把"有时间序结构"的公式误判成恒定因子(实测 2026-10-20
    军工电子 seed 2024 的冠军公式即因此全为 0)。
    """
    x = torch.nan_to_num(x)
    abs_sum = x.abs().cumsum(dim=1) + 1e-6
    return _nan_to_num(x / abs_sum)


def _ts_product(x: torch.Tensor, d: int) -> torch.Tensor:
    """滑动乘积 (用对数累加避免数值爆炸): exp(sum(log(x+1)))-1"""
    x_safe = x.clamp(min=-0.999)
    log_x = torch.log1p(x_safe)
    log_sum = _ts_rolling(log_x, d).sum(dim=-1).clamp(-10, 10)
    return _nan_to_num(torch.expm1(log_sum))


def _ts_delta(x: torch.Tensor, d: int) -> torch.Tensor:
    """d 期差分: x[t] - x[t-d], 前 d 位强制置 0 (与 AlphaMaster _delta 逐位一致)

    注意: warm-up 期样本不足时必须置 0 (中性, 无信号), 不能透传 x[t]。
    原实现写成 x - _ts_delay(x, d), 而 _ts_delay 左补零, 导致前 d 位输出 x[t]
    原始量纲, 与原版约定不符。
    """
    if d <= 0:
        return x
    out = torch.zeros_like(x)
    out[:, d:] = x[:, d:] - x[:, :-d]
    return _nan_to_num(out)


# ============================================================
# 一元/二元/三元 数学算子
# ============================================================

def op_power(a: torch.Tensor, p: float = 2.0) -> torch.Tensor:
    """带符号乘方: sign(x)*|x|^p (与原版 SIGNED_POWER_2 一致, clamp 防溢出)"""
    out = torch.sign(a) * torch.abs(a) ** p
    return _nan_to_num(out.clamp(-1e9, 1e9))


def op_max2(a: torch.Tensor, b: torch.Tensor) -> torch.Tensor:
    """二元逐元素取大 (原版 MAX, arity=2)"""
    return _nan_to_num(torch.maximum(a, b))


def op_min2(a: torch.Tensor, b: torch.Tensor) -> torch.Tensor:
    """二元逐元素取小 (原版 MIN, arity=2)"""
    return _nan_to_num(torch.minimum(a, b))


def op_signed_log(a: torch.Tensor) -> torch.Tensor:
    return _nan_to_num(torch.sign(a) * torch.log1p(torch.abs(a)))


def op_sqrt(a: torch.Tensor) -> torch.Tensor:
    return _nan_to_num(torch.sign(a) * torch.sqrt(torch.abs(a)))


def op_clip(a: torch.Tensor, lo: float = -3.0, hi: float = 3.0) -> torch.Tensor:
    return _nan_to_num(a.clamp(lo, hi))


def op_sigmoid(a: torch.Tensor) -> torch.Tensor:
    """原版 SIGMOID: 2*sigmoid(x)-1, 输出 [-1,1] (±inf -> ±1 是饱和极限)"""
    return _nan_to_num_saturate(2.0 * torch.sigmoid(a) - 1.0)


def op_tanh_squash(a: torch.Tensor) -> torch.Tensor:
    """tanh 压缩到 (-1,1) (±inf -> ±1 是饱和极限)"""
    return _nan_to_num_saturate(torch.tanh(a))


def op_if_gt(cond: torch.Tensor, x: torch.Tensor, y: torch.Tensor) -> torch.Tensor:
    """三元选择: cond>0 取 x, 否则取 y

    必须用 torch.where 而非算术掩码 (mask*x+(1-mask)*y): 后者在"未被选中的那一支"
    含 ±inf 时会因 0*inf=NaN 产生错误结果, 与原版 IF_GT 不一致。
    出口哨兵 0/0/0, 与原版一致。
    """
    return _nan_to_num(torch.where(cond > 0, x, y))


def op_winsorize(a: torch.Tensor, lo: float = 0.05, hi: float = 0.95) -> torch.Tensor:
    """原版 WINSORIZE: 20 期因果滚动分位裁剪 (5%/95%)"""
    w = 20
    windows = _ts_rolling(a, w).float()
    lower = torch.quantile(windows, lo, dim=-1).to(a.dtype)
    upper = torch.quantile(windows, hi, dim=-1).to(a.dtype)
    span = upper - lower
    safe_lower = torch.where(span < 1e-9, a, lower)
    safe_upper = torch.where(span < 1e-9, a, upper)
    out = torch.clamp(a, safe_lower, safe_upper)
    return _nan_to_num(out)


# ============================================================
# 截面算子 (沿 N 维逐时间步, N=1 时恒等退化)
# ============================================================

def op_cs_rank(x: torch.Tensor) -> torch.Tensor:
    """截面排名 (逐时间步跨股票, 归一化到 [0,1], N=1 恒等退化)

    出口走比例类哨兵: nan / ±inf -> 0.5 (排在中位, 该算子的中性位置)。
    """
    if x.shape[0] <= 1:
        return _nan_to_num_unit(x)
    sorted_idx = x.argsort(dim=0)
    ranks = torch.empty_like(sorted_idx, dtype=torch.float)
    arange = torch.arange(x.shape[0], device=x.device).float().unsqueeze(1)
    ranks.scatter_(0, sorted_idx, arange.expand_as(sorted_idx))
    return _nan_to_num_unit(ranks / max(x.shape[0] - 1, 1))


def op_cs_scale(x: torch.Tensor) -> torch.Tensor:
    """原版 CS_SCALE: 截面 min-max 缩放到 [0,1], N=1 恒等退化

    出口走比例类哨兵: nan / ±inf -> 0.5。
    """
    if x.shape[0] <= 1:
        return _nan_to_num_unit(x)
    mn = x.min(dim=0, keepdim=True).values
    mx = x.max(dim=0, keepdim=True).values
    span = mx - mn
    zero_span = span.abs() < 1e-9
    span_safe = torch.where(zero_span, torch.ones_like(span), span)
    out = (x - mn) / span_safe
    out = torch.where(zero_span.expand_as(out), torch.full_like(out, 0.5), out)
    return _nan_to_num_unit(out)


def op_cs_demean(x: torch.Tensor) -> torch.Tensor:
    """截面去均值 (逐时间步)"""
    if x.shape[0] <= 1:
        return _nan_to_num(x)
    mean = x.mean(dim=0, keepdim=True)
    return _nan_to_num(x - mean)


def op_cs_zscore(x: torch.Tensor) -> torch.Tensor:
    """截面 zscore (逐时间步)

    值域无界, 出口走默认哨兵: nan / ±inf -> 0 (与均值重合的中性位置)。

    标准差口径与原版不同的说明: 原版本无 CS_ZSCORE 算子, 该算子是本地为适配
    本系统截面 zscore 评价口径而新增; 因此口径以本系统既有 cs_Zscore 为准, 即
    pandas `df.std(axis=1)` 的默认 ddof=1 (QuantGP 挖掘侧 t_cs_Zscore 同为 ddof=1)。
    RL 侧若用 ddof=0, 解码出的 cs_ZscoreRL 会比引擎的 cs_Zscore 系统性偏小
    sqrt(N/(N-1)), 使"挖掘时打分"与"入库后引擎评价"出现标度偏差。
    """
    if x.shape[0] <= 1:
        return _nan_to_num(x)
    mean = x.mean(dim=0, keepdim=True)
    std = x.std(dim=0, unbiased=True, keepdim=True).clamp_min(1e-8)
    return _nan_to_num((x - mean) / std)


# ============================================================
# 算子注册表 (name -> (transform, arity))
# 算子名采用本系统风格, 解码时映射为本系统参数化表达式
# ============================================================

OPERATOR_REGISTRY = {
    # 基础算术
    "add": (op_add, 2), "sub": (op_sub, 2), "mul": (op_mul, 2), "div": (op_div, 2),
    "neg": (op_neg, 1), "abs": (op_abs, 1), "sign": (op_sign, 1),
    "gate": (op_gate, 3), "jump": (op_jump, 1), "max3": (op_max3, 1),
    "max": (op_max2, 2), "min": (op_min2, 2),
    "delay1": (lambda x: _ts_delay(x, 1), 1),
    "delay4": (lambda x: _ts_delay(x, 4), 1),
    # 原版 SIGNED_POWER_2 与 POWER 是**完全相同的算式**, 且都作为独立 token 存在;
    # 这里保留两个 token(同一实现), 与原版一致, 不合并。
    "power": (op_power, 1), "signed_power": (op_power, 1),
    "signed_log": (op_signed_log, 1), "sqrt": (op_sqrt, 1),
    "clip": (op_clip, 1), "sigmoid": (op_sigmoid, 1), "tanh_squash": (op_tanh_squash, 1),
    "if_gt": (op_if_gt, 3), "winsorize": (op_winsorize, 1),
    # 时序 (带窗, arity 1)
    "ts_Mean_5": (lambda x: _ts_mean(x, 5), 1),
    "ts_Mean_10": (lambda x: _ts_mean(x, 10), 1),
    "ts_Mean_20": (lambda x: _ts_mean(x, 20), 1),
    # 窗口扩展 60 期 (2026-10-18 频率适配): 原版是 H1 小时线, 5/10/20 根约等于
    # 半个交易日/1 个交易日/2.5 个交易日; 本系统换成日线后, 这套窗口只能覆盖
    # "一周到一个月", 缺少"一个季度"这个选股最常用的中周期。补 60 期 (约 3 个月)
    # 且只补这一档: 120/250 会让单算子预热超过半年, 与可用历史冲突 (已定不补)。
    "ts_Mean_60": (lambda x: _ts_mean(x, 60), 1),
    "ts_Stdev_5": (lambda x: _ts_std(x, 5), 1),
    "ts_Stdev_10": (lambda x: _ts_std(x, 10), 1),
    "ts_Stdev_20": (lambda x: _ts_std(x, 20), 1),
    "ts_Stdev_60": (lambda x: _ts_std(x, 60), 1),
    "ts_Rank_5": (lambda x: _ts_rank(x, 5), 1),
    "ts_Rank_10": (lambda x: _ts_rank(x, 10), 1),
    "ts_Rank_20": (lambda x: _ts_rank(x, 20), 1),
    "ts_Rank_60": (lambda x: _ts_rank(x, 60), 1),
    "ts_Sum_5": (lambda x: _ts_sum(x, 5), 1),
    "ts_Sum_10": (lambda x: _ts_sum(x, 10), 1),
    "ts_Sum_20": (lambda x: _ts_sum(x, 20), 1),
    "ts_Max_10": (lambda x: _ts_max(x, 10), 1),
    "ts_Max_20": (lambda x: _ts_max(x, 20), 1),
    "ts_Max_60": (lambda x: _ts_max(x, 60), 1),
    "ts_Min_10": (lambda x: _ts_min(x, 10), 1),
    "ts_Min_20": (lambda x: _ts_min(x, 20), 1),
    "ts_Min_60": (lambda x: _ts_min(x, 60), 1),
    "ts_Delta_5": (lambda x: _ts_delta(x, 5), 1),
    "ts_Decay_5": (_op_decay, 1),
    "ts_DecayExp_5": (lambda x: _ts_decay_exp(x, 5, 0.5), 1),
    "ts_ArgMax_5": (lambda x: _ts_argmax(x, 5), 1),
    "ts_ArgMin_5": (lambda x: _ts_argmin(x, 5), 1),
    # 窗口扩展: 原版只有 5 期 ArgMax/ArgMin, 本地补 10 期。
    # 理由: 选股场景常用的突破/支撑位置窗口是 10 日; 5 期过短易被单日噪声主导,
    # 且原版另有一整套 10/20 期窗口算子(TS_MAX_10/TS_MIN_10 等), 唯独 ArgMax/ArgMin
    # 只有 5 期, 属原版覆盖不全。二者共用同一实现, 仅周期不同, 不构成新语义。
    "ts_ArgMax_10": (lambda x: _ts_argmax(x, 10), 1),
    "ts_ArgMin_10": (lambda x: _ts_argmin(x, 10), 1),
    "ts_Product_5": (lambda x: _ts_product(x, 5), 1),
    "ts_Scale": (_ts_scale, 1),
    "ts_Zscore_10": (lambda x: _ts_zscore(x, 10), 1),
    "ts_Zscore_20": (lambda x: _ts_zscore(x, 20), 1),
    "ts_Quantile_10": (lambda x: _ts_quantile(x, 10), 1),
    "ts_Skew_10": (lambda x: _ts_skew(x, 10), 1),
    "momentum_5": (lambda x: _ts_momentum(x, 5), 1),
    "momentum_10": (lambda x: _ts_momentum(x, 10), 1),
    "ts_EMA_5": (lambda x: _ema_simple(x, 5), 1),
    "ts_EMA_20": (lambda x: _ema_simple(x, 20), 1),
    "wma": (_op_wma, 1),
    "delta": (lambda x: _ts_delta(x, 1), 1),
    "ts_DecayLinear_5": (lambda x: _ts_decay_linear(x, 5), 1),
    "ts_Cov_10": (lambda x, y: _ts_covariance(x, y, 10), 2),
    # 时序 (带窗, arity 2)
    "ts_Corr_10": (lambda x, y: _ts_corr(x, y, 10), 2),
    # 截面 (arity 1)
    "cs_Rank": (op_cs_rank, 1),
    "cs_Demean": (op_cs_demean, 1),
    "cs_Scale": (op_cs_scale, 1),
    # 必要适配: 原版 CS_NEUTRALIZE/CS_SCALE 都是"有界"截面算子(值域 [0,1] 或去均值),
    # 而本系统因子评价走截面 zscore 口径, 需要无界的截面 zscore 才能与 RankIC 标度匹配;
    # 原版没有对应算子, 故新增 cs_Zscore (映射到本系统 cs_ZscoreRL)。
    "cs_Zscore": (op_cs_zscore, 1),
}

# 恒正算子 (输出值域非负, 连续使用丢失符号信息)
POSITIVE_ONLY_OPS = {"ts_Rank_5", "ts_Rank_10", "ts_Rank_20", "ts_Rank_60", "abs"}

# 恒正传播算子 (在恒正输入上输出仍恒正)
INFECTED_PROPAGATING_OPS = {
    "ts_Rank_5", "ts_Rank_10", "ts_Rank_20", "ts_Rank_60", "abs",
    "ts_Mean_5", "ts_Mean_10", "ts_Mean_20", "ts_Mean_60",
    "ts_Sum_5", "ts_Sum_10", "ts_Sum_20",
    "ts_Max_10", "ts_Max_20", "ts_Max_60",
    "clip", "sqrt", "power", "signed_log", "sigmoid", "tanh_squash", "winsorize",
    "wma", "ts_EMA_5", "ts_EMA_20",
    "ts_Decay_5", "ts_DecayExp_5", "ts_DecayLinear_5",
}

# 符号恢复算子 (能恢复符号信息)
SIGN_RESTORE_OPS = {
    "sub", "div", "neg", "gate", "if_gt",
    "ts_Zscore_10", "ts_Zscore_20",
    "cs_Demean", "cs_Rank", "cs_Scale",
    "ts_Stdev_5", "ts_Stdev_10", "ts_Stdev_20", "ts_Stdev_60",
    "ts_Corr_10", "ts_Skew_10", "ts_Quantile_10",
    "delta", "ts_Delta_5", "momentum_5", "momentum_10",
}

# 算子名称列表 (有序, 供词表派生)
OPERATOR_NAMES = list(OPERATOR_REGISTRY.keys())

# 解码映射: 算子名 -> 本系统参数化表达式模板 (x 为操作数占位)
# 用于把 RL 表达式解码为本系统引擎可求值的形式
DECODE_MAP = {
    "add": "({a} + {b})", "sub": "({a} - {b})", "mul": "({a} * {b})", "div": "(({a}) / (({b}) + 0.000001))",
    "neg": "((-1) * ({a}))", "abs": "abs({a})", "sign": "sign({a})",
    "gate": "gate({a}, {b}, {c})", "jump": "ts_RLJump({a})", "max3": "max3({a})",
    "max": "({a} + {b} + abs({a} - {b})) / 2",
    "min": "({a} + {b} - abs({a} - {b})) / 2",
    "delay1": "ts_ShiftZero({a}, 1)", "delay4": "ts_ShiftZero({a}, 4)",
    "power": "power({a}, 2)", "signed_power": "power({a}, 2)",
    "signed_log": "signed_log({a})", "sqrt": "sqrt({a})",
    "clip": "clip({a}, -3, 3)", "sigmoid": "sigmoid_squash({a})", "tanh_squash": "tanh_squash({a})",
    "if_gt": "if_gt({a}, {b}, {c})", "winsorize": "ts_Winsorize({a}, 20)",
    "ts_Mean_5": "ts_RLMean({a}, 5)", "ts_Mean_10": "ts_RLMean({a}, 10)", "ts_Mean_20": "ts_RLMean({a}, 20)",
    "ts_Mean_60": "ts_RLMean({a}, 60)",
    "ts_Stdev_5": "ts_RLStdev({a}, 5)", "ts_Stdev_10": "ts_RLStdev({a}, 10)", "ts_Stdev_20": "ts_RLStdev({a}, 20)",
    "ts_Stdev_60": "ts_RLStdev({a}, 60)",
    "ts_Rank_5": "ts_RLRank({a}, 5)", "ts_Rank_10": "ts_RLRank({a}, 10)", "ts_Rank_20": "ts_RLRank({a}, 20)",
    "ts_Rank_60": "ts_RLRank({a}, 60)",
    "ts_Sum_5": "ts_RLSum({a}, 5)", "ts_Sum_10": "ts_RLSum({a}, 10)", "ts_Sum_20": "ts_RLSum({a}, 20)",
    "ts_Max_10": "ts_RLMax({a}, 10)", "ts_Max_20": "ts_RLMax({a}, 20)", "ts_Max_60": "ts_RLMax({a}, 60)",
    "ts_Min_10": "ts_RLMin({a}, 10)", "ts_Min_20": "ts_RLMin({a}, 20)", "ts_Min_60": "ts_RLMin({a}, 60)",
    "ts_Delta_5": "ts_RLDelta({a}, 5)",
    "ts_Decay_5": "(({a}) + 0.8 * ts_ShiftZero({a}, 1) + 0.6 * ts_ShiftZero({a}, 2)) / 2.4",
    "ts_DecayExp_5": "ts_RLDecayExp({a}, 5, 0.5)",
    "ts_ArgMax_5": "ts_RLArgMax({a}, 5)", "ts_ArgMin_5": "ts_RLArgMin({a}, 5)",
    "ts_ArgMax_10": "ts_RLArgMax({a}, 10)", "ts_ArgMin_10": "ts_RLArgMin({a}, 10)",
    "ts_Product_5": "ts_RLProduct({a}, 5)",
    "ts_Scale": "ts_RLScale({a})",
    "ts_Zscore_10": "ts_RLZscore({a}, 10)",
    "ts_Zscore_20": "ts_RLZscore({a}, 20)",
    "ts_Quantile_10": "ts_RLQuantile({a}, 10)",
    "ts_Skew_10": "ts_RLSkew({a}, 10)",
    "momentum_5": "ts_RLMean({a}, 5) - ts_RLMean({a}, 20)",
    "momentum_10": "ts_RLMean({a}, 10) - ts_RLMean({a}, 20)",
    "ts_EMA_5": "ts_RLEMA({a}, 5)", "ts_EMA_20": "ts_RLEMA({a}, 20)",
    "wma": "ts_RLWMA({a})",
    "delta": "ts_RLDelta({a}, 1)",
    "ts_DecayLinear_5": "ts_RLDecayLinear({a}, 5)",
    "ts_Cov_10": "ts_RLCov({a}, {b}, 10)",
    "ts_Corr_10": "ts_RLCorr({a}, {b}, 10)",
    "cs_Rank": "cs_RankRL({a})", "cs_Demean": "cs_Demean({a})",
    "cs_Scale": "cs_MinMaxScale({a})", "cs_Zscore": "cs_ZscoreRL({a})",
}
