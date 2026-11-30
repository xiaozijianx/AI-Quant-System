# -*- coding: utf-8 -*-
"""
lib/factor_rl/pipeline.py -- RL 因子挖掘高层编排 (适配本系统股票池 + 截面 RankIC)

流程:
  1. 加载股票池 + 行情面板 (复用本系统 load_daily_kline / get_pool_stocks)
  2. 构建 [N, F, T] 特征张量 (FeatureEngine)
  3. 构建未来收益张量 [N, T] (截面未来 rebal_period 日收益)
  4. 训练 RL 引擎 (AlphaEngine.train)
  5. 解码候选公式 (token -> 表达式字符串)
  6. 去冗余 + OOS 复核 (复用本系统 dedup_by_corr / oos_recheck)
  7. 返回候选 (可直接入库)
"""
from __future__ import annotations

import os
import numpy as np
import pandas as pd
import torch

from .vocab import FORMULA_VOCAB
from .features import FeatureEngine, NORM_WINDOW
from .trainer import AlphaEngine

# 收尾复核 (OOS 复核 + 测试段内分段一致性) 的求值预热天数
#   特征层: REL_RET5/REL_RET20/REL_VOL 是双层 robust 归一化, 需要 2*(NORM_WINDOW-1)=238 日
#   算子层: 公式里最长窗口 ts_*_60, 再需要 59 日
# 收尾复核是在"测试段切片"上重新求值表达式的: 若切片不带这段历史, 归一化窗口会把整段
# 输出压成 0 (factor_engine.ts_RobustNorm 还会把 w 截断到切片长度), IC 结构性为 0,
# 于是 OOS 复核结论恒为"不通过" —— 不是因子差, 是求值窗口不够。
EVAL_PRE_WARMUP = 2 * (NORM_WINDOW - 1) + 59


def _decode_formula(tokens) -> str:
    """token 序列 -> 本系统表达式字符串 (中缀, 可被 evaluate_expression 求值)

    用 DECODE_MAP 把 RL 算子名映射为本系统参数化表达式 (如 ts_Mean_5 -> ts_Mean(x, 5))。
    特征叶子用 FEATURE_DECODE_EXPRS 替换为本系统因子库表达式 (如 RET -> ts_RobustNorm(returns(1),NORM_WINDOW)),
    从而保证最终评估/入库的取值与 RL 训练时使用的 robust 归一化特征一致。

    注意 (2026-10-12 用户裁决): **不再套 StackVM 的输出标准化壳 ts_OutputNorm**。
    该标准化是原版 VM 的"执行器行为"(model_core/vm.py 的 _normalize_output: 截面 zscore + clip ±3),
    属于执行环境而非因子定义; 固化进公式会让入库因子带上 zscore 量纲, 并因 clip 造成不可逆的
    信息损失 (实测 0~1.7% 的格子被截断成 ±3)。去掉后对评价的影响 <= 1.6e-05
    (截面 zscore 是逐日单调线性变换, 完全不改截面排序; 仅 clip 那一小部分会改), 远小于
    引擎评价一致性校验阈值 0.02; 且库内 283 个既有因子均无此类包装, 去掉后量纲语义一致。
    特征层的 ts_RobustNorm 必须保留 —— 那是特征计算口径的一部分, 与输出标准化无关。
    """
    names = [FORMULA_VOCAB.token_names[t] if t < FORMULA_VOCAB.size else "?" for t in tokens]
    from .ops import OPERATOR_REGISTRY, DECODE_MAP
    from .features import FEATURE_DECODE_EXPRS
    stack = []
    for name in names:
        if name in OPERATOR_REGISTRY:
            _, arity = OPERATOR_REGISTRY[name]
            if len(stack) < arity:
                return ""
            args = [stack.pop() for _ in range(arity)]
            args.reverse()
            template = DECODE_MAP.get(name)
            if template is None:
                return ""
            # 用操作数填充模板
            try:
                if arity == 1:
                    stack.append(template.format(a=args[0]))
                elif arity == 2:
                    stack.append(template.format(a=args[0], b=args[1]))
                elif arity == 3:
                    stack.append(template.format(a=args[0], b=args[1], c=args[2]))
                else:
                    stack.append(template.format(a=args[0]))
            except Exception:
                return ""
        else:
            fexpr = FEATURE_DECODE_EXPRS.get(name)
            stack.append(f"({fexpr})" if fexpr else name)
    if len(stack) == 1:
        return stack[0]
    return ""


def _build_future_returns(panel: dict, codes: list, dates: list,
                          rebal_period: int = 5) -> torch.Tensor:
    """构建未来收益张量 [N, T] (截面未来 rebal_period 日收益)"""
    N = len(codes)
    T = len(dates)
    fut = torch.zeros(N, T, dtype=torch.float32)
    for ni, code in enumerate(codes):
        df = panel.get(code)
        if df is None or "close" not in df.columns:
            continue
        close = df["close"].reindex(dates)
        # 未来 rebal_period 日收益: close[t+rebal]/close[t] - 1
        fwd = close.shift(-rebal_period) / close - 1.0
        fut[ni, :] = torch.tensor(fwd.values, dtype=torch.float32)
    return fut


def _residualize_target(fut: torch.Tensor, libs) -> torch.Tensor:
    """正交残差 (标签侧): 逐日截面回归, 扣掉"库因子能解释的那部分收益"

    与因子评分侧的 target 正交化同口径 —— 残差化的是**目标**,
    因此奖励口径与最终交付的因子一致 (交付的就是被评分的那条表达式)。

    为什么在截面秩空间做: IC 本身是秩口径, 在秩空间回归得到的残差与 IC 同尺度,
    且对因子的量纲/极值不敏感 (库因子可达 1e2 量级)。
    为什么不用因子侧残差: 因子侧的分母 sqrt(1-rho_yx^2) 随候选变化, 会系统性偏袒
    "与库相似"的候选 (实测两口径 Spearman 仅 0.786, 因子侧保留比例反而更高)。

    fut:  [N, T] 未来收益 (含 NaN 表示该日不可评)
    libs: [[N, T], ...] 库因子张量
    返回同形状残差张量; 某日有效样本 < 10 时原样返回该日 (不做残差化)。
    """
    if not libs:
        return fut
    y = fut.detach().cpu().numpy().astype(float)
    xs = [l.detach().cpu().numpy().astype(float) for l in libs]
    out = np.full_like(y, np.nan)
    for t in range(y.shape[1]):
        col = y[:, t]
        ok = ~np.isnan(col)
        for x in xs:
            ok &= ~np.isnan(x[:, t])
        if int(ok.sum()) < 10:
            continue
        ry = pd.Series(col[ok]).rank(method="average").values
        cols = [np.ones(int(ok.sum()))]
        for x in xs:
            cols.append(pd.Series(x[ok, t]).rank(method="average").values)
        A = np.column_stack(cols)
        coef, *_ = np.linalg.lstsq(A, ry, rcond=None)
        out[ok, t] = ry - A @ coef
    return torch.tensor(out, dtype=torch.float32)


def _combo_metrics(pairs, panel, codes, test_dates, rebal_period):
    """把若干因子在测试段上做截面秩等权合成, 返回 (IC 均值, ICIR)

    pairs: [(表达式, 方向)]; 方向由训练段 IC 的符号决定 (与交付口径一致)
    """
    import torch
    from lib.factor_engine import evaluate_expression
    from .backtest import _cs_rank, mean_rank_ic
    mats = []
    for expr, d in pairs:
        fv = evaluate_expression(expr, panel)
        arr = fv.reindex(index=test_dates, columns=codes).values.T.astype(float)
        mats.append(_cs_rank(torch.tensor(arr, dtype=torch.float32)) * float(d))
    combo = torch.nanmean(torch.stack(mats), dim=0)
    ret = _build_future_returns({c: panel[c].reindex(test_dates) for c in codes},
                                codes, test_dates, rebal_period)
    r = mean_rank_ic(combo, ret, rebal_period)
    return float(r["rank_ic_mean"]), float(r["rank_ic_ir"])


def _price_limit_threshold(code: str) -> float:
    """按板块给出近似涨跌停阈值

    仅用于 4.3a 的只读诊断, 不参与训练/奖励。真实涨跌停价由交易所规则与
    前收盘价决定, 这里用近似阈值统计"接近/达到涨跌停"的比例。
    """
    c = str(code).upper()
    if c.endswith(".BJ"):
        return 0.295
    if c.startswith(("300", "301", "688")):
        return 0.195
    return 0.095


