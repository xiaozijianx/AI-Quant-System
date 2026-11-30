# -*- coding: utf-8 -*-
"""
lib/factor_rl/features.py -- RL 因子挖掘特征集 (深度复刻 AlphaMaster, 适配本系统股票池)

特征定义依  docs/AlphaMaster特征算子与因子库映射方案.md 的 65 特征映射表 (阶段三落地),
顺序与原版 model_core/features.py 的 _FEATURE_DEFS 完全一致 (0..64), 保证词表 token 顺序稳定。

特征 token 派生原则:
  - 每个 AlphaMaster 特征 -> 本系统因子库表达式 (基类+算子自包含形式),
    使 RL 挖出的公式解码后能被本系统 evaluate_expression 求值、被因子库消费。
  - 标度类差异 (原版 RSI/MFI/WILLR 归一化 [-1,1] vs 本系统 0~100) 由特征通道的
    robust 归一化 (median/MAD, clip ±5) 吸收; 公式类差异 (SLOPE20/MA_DIFF/OBV_SLOPE
    为库内近似) 遵循映射方案已批准口径。
  - 【归一化策略, 2026-10-09 对齐原版】原版 _c_* 出口分两类: _norm (滚动 median/MAD
    归一化) 与 _clean (仅 nan_to_num, 直接返回有界指标原值)。本地必须逐特征跟随 ——
    若对原版 _clean 的特征也叠加 robust_norm, 会因其"每只股票各自一段 NORM_WINDOW 期
    窗口的 median/MAD"是不同仿射变换而改变跨股票排序 (实测 PRESSURE 日均截面一致性
    0.9721 -> 0.9992、ULT_OSC 0.9137 -> 1.0000、HURST_50 0.8431 -> 0.9975)。
    故 25 个 _clean 特征不再叠加 robust_norm, 40 个 _norm 特征保持叠加。
    名单来源: 逐函数提取 `third_party/AlphaMaster-main/model_core/features.py` 的
    `_c_*` 出口写法; 详见 docs/RL主线-特征本地化偏差清单与量化对照.md。
  - 【表达式对齐, 2026-10-09】按原版 `_c_*` 的实际算式改写 16 条本地表达式 (原实现属"库内近似",
    与原版不是同一个量)。第一批 6 条: MA_DIFF (均线之比)、SLOPE20 (回归斜率/窗内均价)、
    OBV_SLOPE (OBV 的回归斜率/窗内均价)、RET_ACCEL (ret5 的 5 日差分)、
    VWAP_DEV (20 期滚动 VWAP, 非行情 VWAP 字段)、
    PV_CORR (归一化 RET 与 log1p(归一化量比) 的 10 期相关, 非 corr(Close,Volume))。
    第二批 10 条: ATR/VOL_REGIME (TR 的 14 期**简单**滚动均值, 非 talib Wilder)、
    DMI_ADX_14 (原版自研 DM/DI/DX: DM 无 "up>down" 条件, 且含 14 期均值项),
    RSI14 (原版简单均值版 RSI, 复用引擎既有 `ts_RSI_GP`)、STOCH_K_14/STOCH_D_3 (窗 14、%K 无 slow 平滑)、
    AD_LINE_SLOPE (累积 A/D 线的回归斜率/窗内均价, 非窗口内乖离)、
    REL_RET5/REL_RET20/REL_VOL (**原版 `_c_rel_*` 对内层已归一化的量再做一次 `_norm`,
    属双重归一化** —— 本地照原样复刻, 不加"更优雅"的归一化)。
    算式片段见本模块顶部的 `_TR`/`_ATR_RAW`/`_DI_*`/`_RVOL_RAW` 等变量。

特征计算: 统一用本系统 evaluate_expression 在面板上求值, 得到 [日期, 股票] 面板,
再按股票转置为 [N, T] 张量, 按原版口径逐特征决定是否 robust 归一化后堆叠为 [N, F, T]。
"""
from __future__ import annotations

import torch