def _label_tradability_diagnostics(panel: dict, codes: list, dates: list,
                                   rebal_period: int = 5) -> dict:
    """阶段 4.3a: 停牌 / 一字板 / 涨跌停的只读诊断

    定位: 涨跌停与停牌都是正常市场状态, **不是脏数据**, 因此训练标签不做任何清洗。
    这里只统计它们在"标签窗口"两端出现的比例, 用于判断 IC 中有多少来自
    不可成交事件。结果只进日志与基线 JSON, 不改变任何奖励或样本。
    """
    n_rows = n_suspend = n_flat = n_limit = 0
    n_labels = 0
    n_entry_suspend = n_exit_suspend = 0
    n_entry_flat = n_exit_flat = 0
    k = max(int(rebal_period), 1)
    for code in codes:
        df = panel.get(code)
        if df is None or "close" not in df.columns:
            continue
        d = df.reindex(dates)
        close = pd.to_numeric(d["close"], errors="coerce")
        high = pd.to_numeric(d["high"], errors="coerce")
        low = pd.to_numeric(d["low"], errors="coerce")
        vol = pd.to_numeric(d["volume"], errors="coerce")
        prev = close.shift(1)
        # 停牌: 成交量 <=0 或价格缺失; 一字板: 最高=最低且非停牌
        suspend = (vol <= 0) | vol.isna() | close.isna()
        flat = (high == low) & ~suspend
        thr = _price_limit_threshold(code)
        limit = ((close / prev - 1.0).abs() >= thr) & ~suspend
        n_rows += len(d)
        n_suspend += int(suspend.sum())
        n_flat += int(flat.sum())
        n_limit += int(limit.sum())
        # 标签窗口: 入场 t, 出场 t+rebal; 只统计两端价格都可算的标签
        if len(d) > k:
            valid = close.notna().values[:-k] & close.notna().values[k:]
            n_labels += int(valid.sum())
            n_entry_suspend += int((suspend.values[:-k] & valid).sum())
            n_exit_suspend += int((suspend.values[k:] & valid).sum())
            n_entry_flat += int((flat.values[:-k] & valid).sum())
            n_exit_flat += int((flat.values[k:] & valid).sum())

    def _r(x, y):
        return float(x) / float(y) if y else 0.0

    return {
        "n_rows": n_rows,
        "suspend_rows": n_suspend,
        "suspend_row_ratio": _r(n_suspend, n_rows),
        "flat_rows": n_flat,
        "flat_row_ratio": _r(n_flat, n_rows),
        "limit_rows": n_limit,
        "limit_row_ratio": _r(n_limit, n_rows),
        "n_labels": n_labels,
        "entry_suspend_ratio": _r(n_entry_suspend, n_labels),
        "exit_suspend_ratio": _r(n_exit_suspend, n_labels),
        "entry_flat_ratio": _r(n_entry_flat, n_labels),
        "exit_flat_ratio": _r(n_exit_flat, n_labels),
        "note": "只读诊断, 不参与训练/奖励; 涨跌停判定为按板块阈值的近似",
    }