# ============================================================
# 归一化窗口 (单位: 交易日) —— 频率适配定案 (2026-10-18)
# ============================================================
# 原版是 H1 小时线, 其 _NORM_WINDOW=200 指 200 根 H1 K 线 (约 8 个月)。
# 本系统是日线: 200 个交易日 ≈ 10 个月, 且 REL_RET5/REL_RET20/REL_VOL 是**双层嵌套**
# (内层 200 + 外层 200), 最大总预热达 400 个交易日 ≈ 1.6 年, 与"实盘可用的历史长度"
# 严重不匹配。2026-10-18 定案: 按"样本量口径"折中到 120 个交易日 (约半年),
# 并配套把前置回溯设为 2*(NORM_WINDOW-1)=238 个交易日 (见 pipeline.py)。
NORM_WINDOW = 120

# ============================================================
# 复杂特征的原版算式片段 (2026-10-09 逐项对齐原版 `model_core/features.py`)
# ============================================================
# 这些片段直接照抄原版 helper 的实际算式, 拆成变量只为可读 (拼出来的表达式过长):
#   _TR         <- _atr 的 TR 分量: max(High-Low, |High-prevC|, |Low-prevC|)
#                  (用恒等式 max(H,Cp)-min(L,Cp) = ((H-L)+|H-Cp|+|L-Cp|)/2)
#   _ATR_RAW    <- _atr: TR 的 14 期简单滚动均值 (原版是简单均值, 非 talib Wilder)
#   _DM_POS/NEG <- _c_dmi_adx_14 的 DM+ = max(H-prevH, 0), DM- = max(prevL-L, 0)
#                  (原版无 "up > down" 条件, 与 talib/QuantGP 版不同)
#   _DI_POS/NEG <- DI± = mean(DM±,14) / (mean(TR,14) + eps)
#   _LOG_RET    <- 原版的对数收益: _rvol/_rsi 里的 log(close[t]/close[t-1])
#                  (本地 returns(n) 是简单收益, 故用 ts_Log(1+returns(1)) 还原对数收益)
#   _RVOL_RAW   <- _rvol: 对数收益的 20 期滚动标准差 (ddof=0, 手写二阶矩)
_PREV_C = "ts_ShiftZero(Close,1)"
_PREV_H = "ts_ShiftZero(High,1)"
_PREV_L = "ts_ShiftZero(Low,1)"
_TR = f"((High-Low)+abs(High-{_PREV_C})+abs(Low-{_PREV_C}))/2"
_ATR_RAW = f"ts_Mean({_TR},14)"
_DM_POS = f"((High-{_PREV_H}+abs(High-{_PREV_H}))/2)"
_DM_NEG = f"(({_PREV_L}-Low+abs({_PREV_L}-Low))/2)"
_DI_POS = f"(ts_Mean({_DM_POS},14)/({_ATR_RAW}+0.000001))"
_DI_NEG = f"(ts_Mean({_DM_NEG},14)/({_ATR_RAW}+0.000001))"
_LOG_RET = "ts_Log(1+returns(1))"
_RVOL_RAW = (f"sqrt(ts_Mean(({_LOG_RET})*({_LOG_RET}),20)"
             f"-ts_Mean({_LOG_RET},20)*ts_Mean({_LOG_RET},20))")

# ============================================================
# AlphaMaster 65 特征 -> 本系统因子库表达式 (顺序与原版一致)
# ============================================================
# 表达式均为"基类+算子自包含形式", 与 factor_init.py 中已入库因子的 formula 同构
# (可直接 evaluate_expression 求值, 无需依赖因子表)。
FEATURE_SPECS: list = [
    # ---- 趋势类 trend (0-4) ----
    ("RET",           "returns(1)"),
    ("RET5",          "returns(5)"),
    ("RET20",         "returns(20)"),
    ("MA_DIFF",       "ts_Mean(Close,10)/ts_Mean(Close,30)-1"),
    ("SLOPE20",       "ts_LINEARREG_SLOPE(Close,20)/ts_Mean(Close,20)"),
    # ---- 波动类 volatility (5-8) ----
    ("ATR",           f"ts_Log(1+{_ATR_RAW})"),
    ("RVOL",          "volatility(20)"),
    ("HL_RANGE",      "(High-Low)/Close"),
    ("VOL_REGIME",    f"({_ATR_RAW}/ts_Mean({_ATR_RAW},20)-1)"),
    # ---- 反转类 reversal (9-13) ----
    ("DEV",           "bias(20)"),
    ("DEV60",         "bias(60)"),
    ("RSI14",         "clip((ts_RSI_GP(Close,14)-50)/50,-1,1)"),
    ("PRESSURE",      "(Close-Open)/(High-Low)"),
    ("AC1",           "autocorr(20,1)"),
    # ---- 量能类 volume (14-16) ----
    ("VOL_RATIO",     "volume_ratio(20)"),
    ("VOL_Z",         "(volume_ratio(20)-1)/ts_Stdev(volume_ratio(20),20)"),
    ("PV_CORR",       f"ts_Corr(ts_RobustNorm(returns(1),{NORM_WINDOW}), ts_Log(1+clip(ts_RobustNorm(volume_ratio(20),{NORM_WINDOW}),-0.99,5)), 10)"),
    # ---- 跨截面相对强弱 cross_sectional (17-19) ----
    ("REL_RET5",      f"cs_Demean(ts_RobustNorm(returns(5),{NORM_WINDOW}))"),
    ("REL_RET20",     f"cs_Demean(ts_RobustNorm(returns(20),{NORM_WINDOW}))"),
    ("REL_VOL",       f"cs_Demean(ts_RobustNorm(ts_Log(1+{_RVOL_RAW}),{NORM_WINDOW}))"),
    # ---- 量能/技术补充 (20-25) ----
    ("VWAP_DEV",      "(Close-(ts_Sum((High+Low+Close)/3*Volume,20)/ts_Sum(Volume,20)))/(ts_Sum((High+Low+Close)/3*Volume,20)/ts_Sum(Volume,20))"),
    ("BOLL_POS",      "bbands()"),
    ("BOLL_WIDTH",    "bbands_width()"),
    ("MACD_HIST",     "ts_MACD_HIST(Close,12,26,9)"),
    ("OBV_SLOPE",     "ts_LINEARREG_SLOPE(ts_OBV(Close,Volume),20)/ts_Mean(ts_OBV(Close,Volume),20)"),
    ("MFI14",         "(TALIB_MFI()-50)/50"),
    # ---- Alpha101 系列 (26-29) ----
    ("WILLR_14",      "willr(14)"),
    ("CCI_14",        "clip(cci(14)/200,-1,1)"),
    ("ROC_12",        "momentum(12)"),
    ("TYPICAL_DEV",   "typical_dev(20)"),
    # ---- 趋势类补充 (30-32) ----
    ("EMA_RATIO_12_26",  "ema(12)/ema(26)-1"),
    ("TREND_STRENGTH_50","trend_strength(50)"),
    ("PRICE_POS_50",     "clip((Close-ts_Min(Low,50))/(ts_Max(High,50)-ts_Min(Low,50)+0.000001),0,1)"),
    # ---- 动量类 (33-36) ----
    ("TRIX_15",       "trix(15)"),
    ("PPO",           "(ema(12)-ema(26))/(abs(ema(26))+0.000001)"),
    ("ULT_OSC",       "clip(TALIB_UO()/50-1,-1,1)"),
    ("RET_ACCEL",     "returns(5)-ts_ShiftZero(returns(5),5)"),
    # ---- OHLC 波动估计量 (37-40) ----
    ("GK_VOL",        "gk_vol(20)"),
    ("PARKINSON_VOL", "parkinson_vol(20)"),
    ("YANG_ZHANG_VOL","yang_zhang_vol(20)"),
    ("RS_VOL",        "rs_vol(20)"),
    # ---- 量能/流动性 (41-44) ----
    ("AMIHUD_ILLIQ",  "amihud_illiq(20)"),
    ("KYLE_LAMBDA",   "kyle_lambda(20)"),
    ("CMF_20",        "cmf(20)"),
    ("AD_LINE_SLOPE", "ts_LINEARREG_SLOPE(ts_AD(High,Low,Close,Volume),20)/ts_Mean(ts_AD(High,Low,Close,Volume),20)"),
    # ---- 反转/振荡 (45-50) ----
    ("STOCH_K_14",    "clip(2*(Close-ts_Min(Low,14))/(ts_Max(High,14)-ts_Min(Low,14)+0.000001)-1,-1,1)"),
    ("STOCH_D_3",     "clip(2*ts_Mean((Close-ts_Min(Low,14))/(ts_Max(High,14)-ts_Min(Low,14)+0.000001),3)-1,-1,1)"),
    ("AROON_OSC_25",  "0.96*(ts_ArgMax(High,25)-ts_ArgMin(Low,25))"),
    ("DMI_ADX_14",    f"ts_Mean(abs({_DI_POS}-{_DI_NEG})/({_DI_POS}+{_DI_NEG}+0.000001),14)"),
    ("DMI_DIFF_14",   "dmi_diff(14)"),
    ("TRIX_SIGNAL",   "trix(15)-ts_Mean(trix(15),9)"),
    # ---- 通道/突破 (51-56) ----
    ("DONCHIAN_POS_20",    "clip((Close-ts_Min(Low,20))/(ts_Max(High,20)-ts_Min(Low,20)+0.000001),0,1)"),
    ("KELTNER_POS_20",     "keltner(20)"),
    ("ICHIMOKU_KIJUN_DEV", "(Close-(ts_Max(High,26)+ts_Min(Low,26))/2)/((ts_Max(High,26)+ts_Min(Low,26))/2)"),
    ("ICHIMOKU_TENKAN_DEV","(Close-(ts_Max(High,9)+ts_Min(Low,9))/2)/((ts_Max(High,9)+ts_Min(Low,9))/2)"),
    ("SUPERTREND_DIR",     "supertrend(14)"),
    ("SAR_DIST",           "ema(20)-ema(50)"),
    # ---- 统计类 (57-62) ----
    ("ROLL_SKEW_20",  "ts_Skewness(returns(1),20)"),
    ("ROLL_KURT_20",  "ts_Kurtosis(ts_Log(1+returns(1)),20)"),
    ("HURST_50",      "hurst(50)"),
    ("FRACTAL_DIM_30","fractal_dim(30)"),
    ("AC2",           "autocorr(20,2)"),
    ("RET_ENTROPY_20","ret_entropy(20)"),
    # ---- 跨截面相对强弱补充 (63-64) ----
    ("CS_RANK_RET5",    "cs_Rank(returns(5))"),
    ("CS_ZSCORE_RET20", "cs_Zscore(returns(20))"),
]