def _run_rl_pipeline_once(body: dict, progress_cb=None, restart_cb=None, elite_cb=None,
                          diag_cb=None, diag_interval: int = 50):
    """RL 因子挖掘主流程

    body: 请求参数 (见 /mine_rl/stream)
    返回: {candidates, training_history, best, ...}
    """
    # ============ 1. 参数解析 ============
    pool_type = body.get("pool_type", "")
    pool_ref = body.get("pool_ref", "")
    stock_codes = body.get("stock_codes", [])
    start_date = body.get("start_date", "2023-01-01")
    end_date = body.get("end_date", "2025-12-31")
    train_ratio = float(body.get("train_ratio", 0.7))
    val_ratio = float(body.get("val_ratio", 0.15))
    # 时间切分 (2026-10-20 修订):
    #   优先用 test_days (交易日) —— "总数据区间 - 最后 N 天测试段", 剩下的整段作为
    #   训练+验证轴, 内部再按 n_folds 切折。这样训练/验证不是靠比例加减配置出来的,
    #   而是折结构决定的 (与 build_walk_forward_folds 一致)。
    #   未传 test_days 时保留旧的比例口径 (test = 1 - train - val), 兼容脚本与旧调用。
    _test_days_body = body.get("test_days")
    test_days_req = None
    if _test_days_body is not None:
        test_days_req = int(_test_days_body)
        if test_days_req < 0:
            raise ValueError(f"test_days 必须 >= 0 (当前 {test_days_req})")
        test_ratio = 0.0  # 占位: 实际比例在拿到 n 之后按交易日覆盖
    else:
        _test_ratio_body = body.get("test_ratio")
        if _test_ratio_body is None:
            test_ratio = 1.0 - train_ratio - val_ratio
        else:
            test_ratio = float(_test_ratio_body)
            _val_body = body.get("val_ratio")
            if (_val_body is not None
                    and abs(train_ratio + float(_val_body) + test_ratio - 1.0) > 1e-6):
                raise ValueError(
                    f"train_ratio + val_ratio + test_ratio 必须等于 1, "
                    f"当前 {train_ratio} + {float(_val_body)} + {test_ratio} = "
                    f"{train_ratio + float(_val_body) + test_ratio:.4f}")
            if _val_body is None:
                val_ratio = 1.0 - train_ratio - test_ratio
    # 阶段 4.3c: 时间切分越界保护。
    # 此前 train_ratio + val_ratio > 1 会一路走到切片处: val_end > n 使测试段为空,
    # 后段 test_start_idx 越界抛 IndexError, 报错位置很深且信息不明确;
    # 负值或 0 也会产生空段。这里在参数入口直接拒绝, 保证三段都非退化。
    if test_days_req is None:
        if not (0.0 < train_ratio < 1.0):
            raise ValueError(f"train_ratio 必须在 (0, 1) 内 (当前 {train_ratio})")
        if not (0.0 <= val_ratio < 1.0):
            raise ValueError(f"val_ratio 必须在 [0, 1) 内 (当前 {val_ratio})")
        if not (0.0 <= test_ratio < 1.0):
            raise ValueError(f"test_ratio 必须在 [0, 1) 内 (当前 {test_ratio})")
        if train_ratio + val_ratio + test_ratio > 1.0 + 1e-6:
            raise ValueError(
                f"train_ratio + val_ratio + test_ratio 必须 <= 1, "
                f"当前 {train_ratio} + {val_ratio} + {test_ratio} = "
                f"{train_ratio + val_ratio + test_ratio:.4f}")
    rebal_period = int(body.get("rebal_period", 5))
    random_state = int(body.get("random_state", 42))

    # RL 训练参数
    # 批量执行开关（BatchStackVM）：固定 CPU 批量（实测比逐条快约 3 倍；GPU 反而慢约 7 倍）
    use_batch_vm = bool(body.get("use_batch_vm", False))

    # 收尾复核 (OOS / walk-forward / 置换检验) 的排序指标: 参数化, 不再三处硬编码 rank_ic
    fitness_mode = (body.get("fitness_mode") or "rank_ic").strip().lower()
    if fitness_mode not in ("rank_ic", "rank_icir", "long_short_sharpe"):
        raise ValueError(
            f"fitness_mode 不合法: {fitness_mode} "
            f"(可选 rank_ic / rank_icir / long_short_sharpe)")

    # 训练内 walk-forward **块数**（参数名沿用 n_folds，但真实含义是块数：折数 = 块数 − 1。
    #   build_walk_forward_folds 只生成 n_folds−1 折，第 0 块只作第一折的训练段）。
    # 必须 >= 2：移除"降级 OOS 门控"(阶段 2.2) 后，块数 < 2 意味着冠军选择完全没有 OOS 保护。
    # 2026-10-19: 默认 4 -> 5，与原版 AlphaMaster 的 n_folds=5 一致 -> **4 折**、每块 122 日；
    #   梯度/验证覆盖率 74.4% -> 79.1%；单折 IC 标准误 0.0238 -> 0.0266（仍远小于我们
    #   关心的 IC 量级 0.03~0.08），用这点噪声换更大覆盖与更稳的冠军选择。
    # 该参数前端可配（rlNFolds），且已纳入 checkpoint 超参指纹（改了会让旧断点失效）。
    # 注意：它只影响**训练内**的块/折；收尾复核已于 2026-10-19 与之解耦。
    n_folds = int(body.get("n_folds", 5))
    if n_folds < 2:
        raise ValueError(
            f"n_folds 必须 >= 2 (当前 {n_folds}); 关闭折叠会让冠军选择失去 OOS 门控")

    # 附加折口径 (仅 extra_full_fold 打开时生效):
    #   tail   = 只覆盖原验证段 (尾部权重最大, 约 1/折数)
    #   extend = 从原末折训练块起点覆盖到末端
    #   full   = 全历史再拟合一遍 (尾部权重被稀释)
    extra_fold_mode = str(body.get("extra_fold_mode", "full") or "full").strip().lower()
    if extra_fold_mode not in ("tail", "extend", "full"):
        raise ValueError(f"extra_fold_mode 不合法: {extra_fold_mode} (tail/extend/full)")

    # 收尾 OOS 判据的 t 值门槛 (2026-10-19): 前端可配。
    #   2.0 = 双侧 5% (默认, 量测校准后采用) / 1.65 = 双侧 10% / 0 = 只保留 |IC| 地板。
    #   判据见 factor_screening.oos_recheck: |test_rank_ic| >= 0.03 且 |t| >= min_test_t。
    min_test_t = float(body.get("min_test_t", 2.0))

    rl_cfg = {
        "use_gpu": bool(body.get("use_gpu", False)),
        "use_batch_vm": use_batch_vm,
        "batch_size": int(body.get("batch_size", 64)),
        "train_steps": int(body.get("train_steps", 500)),
        "max_formula_len": int(body.get("max_formula_len", 8)),
        "lr": float(body.get("lr", 1e-3)),
        "entropy_coeff_max": float(body.get("entropy_coeff_max", 1.0)),
        "elite_pool_size": int(body.get("elite_pool_size", 60)),
        "elite_replay_frac": float(body.get("elite_replay_frac", 0.25)),
        "max_restarts": int(body.get("max_restarts", 10)),
        "restart_noise": float(body.get("restart_noise", 0.25)),
        "use_lord": bool(body.get("use_lord", True)),
        "reward_ic_weight": float(body.get("reward_ic_weight", 1.0)),
        "reward_ir_weight": float(body.get("reward_ir_weight", 0.3)),
        # 3C 收官再定标 (2026-10-19): 分层/价差 0.2 -> 0.6/0.5 (量测驱动的权重调高,
        # 见 rl.js 同注释; IC/ICIR 维持 1.0/0.3)
        "reward_layered_weight": float(body.get("reward_layered_weight", 0.6)),
        "reward_spread_weight": float(body.get("reward_spread_weight", 0.5)),
        # 多头口径 (默认关): 第 4 分量由"多空价差(顶层-底层)"换成"多头超额(顶层-全池均值)"。
        #   A 股只能做多; 实测交付因子的多空价差里 67.8% 来自空头腿 (9.84), 原口径等于
        #   把一半以上的奖励打给了拿不到的收益。IC / ICIR / 分层单调性口径不变。
        "reward_long_only": bool(body.get("reward_long_only", False)),
        # 近期加权半衰期 (交易日, 0=关闭): 各折奖励按"训练块末端到数据末端"的距离
        # 做指数衰减, 让近期数据权重更高。默认 0 = 与原来的等权平均完全一致。
        "reward_recency_halflife": float(
            body.get("reward_recency_halflife", 0.0) or 0.0),
        # 末折全量进梯度 (默认关): 在既有折之后追加一折 train=[0, T-持有期)、val=[]，
        # 只进奖励梯度、不参与验证与冠军选择。用于让最近约 5 个月的数据进入拟合，
        # 解决 walk-forward 布局的"末端只验证不训练"缺口。关闭时行为完全不变。
        "extra_full_fold": bool(body.get("extra_full_fold", False)),
        "extra_fold_mode": extra_fold_mode,
        # ("parsimony" 已删除: 原版没有该机制、且公式长度恒为 max_formula_len 使惩罚
        #  恒为常数 -> 对梯度零影响。见 lib/factor_rl/backtest.py"复杂度说明", 2026-10-19)
        "random_state": random_state,
        "n_folds": n_folds,
        "wf_gap": int(body.get("wf_gap", 20) or 20),
        # 验证段长度 (交易日, 0=原版口径: 验证段 = 训练块长度)。设短可提高训练覆盖率,
        # 代价是每折选型样本变少; 见 backtest.build_walk_forward_folds(val_days)。
        "wf_val_days": int(body.get("wf_val_days", 0) or 0),
        # 天级时间衰减半衰期 (交易日, 0=关闭): 训练段逐日按 0.5^(age/hl) 加权,
        # 越靠近当前权重越高; 验证段不加权 (选型口径不变)。
        "sample_halflife_days": float(body.get("sample_halflife_days", 0) or 0),
        # 多样性惩罚 (本次大挖掘的临时因子库): R² 超过 tau 时奖励/验证分按
        # (1 - lambda*(R²-tau)) 折算; 库为空时不生效 (默认关闭)。
        "diversity_tau": float(body.get("diversity_tau", 0) or 0),
        # 残差库是否并入 Barra 价量风格 (默认关): 打开后把 SIZE/BETA/RESVOL/
        # NONLINEAR_MV/LIQUIDITY 五条风格张量加入库, 与 library_exprs 合并。
        # 不含 MOMENTUM: 其 504 日预热远超本窗口的 268 日, 塞进来会让残差回归
        # 只在后段有效日上成立, 等于隐性引入"只用近期数据"。
        "residual_style_lib": bool(body.get("residual_style_lib", False)),
        "diversity_lambda": float(body.get("diversity_lambda", 0) or 0),
        # 本轮因子池并入多样性库的条数 (0=只用跨子挖掘库) 与库刷新周期 (步)
        "diversity_pool_top": int(body.get("diversity_pool_top", 0) or 0),
        "diversity_refresh_steps": int(body.get("diversity_refresh_steps", 25) or 25),
        # 样本密度门槛 (与 GPU 挖掘侧同判据/同默认值, 防止稀疏样本伪高分)
        "min_daily_obs": int(body.get("min_daily_obs", 5)),
        "min_daily_frac": float(body.get("min_daily_frac", 0.3)),
        "min_valid_days": int(body.get("min_valid_days", 20)),
        "min_valid_days_frac": float(body.get("min_valid_days_frac", 0.2)),
        # 3B-6 暴露惩罚开关 (默认关): 预置市值/波动/动量/流动性代理进 factor_pool，
        # 复用 corr penalty 给风格暴露型候选打折；不改因子值
        "exposure_penalty": bool(body.get("exposure_penalty", False)),
        # 暴露阈值: 与 corr_thresh(0.85, 因子间重复) 语义不同; 默认 0.5 = 单一风格
        # 解释 25% 以上截面方差 (实测技术特征上限 0.292, 故当前空间下不触发)
        "exposure_thresh": float(body.get("exposure_thresh", 0.5)),
    }
    # corr_thresh 默认 0.85 (2026-10-19, 3C 回标定对齐原版 CORR_THRESHOLD,
    # config.py:133; 9.11/9.12 口径修复后该值才有扁平 Pearson 语义)
    corr_thresh = float(body.get("corr_thresh", 0.85))
    # 奖励侧的相关性惩罚阈值也用它 (否则 trainer 会退回 RLBacktest 的内置默认 0.85,
    # 与前端填写值分叉; 修复 2026-10-15)
    rl_cfg["corr_thresh"] = corr_thresh
    return_candidates = int(body.get("return_candidates", 20))
    n_islands = int(body.get("n_islands", 1))
    migration_interval = int(body.get("migration_interval", 100))
    use_gpu = bool(body.get("use_gpu", False))
    perm_n = int(body.get("perm_n", 0))
    resume = bool(body.get("resume", False))
    checkpoint_dir = body.get("checkpoint_dir")
    if not checkpoint_dir:
        checkpoint_dir = os.path.join("data", "factor_rl_checkpoints")

    np.random.seed(random_state)
    torch.manual_seed(random_state)

    # ============ 2. 加载股票池 + 行情面板 ============
    from lib.factor_evaluator import get_pool_stocks, get_active_stock_pool
    from lib.backtest_data import load_daily_kline

    _pool_fallback = False
    if stock_codes:
        codes = [c for c in stock_codes if c]
    elif pool_type and pool_type != "active":
        codes = get_pool_stocks(pool_type, pool_ref, n=80, min_days=200)
    else:
        codes = get_active_stock_pool(n=80, min_days=200)
    if not codes:
        codes = get_active_stock_pool(n=80, min_days=200)
        _pool_fallback = True
    if len(codes) < 10:
        codes = get_active_stock_pool(n=80, min_days=100)
        _pool_fallback = True

    # ---- 阶段 4.3b: 股票池选样口径标注（只报告, 不改行为）----
    # 活跃股池是"站在今天"用近 30 日成交额选的, 天然含幸存者偏差与前视偏差。
    # 4.2 的快照只保证跨版本同池、使对照成立, 不能消除偏差本身。
    if stock_codes:
        _pool_selection = "explicit"
        _pool_note = "用户显式指定股票名单；若名单来自活跃股/指数筛选，其选样偏差随名单一并带入"
    elif pool_type and pool_type != "active" and not _pool_fallback:
        _pool_selection = f"pool:{pool_type}"
        _pool_note = "按指定股票池选样；若成分表为当前版本，仍含幸存者/前视偏差"
    else:
        _pool_selection = "active_recent_volume"
        _pool_note = ("按当前时点近 30 日成交额选活跃股：含幸存者偏差（退市/长期停牌股被排除）"
                      "与前视偏差（用今天的流动性选历史区间）；快照只保证跨版本同池，不消除偏差")
    print(f"[RL][口径] 股票池选样 = {_pool_selection}；{_pool_note}", flush=True)

    # ---- 板块中性化 (可选, 默认关) ----
    # 分组口径: 申万二级板块 (trade_stock_status.sector_2)。只去组均值, 不在组内排序,
    # 也不改未来收益标签。单只成分的板块合并为一个 OTHER 组, 否则组均值等于自身、
    # 去均值会把该股直接置 0。
    industry_neutral = bool(body.get("industry_neutral", False))
    neutral_gid = None
    neutral_n_groups = 0
    neutral_n_eff = None
    neutral_meta = {"industry_neutral": False}
    if industry_neutral:
        from lib.stock_classify import load_sector_map
        sec_map = load_sector_map(codes, level=2)
        raw_groups = {}
        for i, c in enumerate(codes):
            raw_groups.setdefault(sec_map.get(c) or "UNKNOWN", []).append(i)
        gid_list = [0] * len(codes)
        other = [i for v in raw_groups.values() if len(v) == 1 for i in v]
        groups = [v for v in raw_groups.values() if len(v) >= 2]
        if other:
            groups.append(other)
        for g, idx in enumerate(groups):
            for i in idx:
                gid_list[i] = g
        neutral_n_groups = len(groups)
        sizes = sorted((len(v) for v in groups), reverse=True)
        median_size = sizes[len(sizes) // 2] if sizes else 0
        neutral_gid = torch.tensor(gid_list, dtype=torch.long)
        # 有效独立观测: 一次组内去均值消耗 (G-1) 个自由度
        neutral_n_eff = max(len(codes) - neutral_n_groups + 1, 2)
        neutral_meta = {
            "industry_neutral": True,
            "level": "SW2",
            "n_groups": neutral_n_groups,
            "median_group_size": int(median_size),
            "max_group_size": int(sizes[0]) if sizes else 0,
            "n_merged_singletons": len(other),
            "effective_n": int(neutral_n_eff),
        }
        print(f"[RL][中性化] 板块中性化 ON | 组数 {neutral_n_groups} | "
              f"组规模中位 {median_size} | 最大 {sizes[0] if sizes else 0} | "
              f"单只板块合并 {len(other)} 只 | 有效独立观测 {neutral_n_eff}/{len(codes)}",
              flush=True)
        if neutral_n_groups <= 1:
            print("[RL][中性化] 全池同属一个板块: 去组均值只整体平移, 因子排序不变 "
                  "(仅用于耗时对照)", flush=True)
        print("[RL][中性化] 注意: 收尾 OOS 复核仍用原始口径 (未中性化), 两者需分开解读",
              flush=True)
    # 注入奖励计算 (trainer/RLBacktest); 关闭时保持 None, 行为与原来一致
    rl_cfg["neutral_gid"] = neutral_gid
    rl_cfg["neutral_n_groups"] = neutral_n_groups
    rl_cfg["neutral_n_eff"] = neutral_n_eff

    # ---- 预热期前置载入（阶段 4.1）----
    # 动因（2026-10-15 实测）：40/65 个 _norm 特征被 robust 归一化包装，其预热期
    #   （窗口未满的 <w 日）**输出恒为 0**。旧做法只在"收尾评价"用 min_warmup=60，
    #   训练段完全没管，导致训练前段大量退化（折0 训练段退化率 75.9%、整体 51~52%）。
    # 处置：数据向前多载入 warmup_days 个交易日，特征在"含预热的扩展面板"上算完后再裁掉
    #   预热列 —— 这样**全部训练日都健康**，且 train/val/test 的切分与日期范围完全不变。
    #   （备选方案"直接裁掉预热期"会白丢同样多的训练数据，故不采用。）
    # 2026-10-18 频率适配（原版 H1 小时线 -> 本系统日线）后重算真实需求：
    #   单层归一化只需 NORM_WINDOW-1 = 119 个交易日；但 REL_RET5/REL_RET20/REL_VOL 是
    #   "内层 robust_norm + 外层 robust_norm" 两层串联，外层窗口里混着内层输出的 0 会
    #   二次饱和（实测 200 窗口下第 250~298 日整体 |值| 恒为 5），所以完整干净需要
    #   2*(NORM_WINDOW-1) = 238 个交易日。默认按 2*(NORM_WINDOW-1) 回溯，不写死常量。
    warmup_target = 2 * (NORM_WINDOW - 1)
    warmup_days = int(body.get("min_warmup", warmup_target))
    _pre_pad_cal = int(warmup_days * 1.6) + 20      # 交易日 -> 日历日的宽松换算
    pre_start = (pd.Timestamp(start_date) - pd.Timedelta(days=_pre_pad_cal)).strftime("%Y-%m-%d")

    panel_all = {}
    for c in codes:
        df = load_daily_kline(c, pre_start, end_date, prefer="mysql")
        if df is not None and len(df) > 130:
            panel_all[c] = df
    if len(panel_all) < 10:
        raise ValueError(f"有效股票数不足 (需>=10, 当前 {len(panel_all)})")
    codes = [c for c in codes if c in panel_all]

    # ---- 日期轴: 研究区间用交集, 预热段用并集（2026-10-18）----
    # 研究区间必须取全池交集: 截面算子 (cs_Demean/cs_Zscore/cs_Rank) 要求同一交易日上
    #   多只股票同时有值, 混入缺数据的股票会改变截面分布, 所以这里不放宽。
    # 预热段改为全池并集: 每只股票各自往前取自己的历史 —— 长历史股票满额预热, 短历史
    #   股票有多少用多少, 不再由"池内最晚上市的那一只"替全池决定回溯长度。
    #   旧实现两段都用交集, 后果是: 一只 2021-09-28 上市的股票遇到 2021-01-01 的研究区间
    #   起点时, 会把全池回溯削成 0 天, 并把研究区间起点整体推到 2021-09-28, 且完全静默。
    #   缺数据的格子由特征层自然降级: reindex -> NaN -> 窗口 median 传播 NaN -> 输出 0,
    #   该股票自己攒够 NORM_WINDOW 期真实数据后自动转为有效值。
    _study_ts = pd.Timestamp(start_date)

    # ---- 日期轴: 研究区间与预热段统一取并集（阶段 4.3d, 2026-10-19）----
    # 旧口径研究区间取"全池交集": 只要一只股票缺一行(停牌/数据缺口/次新股),
    #   这一交易日就对所有股票消失 -> 窗口静默收缩, T / 折长 / 三段切分全跟着变,
    #   历史基线不可比; 而且与预热段的"并集"口径不一致。
    # 现改为并集: 缺行股票在面板层 reindex 后是 NaN; 特征层按系统既有口径把它降级为
    #   0 / 中性值 (窗口 median 传播 NaN -> 出口 nan_to_num), 标签层则保持 NaN 并被
    #   IC/分层的有效样本掩码排除。两种处理方向不同但都是既有约定, 与预热段一致。
    # 实测当前 60 只池: 并集 727 日 = 交集 727 日, 该改动不改变任何数值。
    study_union = set()
    for c in codes:
        study_union |= set(panel_all[c].index)
    dates = sorted(d for d in study_union if d >= _study_ts)      # 研究区间（切分/收尾用）

    # ---- 轴诊断 + 防呆: 交集覆盖率过低说明数据源或股票池发生了结构性变化 ----
    _inter = set(panel_all[codes[0]].index)
    for c in codes[1:]:
        _inter &= set(panel_all[c].index)
    _inter_dates = [d for d in dates if d in _inter]
    _date_count = {}
    for c in codes:
        for d in panel_all[c].index:
            if d >= _study_ts:
                _date_count[d] = _date_count.get(d, 0) + 1
    _n_missing_days = sum(1 for d in dates if _date_count.get(d, 0) < len(codes))
    _max_missing = max((len(codes) - _date_count.get(d, 0)) for d in dates) if dates else 0
    _inter_cover = len(_inter_dates) / max(len(dates), 1)
    print(f"[RL] 日期轴: 并集 {len(dates)} 日 | 交集 {len(_inter_dates)} 日 | "
          f"有缺行 {_n_missing_days} 日 | 单日最大缺失 {_max_missing} 只 | "
          f"交集覆盖率 {_inter_cover:.2%}", flush=True)
    if _inter_cover < 0.95:
        print(f"[RL][警告] 全池交集覆盖率仅 {_inter_cover:.2%} (<95%): "
              f"若沿用旧交集口径会丢掉 {len(dates) - len(_inter_dates)} 个交易日; "
              f"当前已改为并集口径, 缺行股票按 NaN 处理", flush=True)

    pre_union = set()
    for c in codes:
        pre_union |= set(panel_all[c].index)
    pre_dates = sorted(d for d in pre_union if d < _study_ts)       # 预热段（只喂特征）

    if len(dates) < 150:
        raise ValueError(f"公共交易日不足 (需>=150, 当前 {len(dates)})")

    # ---- 回溯量诊断: 轴内达标不等于每只股票都达标 ----
    # 并集轴上"某只股票本人没数据"的那些格子是 NaN, 会被特征层当成 0 (中性), 所以它
    # 真正可用的回溯只有自己那一段。这里按股票统计实际回溯, 不足时显式告警。
    pre_set = set(pre_dates)
    per_code_pre = {c: sum(1 for d in panel_all[c].index if d in pre_set) for c in codes}
    pre_min_code = min(per_code_pre, key=per_code_pre.get)
    pre_min = per_code_pre[pre_min_code]
    print(f"[RL] 预热回溯: 目标 {warmup_target} 日 (归一化窗口 {NORM_WINDOW}) | "
          f"轴内 {len(pre_dates)} 日 | 池内最少 {pre_min_code} {pre_min} 日", flush=True)
    if pre_min < warmup_target:
        print(f"[RL][警告] {pre_min_code} 的实际回溯只有 {pre_min} 日 < 目标 {warmup_target} 日: "
              f"该股在研究区间前 {warmup_target - pre_min} 日的特征为 0 (中性), 不影响其他股票",
              flush=True)
    if len(pre_dates) < warmup_target:
        print(f"[RL][警告] 整体回溯不足: 轴内仅 {len(pre_dates)} 日 < 目标 {warmup_target} 日, "
              f"研究区间前 {warmup_target - len(pre_dates)} 日的归一化特征仍会被置零", flush=True)
    # panel 仅保留研究区间（与旧实现语义一致：各股票在研究区间内的自有日期）
    panel = {c: panel_all[c].loc[_study_ts:] for c in codes}

    # ---- 阶段 4.3a: 停牌 / 一字板 / 涨跌停的只读诊断 ----
    # 定位说明: 这些是正常市场状态, 不是脏数据, 因此**不进入训练标签清洗**。
    # 这里只统计它们在标签窗口两端出现的比例, 供判断 IC 是否依赖不可成交事件。
    label_tradability = _label_tradability_diagnostics(
        panel_all, codes, dates, rebal_period)
    print(f"[RL] 标签可交易性诊断: 停牌行 {label_tradability['suspend_row_ratio']:.2%} | "
          f"一字板 {label_tradability['flat_row_ratio']:.2%} | "
          f"涨跌停(近似) {label_tradability['limit_row_ratio']:.2%} | "
          f"标签入场/出场涉及停牌 {label_tradability['entry_suspend_ratio']:.2%}/"
          f"{label_tradability['exit_suspend_ratio']:.2%}、一字板 "
          f"{label_tradability['entry_flat_ratio']:.2%}/"
          f"{label_tradability['exit_flat_ratio']:.2%} (只读, 不进训练)", flush=True)

    # ============ 3. 三段分段 ============
    from lib.factor_screening import split_train_test_dates, trim_panel_to_dates
    n = len(dates)
    if test_days_req is not None:
        # 按交易日切分: 最后 test_days 天做测试, 其余全部是训练+验证轴 (内部按 n_folds 切折)
        if test_days_req >= n - 10:
            raise ValueError(
                f"test_days={test_days_req} 过长: 总交易日 {n}, 至少需保留 10 天训练")
        test_start_idx = n - test_days_req
        train_end = test_start_idx
        val_end = test_start_idx
        train_ratio = test_start_idx / float(n)
        val_ratio = 0.0
        test_ratio = test_days_req / float(n)
    else:
        train_end = int(n * train_ratio)
        # 测试段由 test_ratio 直接决定 (可配); val_end 与之对齐, 避免两处取整不一致
        test_start_idx = int(round(n * (1.0 - test_ratio)))
        test_start_idx = max(train_end, min(test_start_idx, n))
        val_end = test_start_idx
    train_dates = dates[:train_end]
    val_dates = dates[train_end:val_end]
    test_dates = dates[val_end:]
    if test_ratio > 0 and len(test_dates) < 40:
        print(f"[RL][提示] 测试段 {len(test_dates)} 个交易日: 只做单窗 IC 与短窗方向一致性, "
              f"不做显著性判定", flush=True)
    print(f"[RL] 切分: 训练轴 {len(train_dates) + len(val_dates)} 日 / "
          f"测试 {len(test_dates)} 日 (ratio {train_ratio:.3f}/{val_ratio:.3f}/{test_ratio:.3f})",
          flush=True)

    # 训练用 train + val (RL 训练段), 测试段用于 OOS 复核
    train_panel = {c: panel[c].reindex(train_dates + val_dates) for c in codes}
    test_panel = {c: panel[c].reindex(test_dates) for c in codes}
    train_dates_all = train_dates + val_dates

    # 中性化不参与挖掘（原版无此步骤）：因子按原始值挖掘与打分，
    # 中性化留给下游评价/多因子环节（factor_gpu_evaluator / factor_engine 已支持）。

    # ============ 4. 构建特征张量 + 未来收益 ============
    fe = FeatureEngine()
    # 阶段 4.1: 特征在"预热窗口 + 训练区间"的扩展轴上一次算完, 再裁掉预热列 ——
    # 训练张量全程健康（不再有前 200 日恒 0 的 _norm 特征）, 且张量长度与旧实现一致。
    feat_axis = pre_dates + train_dates_all
    feats_full = fe.compute(
        {c: panel_all[c].reindex(feat_axis) for c in codes}, codes, feat_axis)
    feat_tensor = feats_full[:, :, len(pre_dates):]               # [N, F, T]
    future_ret = _build_future_returns(train_panel, codes, train_dates_all, rebal_period)  # [N, T]

    # 多样性: 本次大挖掘内部的临时因子库 (前几次子挖掘交付的表达式)，
    # 与训练轴对齐成 [N, T] 张量, 供 trainer 计算"候选被库解释的程度 R²"。
    # 求值轴必须与 feat_tensor 完全一致: 带预热窗口求值后再裁掉预热列,
    # 否则库因子在研究区间前段仍是归一化窗口不足的 0 值, 与候选不可比。
    # 库为空时完全不生效, 行为与原来一致。
    library_exprs = [e for e in (body.get("library_exprs") or [])
                     if isinstance(e, str) and e.strip()]
    lib_tensors = []
    if library_exprs:
        from lib.factor_engine import evaluate_expression as _eval_expr
        _lib_panel = {c: panel_all[c].reindex(feat_axis) for c in codes}
        for _e in library_exprs:
            try:
                _fv = _eval_expr(_e, _lib_panel)
                _arr = _fv.reindex(index=feat_axis, columns=codes).values
                # 因子张量约定为 [N, T] (股票 x 日期), 而 DataFrame 是 [T, N] -> 转置
                lib_tensors.append(torch.tensor(_arr.T, dtype=torch.float32)[
                    :, len(pre_dates):])
            except Exception as _ex:
                print(f"[RL][多样性] 库因子求值失败, 跳过: {_ex}", flush=True)
    if lib_tensors or (rl_cfg["diversity_tau"] > 0 and rl_cfg["diversity_pool_top"] > 0):
        print(f"[RL][多样性] 临时库 {len(lib_tensors)} 条 | tau={rl_cfg['diversity_tau']:g} "
              f"lambda={rl_cfg['diversity_lambda']:g} | 本轮池 "
              f"{rl_cfg['diversity_pool_top']} 条", flush=True)

    # 3B-6 暴露代理: 与特征同轴(含预热)求值后裁掉预热列, 保证与候选同形 [N, T]。
    # 直接复用系统既有的 Barra 风格面板 (factor_engine.build_barra_style_panels),
    # 与因子库 BARRA_* 同算子口径; 只取 6 条价量风格, 财务类(BTOP/PROFIT/GROWTH/LEVERAGE)
    # 需要财报数据, RL 主线是纯技术面, 不接入。
    # 注意: MOMENTUM 用 504 日窗口, 预热 268 日不足 -> 训练段前段为 NaN,
    #       相关判定会自动 mask 掉这些天 (有效段从第 ~525 个自然日开始)。
    exposure_proxies = None
    style_lib_tensors = None
    if rl_cfg.get("exposure_penalty") or rl_cfg.get("residual_style_lib"):
        from lib.factor_engine import build_barra_style_panels
        _panel_axis = {c: panel_all[c].reindex(feat_axis) for c in codes}
        _styles = build_barra_style_panels(_panel_axis)

        def _style_tensor(_name):
            _sdf = _styles[_name]
            _m = torch.full((len(codes), len(feat_axis)), float("nan"))
            for _ni, _code in enumerate(codes):
                if _code in _sdf.columns:
                    _vals = pd.to_numeric(_sdf[_code].reindex(feat_axis),
                                          errors="coerce").values
                    _m[_ni, :] = torch.tensor(_vals, dtype=torch.float32)
            return _m[:, len(pre_dates):]

        if rl_cfg.get("exposure_penalty"):
            exposure_proxies = [_style_tensor(_n) for _n in
                                ("SIZE", "BETA", "MOMENTUM", "RESVOL",
                                 "NONLINEAR_MV", "LIQUIDITY")]
        if rl_cfg.get("residual_style_lib"):
            # 残差库只用 5 条: MOMENTUM 需 504 日预热, 本窗口只给约 268 日,
            # 训练段前段全为 NaN; 若把它塞进残差回归, 会隐性变成"只用近期数据"
            # (等于偷偷引入天级衰减, 而 9.81 已证其有害)。
            style_lib_tensors = [_style_tensor(_n) for _n in
                                 ("SIZE", "BETA", "RESVOL",
                                  "NONLINEAR_MV", "LIQUIDITY")]
            print(f"[RL][残差库] Barra 价量风格 {len(style_lib_tensors)} 条已加入 "
                  f"(不含 MOMENTUM: 预热不足)", flush=True)

    # 风格张量与表达式库合并成最终残差库 (风格在前: 它们是"必须先扣掉的公共暴露")
    if style_lib_tensors:
        lib_tensors = list(style_lib_tensors) + list(lib_tensors)
        print(f"[RL][残差库] 合计 {len(lib_tensors)} 条 "
              f"({len(style_lib_tensors)} 条 Barra 风格 + {len(lib_tensors) - len(style_lib_tensors)} 条表达式)",
              flush=True)

    # 构建验证段未来收益 (Walk-Forward OOS 门控): 只在验证段日期非 NaN
    val_future_ret = None
    if val_dates:
        val_future_ret = torch.full_like(future_ret, float("nan"))
        val_idx = [i for i, d in enumerate(train_dates_all) if d in set(val_dates)]
        if val_idx:
            # 验证段子面板
            val_panel = {c: train_panel[c].reindex(val_dates) for c in codes}
            val_sub = _build_future_returns(val_panel, codes, val_dates, rebal_period)  # [N, len(val)]
            for j, i in enumerate(val_idx):
                if j < val_sub.shape[1]:
                    val_future_ret[:, i] = val_sub[:, j]

    # 正交残差 (标签侧): 第二次起子挖掘的目标换成"扣掉库能解释部分后的收益"。
    # 库为空 (第一次子挖掘) 时原样返回, 行为与原版完全一致 —— 这是"保持单次挖掘效果"
    # 的关键: 第一次不换目标, 只有后续子挖掘被要求去解释上一次没解释掉的部分。
    # 只替换训练/选型的目标; 候选表里的 rank_ic 仍按原始收益计算, 保持跨实验口径可比。
    if lib_tensors and bool(body.get("residual_target", False)):
        future_ret_train = _residualize_target(future_ret, lib_tensors)
        val_future_ret_train = (_residualize_target(val_future_ret, lib_tensors)
                                if val_future_ret is not None else None)
        _std_raw = float(np.nanstd(future_ret.numpy()))
        _std_res = float(np.nanstd(future_ret_train.numpy()))
        # 两者单位不同: 原目标是被收益单位 (~0.08), 残差是秩单位 (1..N)。
        # IC / 分层是秩口径、多空价差是比值, 都不受这个尺度影响。
        print(f"[RL][正交残差] 目标已残差化: 库 {len(lib_tensors)} 条 | "
              f"原目标 std {_std_raw:.5f} (收益单位) -> 残差 std {_std_res:.3f} (秩单位)",
              flush=True)
    else:
        future_ret_train = future_ret
        val_future_ret_train = val_future_ret

    # ============ 5. 训练 RL 引擎 (单岛或多岛) ============
    engine = None
    result = None
    # 数据域指纹: 与超参一起写入断点并用于续训校验。换了股票池/代码/
    # 日期/调仓周期/训练验证比例都视为新数据集, 旧断点失效 -> 从头训练。
    resume_scope = {
        "pool_type": pool_type,
        "pool_ref": pool_ref,
        "codes": tuple(sorted(codes)),
        "start_date": start_date,
        "end_date": end_date,
        "rebal_period": rebal_period,
        "train_ratio": train_ratio,
        "val_ratio": val_ratio,
        "test_ratio": test_ratio,
        "n_stocks": len(codes),
        "n_dates": len(dates),
        # 阶段 4.1: 预热窗口长度会改变特征数值(研究区间前段由恒 0 变为真实值),
        # 故必须纳入指纹 —— 否则旧断点会被误当作同一数据集加载。
        "warmup_days": warmup_days,
        "n_pre_dates": len(pre_dates),
    }
    if n_islands > 1:
        from .island import IslandAlphaEngine
        isl_engine = IslandAlphaEngine(
            rl_cfg, n_islands=n_islands, migration_interval=migration_interval)
        result = isl_engine.train(
            feat_tensor, future_ret_train, rebal_period=rebal_period,
            progress_cb=progress_cb, restart_cb=restart_cb, elite_cb=elite_cb,
            checkpoint_dir=checkpoint_dir, resume=resume,
            val_future_ret=val_future_ret_train,
            resume_scope=resume_scope, exposure_proxies=exposure_proxies,
        )
        engine = isl_engine
    else:
        engine = AlphaEngine(rl_cfg)
        result = engine.train(
            feat_tensor, future_ret_train, rebal_period=rebal_period,
            progress_cb=progress_cb, restart_cb=restart_cb, elite_cb=elite_cb,
            checkpoint_dir=checkpoint_dir, resume=resume,
            val_future_ret=val_future_ret_train,
            resume_scope=resume_scope, exposure_proxies=exposure_proxies,
            # 只读诊断回调 (精英池多样性审计); 多岛路径暂不支持
            diag_cb=diag_cb, diag_interval=diag_interval,
            # 临时因子库 (本次大挖掘内前几次子挖掘的交付因子), 空列表时行为不变
            lib_tensors=lib_tensors,
        )

    # ============ 6. 收集候选公式 ============
    # 单岛: 从 engine._elite_pool + best 收集; 多岛: 从 island 汇总
    if n_islands > 1:
        candidates_raw = engine.collect_candidates(max_count=return_candidates * 5)
    else:
        candidates_raw = []
        if engine.best_formula:
            candidates_raw.append(engine.best_formula)
        for score, counter, fml, birth in sorted(engine._elite_pool, key=lambda x: x[0], reverse=True):
            candidates_raw.append(fml)

    # 去重 + 解码为表达式
    seen = set()
    exprs = []
    for fml in candidates_raw:
        key = tuple(fml)
        if key in seen:
            continue
        seen.add(key)
        expr = _decode_formula(fml)
        if expr:
            exprs.append(expr)

    # ============ 7. 收尾筛选管线 (复用本系统 oos/WF/permutation/dedup) ============
    # prices_panel: {code: 日K DataFrame} 供 oos_recheck/dedup_by_corr 使用
    prices_panel = {c: panel[c] for c in codes}
    # 测试段起点沿用上面的切分 (test_ratio 决定), 不再按比例二次计算
    # test_ratio = 0 时没有测试段: 收尾 OOS 复核整体跳过, 只保留训练与候选组装。
    has_test = test_ratio > 0 and test_start_idx < n
    if has_test:
        test_start = str(dates[test_start_idx])
    else:
        test_start = str(dates[-1])
    # 收尾复核的求值起点: 向前多取 EVAL_PRE_WARMUP 个交易日, 让表达式在切片上也能预热。
    # 真正参与 IC 的仍只有 [test_start, 末尾] —— 多出来的天数通过 min_warmup 丢弃。
    eval_start_idx = max(0, test_start_idx - EVAL_PRE_WARMUP)
    eval_start = str(dates[eval_start_idx])
    oos_warmup = test_start_idx - eval_start_idx

    oos_list = []
    split_list = []
    perm_list = []
    dedup_report = None
    candidates = []
    n_flat_candidates = 0

    if exprs:
        # 收尾各步的候选取样范围必须与 7.4 组装候选表时一致 (同为 exprs[:n_eval])。
        # 否则排名靠后的候选会"没被复核却显示未通过" —— 把"未评估"伪装成"没通过"。
        # 2026-10-19: 原来三处硬编码 *3 而组装用 *5, 前 9~14 条候选因此漏评, 现统一到此常量。
        n_eval = return_candidates * 5

        # 7.1 测试段 OOS 复核 (test_ratio=0 时没有测试段, 整段跳过)
        if has_test:
            try:
                from lib.factor_screening import oos_recheck
                from lib.factor_evaluator import get_pool_stocks
                oos_list = oos_recheck(
                    exprs[:n_eval], panel, prices_panel,
                    eval_start, str(dates[-1]),
                    rebal_period=rebal_period, min_warmup=oos_warmup,
                    min_test_t=min_test_t,
                    use_gpu=use_gpu, fitness_mode=fitness_mode)
            except Exception:
                oos_list = []

        # 7.2 测试段内分段一致性 (2026-10-19, 取代原来的"全域 Walk-Forward")
        # 原做法用 walk_forward_recheck 在**整个研究区间**上切折, 但 RL 的训练与冠军选择
        # 已经用过其中约 2/3 的日子 -> 对 RL 而言那不是样本外; 且那个函数沿用 GP 语义的
        # "每段丢前 70%", 每折最终只剩 2 个 IC 观测。
        # 现改为只在**测试段内部**(唯一真样本外)切 n_windows 个连续、互不重叠的窗口,
        # 逐窗口整段算 IC, 看各窗口是否同号。不做逐段硬门槛: 55 天窗口只有 10 个 IC 观测
        # (SE≈0.041 > 门槛 0.03), 判不出显著性; 主判据仍是 7.1 的整段 OOS。
        # 2026-10-20: 窗口数按"约 20 个交易日一窗"自适应 (2~6 窗), 让 1 个月的短测试段
        # 也能切成 2 窗看方向, 6 个月则切成 5 窗, 比固定 2 窗更有诊断力。
        if has_test:
            test_days_actual = n - test_start_idx
            # 每窗长度 = 持仓期 (1 个独立观测), 1 个月可切 4 窗
            _win = max(int(rebal_period), 5)
            n_split = max(0, min(10, test_days_actual // _win))
            try:
                from lib.factor_screening import test_segment_split_recheck
                split_list = test_segment_split_recheck(
                    exprs[:n_eval], panel, prices_panel,
                    test_start, str(dates[-1]),
                    n_windows=max(1, n_split), rebal_period=rebal_period, min_warmup=0,
                    pre_warmup_days=EVAL_PRE_WARMUP,
                    min_window_days=_win,
                    use_gpu=use_gpu, fitness_mode=fitness_mode) if n_split >= 1 else []
            except Exception:
                split_list = []

        # 7.3 置换显著性检验
        if perm_n > 0:
            try:
                from lib.factor_screening import permutation_significance
                perm_list = permutation_significance(
                    exprs[:n_eval], panel, prices_panel,
                    str(dates[0]), str(dates[-1]), n_perm=perm_n,
                    rebal_period=rebal_period, use_gpu=use_gpu,
                    fitness_mode=fitness_mode)
            except Exception:
                perm_list = []

        # 7.4 组装候选 (先算训练段 RankIC 排序)
        try:
            from lib.factor_rl.backtest import mean_rank_ic
            from lib.factor_engine import evaluate_expression
            temp_candidates = []
            n_flat = 0
            for expr in exprs[:n_eval]:
                try:
                    fv = evaluate_expression(expr, train_panel)
                    fv_t = torch.tensor(fv.reindex(train_dates_all).values.T, dtype=torch.float32)
                    # 7.4a 截面恒定硬过滤 (2026-10-20):
                    # 逐日截面标准差恒为 0 的公式没有任何横截面区分度, 却可能因为
                    # 下游求值异常/常数化而以"test_rank_ic=None"混进候选表
                    # (实测: 军工电子 seed 2024 曾输出 10 条恒零公式)。
                    # 这里用"可用横截面日占比"判定, 只做一次向量化统计, 不进训练循环。
                    _valid = ~torch.isnan(fv_t)
                    _cnt = _valid.sum(dim=0).float()
                    _mu = torch.where(_valid, fv_t, torch.zeros_like(fv_t)).sum(dim=0) \
                        / _cnt.clamp_min(1.0)
                    _dev = torch.where(_valid, fv_t - _mu, torch.zeros_like(fv_t))
                    _sd = (_dev * _dev).sum(dim=0).div(_cnt.clamp_min(1.0)).sqrt()
                    _usable = ((_cnt >= 5) & (_sd > 1e-8)).float().mean().item()
                    if _usable < 0.3:
                        n_flat += 1
                        continue
                    # 与训练同一密度门槛口径, 稀疏候选在此同样被拦 (rank_ic 记 0)
                    ic_res = mean_rank_ic(
                        fv_t, future_ret, rebal_period,
                        min_daily_obs=rl_cfg["min_daily_obs"],
                        min_daily_frac=rl_cfg["min_daily_frac"],
                        min_valid_days=rl_cfg["min_valid_days"],
                        min_valid_days_frac=rl_cfg["min_valid_days_frac"])
                    # 测试段四分量 (与训练同一套奖励定义): 不只报 IC, 还要看 ICIR/分层/价差
                    # 是否同时成立 —— 四目标里只有 IC 达标、其他塌掉, 说明因子形状有问题。
                    test_parts = None
                    if has_test:
                        try:
                            from .backtest import RLBacktest as _RLBT
                            fv_all = evaluate_expression(expr, panel)
                            f_test = fv_all.reindex(index=test_dates, columns=codes).values.T
                            ret_test = _build_future_returns(
                                {c: panel[c].reindex(test_dates) for c in codes},
                                codes, test_dates, rebal_period)
                            _bt = _RLBT(
                                min_daily_obs=rl_cfg["min_daily_obs"],
                                min_daily_frac=rl_cfg["min_daily_frac"],
                                min_valid_days=rl_cfg["min_valid_days"],
                                min_valid_days_frac=rl_cfg["min_valid_days_frac"])
                            _r = _bt.evaluate(
                                torch.tensor(f_test, dtype=torch.float32),
                                ret_test, len(expr), rebal_period)
                            test_parts = {
                                "rank_ic": _r["rank_ic_mean"],
                                "rank_ic_ir": _r["rank_ic_ir"],
                                "layered": _r["layered"],
                                "spread": _r["spread"],
                                # 多头腿: 顶层 - 全池均值 (A 股只能做多, 判据用它而不是 spread)
                                "long_excess": _r["long_excess"],
                                "layers_eff": _r["layers_eff"],
                                "degenerate": bool(_r["degenerate"]),
                            }
                        except Exception:
                            test_parts = None
                    # 汇总 OOS / 测试段分段一致性 / permutation 结果
                    oos_info = next((o for o in oos_list if o.get("expr") == expr), {})
                    split_info = next((w for w in split_list if w.get("expr") == expr), {})
                    perm_info = next((p for p in perm_list if p.get("expr") == expr), {})
                    temp_candidates.append({
                        "expr": expr,
                        "rank_ic": ic_res["rank_ic_mean"],
                        "rank_ic_ir": ic_res["rank_ic_ir"],
                        "direction": 1 if ic_res["rank_ic_mean"] >= 0 else -1,
                        "test_rank_ic": oos_info.get("test_rank_ic"),
                        "test_rank_ic_ir": oos_info.get("test_rank_ic_ir"),
                        "test_ic_positive_ratio": oos_info.get("test_ic_positive_ratio"),
                        "test_n_obs": oos_info.get("test_n_obs"),
                        "test_t": oos_info.get("test_t"),
                        "oos_evaluable": bool(oos_info.get("oos_evaluable", False)),
                        "oos_ok": bool(oos_info.get("oos_ok", False)),
                        "test_components": test_parts,
                        "split_fold_ics": split_info.get("split_fold_ics"),
                        "split_mean_ic": split_info.get("split_mean_ic"),
                        "split_same_sign_ratio": split_info.get("split_same_sign_ratio"),
                        "split_n_windows": split_info.get("split_n_windows", 0),
                        "split_window_days": split_info.get("split_window_days"),
                        "p_value": perm_info.get("p_value"),
                        "significant": bool(perm_info.get("significant", False)),
                    })
                except Exception:
                    continue
            candidates = temp_candidates
            n_flat_candidates = n_flat
            if n_flat:
                print(f"[RL][候选] 截面恒定/不可用公式剔除 {n_flat} 条 (不进候选表)",
                      flush=True)
        except Exception:
            candidates = []

        # 7.5 去冗余 (dedup_by_corr)
        if candidates:
            try:
                from lib.factor_screening import dedup_by_corr
                # 为 dedup 准备基本指标 (每候选需 ic_metric 字段)
                for c in candidates:
                    c["rank_ic_mean"] = c["rank_ic"]
                kept, dedup_report = dedup_by_corr(
                    candidates, panel, prices_panel,
                    rebal_period=rebal_period, min_warmup=60,
                    corr_thresh=corr_thresh, ic_metric="rank_ic_mean")
                candidates = kept
            except Exception:
                dedup_report = None

    # 按 RankIC 排序, 取 Top-N
    candidates.sort(key=lambda x: abs(x["rank_ic"] or 0), reverse=True)
    candidates = candidates[:return_candidates]

    # 组合评估: 前几轮交付因子(可选) + 本轮交付, 在测试段上截面秩等权合成的表现。
    # 多轮的价值主要体现在组合的下限, 单看每轮的单因子 IC 会误判 (见路线文档 9.78)。
    combo_eval = None
    _lib = [x for x in (body.get("_combo_lib") or [])
            if isinstance(x, dict) and isinstance(x.get("expr"), str) and x["expr"].strip()]
    if has_test and candidates:
        try:
            _prev = [(x["expr"], 1 if float(x.get("train_ic") or 0) >= 0 else -1) for x in _lib]
            _top = (candidates[0]["expr"], candidates[0].get("direction", 1))
            _c_all, _r_all = _combo_metrics(_prev + [_top], panel, codes, test_dates, rebal_period)
            combo_eval = {"n_prev": len(_prev), "n_total": len(_prev) + 1,
                          "combo_ic": _c_all, "combo_icir": _r_all}
            if _prev:
                _c_p, _r_p = _combo_metrics(_prev, panel, codes, test_dates, rebal_period)
                combo_eval["prev_ic"] = _c_p
                combo_eval["prev_icir"] = _r_p
        except Exception as _e:
            print(f"[RL][组合评估] 跳过: {type(_e).__name__}: {_e}", flush=True)

    return {
        "candidates": candidates,
        "training_history": result["training_history"],
        "pool_div": result.get("pool_div"),
        "combo_eval": combo_eval,
        "best": {
            "score": result["best_score"],
            "formula": _decode_formula(result["best_formula"]) if result.get("best_formula") else "",
        },
        "best_score": result["best_score"],
        "elite_pool_size": result["elite_pool_size"],
        "restart_count": result["restart_count"],
        "n_islands": n_islands,
        "n_stocks": len(codes),
        "n_dates": len(dates),
        "vocab_size": FORMULA_VOCAB.size,
        "feature_count": FORMULA_VOCAB.feature_count,
        "operator_count": len(FORMULA_VOCAB.operator_names),
        "migration_events": result.get("migration_events", []),
        "dedup_report": dedup_report,
        "use_batch_vm": use_batch_vm,
        # 阶段 4.3a/4.3b: 只读口径信息 (不参与训练/奖励)
        "label_tradability": label_tradability,
        "pool_bias": {"selection": _pool_selection, "note": _pool_note},
        # 板块中性化口径 (关闭时只有 industry_neutral=False)
        "industry_neutral_meta": neutral_meta,
        # 收尾硬过滤: 被剔除的"截面恒定/不可用"公式条数
        "n_flat_candidates": n_flat_candidates,
        # 时间切分口径 (测试段长度可配)
        "split": {
            "train_ratio": train_ratio, "val_ratio": val_ratio, "test_ratio": test_ratio,
            "n_train": len(train_dates), "n_val": len(val_dates),
            "n_test": len(test_dates),
        },
    }


def run_rl_pipeline(body: dict, progress_cb=None, restart_cb=None, elite_cb=None,
                    diag_cb=None, diag_interval: int = 50):
    """RL 因子挖掘主流程 (支持"一次大挖掘内的多次顺序子挖掘")

    参数 (在单次挖掘的参数之上新增):
      subruns:       子挖掘次数 K (默认 1 = 与旧行为完全一致)
      subrun_steps:  每轮步数 (0 = train_steps // K)
      library_max:   临时因子库上限 (默认 6)
      residual_target: 第 2 轮起是否在"正交残差"目标上挖掘 (默认关)
      library_exprs: 外部种子库 (由本函数在轮次之间维护, 调用方通常不传)

    为什么在 pipeline 层做: Web 路由只调用一次 run_rl_pipeline, 子挖掘的串行与
    库传递若留在脚本里, 页面就无法使用。此处下沉后, 路由无需改动。

    串行性: K 轮严格顺序执行, 第 i 轮的库 = 前 i-1 轮交付的因子, 不存在并发。
    第 1 轮库为空 -> 目标与单次挖掘完全相同 (保证"无损")。
    """
    k = max(1, int(body.get("subruns", 1) or 1))
    if k <= 1:
        return _run_rl_pipeline_once(
            body, progress_cb=progress_cb, restart_cb=restart_cb,
            elite_cb=elite_cb, diag_cb=diag_cb, diag_interval=diag_interval)

    base_steps = int(body.get("train_steps", 500) or 500)
    per = int(body.get("subrun_steps", 0) or 0) or max(20, base_steps // k)
    cap = max(1, int(body.get("library_max", 6) or 6))
    seed0 = int(body.get("random_state", 42) or 42)
    rc = int(body.get("return_candidates", 20) or 20)

    # 种子库条目 pin=True: 它们没有训练段 IC (记 0.0), 若参与按 |IC| 截断会被最先挤掉。
    # 截断只作用于内生条目, 种子始终保留 (见下方 library 重组)。
    library = [{"expr": e, "train_ic": 0.0, "pinned": True}
               for e in (body.get("library_exprs") or []) if isinstance(e, str) and e.strip()]
    subs, merged = [], []
    last = None
    for i in range(k):
        body_i = dict(body)
        body_i["train_steps"] = per
        # 每轮独立的随机轨迹, 否则后几轮只是重复同一条路径
        body_i["random_state"] = seed0 + 1000 * i
        body_i["library_exprs"] = [x["expr"] for x in library]
        # 组合评估用: 前几轮交付因子 (含方向所需的 train_ic)
        body_i["_combo_lib"] = [dict(x) for x in library]

        def _pcb(step, stats, _i=i):
            if progress_cb:
                progress_cb(step, {**stats, "subrun": _i + 1, "n_subruns": k,
                                   "subrun_steps": per})

        res = _run_rl_pipeline_once(
            body_i, progress_cb=_pcb, restart_cb=restart_cb, elite_cb=elite_cb,
            diag_cb=diag_cb, diag_interval=diag_interval)

        cands = res.get("candidates") or []
        top = cands[0] if cands else {}
        expr = top.get("expr") or ""
        subs.append({
            "subrun": i + 1, "steps": per, "seed": body_i["random_state"],
            "library_size": len(library), "expr": expr,
            "train_ic": top.get("rank_ic"),
            "test_ic": top.get("test_rank_ic"),
            "best_score": res.get("best_score"),
            "pool_div": res.get("pool_div"),
            "combo_eval": res.get("combo_eval"),
        })
        for c in cands:
            c = dict(c)
            c["subrun"] = i + 1
            merged.append(c)
        if expr:
            library.append({"expr": expr,
                            "train_ic": float(top.get("rank_ic") or 0.0)})
            # 种子固定保留, 只有内生条目按 |训练IC| 竞争剩余名额
            _pinned = [x for x in library if x.get("pinned")]
            _own = sorted([x for x in library if not x.get("pinned")],
                          key=lambda x: -abs(x["train_ic"]))
            library = _pinned + _own[:max(0, cap - len(_pinned))]
        last = res

    out = dict(last or {})
    merged.sort(key=lambda c: abs(c.get("rank_ic") or 0), reverse=True)
    out["candidates"] = merged[:rc]
    out["subruns"] = subs
    out["library"] = library
    out["n_subruns"] = k
    out["library_max"] = cap
    return out