# 完整特征名列表 (有序, 供词表派生)
FEATURE_NAMES = [name for name, _expr in FEATURE_SPECS]

# 特征名 -> 本系统表达式 (供 token 解码时替换, 保证 evaluate_expression 可求值)
FEATURE_EXPRS = {name: expr for name, expr in FEATURE_SPECS}

# 归一化口径为"仅 _clean"的特征 (原版不做 robust 归一化, 只做 nan_to_num)
# 依据: 逐函数提取 third_party/AlphaMaster-main/model_core/features.py 中每个 _c_* 的出口写法
#   - 出口为 `return cls._clean(...)`          -> 计入本集合 (原版不归一化)
#   - 出口为 `return cls._norm(...)`           -> 不列入 (原版做 median/MAD 归一化)
#   - `_c_rel_ret5/_c_rel_ret20/_c_rel_vol/_c_cs_zscore_ret20` 的 N=1 分支走 _clean、
#     多品种(N>1)分支走 _norm; 本系统按多品种运行, 故不列入本集合。
# 2026-10-09 统计: _clean 25 个 / _norm 40 个 (共 65)。
FEATURE_CLEAN_ONLY = {
    "RSI14", "PRESSURE", "AC1", "VOL_Z", "PV_CORR", "BOLL_POS", "MFI14",
    "WILLR_14", "CCI_14", "PRICE_POS_50", "ULT_OSC", "CMF_20",
    "STOCH_K_14", "STOCH_D_3", "AROON_OSC_25", "DMI_ADX_14", "DMI_DIFF_14",
    "DONCHIAN_POS_20", "KELTNER_POS_20", "SUPERTREND_DIR",
    "HURST_50", "FRACTAL_DIM_30", "AC2", "RET_ENTROPY_20", "CS_RANK_RET5",
}

# 特征名 -> 解码后的完整表达式 (包含与 RL 训练相同的归一化处理)
# FeatureEngine.compute 对特征先求原始表达式, 再按原版口径决定是否做 median/MAD
# robust 归一化 (_norm 组做、_clean 组不做)。因此最终入库/评估的表达式必须用同一口径
# 包装, 才能与 RL 训练取值一致 (否则训练侧与入库侧又是"两套数")。
FEATURE_DECODE_EXPRS = {
    name: (expr if name in FEATURE_CLEAN_ONLY else f"ts_RobustNorm(({expr}), {NORM_WINDOW})")
    for name, expr in FEATURE_SPECS
}


# 特征计算实现版本: 当"表达式与归一化策略都没变、但特征所依赖的引擎算子实现变了"时,
# 必须递增本常量 —— 否则 VOCAB_VERSION 不变, 旧 checkpoint 会被静默加载并按新特征通道续训。
#   impl1  2026-10-10 之前
#   impl2  2026-10-10 引擎 ts_Hurst 修正为原版口径 (对数收益 + 零填充满窗 + 退化窗口中性 0),
#                     该修复改变了 HURST_50 的取值但未改表达式
#   impl3  2026-10-10 引擎 ts_FractalDim 修正同类预热期失真 (双窗口零填充满窗 + mad 取
#                     |Δclose| 序列的 n 期均值), 改变 FRACTAL_DIM_30 的取值但未改表达式
#   impl4  2026-10-18 频率适配: 归一化窗口 200 -> 120 (H1 小时线 -> 日线), 含 PV_CORR 的
#                     两处内层窗口、REL_RET5/REL_RET20/REL_VOL 的内层窗口、外层包装窗口
FEATURE_IMPL_VERSION = "impl4"


def _build_feature_semantics_signature() -> str:
    """构造"特征语义签名": 逐特征记录归一化口径、表达式原文与特征计算实现版本

    用途: 参与 RL 词表版本派生 (见 lib/factor_rl/vocab.py)。token 名称序列不变、
    但特征"取值口径"变化时, 旧 checkpoint 必须显式失效 —— 仅靠名称序列哈希
    无法察觉取值变化 (如 2026-10-09 归一化策略调整: 25 个 _clean 特征的通道由
    "robust 归一化后"改为"原始值", 名称一字未变)。
    """
    norm_part = ",".join(
        f"{n}={'clean' if n in FEATURE_CLEAN_ONLY else 'norm'}" for n in FEATURE_NAMES
    )
    expr_part = "\n".join(f"{n}={FEATURE_EXPRS[n]}" for n in FEATURE_NAMES)
    return ("impl=" + FEATURE_IMPL_VERSION + "\nnorm_policy=" + norm_part
            + "\nexprs=\n" + expr_part)


FEATURE_SEMANTICS_SIGNATURE = _build_feature_semantics_signature()

# 基础字段 (保留常量: 恒等叶子, 供需要时直接取面板值; 默认特征集不使用)
BASE_FIELDS = ["Open", "High", "Low", "Close", "Volume", "Amount", "VWAP",
               "Turnover", "IdioRet", "Value", "TotalRet"]


def _robust_norm(x: torch.Tensor, w: int = NORM_WINDOW) -> torch.Tensor:
    """因果滚动 robust 归一化 (median/MAD, clip ±5, warm-up 期输出 0)

    每个时间步 t 只用 [t-w+1..t] 共 w 期数据计算 median/MAD, 彻底消除 look-ahead。
    出口统一 nan_to_num (0), 避免窗口内 NaN 污染下游。

    窗口内出现 NaN (个股缺该日数据) 时 torch.median 会传播 NaN -> 本函数输出 0,
    因此短历史的股票会"自动降级": 从它自己攒够 w 期真实数据那一步起才产出有效值,
    在此之前恒为 0 (中性)。这是逐股各自生效的, 不依赖日期轴是否对齐。
    """
    N, T = x.shape
    if T <= 1:
        return torch.zeros_like(x)
    w = min(w, T)
    pad = torch.zeros(N, w - 1, dtype=x.dtype, device=x.device)
    wnd = torch.cat([pad, x], dim=1).unfold(1, w, 1)  # [N, T, w]
    med = wnd.median(dim=-1).values
    mad = (wnd - med.unsqueeze(-1)).abs().median(dim=-1).values + 1e-6
    out = torch.clamp((x - med) / mad, -5.0, 5.0)
    out = torch.nan_to_num(out, nan=0.0, posinf=5.0, neginf=-5.0)
    # warm-up 期 (t < w-1) 输出 0
    warmup_mask = torch.arange(T, device=x.device) < (w - 1)
    out[:, warmup_mask] = 0.0
    return out


class FeatureEngine:
    """从本系统面板构建 [N, F, T] 特征张量 (65 特征, 深度复刻 AlphaMaster)"""

    def __init__(self, feature_names=None):
        self.feature_names = list(feature_names or FEATURE_NAMES)
        if not self.feature_names:
            raise ValueError("特征名列表为空")

    def compute(self, panel: dict, codes: list, dates: list) -> torch.Tensor:
        """计算特征张量 [N, F, T]

        panel: {code: DataFrame(index=日期, columns=open/high/low/close/volume/...)}
        codes: 股票代码列表 (N)
        dates: 日期列表 (T, 对齐后的统一日期轴)

        每个特征用本系统 evaluate_expression 在面板上求值 -> [日期, 股票] 面板,
        转置为 [N, T] 后逐特征 robust 归一化。单特征失败仅告警并零填充 (不中断训练)。
        """
        from lib.factor_engine import evaluate_expression

        N = len(codes)
        T = len(dates)
        F = len(self.feature_names)
        feat = torch.zeros(N, F, T, dtype=torch.float32)

        # 只计算已定义表达式的特征
        expr_of = {name: expr for name, expr in FEATURE_SPECS}
        for fi, fname in enumerate(self.feature_names):
            expr = expr_of.get(fname)
            if not expr:
                continue
            try:
                fdf = evaluate_expression(expr, panel)  # DataFrame(index=日期, columns=股票代码)
            except Exception as e:
                print(f"[RL] 特征 {fname} 计算失败 (零填充): {e}")
                continue
            if fdf is None or len(fdf) == 0:
                continue
            for ni, code in enumerate(codes):
                if code not in fdf.columns:
                    continue
                vals = fdf[code].reindex(dates).values
                feat[ni, fi, :] = torch.tensor(vals, dtype=torch.float32)

        # 归一化: 按原版口径逐特征决定
        #   _norm 组 (不在 FEATURE_CLEAN_ONLY 中) -> median/MAD robust 归一化
        #   _clean 组 (在 FEATURE_CLEAN_ONLY 中)  -> 直接用表达式原值 (与原版一致)
        for fi, fname in enumerate(self.feature_names):
            if fname in FEATURE_CLEAN_ONLY:
                continue
            feat[:, fi, :] = _robust_norm(feat[:, fi, :])

        # 出口统一清理 (与原版 MT5FeatureEngineer.compute_features 的最后一步一致):
        # 原版逐特征算完后还会做一次全局 nan_to_num(nan=0, ±inf=0)。_clean 组特征不做
        # robust_norm, 其表达式自身产生的 NaN/±inf (如 ts_Log 对 0 的输出、除零) 只能靠
        # 这一步清掉, 否则非有限值会直接进入 StackVM 的特征叶子。
        feat = torch.nan_to_num(feat, nan=0.0, posinf=0.0, neginf=0.0)
        return feat