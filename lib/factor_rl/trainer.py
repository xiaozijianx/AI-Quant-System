# -*- coding: utf-8 -*-
"""
lib/factor_rl/trainer.py -- AlphaEngine 训练循环 (深度复刻 AlphaMaster model_core/engine.py)

Part A~G 全流程:
  A: 采样 n_new 条新公式 (ConstrainedSampler 约束自回归采样)
  B: 从 Elite Pool 按得分加权采样 n_elite 条历史最优公式 (回放)
  C: 全部公式 -> StackVM 执行 -> RLBacktest 多目标评分
  D: REINFORCE 策略梯度更新 (loss = -log_prob*advantage - entropy_coeff*entropy)
  E: 日志/训练历史/checkpoint 保存
  F: 迁移 hook (Island 模式, 默认单岛关闭)
  G: 熵坍塌检测 -> 重启 (best snapshot 恢复 + 噪声扰动)

数据/评价适配: 本系统为股票池 + 截面 RankIC 系 (见 backtest.py)。
"""
from __future__ import annotations

import copy
import math
import os
import random
import heapq
from concurrent.futures import ThreadPoolExecutor
import numpy as np
import torch
from torch.distributions import Categorical

from .vocab import FORMULA_VOCAB, VOCAB_VERSION
from .alphagpt import AlphaGPT, NewtonSchulzLowRankDecay, StableRankMonitor
from .vm import StackVM
from .sampler import ConstrainedSampler
from .backtest import RLBacktest


class AlphaEngine:
    def __init__(self, config=None):
        self.cfg = config or {}
        # 训练设备：默认 CPU；use_gpu=true 且 CUDA 可用时使用 GPU
        self.device = torch.device(self.cfg.get("device") or (
            "cuda" if self.cfg.get("use_gpu") and torch.cuda.is_available() else "cpu"
        ))
        # 批量执行（BatchStackVM）：固定走 CPU。
        # 实测 GPU 批量执行比 CPU 慢约 7 倍（小张量 + 逐 token Python 调度），
        # 与 AlphaMaster 原版“小张量下 GPU 反而慢”的结论一致，故不提供 GPU 批量。
        self.use_batch_vm = bool(self.cfg.get("use_batch_vm", False))
        self.batch_device = torch.device("cpu")
        self.batch_vm = None

        # 超参数
        self.batch_size = int(self.cfg.get("batch_size", 192))
        self.train_steps = int(self.cfg.get("train_steps", 2000))
        self.max_formula_len = int(self.cfg.get("max_formula_len", 8))
        self.lr = float(self.cfg.get("lr", 1e-3))
        self.entropy_coeff_max = float(self.cfg.get("entropy_coeff_max", 1.0))
        self.entropy_coeff_power = float(self.cfg.get("entropy_coeff_power", 1.0))
        self.entropy_collapse_thresh = float(self.cfg.get(
            "entropy_collapse_thresh", 0.15 * math.log(FORMULA_VOCAB.size)))
        self.entropy_collapse_steps = int(self.cfg.get("entropy_collapse_steps", 20))
        self.entropy_floor = bool(self.cfg.get("entropy_floor", True))
        self.entropy_floor_thresh = float(self.cfg.get("entropy_floor_thresh", 1.0))
        self.entropy_floor_lambda = float(self.cfg.get("entropy_floor_lambda", 5.0))
        self.max_restarts = int(self.cfg.get("max_restarts", 10))
        self.restart_noise = float(self.cfg.get("restart_noise", 0.25))
        self.full_reset_every = int(self.cfg.get("full_reset_every", 3))
        self.partial_reset_layers = tuple(self.cfg.get(
            "partial_reset_layers", ("ln_f", "mtp_head", "blocks", "token_emb")))
        self.adaptive_noise = bool(self.cfg.get("adaptive_noise", True))
        self.noise_min = float(self.cfg.get("noise_min", 0.15))
        self.noise_max = float(self.cfg.get("noise_max", 0.60))
        self.noise_boost_factor = float(self.cfg.get("noise_boost_factor", 2.0))
        self.stagnation_window = int(self.cfg.get("stagnation_window", 500))

        self.elite_pool_size = int(self.cfg.get("elite_pool_size", 60))
        self.elite_replay_frac = float(self.cfg.get("elite_replay_frac", 0.25))
        self.elite_reward_scale = float(self.cfg.get("elite_reward_scale", 1.2))
        self.elite_decay = bool(self.cfg.get("elite_decay", True))
        self.elite_decay_half_life = int(self.cfg.get("elite_decay_half_life", 300))

        self.reward_ema_baseline = bool(self.cfg.get("reward_ema_baseline", True))
        self.reward_ema_decay = float(self.cfg.get("reward_ema_decay", 0.95))
        self.reward_ema_warmup = int(self.cfg.get("reward_ema_warmup", 10))

        self.use_lord = bool(self.cfg.get("use_lord", True))
        self.checkpoint_interval = int(self.cfg.get("checkpoint_interval", 20))
        # walk-forward 折数: 必须 >= 2。旧实现 `or 4` 会把传 0 静默改成 4 (配置陷阱);
        # 移除"降级 OOS 门控"(阶段 2.2) 后, n_folds<2 等于冠军选择没有任何 OOS 保护,
        # 故直接拒绝而不是兜底 (pipeline 侧也有同样校验, 此处是引擎侧的最后一道)。
        self.n_folds = int(self.cfg.get("n_folds", 5))
        if self.n_folds < 2:
            raise ValueError(
                f"n_folds 必须 >= 2 (当前 {self.n_folds}); 关闭折叠会让冠军选择失去 OOS 门控")
        self.wf_gap = int(self.cfg.get("wf_gap", 20) or 20)
        # 验证段长度 (交易日, 0=沿用原版"验证段=训练块长度"): 设短可提高训练覆盖率,
        # 代价是每折选型样本变少。见 backtest.build_walk_forward_folds 的 val_days。
        self.wf_val_days = int(self.cfg.get("wf_val_days", 0) or 0)
        # 天级时间衰减半衰期 (交易日, 0=关闭): 训练段逐日按 0.5^(age/hl) 加权,
        # age = (数据末端 - 该日), 越靠近当前权重越高。验证段不加权 (选型口径不变)。
        self.sample_halflife_days = float(self.cfg.get("sample_halflife_days", 0.0) or 0.0)
        self._dw_cache = None
        # 临时因子库张量 (本次大挖掘前几次子挖掘的交付因子); 由 train() 注入
        self._lib_tensors = None
        # 多样性库的"本轮"部分: 从 factor_pool 取前 K 条并入对照 (0=只用跨子挖掘库)。
        # 跨子挖掘库只能约束"不同次挖掘之间"的重复; 同一次挖掘内策略围绕同一个模板
        # 改叶子产生的大量变体, 彼此 R² 常在 0.3~0.7, 旧机制拦不住。
        self.diversity_pool_top = int(self.cfg.get("diversity_pool_top", 0) or 0)
        # 库刷新周期 (步): 太短会让 advantage 的基准随库抖动 (同一条候选这一步被罚、
        # 下一步不被罚), 太长则惩罚对象滞后。25 步约覆盖 1600 条候选。
        self.diversity_refresh_steps = int(self.cfg.get("diversity_refresh_steps", 25) or 25)
        self._div_lib_packs = []
        self._div_cross = []      # 跨子挖掘库的秩缓存
        self._div_intra = []      # 本轮因子池: [(token 元组, 秩缓存)]
        self._div_intra_n = 0
        # 因子池成员的 token (按池内 counter 索引): 用于"不惩罚候选自己"
        self._pool_tokens = {}
        self.random_state = int(self.cfg.get("random_state", 42))

        # 3B-6 暴露惩罚 (默认关, 便于对照实验): 把市值/波动/动量/流动性代理预置进
        # factor_pool, 复用既有 corr penalty 机制给"风格暴露型候选"打折;
        # 不改因子值, 因此不破坏入库口径 (与中性化的取舍见路线文档 3B.1)。
        self.exposure_penalty = bool(self.cfg.get("exposure_penalty", False))
        # 暴露阈值独立于 corr_thresh: 0.85 是"因子间重复"语义; 实测 65 个技术特征与
        # 6 条 Barra 价量风格的逐日截面 |corr| 上限 0.292、联合 R² 上限 0.384
        # -> 默认 0.5 = "单一风格解释 25% 以上截面方差"
        self.exposure_thresh = float(self.cfg.get("exposure_thresh", 0.5))
        self.exposure_pool = []
        # 近期加权半衰期 (交易日, 0=关闭): 按下标时间距离给各折奖励做指数衰减,
        # 让靠近当前的训练块权重更高。关闭时与原来的"等权平均"完全一致。
        self.reward_recency_halflife = float(
            self.cfg.get("reward_recency_halflife", 0.0) or 0.0)
        # 末折全量进梯度 (默认关): 在既有折之后追加一折 train=[0, T-持有期)、val=[]，
        # 该折只进奖励梯度、不参与验证与冠军选择。用于解决"walk-forward 布局下
        # 最近约 5 个月只做验证、从不进梯度"的结构缺口。关闭时与原来完全一致。
        self.extra_full_fold = bool(self.cfg.get("extra_full_fold", False))
        # 附加折的覆盖口径 (仅 extra_full_fold 打开时生效):
        #   tail   = 只覆盖原验证段 (末折训练块之后 ~ 数据末端), 尾部权重最大 (约 1/N)
        #   extend = 从原末折训练块起点覆盖到数据末端 (原末折保留, 其验证段仍选冠军)
        #   full   = 全历史再拟合一遍 (尾部权重被稀释, 约 尾部占比/N)
        self.extra_fold_mode = str(self.cfg.get("extra_fold_mode", "full") or "full").lower()

        # 板块中性化 (可选, 默认关): neutral_gid 为 [N] 组号, 与股票池行一一对应。
        # 由 pipeline 按板块成分构建后注入; 关闭时为 None, 行为与原来完全一致。
        self.neutral_gid = self.cfg.get("neutral_gid")
        self.neutral_n_groups = int(self.cfg.get("neutral_n_groups", 0) or 0)
        self.neutral_n_eff = self.cfg.get("neutral_n_eff")

        # 并行公式评估：原版实测并行反而更慢（+55%~69%）故设为 False；
        # 本系统复测同样更慢（8 线程 1378ms vs 串行 1294ms），保持一致默认关闭。
        self.parallel_eval = bool(self.cfg.get("parallel_eval", False))
        self.eval_workers = int(self.cfg.get("eval_workers", min(os.cpu_count() or 4, 8)))
        self._eval_pool = None
        self._eval_workers = 1

        # 奖励
        self.bt = RLBacktest(
            ic_weight=float(self.cfg.get("reward_ic_weight", 1.0)),
            ir_weight=float(self.cfg.get("reward_ir_weight", 0.3)),
            layered_weight=float(self.cfg.get("reward_layered_weight", 0.6)),
            spread_weight=float(self.cfg.get("reward_spread_weight", 0.5)),
            # 相关性惩罚阈值: 必须把前端值传进来, 否则奖励侧会一直用 RLBacktest 的内置默认 0.85,
            # 而前端调 corr_thresh 只影响收尾 dedup_by_corr -> 两侧口径分叉 (修复 2026-10-15)
            # 默认 0.85 对齐原版 CORR_THRESHOLD (2026-10-19, 3C 回标定; pipeline 同步)
            corr_thresh=float(self.cfg.get("corr_thresh", 0.85)),
            # 样本密度门槛 (与 GPU 挖掘侧同判据/同默认值)
            min_daily_obs=int(self.cfg.get("min_daily_obs", 5)),
            min_daily_frac=float(self.cfg.get("min_daily_frac", 0.3)),
            min_valid_days=int(self.cfg.get("min_valid_days", 20)),
            min_valid_days_frac=float(self.cfg.get("min_valid_days_frac", 0.2)),
            # 板块中性化: 组号张量在 train() 里随设备搬运后再同步给 bt
            neutral_gid=self.neutral_gid,
            neutral_n_groups=self.neutral_n_groups,
            neutral_n_eff=self.neutral_n_eff,
            # 多样性惩罚 (默认关): 候选被"本次大挖掘临时库"解释的 R² 超过 tau 时折算奖励与验证分
            diversity_tau=float(self.cfg.get("diversity_tau", 0.0)),
            diversity_lambda=float(self.cfg.get("diversity_lambda", 0.0)),
            # 多头口径 (默认关): 第 4 分量由"多空价差"换成"顶层 - 全池均值"的超额。
            # A 股只能做多, 而实测多空价差里约 68% 来自空头腿 (9.84), 打开后不再为空头付钱。
            long_only=bool(self.cfg.get("reward_long_only", False)),
        )

        # 模型
        self.model = AlphaGPT().to(self.device)
        self.opt = torch.optim.AdamW(self.model.parameters(), lr=self.lr)
        self.lord_opt = NewtonSchulzLowRankDecay(
            self.model.named_parameters(), decay_rate=1e-3, num_iterations=5,
            target_keywords=["attention", "qk_norm"])
        self.rank_monitor = StableRankMonitor(self.model)

        # 执行器 / 采样器
        self.vm = StackVM()
        self.sampler = ConstrainedSampler(
            FORMULA_VOCAB.size, FORMULA_VOCAB.operator_offset,
            self.vm.arity_map, self.vm.positive_only_ids)

        # 批量评估器（可选）：BatchStackVM + 与 StackVM 逐位一致的批量输出标准化
        if self.use_batch_vm:
            from .batch_vm import BatchStackVM
            self.batch_vm = BatchStackVM()

        # 并行评估线程池
        self._init_parallel_eval()

        # 状态
        self.best_score = -float("inf")
        self.best_formula = None
        self._best_snapshot = None
        self._elite_pool = []  # (val_score, counter, formula_tokens, birth_step)
        self._elite_counter = 0
        self.factor_pool = []  # (val_score, counter, factor_tensor)
        self._factor_pool_counter = 0
        self._reward_ema = None
        self._ema_step = 0
        self.restart_count = 0
        self.low_entropy_streak = 0
        self.stagnation_steps = 0
        self._last_best = -float("inf")
        self.training_history = []
        self._ckpt_hyperparams = None
        self._resume_scope = None

    # ============================================================
    # 近期加权: 按下标时间距离给各折奖励做指数衰减
    #   halflife<=0 时返回 None -> 调用方走原来的等权平均, 行为完全不变。
    #   权重按"训练块末端到数据末端的距离"计算, 与折的生成方式无关。
    # ============================================================
    def _refresh_div_library(self):
        """重建多样性库的秩缓存: 跨子挖掘库 + 本轮因子池 top-K

        K 的作用不是"抓得更全"(库里只要有一条同源成员, R² 就会抬起来), 而是把
        "本轮的主流方向"也纳入对照, 同时控制每次调用的矩阵宽度与缓存重建成本。
        入池去重: 与已选成员 R²>0.9 视为同一条, 跳过 —— 否则 top-K 会退化成同一
        模板的多份拷贝, 多样性压力直接失效。
        两侧统一走 bt.neutralize: 候选是未中性化的原始张量, 而 factor_pool 存的是
        中性化后的版本 (供 corr 惩罚用), 不在同一口径下比较会把"中性化差异"当成
        "因子差异"。未启用中性化时 neutralize 原样返回, 无额外开销。
        """
        if self.bt.diversity_lambda <= 0 or self.bt.diversity_tau <= 0:
            return
        from .backtest import rank_pack, _pooled_r2_ranked
        packs = [rank_pack(self.bt.neutralize(t))
                 for t in (getattr(self, "_lib_tensors", None) or [])]
        intra = []
        k = max(0, self.diversity_pool_top)
        if k > 0 and self.factor_pool:
            for _score, _cnt, f in sorted(self.factor_pool, key=lambda x: x[0], reverse=True):
                if len(intra) >= k:
                    break
                fz = self.bt.neutralize(f)
                if any(_pooled_r2_ranked(fz, [p]) > 0.9 for _, p in intra):
                    continue
                intra.append((self._pool_tokens.get(_cnt), rank_pack(fz)))
        self._div_cross = packs
        self._div_intra = intra
        self._div_lib_packs = packs + [p for _, p in intra]
        self._div_intra_n = len(intra)

    def _apply_diversity(self, factor_tensor, rw, vw, tokens=None):
        """公式级多样性折算: 用全训练轴的 R² 同时折算训练分与验证分。

        放在聚合处而不是逐折, 是因为折内样本短(约100天)时 R² 噪声大;
        全轴(约480天)上的 R² 更接近实测的因子间解释度。
        库由 _refresh_div_library 维护 (跨子挖掘 + 本轮因子池 top-K), 这里只做查表;
        每次调用的 R² 都累积到 self._div_stats, 训练结束打印分布, 用来判断
        惩罚阈值是否真的被触发 (此前只看第一条候选, 无代表性)。

        tokens: 候选自身的 token 序列。库里的本轮成员若是同一条公式 (精英回放
        会原样重评), 必须从解释变量里剔除 —— 否则它对自己的 R²=1, 会被判为
        "完全重复"而归零, 等于把已找到的最好因子从梯度里删掉。
        """
        if self.bt.diversity_lambda <= 0 or self.bt.diversity_tau <= 0:
            return rw, vw
        key = tuple(tokens) if tokens is not None else None
        libs = self._div_cross + [p for t, p in self._div_intra if t != key]
        if not libs:
            return rw, vw
        try:
            from .backtest import _pooled_r2_ranked
            _r2 = _pooled_r2_ranked(self.bt.neutralize(factor_tensor), libs)
            _m = self.bt.diversity_mult(_r2)
            self._div_stats.append(_r2)
            return rw * _m, vw * _m
        except Exception as _e:
            if not getattr(self, "_div_dbg3", False):
                self._div_dbg3 = True
                print(f"[RL][多样性] 折算失败: {type(_e).__name__}: {_e}", flush=True)
            return rw, vw

    def _pool_div_stats(self, n=5):
        """本轮因子池前 N 条的两两截面相关均值 (多样性机制的直接作用对象)

        交付前还有一层 dedup_by_corr(0.85), 会把候选压到 1~2 条, 从交付结果看不出
        训练期间的多样性压力; 这里单独量"机制到底把它推向多分散", 与交付结果无关。
        池成员统一走 bt.neutralize, 与 _refresh_div_library 同口径。
        """
        from .backtest import rank_pack, mean_daily_corr_ranked
        top = sorted(self.factor_pool, key=lambda x: x[0], reverse=True)[:max(2, int(n))]
        if len(top) < 2:
            return None
        packs = [rank_pack(self.bt.neutralize(f)) for _, _, f in top]
        cs = []
        for i in range(len(packs)):
            for j in range(i + 1, len(packs)):
                v = mean_daily_corr_ranked(packs[i], packs[j])
                if v is not None:
                    cs.append(v)
        if not cs:
            return None
        return {"n": len(packs), "mean_corr": float(np.mean(cs))}

    def _log_diversity_stats(self):
        """训练结束汇总: R² 分布与惩罚触发率 (库为空或未启用时不打印)"""
        if not getattr(self, "_div_stats", None) or not self._div_lib_packs:
            return
        a = np.asarray(self._div_stats, dtype=float)
        n = a.size
        hits = int(np.sum(
            [self.bt.diversity_mult(float(x)) < 1.0 for x in a]))
        print(f"[RL][多样性] 统计: 调用 {n} 次 | 库 {len(self._div_lib_packs)} 条 "
              f"(跨子挖掘 {len(self._div_lib_packs) - self._div_intra_n} + 本轮 "
              f"{self._div_intra_n}) | R² 均值 {a.mean():.4f} "
              f"p50 {np.percentile(a, 50):.4f} p90 {np.percentile(a, 90):.4f} "
              f"p99 {np.percentile(a, 99):.4f} 最大 {a.max():.4f} | "
              f"触发惩罚 {hits} 次 ({hits / max(n, 1):.2%}) | "
              f"tau={self.bt.diversity_tau:g} lambda={self.bt.diversity_lambda:g}",
              flush=True)

    def _day_weights(self, T: int):
        """天级时间衰减权重 (长度 T, 按"距数据末端天数"指数衰减); 关闭时返回 None"""
        hl = float(self.sample_halflife_days or 0.0)
        if hl <= 0 or T <= 1:
            return None
        if self._dw_cache is not None and self._dw_cache[0] == T:
            return self._dw_cache[1]
        age = (float(T) - 1.0) - np.arange(T, dtype=np.float64)
        w = np.power(0.5, np.maximum(age, 0.0) / hl)
        self._dw_cache = (T, w)
        return w

    def _fold_weights(self, fold_specs, n_days):
        hl = float(self.reward_recency_halflife or 0.0)
        if hl <= 0 or not fold_specs or n_days <= 1:
            return None
        ends = np.array([int(tr[-1]) for tr, _ in fold_specs], dtype=float)
        age = (float(n_days) - 1.0) - ends
        w = np.power(0.5, np.maximum(age, 0.0) / hl)
        s = float(w.sum())
        return w / s if s > 0 else None

    # ============================================================
    # 折得分合成: reward 用全部折 (含"末折全量折"), val_score 只用有验证段的折
    #   末折全量折的 val 为空, evaluate_fold 会把 val_score 回退成 train_score,
    #   若混入平均会污染冠军/精英池排序, 因此这里按验证段是否可用过滤。
    #   无近期加权时退化为等权平均, 与旧行为逐位一致。
    # ============================================================
    def _fold_scores(self, train_scores, val_scores, fold_specs, n_days):
        w = self._fold_weights(fold_specs, n_days) if fold_specs else None
        if w is not None and len(w) != len(train_scores):
            w = None
        rw = float(np.dot(w, train_scores)) if w is not None else float(np.mean(train_scores))
        vidx = [i for i, (_, va) in enumerate(fold_specs or []) if len(va) >= 5]
        if not vidx or len(fold_specs) != len(val_scores):
            return rw, float(np.mean(val_scores))
        vs = [val_scores[i] for i in vidx]
        if w is None:
            return rw, float(np.mean(vs))
        wv = w[vidx]
        s = float(wv.sum())
        return rw, (float(np.dot(wv / s, vs)) if s > 0 else float(np.mean(vs)))

    # ============================================================
    # 重复惩罚 (复刻原版 engine._repetition_penalty: 相邻相同 token 连续段
    # 第 2 个起每个额外重复 +0.3, 同时作用于 reward 与 val_score)
    # ============================================================
    @staticmethod
    def _repetition_penalty(formula) -> float:
        if not formula:
            return 0.0
        penalty, count = 0.0, 1
        for i in range(1, len(formula)):
            if formula[i] == formula[i - 1]:
                count += 1
                if count >= 2:
                    penalty += 0.3
            else:
                count = 1
        return penalty

    # ============================================================
    # Part A: 采样新公式
    # ============================================================
    def _sample_new(self, n_new):
        inp = torch.zeros((n_new, 1), dtype=torch.long, device=self.device)
        stack_depths = torch.zeros(n_new, dtype=torch.long)  # 栈中元素数, 初始 0
        prev_tokens = torch.full((n_new,), -1, dtype=torch.long)
        infected_chain_lens = torch.zeros(n_new, dtype=torch.long)
        lp_all = []
        tok_all = []
        ent_all = []
        for si in range(self.max_formula_len):
            logits, _, _ = self.model(inp)
            logits = self.sampler.apply_mask_to_logits(
                logits, stack_depths, si, self.max_formula_len,
                prev_tokens, infected_chain_lens)
            dist = Categorical(logits=logits)
            a = dist.sample()
            lp_all.append(dist.log_prob(a))
            tok_all.append(a)
            ent_all.append(dist.entropy())
            inp = torch.cat([inp, a.unsqueeze(1)], dim=1)
            # 更新栈深度 / 感染链
            for b in range(n_new):
                tid = int(a[b].item())
                if tid < self.sampler.feat_offset:
                    stack_depths[b] += 1  # 特征压栈
                else:
                    stack_depths[b] += 1 - self.sampler.arity_map[tid]  # 算子弹栈
                infected_chain_lens[b] = self.sampler.update_infection(
                    tid, int(infected_chain_lens[b]))
                prev_tokens[b] = tid
        seqs = torch.stack(tok_all, dim=1)  # [n_new, max_len]
        lp = torch.stack(lp_all, dim=1)     # [n_new, max_len]
        ent = torch.stack(ent_all, dim=1)   # [n_new, max_len]
        return seqs, lp, ent

    # ============================================================
    # Part B: Elite Replay
    # ============================================================
    def _sample_elite(self, n_elite):
        if not self._elite_pool:
            return [], []
        # 计算采样权重: 分数 softmax + 时间衰减
        scores = []
        weights = []
        for val_score, counter, fml, birth in self._elite_pool:
            scores.append(val_score)
            if self.elite_decay:
                age = self._elite_counter - birth
                decay = 0.5 ** (age / self.elite_decay_half_life)
            else:
                decay = 1.0
            weights.append(decay)
        scores = np.array(scores, dtype=float)
        weights = np.array(weights, dtype=float)
        # 非有限分数兜底: 用池内最小有限分替换, 防止 NaN/inf 污染 softmax 概率
        finite = np.isfinite(scores)
        if not finite.all():
            floor = float(np.min(scores[finite])) if finite.any() else 0.0
            scores = np.where(finite, scores, floor)
        # 分数归一化到 [0,1]
        s_min = scores.min()
        s_max = scores.max()
        if s_max - s_min > 1e-8:
            norm_scores = (scores - s_min) / (s_max - s_min)
        else:
            norm_scores = np.ones_like(scores)
        # softmax (温度 0.5), 与原版 AlphaMaster 完全一致: 2.0 ** (norm / temp)。
        # 必须除以 probs 自身的和, 不能加 1e-8 再做分母:
        # 否则 p.sum() 恒偏小 1e-8 量级, 会触发 np.random.choice 抛
        # "probabilities do not sum to 1" (batch=192 下约第 20 步必现)。
        probs = np.power(2.0, np.clip(norm_scores / 0.5, -50.0, 50.0)) * weights
        total = probs.sum()
        if not np.isfinite(total) or total <= 0:
            probs = np.ones_like(probs)
        else:
            probs = probs / total
        # 最终兜底: 概率必须有限、非负
        if not np.isfinite(probs).all() or (probs < 0).any():
            probs = np.ones_like(probs)
            probs = probs / probs.sum()
        # 采样
        idxs = np.random.choice(len(self._elite_pool), size=min(n_elite, len(self._elite_pool)),
                                replace=True, p=probs)
        elite_formulas = [self._elite_pool[i][2] for i in idxs]
        return elite_formulas, idxs

    def _elite_log_prob(self, formulas):
        """对精英公式 teacher-forcing 重算 log_prob"""
        if not formulas:
            return [], []
        n = len(formulas)
        inp = torch.zeros((n, 1), dtype=torch.long, device=self.device)
        lp_all = []
        for si in range(self.max_formula_len):
            logits, _, _ = self.model(inp)
            dist = Categorical(logits=logits)
            # 用真实 token 计算 log_prob
            toks = torch.tensor([f[si] if si < len(f) else 0 for f in formulas],
                                dtype=torch.long, device=self.device)
            lp_all.append(dist.log_prob(toks))
            inp = torch.cat([inp, toks.unsqueeze(1)], dim=1)
        lp = torch.stack(lp_all, dim=1)
        return lp, [f[:self.max_formula_len] for f in formulas]

    # ============================================================
    # 并行公式评估 (复刻原版 ThreadPoolExecutor)
    # ============================================================
    def _init_parallel_eval(self):
        """初始化并行评估线程池"""
        if not self.parallel_eval or self._eval_pool is not None:
            return
        self._eval_workers = max(1, int(self.eval_workers))
        try:
            self._eval_pool = ThreadPoolExecutor(
                max_workers=self._eval_workers,
                thread_name_prefix="rl-eval",
            )
        except Exception:
            self._eval_pool = None
            self._eval_workers = 1

    def _eval_formula_task(self, idx, fml, feat_tensor, future_ret,
                           rebal_period, fold_specs, factor_pool_snapshot):
        """评估单条公式 (线程安全, 只读 self.vm/self.bt, factor_pool 用快照)"""
        with torch.no_grad():
            # 1. StackVM 执行
            res = self.vm.execute(fml, feat_tensor)
            if res is None:
                return idx, -5.0, {"reward": -5.0, "val_score": -5.0, "rank_ic_mean": 0.0,
                                   "rank_ic_ir": 0.0, "layered": 0.0,
                                   "corr_penalty_applied": False, "valid": False}
            # 2. 常数因子拦截
            if res.std() < 1e-4:
                return idx, -2.0, {"reward": -2.0, "val_score": -2.0, "rank_ic_mean": 0.0,
                                   "rank_ic_ir": 0.0, "layered": 0.0,
                                   "corr_penalty_applied": False, "valid": False}
            pool = [p[2] for p in factor_pool_snapshot[-20:]] if factor_pool_snapshot else None
            # 3B-1 覆盖率复核的诊断量 (纯统计, 不进奖励)
            disp = self._dispersion_stats(res)
            if fold_specs:
                # 3a. walk-forward 多折: 训练段得分均值进梯度, 验证段得分均值选冠军
                train_scores, val_scores, ic_scores = [], [], []
                ir_parts, lay_parts, spread_parts = [], [], []
                degenerate = False
                corr_hit = False
                expo_hit = False
                val_unusable = 0
                val_layers = []
                for tr_idx, va_idx in fold_specs:
                    ts_s, vs_s, tic, degen, chit, parts = self.bt.evaluate_fold(
                        res, future_ret, tr_idx, va_idx, len(fml), rebal_period,
                        factor_pool=pool, exposure_pool=self.exposure_pool,
                        exposure_thresh=self.exposure_thresh,
                        day_w=self._day_weights(future_ret.shape[1]),
                        lib_tensors=getattr(self, "_lib_tensors", None))
                    train_scores.append(ts_s)
                    val_scores.append(vs_s)
                    ic_scores.append(tic)
                    if parts is not None:
                        expo_hit = expo_hit or bool(parts.get("exposure_hit", False))
                        ir_parts.append(parts["rank_ic_ir"])
                        lay_parts.append(parts["layered"])
                        spread_parts.append(parts["spread"])
                        # 3B-5: 统计验证段"不可用"的折数 (分层塌缩 / 样本密度不足)
                        if parts.get("val_degenerate") or parts.get("val_density_gated"):
                            val_unusable += 1
                        val_layers.append(parts.get("val_layers_eff", 0.0))
                    # 任一折判退化即视为退化 (折叠路径此前不回传该标记, 症状统计恒为 0)
                    degenerate = degenerate or degen
                    corr_hit = corr_hit or chit
                if not train_scores:
                    return idx, -5.0, {"reward": -5.0, "val_score": -5.0, "rank_ic_mean": 0.0,
                                       "rank_ic_ir": 0.0, "layered": 0.0,
                                       "corr_penalty_applied": False, "valid": False}
                _rw, _vw = self._fold_scores(
                    train_scores, val_scores, fold_specs, future_ret.shape[1])
                _rw, _vw = self._apply_diversity(res, _rw, _vw, tokens=fml)
                r = {"reward": _rw,
                     "val_score": _vw,
                     # 训练段四分量真值 (折叠均值, 3C 权重再定标量测用; 此前仅 IC 有真值)
                     "rank_ic_mean": float(np.mean(ic_scores)),
                     "rank_ic_ir": float(np.mean(ir_parts)) if ir_parts else 0.0,
                     "layered": float(np.mean(lay_parts)) if lay_parts else 0.0,
                     "spread": float(np.mean(spread_parts)) if spread_parts else 0.0,
                     "corr_penalty_applied": bool(corr_hit), "valid": True,
                     "exposure_penalty_applied": bool(expo_hit),
                     "degenerate": bool(degenerate),
                     # 3B-5 冠军离散度闸门输入 (验证段可用性)
                     "val_unusable_folds": int(val_unusable),
                     # 验证折数: 只数有验证段的折 (末折全量折 val 为空, 不计入)
                     "val_n_folds": int(sum(1 for _, _va in (fold_specs or [])
                                            if len(_va) >= 5) or len(train_scores)),
                     "val_layers_eff": float(np.mean(val_layers)) if val_layers else 0.0}
            else:
                # 3b. 全区间单次多目标奖励
                r = self.bt.evaluate(res, future_ret, len(fml), rebal_period,
                                     factor_pool=pool,
                                     exposure_pool=self.exposure_pool,
                                     exposure_thresh=self.exposure_thresh)
                r["val_score"] = r["reward"]
                r["valid"] = True
                # 无折叠时验证段即全区间: 沿用该次评估的可用性标记
                r["val_unusable_folds"] = int(bool(r.get("degenerate") or r.get("density_gated")))
                r["val_n_folds"] = 1
                r["val_layers_eff"] = float(r.get("layers_eff", 0.0) or 0.0)
            # 3B-1 诊断量: 两条路径统一挂到结果上 (供训练历史做覆盖率复核)
            r["uniq_ratio"], r["kurt"] = disp if disp else (None, None)
            # 重复惩罚 (只对合法公式, 同步扣减 reward 与 val_score, 复刻原版)
            rep = self._repetition_penalty(fml)
            if rep > 0:
                r["reward"] = r["reward"] - rep
                r["val_score"] = r["val_score"] - rep
            return idx, r["reward"], r

    def _evaluate_batch(self, formulas, feat_tensor, future_ret, rebal_period, fold_specs=None):
        """批量评估路径：BatchStackVM + 批量输出标准化 + 批量 RankIC 奖励计算

        张量由调用方保证位于 batch_device(CPU)；批量输出标准化与 StackVM 逐位一致。
        """
        from .backtest import batch_mean_rank_ic, batch_layered_quality, group_demean

        feat = feat_tensor
        ret = future_ret
        out, valid = self.batch_vm.execute(formulas, feat)
        # 板块中性化 (可选): 整批 [B,N,T] 一次性去组均值, 与逐条路径 RLBacktest.evaluate 同口径
        if self.neutral_gid is not None:
            out = group_demean(out, self.neutral_gid, self.neutral_n_groups)
        pool_snapshot = list(self.factor_pool)
        pool = [p[2] for p in pool_snapshot[-20:]] if pool_snapshot else None
        rewards = []
        results = []

        # 无 fold 时使用批量 RankIC 计算，减少 192 次逐条调用
        if not fold_specs:
            ic = batch_mean_rank_ic(out, ret, rebal_period, **self.bt._density_kwargs())
            ic_mean = ic["rank_ic_mean"]  # [B]
            ic_ir = ic["rank_ic_ir"]      # [B]
            gated = ic.get("density_gated")  # [B] bool 或 None
            lq = batch_layered_quality(out, ret, n_layers=5)  # 各分量 [B]
            layered_all = lq["monotonicity"]
            spread_all = lq["spread"]
            long_excess_all = lq["long_excess"]
            degenerate_all = lq["degenerate"]
            for i, fml in enumerate(formulas):
                if not bool(valid[i]):
                    rewards.append(-5.0)
                    results.append({"reward": -5.0, "val_score": -5.0, "rank_ic_mean": 0.0,
                                    "rank_ic_ir": 0.0, "layered": 0.0, "spread": 0.0,
                                    "layers_eff": 0.0, "degenerate": False,
                                    "corr_penalty_applied": False, "valid": False})
                    continue
                res = out[i]
                if res.std() < 1e-4:
                    rewards.append(-2.0)
                    results.append({"reward": -2.0, "val_score": -2.0, "rank_ic_mean": 0.0,
                                    "rank_ic_ir": 0.0, "layered": 0.0, "spread": 0.0,
                                    "layers_eff": 0.0, "degenerate": False,
                                    "corr_penalty_applied": False, "valid": False})
                    continue
                rank_ic = float(ic_mean[i].item())
                rank_ic_ir = float(ic_ir[i].item())
                layered = float(layered_all[i].item())
                spread = float(spread_all[i].item())
                degenerate = bool(degenerate_all[i])
                # 基础奖励: 四分量先按各自参考尺度归一, 再加权 (与 RLBacktest.evaluate 同一口径)
                #   long_only=True 时第 4 分量换成"多头超额"(顶层 - 全池), 尺度取价差的一半,
                #   与逐条路径完全一致 (setter 见 RLBacktest.__init__)。
                ic_ref, ir_ref, lay_ref, spread_ref = self.bt.reward_ref_scales(rebal_period)
                if self.bt.long_only:
                    rw4 = float(long_excess_all[i].item())
                    ref4 = spread_ref * 0.5
                else:
                    rw4 = spread
                    ref4 = spread_ref
                reward = (self.bt.ic_weight * (rank_ic / ic_ref)
                          + self.bt.ir_weight * (rank_ic_ir / ir_ref)
                          + self.bt.layered_weight * (layered / lay_ref)
                          + self.bt.spread_weight * (rw4 / ref4))
                if abs(rank_ic) > self.bt.ic_gate_thresh:
                    reward *= self.bt.ic_gate_mult if rank_ic > 0 else self.bt.ic_neg_mult
                # (原 complexity_penalty 计算已删: parsimony 机制无效且原版没有,
                #  见 backtest.py"复杂度说明")
                corr_penalty_applied = False
                exposure_hit = False
                if pool:
                    for pf in pool:
                        valid_mask = ~(torch.isnan(res) | torch.isnan(pf))
                        if valid_mask.sum() < 3:
                            continue
                        fv = res[valid_mask]
                        pv = pf[valid_mask]
                        fr = fv - fv.mean()
                        pr = pv - pv.mean()
                        denom = (fr.norm() * pr.norm()).clamp_min(1e-8)
                        corr = float((fr * pr).sum() / denom)
                        if abs(corr) > self.bt.corr_thresh:
                            reward *= self.bt.corr_penalty
                            corr_penalty_applied = True
                            break
                # 3B-6 暴露惩罚 (可选): 与 Barra 风格代理做逐日截面相关,
                # 取 |corr| 时间中位 > 阈值则打折 (口径与 RLBacktest.evaluate 一致)
                if (not corr_penalty_applied) and self.exposure_pool:
                    best_expo = 0.0
                    for pf in self.exposure_pool:
                        valid_mask = ~(torch.isnan(res) | torch.isnan(pf))
                        cnt = valid_mask.sum(dim=0).float()
                        if float(cnt.max()) < 3:
                            continue
                        nn = cnt.clamp_min(1.0)
                        xx = torch.where(valid_mask, res, torch.zeros_like(res))
                        yy = torch.where(valid_mask, pf, torch.zeros_like(pf))
                        mx = xx.sum(dim=0) / nn
                        my = yy.sum(dim=0) / nn
                        xc = torch.where(valid_mask, res - mx.unsqueeze(0), torch.zeros_like(res))
                        yc = torch.where(valid_mask, pf - my.unsqueeze(0), torch.zeros_like(pf))
                        cov = (xc * yc).sum(dim=0) / nn
                        sx = ((xc * xc).sum(dim=0) / nn).clamp_min(1e-12).sqrt()
                        sy = ((yc * yc).sum(dim=0) / nn).clamp_min(1e-12).sqrt()
                        cc = (cov / (sx * sy))[cnt >= 10]
                        if cc.numel() == 0:
                            continue
                        best_expo = max(best_expo, float(cc.abs().median()))
                    if best_expo > self.exposure_thresh:
                        reward *= self.bt.corr_penalty
                        corr_penalty_applied = True
                        exposure_hit = True
                rep = self._repetition_penalty(fml)
                if rep > 0:
                    reward -= rep
                # 样本密度门槛: 稀疏样本整体记 0 (与 RLBacktest.evaluate / GP 侧一致)
                density_gated = bool(gated[i]) if gated is not None else False
                if density_gated or degenerate:
                    reward = 0.0
                # 3B-1 诊断量 (纯统计, 不进奖励): 逐条算截面唯一率与超额峰度
                disp = self._dispersion_stats(res)
                r = {
                    "reward": reward,
                    "val_score": reward,
                    "rank_ic_mean": rank_ic,
                    "rank_ic_ir": rank_ic_ir,
                    "layered": layered,
                    "spread": spread,
                    "layers_eff": float(lq["layers_eff"][i].item()),
                    "degenerate": degenerate,
                    "corr_penalty_applied": corr_penalty_applied,
                    "exposure_penalty_applied": exposure_hit,
                    "density_gated": density_gated,
                    "uniq_ratio": disp[0] if disp else None,
                    "kurt": disp[1] if disp else None,
                    "valid": True,
                }
                rewards.append(r["reward"])
                results.append(r)
            return rewards, results

        # fold_specs 存在时暂保留逐条评估（后续可再优化）
        for i, fml in enumerate(formulas):
            if not bool(valid[i]):
                rewards.append(-5.0)
                results.append({"reward": -5.0, "val_score": -5.0, "rank_ic_mean": 0.0,
                                "rank_ic_ir": 0.0, "layered": 0.0,
                                "corr_penalty_applied": False, "valid": False})
                continue
            res = out[i]
            if res.std() < 1e-4:
                rewards.append(-2.0)
                results.append({"reward": -2.0, "val_score": -2.0, "rank_ic_mean": 0.0,
                                "rank_ic_ir": 0.0, "layered": 0.0,
                                "corr_penalty_applied": False, "valid": False})
                continue
            train_scores, val_scores, ic_scores = [], [], []
            ir_parts, lay_parts, spread_parts = [], [], []
            degenerate = False
            corr_hit = False
            expo_hit = False
            val_unusable = 0
            val_layers = []
            for tr_idx, va_idx in fold_specs:
                ts_s, vs_s, tic, degen, chit, parts = self.bt.evaluate_fold(
                    res, ret, tr_idx, va_idx, len(fml), rebal_period,
                    factor_pool=pool, exposure_pool=self.exposure_pool,
                    exposure_thresh=self.exposure_thresh,
                    day_w=self._day_weights(ret.shape[1]),
                    lib_tensors=getattr(self, "_lib_tensors", None))
                train_scores.append(ts_s)
                val_scores.append(vs_s)
                ic_scores.append(tic)
                if parts is not None:
                    expo_hit = expo_hit or bool(parts.get("exposure_hit", False))
                    ir_parts.append(parts["rank_ic_ir"])
                    lay_parts.append(parts["layered"])
                    spread_parts.append(parts["spread"])
                    # 3B-5: 验证段"不可用"折数 (分层塌缩 / 样本密度不足)
                    if parts.get("val_degenerate") or parts.get("val_density_gated"):
                        val_unusable += 1
                    val_layers.append(parts.get("val_layers_eff", 0.0))
                degenerate = degenerate or degen
                corr_hit = corr_hit or chit
            if not train_scores:
                rewards.append(-5.0)
                results.append({"reward": -5.0, "val_score": -5.0, "rank_ic_mean": 0.0,
                                "rank_ic_ir": 0.0, "layered": 0.0,
                                "corr_penalty_applied": False, "valid": False})
                continue
            _rw, _vw = self._fold_scores(train_scores, val_scores, fold_specs, ret.shape[1])
            _rw, _vw = self._apply_diversity(res, _rw, _vw, tokens=fml)
            r = {"reward": _rw,
                 "val_score": _vw,
                 # 训练段四分量真值 (折叠均值, 3C 权重再定标量测用; 此前仅 IC 有真值)
                 "rank_ic_mean": float(np.mean(ic_scores)),
                 "rank_ic_ir": float(np.mean(ir_parts)) if ir_parts else 0.0,
                 "layered": float(np.mean(lay_parts)) if lay_parts else 0.0,
                 "spread": float(np.mean(spread_parts)) if spread_parts else 0.0,
                 "corr_penalty_applied": bool(corr_hit), "valid": True,
                 "exposure_penalty_applied": bool(expo_hit),
                 "degenerate": bool(degenerate),
                 # 3B-5 冠军离散度闸门输入 (验证段可用性)
                 "val_unusable_folds": int(val_unusable),
                 # 验证折数: 只数有验证段的折 (末折全量折 val 为空, 不计入)
                 "val_n_folds": int(sum(1 for _, _va in (fold_specs or [])
                                        if len(_va) >= 5) or len(train_scores)),
                 "val_layers_eff": float(np.mean(val_layers)) if val_layers else 0.0}
            # 3B-1 诊断量 (纯统计, 不进奖励)
            disp = self._dispersion_stats(res)
            r["uniq_ratio"], r["kurt"] = disp if disp else (None, None)
            rep = self._repetition_penalty(fml)
            if rep > 0:
                r["reward"] = r["reward"] - rep
                r["val_score"] = r["val_score"] - rep
            rewards.append(r["reward"])
            results.append(r)
        return rewards, results

    # ============================================================
    # Part C: 评估
    # ============================================================
    def _evaluate(self, formulas, feat_tensor, future_ret, rebal_period, fold_specs=None):
        """评估公式列表, 返回 (rewards, results)

        fold_specs: 提供时按 walk-forward 折叠逐折评估 (训练段得分进梯度,
                    验证段得分 x OOS 门控选冠军); 缺省时用全区间单次评估 (兼容旧行为)。
        """
        if self.use_batch_vm:
            return self._evaluate_batch(
                formulas, feat_tensor, future_ret, rebal_period, fold_specs)

        pool_snapshot = list(self.factor_pool)
        if self._eval_pool is not None and len(formulas) > 1:
            futures = [
                self._eval_pool.submit(
                    self._eval_formula_task, i, fml, feat_tensor, future_ret,
                    rebal_period, fold_specs, pool_snapshot,
                )
                for i, fml in enumerate(formulas)
            ]
            outputs = [f.result() for f in futures]
        else:
            outputs = [
                self._eval_formula_task(i, fml, feat_tensor, future_ret,
                                        rebal_period, fold_specs, pool_snapshot)
                for i, fml in enumerate(formulas)
            ]
        outputs.sort(key=lambda x: x[0])
        rewards = [o[1] for o in outputs]
        results = [o[2] for o in outputs]
        return rewards, results

    # ============================================================
    # Part D: REINFORCE 更新
    # ============================================================
    def _update(self, lp_new, adv_new, lp_elite, adv_elite, ent_val):
        policy_loss = 0.0
        for ti in range(lp_new.shape[1]):
            policy_loss = policy_loss + (-lp_new[:, ti] * adv_new).mean()
        if lp_elite is not None and len(lp_elite) > 0 and lp_elite.shape[0] > 0:
            for ti in range(lp_elite.shape[1]):
                policy_loss = policy_loss + (-lp_elite[:, ti] * adv_elite * self.elite_reward_scale).mean()
        # 熵正则 (自适应系数)
        ent_coeff = self.entropy_coeff_max / ((1.0 + ent_val) ** self.entropy_coeff_power)
        loss = policy_loss - ent_coeff * ent_val
        # 熵下限惩罚
        if self.entropy_floor and ent_val < self.entropy_floor_thresh:
            loss = loss + self.entropy_floor_lambda * (self.entropy_floor_thresh - ent_val)
        self.opt.zero_grad()
        loss.backward()
        torch.nn.utils.clip_grad_norm_(self.model.parameters(), max_norm=1.0)
        self.opt.step()
        if self.use_lord:
            self.lord_opt.step()
        return float(loss.item())

    # ============================================================
    # Part G: 熵坍塌检测与重启
    # ============================================================
    def _check_entropy_collapse(self, ent_val):
        if ent_val < self.entropy_collapse_thresh:
            self.low_entropy_streak += 1
        else:
            self.low_entropy_streak = 0
        if self.low_entropy_streak >= self.entropy_collapse_steps:
            # 自适应噪声
            stagnation_ratio = self.stagnation_steps / max(self.stagnation_window, 1)
            raw_noise = self.restart_noise + self.noise_boost_factor * 0.1 * min(stagnation_ratio, 3.0)
            noise = max(self.noise_min, min(self.noise_max, raw_noise))
            if self.restart_count < self.max_restarts:
                self.restart_count += 1
                do_full_reset = (self.restart_count % self.full_reset_every == 0 or ent_val < 0.3)
                if do_full_reset:
                    for layer in self.model.modules():
                        if hasattr(layer, "reset_parameters"):
                            layer.reset_parameters()
                elif self._best_snapshot is not None:
                    self.model.load_state_dict(self._best_snapshot)
                    # 对齐原版 engine.py L1104: 参数扰动必须在 no_grad 下进行。
                    # 否则对 requires_grad=True 的 leaf 参数做 add_ 会抛
                    # "a leaf Variable that requires grad is being used in an
                    # in-place operation" (2026-10-20 长跑首次触发重启时暴露)。
                    with torch.no_grad():
                        for nm, p in self.model.named_parameters():
                            if any(k in nm for k in self.partial_reset_layers):
                                p.add_(torch.randn_like(p) * noise)
                else:
                    with torch.no_grad():
                        for p in self.model.parameters():
                            p.add_(torch.randn_like(p) * noise)
                self.opt = torch.optim.AdamW(self.model.parameters(), lr=self.lr)
                self.low_entropy_streak = 0
                return {"restart": True, "restart_count": self.restart_count,
                        "noise": noise, "entropy": ent_val, "full_reset": do_full_reset}
            else:
                # 超过重启上限: 强扰动继续训练
                hard_noise = min(self.noise_max, noise * 2.0)
                if self._best_snapshot is not None:
                    self.model.load_state_dict(self._best_snapshot)
                # 同上方: 参数扰动必须在 no_grad 下进行
                with torch.no_grad():
                    for p in self.model.parameters():
                        p.add_(torch.randn_like(p) * hard_noise)
                self.opt = torch.optim.AdamW(self.model.parameters(), lr=self.lr)
                self.low_entropy_streak = 0
                return {"restart": True, "restart_count": self.restart_count,
                        "noise": hard_noise, "entropy": ent_val, "full_reset": False,
                        "hard_noise": True}
        return {"restart": False}

    # ============================================================
    # 精英池维护
    # ============================================================
    @staticmethod
    def _dispersion_stats(res):
        """单条因子的截面离散度诊断 (3B-1 覆盖率复核用, 纯统计不改奖励)

        res: [N, T] VM 输出 (已做逐时间步截面标准化)
        返回 (uniq_ratio, kurt) 或 None:
          uniq_ratio: 时间中位的"有效值唯一率" = (相邻排序值不同的对数+1)/有效数
                      -> 并列值/饱和算子会把该值压低
          kurt:       时间中位的截面超额峰度 (=4阶矩/2阶矩^2 - 3)
                      -> "有离散度但单峰极窄"会表现为高峰度
        用途: 判断 2.1e 退化拦截之外, 是否还存在"分布退化但能分出 5 层"的公式,
              以及这类公式的多空价差是否已经被 spread 分量自然压低。
        """
        valid = torch.isfinite(res)
        cnt = valid.sum(dim=0).float()
        ok = cnt >= 3
        if not bool(ok.any()):
            return None
        big = torch.full_like(res, float("inf"))
        s, _ = torch.sort(torch.where(valid, res, big), dim=0)
        diff = (s[1:] - s[:-1]).abs() > 1e-9
        pair_ok = valid[1:] & valid[:-1]
        u = ((diff & pair_ok).sum(dim=0).float() + 1.0) / cnt.clamp_min(1.0)
        x = torch.where(valid, res, torch.zeros_like(res))
        mean = x.sum(dim=0) / cnt.clamp_min(1.0)
        xc = torch.where(valid, res - mean.unsqueeze(0), torch.zeros_like(res))
        m2 = (xc * xc).sum(dim=0) / cnt.clamp_min(1.0)
        m4 = (xc ** 4).sum(dim=0) / cnt.clamp_min(1.0)
        k = m4 / (m2 * m2 + 1e-12) - 3.0
        return float(u[ok].median()), float(k[ok].median())

    @staticmethod
    def _dispersion_summary(results):
        """把合法公式的离散度诊断聚合成"低唯一率组 vs 其余组"的价差对照

        3B-1 的判据: 若低唯一率组的 spread 明显更低, 说明"分布退化"这一支
        已被 spread 分量自然压低, 不需要新增独立的离散度门槛。
        """
        rows = [r for r in results
                if r.get("valid") and r.get("uniq_ratio") is not None]
        if len(rows) < 4:
            return None
        low = [float(r.get("spread", 0.0)) for r in rows if r["uniq_ratio"] < 0.9]
        high = [float(r.get("spread", 0.0)) for r in rows if r["uniq_ratio"] >= 0.9]
        return {
            "uniq_med": float(np.median([r["uniq_ratio"] for r in rows])),
            "kurt_med": float(np.median([r["kurt"] for r in rows])),
            "n_low_uniq": len(low),
            "n_high_uniq": len(high),
            "spread_low_uniq": float(np.mean([abs(x) for x in low])) if low else None,
            "spread_high_uniq": float(np.mean([abs(x) for x in high])) if high else None,
        }

    def _comp_std(self, results):
        """四个加权分量在合法公式批次内的 std (3C 权重再定标量测, 纯统计不改奖励)

        分量口径与 _evaluate_batch 一致: 奖励 = w_ic*ic/ic_ref + w_ir*ir/ir_ref
        + w_layered*lay/lay_ref + w_spread*spread/spread_ref (不含惩罚项)。
        返回 {ic, ir, layered, spread, total} 的 float 或 None。
        """
        vals = [r for r in results if r.get("valid")]
        if len(vals) < 3:
            return None
        rebal = int(getattr(self, "rebal_period", 5) or 5)
        ic_ref, ir_ref, lay_ref, spread_ref = self.bt.reward_ref_scales(rebal)
        cols = {
            # 折叠路径的结果缺 spread/layered 等键 -> 该分量在奖励里本就是 0, 默认 0.0 即同口径
            "ic": [self.bt.ic_weight * np.nan_to_num(float(r.get("rank_ic_mean", 0.0))) / ic_ref for r in vals],
            "ir": [self.bt.ir_weight * np.nan_to_num(float(r.get("rank_ic_ir", 0.0))) / ir_ref for r in vals],
            "layered": [self.bt.layered_weight * np.nan_to_num(float(r.get("layered", 0.0))) / lay_ref for r in vals],
            "spread": [self.bt.spread_weight * np.nan_to_num(float(r.get("spread", 0.0))) / spread_ref for r in vals],
        }
        rewards = [float(r["reward"]) for r in vals]
        out = {k: float(np.std(v)) for k, v in cols.items()}
        out["total"] = float(np.std(rewards))
        return out

    def _seed_exposure_pool(self, proxies):
        """把暴露代理张量存进独立的 exposure_pool (3B-6)

        独立于 factor_pool 的原因: 两者阈值语义不同 (0.85=因子间重复, 暴露用更低的
        exposure_thresh), 且代理不应被 factor_pool 的 60 项截断淘汰。
        """
        self.exposure_pool = [t.detach().to(self.device) for t in proxies if t is not None]
        # 板块中性化开启时, 暴露代理同样先中性化 (与候选保持同一口径);
        # 组号张量按代理所在设备取, 避免批量路径(CPU)与模型设备不一致
        if self.neutral_gid is not None and self.exposure_pool:
            from .backtest import group_demean
            gid = self.neutral_gid.to(self.exposure_pool[0].device)
            self.exposure_pool = [group_demean(t, gid, self.neutral_n_groups)
                                  for t in self.exposure_pool]

    def _update_elite_pool(self, formulas, rewards, step):
        # 入池去重 (对齐原版 engine._update_elite_pool, 3C 必修 2026-10-19):
        #   同一公式已在池中时, 只在新分数更高时原地替换, 不插入重复副本。
        #   此前本地是无条件 push -> 同公式可占多个坑, 排挤池多样性,
        #   且 Elite Replay 按分数加权采样时同一公式被采到的概率被重复条目放大。
        k = self.elite_pool_size
        for fml, r in zip(formulas, rewards):
            try:
                r = float(r)
                if not np.isfinite(r):
                    continue  # 非有限分数直接跳过, 防止污染精英池/断点文件
            except (TypeError, ValueError):
                continue
            tok_key = list(fml)
            dup_idx = None  # None=无重复 / -1=已有更高分不更新 / >=0=待替换的旧条目下标
            for idx, (sc, _cnt, toks, _birth) in enumerate(self._elite_pool):
                if list(toks) == tok_key:
                    if r <= sc:
                        dup_idx = -1
                    else:
                        dup_idx = idx
                    break
            if dup_idx == -1:
                continue
            if dup_idx is not None:
                # 从堆中移除旧条目 (swap-with-last + heapify), 与原版一致
                self._elite_pool[dup_idx] = self._elite_pool[-1]
                self._elite_pool.pop()
                heapq.heapify(self._elite_pool)
            self._elite_counter += 1
            entry = (r, self._elite_counter, tok_key, step)
            if len(self._elite_pool) < k:
                heapq.heappush(self._elite_pool, entry)
            elif r > self._elite_pool[0][0]:
                heapq.heapreplace(self._elite_pool, entry)

    @staticmethod
    def _dedup_elite_pool(pool):
        """对精英池去重: 相同 tokens 只保留得分最高的一条, 重建最小堆。

        用于恢复断点时清理旧版无去重逻辑产生的重复条目 (对齐原版 engine.py:1345)。
        """
        best = {}
        for sc, cnt, toks, birth in pool:
            key = str(toks)
            if key not in best or sc > best[key][0]:
                best[key] = (sc, cnt, toks, birth)
        deduped = list(best.values())
        heapq.heapify(deduped)
        return deduped

    def _update_factor_pool(self, formulas, results, feat_tensor):
        """更新因子池 (用于相关性惩罚)"""
        for fml, res in zip(formulas, results):
            if not res.get("valid"):
                continue
            if res["rank_ic_mean"] > 0.02:
                f = self.vm.execute(fml, feat_tensor)
                if f is not None:
                    # 板块中性化开启时, 池里存中性化后的版本:
                    # 相关性惩罚比较的必须是同一口径的因子, 否则量到的是已被中性化掉的板块成分
                    f = self.bt.neutralize(f)
                    self._factor_pool_counter += 1
                    self.factor_pool.append((res["rank_ic_mean"], self._factor_pool_counter, f))
                    # 记下 token: 多样性折算时要能识别"候选就是库里这条", 避免自我归零
                    self._pool_tokens[self._factor_pool_counter] = tuple(fml)
                    if len(self.factor_pool) > 60:
                        self.factor_pool.sort(key=lambda x: x[0], reverse=True)
                        self.factor_pool = self.factor_pool[:60]

    # ============================================================
    # 主训练循环
    # ============================================================
    def train(self, feat_tensor, future_ret, rebal_period=5,
              progress_cb=None, restart_cb=None, elite_cb=None,
              checkpoint_dir=None, resume=False, val_future_ret=None,
              fold_specs=None, resume_scope=None, exposure_proxies=None,
              diag_cb=None, diag_interval=50, lib_tensors=None):
        """训练主循环
        feat_tensor: [N, F, T] 特征张量
        future_ret:  [N, T] 未来收益张量
        rebal_period: 调仓周期
        progress_cb: 每步回调 (step, stats)
        restart_cb:  熵坍塌重启回调
        elite_cb:    精英池状态回调
        checkpoint_dir: checkpoint 保存目录
        resume: 是否从 checkpoint_dir 中的最新 checkpoint 续训
        val_future_ret: [N, T] 验证段未来收益 (未启用 walk-forward 折叠时的降级 OOS 门控)
        fold_specs: walk-forward 折叠列表 [(train_idx, val_idx), ...];
                    缺省时按 n_folds/wf_gap 自动构建 (与 AlphaMaster 训练期折叠一致)
        """
        # 按训练设备移动张量 (GPU 直接训练)
        feat_tensor = feat_tensor.to(self.device)
        future_ret = future_ret.to(self.device)
        # 记录本组训练的调仓周期 (症状量测 _comp_std 的锚点缩放用; 默认 5)
        self.rebal_period = int(rebal_period)
        if val_future_ret is not None:
            val_future_ret = val_future_ret.to(self.device)

        # 评估用张量：批量执行固定走 CPU，此处缓存一份 CPU 副本，避免逐步在设备间搬运；
        # 逐条执行则沿用当前设备张量。factor_pool 与 val 门控也统一使用该套张量，
        # 保证「批量评估结果」与「相关性惩罚 / 验证段 RankIC」在同一设备上计算。
        if self.use_batch_vm:
            self._batch_feat = feat_tensor.detach().to(self.batch_device)
            self._batch_ret = future_ret.detach().to(self.batch_device)
            eval_feat, eval_ret = self._batch_feat, self._batch_ret
            eval_val_ret = (val_future_ret.detach().to(self.batch_device)
                            if val_future_ret is not None else None)
        else:
            eval_feat, eval_ret = feat_tensor, future_ret
            eval_val_ret = val_future_ret

        # 板块中性化: 组号张量跟随评估张量所在设备 (批量路径在 CPU, 逐条路径在 self.device)
        if self.neutral_gid is not None:
            gid_dev = self.batch_device if self.use_batch_vm else self.device
            self.neutral_gid = self.neutral_gid.to(gid_dev)
            self.bt.neutral_gid = self.neutral_gid

        # 数据域指纹 (股票池/日期等), 由 pipeline 注入, 参与续训校验
        # 临时因子库: 供 _eval_formula_task / _evaluate_batch 在折叠评估时计算多样性折算。
        # 必须与 future_ret 同形同序 (股票 x 日期), 否则 R² 会退化成纯噪声;
        # 设备必须跟随评估张量 (GPU 路径下若留在 CPU, lstsq 会抛异常并被静默吞掉)。
        if lib_tensors:
            _eval_dev = eval_feat.device
            lib_tensors = [t.to(_eval_dev).float() for t in lib_tensors]
            for _t in lib_tensors:
                if tuple(_t.shape) != tuple(future_ret.shape):
                    raise ValueError(
                        f"因子库张量形状 {tuple(_t.shape)} 与未来收益 "
                        f"{tuple(future_ret.shape)} 不一致 (应为 股票x日期)")
            print(f"[RL][多样性] 库已注入 {len(lib_tensors)} 条 | "
                  f"shape={tuple(future_ret.shape)} | tau={self.bt.diversity_tau:g} "
                  f"lambda={self.bt.diversity_lambda:g}", flush=True)
        self._lib_tensors = lib_tensors
        self._div_stats = []
        # 建库: 跨子挖掘库一开始就有内容; 本轮因子池还空, 后续按周期刷新补齐
        self._refresh_div_library()
        self._resume_scope = resume_scope or None
        # 断点续训: 若 resume 且存在 checkpoint, 先校验超参一致再续训;
        # 参数不一致(或目标步数已到断点位置)则忽略断点、从头训练。
        start_step = 0
        if resume and checkpoint_dir and os.path.isdir(checkpoint_dir):
            def _ckpt_step(fname):
                # "ckpt_step_N.pt" -> N (按真实步数排序, 避免文件名词典序误选)
                try:
                    return int(fname.rsplit("ckpt_step_", 1)[-1].split(".pt")[0])
                except (ValueError, IndexError):
                    return -1
            ckpts = [f for f in os.listdir(checkpoint_dir) if f.endswith(".pt")]
            if ckpts:
                latest = os.path.join(checkpoint_dir, max(ckpts, key=_ckpt_step))
                # 只读断点头信息做校验, 不真正加载状态
                ck_hp, ck_step = None, -1
                try:
                    _probe = torch.load(latest, map_location="cpu")
                    ck_hp = _probe.get("hyperparams")
                    ck_step = int(_probe.get("step", -1))
                    del _probe
                except Exception:
                    ck_hp, ck_step = None, -1

                can_resume = True
                ref = self._ref_params()
                if ck_hp is not None and ck_hp != ref:
                    print(f"[RL] 断点续训: 超参与断点不一致, 忽略断点从头训练."
                          f"\n      当前={ref}\n      断点={ck_hp}")
                    can_resume = False
                elif ck_step >= 0 and self.train_steps <= ck_step:
                    # 目标步数已 <= 断点步数: 续训会空跑返回旧结果, 改为从头新训练
                    print(f"[RL] 断点续训: 目标步数({self.train_steps})已达断点步数({ck_step}), "
                          f"从头训练新一轮")
                    can_resume = False

                if can_resume:
                    try:
                        start_step = self.load_checkpoint(latest) + 1
                        self._apply_val_gate_val = val_future_ret
                        print(f"[RL] 断点续训: 加载 {latest} (起步 step={start_step})")
                    except Exception as e:
                        print(f"[RL] 断点续训失败 (从头训练): {e}")
                        self.training_history = []
                        self._elite_pool = []
                        self.factor_pool = []
                        self.best_score = -float("inf")
                        self.best_formula = None
                        self._best_snapshot = None
                        self.restart_count = 0
                        self._elite_counter = 0
                        self._factor_pool_counter = 0
                        self._pool_tokens = {}
                        start_step = 0
                else:
                    # 从头训练: 清理状态, 保证是全新一轮
                    self.training_history = []
                    self._elite_pool = []
                    self.factor_pool = []
                    self.best_score = -float("inf")
                    self.best_formula = None
                    self._best_snapshot = None
                    self.restart_count = 0
                    self._elite_counter = 0
                    self._factor_pool_counter = 0
                    self._pool_tokens = {}
                    self._reward_ema = None
                    self._ema_step = 0

        n_new = self.batch_size - max(1, int(self.batch_size * self.elite_replay_frac))
        n_elite = self.batch_size - n_new
        self._val_future_ret = eval_val_ret

        # walk-forward 折叠: 缺省时按 n_folds/wf_gap 自动构建 (复刻 AlphaMaster)
        if fold_specs is None and self.n_folds >= 2:
            from .backtest import build_walk_forward_folds
            fold_specs = build_walk_forward_folds(future_ret.shape[1],
                                                  n_folds=self.n_folds, gap=self.wf_gap,
                                                  val_days=self.wf_val_days)
        # 短验证段的覆盖率诊断 (只在上限被改动时打印)
        if fold_specs is not None and self.wf_val_days > 0:
            _cov = int(fold_specs[-1][0][-1]) + 1
            _T = future_ret.shape[1]
            print(f"[RL][折布局] 验证段 {self.wf_val_days} 日 | 训练块 "
                  f"{len(fold_specs[0][0])} 日 | 折数 {len(fold_specs)} | "
                  f"训练覆盖 {_cov}/{_T} ({_cov / max(1, _T) * 100:.1f}%)", flush=True)
        # 天级时间衰减诊断
        if self.sample_halflife_days > 0:
            print(f"[RL][折布局] 天级衰减: 半衰期 {self.sample_halflife_days:.0f} 交易日 "
                  f"(只对训练段逐日加权, 验证段不加权)", flush=True)
        # 末折全量进梯度: 追加一折 train 覆盖到标签可用末端、val=[]。
        # 该折只进 reward (梯度); val_score 求均值时会跳过空验证折, 因此
        # 冠军选择仍只用原有折的样本外得分。持有期前的最后几天没有未来收益标签。
        # 口径由 extra_fold_mode 决定: tail(只覆盖原验证段) / extend(延长原末折) / full(全历史)。
        if fold_specs is not None and self.extra_full_fold:
            _T = future_ret.shape[1]
            _tail = max(1, int(self.cfg.get("rebal_period", 5) or 5))
            _end = max(0, _T - _tail)
            _mode = self.extra_fold_mode
            if _mode == "tail":
                _start = int(fold_specs[-1][0][-1]) + 1
                _tr = list(range(_start, _end))
                _desc = f"tail=[{_start},{_end})"
            elif _mode == "extend":
                _start = int(fold_specs[-1][0][0])
                _tr = list(range(_start, _end))
                _desc = f"extend=[{_start},{_end})"
            else:
                _tr = list(range(0, _end))
                _desc = f"full=[0,{_end})"
            if len(_tr) >= 5:
                fold_specs = list(fold_specs) + [(_tr, [])]
                print(f"[RL][折布局] 增加一折只进梯度: {_desc} ({len(_tr)} 日), "
                      f"val=[] (不参与冠军选择)", flush=True)
        # 3B-6 暴露惩罚: 把代理张量预置进因子池 (开关关闭时不改变任何行为)
        if self.exposure_penalty and exposure_proxies:
            self._seed_exposure_pool(exposure_proxies)
        self._fold_specs = fold_specs

        for step in range(start_step, self.train_steps):
            # Part A: 采样新公式
            seqs_new, lp_new, ent_new = self._sample_new(n_new)
            formulas_new = [list(map(int, seqs_new[b].tolist())) for b in range(n_new)]

            # Part B: Elite Replay
            elite_formulas, _ = self._sample_elite(n_elite)
            lp_elite, formulas_elite = self._elite_log_prob(elite_formulas)

            # Part C: 评估
            all_formulas = formulas_new + formulas_elite
            rewards, results = self._evaluate(
                all_formulas, eval_feat, eval_ret, rebal_period, fold_specs=self._fold_specs)
            rewards_new = rewards[:n_new]
            rewards_elite = rewards[n_new:]
            # 冠军/精英池用验证段得分 (walk-forward OOS 门控后), 梯度用训练段得分
            val_scores = [r.get("val_score", r["reward"]) for r in results]

            # 更新精英池 / 因子池
            # 精英池: 全部批次公式(新采样 + 回放)都参与入池, 对齐原版 engine.py:912
            #   (原版 _update_elite_pool 在 all_fmls = 新 + 回放 的统一后处理循环里);
            #   配合入池去重, 回放重复提交 = 同分不重复入池 / 更高(重评差异)才原地刷新。
            # 因子池: 保持只收新公式 (回放公式已入池过, 重复收会放大自身在 corr 惩罚的对照权重)
            self._update_elite_pool(all_formulas, val_scores, step)
            self._update_factor_pool(formulas_new, results[:n_new], eval_feat)
            # 多样性库刷新 (本轮因子池 top-K 有变化): 按周期重建秩缓存
            if self.diversity_refresh_steps > 0 and step % self.diversity_refresh_steps == 0:
                self._refresh_div_library()

            # 更新 best (带 Walk-Forward OOS 门控)
            n_disp_gated = 0
            for fml, res in zip(all_formulas, results):
                if not res.get("valid"):
                    continue
                # 3B-5 冠军离散度闸门 (等价原版"仓位过稀疏 exposure<0.05 -> 不更新最优"):
                #   验证段全部折都判"不可用"(分层塌缩 / 样本密度不足) 时, 该公式的
                #   OOS 评价不是"有区分度的证据" —— 即使分数最高也不允许刷新冠军。
                #   只拦"全部折不可用", 避免单折预热期噪声误伤 (任一折有有效 OOS 即放行)。
                _n_un = int(res.get("val_unusable_folds", 0) or 0)
                _n_fd = int(res.get("val_n_folds", 0) or 0)
                if _n_fd > 0 and _n_un >= _n_fd:
                    n_disp_gated += 1
                    continue
                # 冠军选择直接用 val_score: 折叠路径下它已含 OOS 门控
                # (原先"关闭折叠时用 abs(val_ic)<0.005 扣 0.5"的降级分支已移除 ——
                #  它是 RankIC 标度下拍脑袋的常数, 且 n_folds<2 时才可达; 见 2.2/2.3)
                candidate_score = res.get("val_score", res["reward"])
                if candidate_score > self.best_score:
                    self.best_score = candidate_score
                    self.best_formula = fml
                    self._best_snapshot = copy.deepcopy(self.model.state_dict())

            # Part D: REINFORCE 更新
            rewards_arr = np.array(rewards, dtype=float)
            batch_mean = rewards_arr.mean()
            batch_std = rewards_arr.std()
            # 症状量测 (阶段 0 基线): 记录"钳制前"的原始批次标准差。
            # advantage std 地板 0.1 是按原版"组合回测标度"(reward ~ O(1)) 设的;
            # 本系统换成 RankIC 标度后批次 std 约 0.01~0.03 -> 地板恒触发、白化失效。
            # 此处保留原有钳制逻辑不变, 仅额外留一个原始值供对照诊断。
            raw_batch_std = float(batch_std)
            if batch_std < 0.1:
                batch_std = 0.1
            # EMA baseline
            if self.reward_ema_baseline and self._ema_step >= self.reward_ema_warmup \
                    and self._reward_ema is not None:
                baseline = self._reward_ema
            else:
                baseline = batch_mean
            adv = (rewards_arr - baseline) / (batch_std + 1e-5)
            adv_new = torch.tensor(adv[:n_new], dtype=torch.float32, device=self.device)
            adv_elite = torch.tensor(adv[n_new:], dtype=torch.float32, device=self.device)
            # 更新 EMA
            if self._reward_ema is None:
                self._reward_ema = batch_mean
            else:
                self._reward_ema = self.reward_ema_decay * self._reward_ema + (1 - self.reward_ema_decay) * batch_mean
            self._ema_step += 1

            ent_val = float(ent_new.mean())
            loss_val = self._update(lp_new, adv_new, lp_elite, adv_elite, ent_val)

            # 停滞检测
            if step > 0 and self.best_score <= self._last_best:
                self.stagnation_steps += 1
            else:
                self.stagnation_steps = 0
            self._last_best = self.best_score

            # Part G: 熵坍塌检测
            restart_info = self._check_entropy_collapse(ent_val)
            if restart_info.get("restart") and restart_cb:
                restart_cb(step, restart_info)

            # 记录训练历史
            self.training_history.append({
                "step": step,
                "avg_reward": float(batch_mean),
                "best_score": float(self.best_score),
                "entropy": ent_val,
                "loss": loss_val,
                "elite_pool_size": len(self._elite_pool),
                "unique_formulas": len(set(tuple(f) for f in all_formulas)),
                # 症状量测 (阶段 0 基线): 钳制前批次 std + 合法公式占比 + 公式长度
                "batch_std": raw_batch_std,
                "n_valid": sum(1 for r in results if r.get("valid")),
                "n_degenerate": sum(1 for r in results if r.get("degenerate")),
                # 相关性惩罚命中数 (2026-10-19 修复切片后才可能 > 0; 修复前恒为 0)
                "n_corr_penalized": sum(1 for r in results if r.get("corr_penalty_applied")),
                # 3B-6 暴露惩罚命中数 (独立于常规池命中, 供开关验收)
                "n_exposure_penalized": sum(1 for r in results
                                            if r.get("exposure_penalty_applied")),
                # 3B-5 冠军离散度闸门: 本步因"验证段全部折不可用"而被拦下的候选数
                "n_champion_dispersion_gated": n_disp_gated,
                # 3A 轻量复核量测 (2026-10-19): 三个原版常数的实际命中率/量级
                #   rep_penalty 与奖励侧同源 (_repetition_penalty 纯函数重算, 只为统计)
                "rep_pen_total": float(np.sum([self._repetition_penalty(f) for f in all_formulas])) if all_formulas else 0.0,
                "n_rep_penalized": sum(1 for f in all_formulas if self._repetition_penalty(f) > 0),
                "n_illegal": sum(1 for r in results if (not r.get("valid")) and r.get("reward") == -5.0),
                "n_const": sum(1 for r in results if (not r.get("valid")) and r.get("reward") == -2.0),
                "n_weak_ic": sum(1 for r in results if r.get("valid")
                                 and abs(r.get("rank_ic_mean", 0.0)) <= self.bt.ic_gate_thresh),
                # 3C 奖励权重再定标的量测 (2026-10-19): 四个加权分量的批次内 std 电位
                #   (合法公式; 加权 = 权重 x 分量/锚点) -> 分量在梯度里的实际影响力
                "comp_std": self._comp_std(results),
                # 3B-1 覆盖率复核: 低唯一率组 vs 其余组的 |spread| 对照
                "disp_stat": self._dispersion_summary(results),
                "n_total": len(results),
                "best_len": (len(self.best_formula) if self.best_formula else 0),
                "avg_len": float(np.mean([len(f) for f in all_formulas])) if all_formulas else 0.0,
            })

            # 只读诊断回调 (默认关闭): 供精英池多样性 / Token 分布审计使用,
            # 不改变任何训练状态 (只传快照副本)。
            if diag_cb and (step % max(1, int(diag_interval)) == 0
                            or step == self.train_steps - 1):
                try:
                    diag_cb(step, list(self._elite_pool), self.best_formula,
                            float(self.best_score), float(ent_val),
                            int(self.restart_count))
                except Exception as e:
                    print(f"[RL][diag] 回调失败: {type(e).__name__}: {e}", flush=True)

            # 进度回调
            if progress_cb:
                progress_cb(step, {
                    "step": step,
                    "train_steps": self.train_steps,
                    "best_score": float(self.best_score),
                    "avg_reward": float(batch_mean),
                    "entropy": ent_val,
                    "unique_formulas": len(set(tuple(f) for f in all_formulas)),
                    "elite_pool_size": len(self._elite_pool),
                    "restart_count": self.restart_count,
                })

            # 精英池状态回调
            if elite_cb and step % 100 == 0:
                top = sorted(self._elite_pool, key=lambda x: x[0], reverse=True)[:1]
                elite_cb(step, {
                    "pool_size": len(self._elite_pool),
                    "top_score": top[0][0] if top else None,
                    "top_formula": top[0][2] if top else None,
                })

            # checkpoint
            if checkpoint_dir and step % self.checkpoint_interval == 0:
                self.save_checkpoint(step, os.path.join(checkpoint_dir, f"ckpt_step_{step}.pt"))

        self._log_diversity_stats()
        _pool_div = self._pool_div_stats()
        if _pool_div:
            print(f"[RL][多样性] 本轮因子池前 {_pool_div['n']} 条平均截面相关 "
                  f"{_pool_div['mean_corr']:.4f}", flush=True)
        return {
            "best_score": self.best_score,
            "best_formula": self.best_formula,
            "training_history": self.training_history,
            "elite_pool_size": len(self._elite_pool),
            "restart_count": self.restart_count,
            "pool_div": _pool_div,
        }

    # ============================================================
    # Checkpoint
    # ============================================================
    @staticmethod
    def _pack_numpy_rng():
        """把 numpy RNG 状态转成 weights_only 可安全反序列化的形式

        np.random.get_state() 返回 tuple(含 ndarray), PyTorch 2.6 起
        torch.load 默认 weights_only=True, 不允许反序列化 numpy 全局对象
        -> 必须转成 tensor + Python 原生类型, 否则续训会静默失败。
        """
        name, keys, pos, has_gauss, cached = np.random.get_state()
        return {
            "name": str(name),
            "keys": torch.from_numpy(np.asarray(keys, dtype=np.int64)),
            "pos": int(pos),
            "has_gauss": int(has_gauss),
            "cached_gaussian": float(cached),
        }

    @staticmethod
    def _unpack_numpy_rng(st):
        if isinstance(st, dict):
            keys = st["keys"].cpu().numpy().astype(np.uint32)
            np.random.set_state((st["name"], keys, int(st["pos"]),
                                 int(st["has_gauss"]), float(st["cached_gaussian"])))
        elif st is not None:
            # 兼容旧断点的 tuple 格式 (仅在 weights_only=False 时可达)
            np.random.set_state(st)

    def _ref_params(self) -> dict:
        """当前训练的超参指纹 (train_steps 除外) + 数据域指纹, 用于续训前校验

        除 train_steps 外的全部超参(采样数/公式长度/学习率/熵相关/重启与
        噪声/精英池/奖励权重/IC门控/WF/随机种子等)完全一致时才允许续训;
        任意一项不同即视为新训练, 忽略断点从头开始, 避免"改了参数却继续
        走旧训练" 的混乱行为。
        训练步数 train_steps 单独处理(见 train() 的续训判定): 允许续训时
        加大步数继续训练; 若目标步数已 <= 断点步数则从头开始新一轮。
        数据域(股票池/实际代码集/日期/调仓周期/训练验证比例)也算超参指纹
        的一部分: 换了股票池或日期就视为新数据集, 必须重新训练。
        """
        hp = {
            "batch_size": self.batch_size,
            "max_formula_len": self.max_formula_len,
            "lr": self.lr,
            "entropy_coeff_max": self.entropy_coeff_max,
            "entropy_coeff_power": self.entropy_coeff_power,
            "entropy_collapse_thresh": self.entropy_collapse_thresh,
            "entropy_collapse_steps": self.entropy_collapse_steps,
            "entropy_floor": self.entropy_floor,
            "entropy_floor_thresh": self.entropy_floor_thresh,
            "entropy_floor_lambda": self.entropy_floor_lambda,
            "max_restarts": self.max_restarts,
            "restart_noise": self.restart_noise,
            "full_reset_every": self.full_reset_every,
            "partial_reset_layers": self.partial_reset_layers,
            "adaptive_noise": self.adaptive_noise,
            "noise_min": self.noise_min,
            "noise_max": self.noise_max,
            "noise_boost_factor": self.noise_boost_factor,
            "stagnation_window": self.stagnation_window,
            "elite_pool_size": self.elite_pool_size,
            "elite_replay_frac": self.elite_replay_frac,
            "elite_reward_scale": self.elite_reward_scale,
            "elite_decay": self.elite_decay,
            "elite_decay_half_life": self.elite_decay_half_life,
            "reward_ema_baseline": self.reward_ema_baseline,
            "reward_ema_decay": self.reward_ema_decay,
            "reward_ema_warmup": self.reward_ema_warmup,
            "use_lord": self.use_lord,
            # 3B-6: 开关会改变奖励 (预置暴露代理参与 corr penalty), 必须进指纹
            "exposure_penalty": self.exposure_penalty,
            "exposure_thresh": self.exposure_thresh,
            # 板块中性化会改变奖励口径 (IC 在去组均值后计算), 必须进指纹
            "industry_neutral": bool(self.neutral_gid is not None),
            "checkpoint_interval": self.checkpoint_interval,
            "n_folds": self.n_folds,
            "wf_gap": self.wf_gap,
            "wf_val_days": self.wf_val_days,
            "random_state": self.random_state,
            # 奖励/评分口径 (直接影响精英池打分, 改了就必须重训)
            "reward_ic_weight": self.bt.ic_weight,
            "reward_ir_weight": self.bt.ir_weight,
            "reward_layered_weight": self.bt.layered_weight,
            "reward_spread_weight": self.bt.spread_weight,
            # ("parsimony" 已从指纹移除: 机制已删除, 见 backtest.py"复杂度说明")
            "ic_gate_thresh": self.bt.ic_gate_thresh,
            "ic_gate_mult": self.bt.ic_gate_mult,
            "ic_neg_mult": self.bt.ic_neg_mult,
            "corr_thresh": self.bt.corr_thresh,
            "corr_penalty": self.bt.corr_penalty,
            # 样本密度门槛 (直接影响精英池打分口径, 改了必须重训)
            "min_daily_obs": self.bt.min_daily_obs,
            "min_daily_frac": self.bt.min_daily_frac,
            "min_valid_days": self.bt.min_valid_days,
            "min_valid_days_frac": self.bt.min_valid_days_frac,
        }
        # 数据域指纹 (由 pipeline 注入): 换股票池/改日期/改调仓周期都会使
        # 旧断点失效 -> 续训校验时判为不一致, 从头训练新一轮
        if self._resume_scope:
            hp["resume_scope"] = self._resume_scope
        return hp

    def save_checkpoint(self, step, path):
        os.makedirs(os.path.dirname(path), exist_ok=True)
        ckpt = {
            "step": step,
            "vocab_version": VOCAB_VERSION,
            "hyperparams": self._ref_params(),
            "model_state_dict": self.model.state_dict(),
            "optimizer_state_dict": self.opt.state_dict(),
            "best_score": self.best_score,
            "best_formula": self.best_formula,
            "best_snapshot": self._best_snapshot,
            "factor_pool": [(s, c, f) for s, c, f in self.factor_pool],
            "factor_pool_counter": self._factor_pool_counter,
            # 池成员的 token: 续训后仍能识别"候选就是库里这条", 否则同一条公式重评时
            # 会与自己比较 (R²=1) 被归零
            "pool_tokens": dict(self._pool_tokens),
            "elite_pool": [(s, c, f, b) for s, c, f, b in self._elite_pool],
            "elite_counter": self._elite_counter,
            "restart_count": self.restart_count,
            "training_history": self.training_history,
            # 续训保真: 采样用 torch Categorical, 精英回放用 np.random.choice。
            # 不保存 RNG 状态时, 续训后的采样序列与"连续训练"不同,
            # 无法复现同一轨迹 (2026-10-20 机制审计 T3 发现)。
            "torch_rng_state": torch.get_rng_state(),
            "numpy_rng_state": self._pack_numpy_rng(),
        }
        tmp = path + ".tmp"
        torch.save(ckpt, tmp)
        os.replace(tmp, path)

    def load_checkpoint(self, path):
        ckpt = torch.load(path, map_location=self.device)
        from .vocab import VocabVersionMismatchError
        FORMULA_VOCAB.verify(ckpt.get("vocab_version", ""))
        self.model.load_state_dict(ckpt["model_state_dict"], strict=False)
        self.opt.load_state_dict(ckpt["optimizer_state_dict"])
        self.best_score = ckpt.get("best_score", -float("inf"))
        self.best_formula = ckpt.get("best_formula")
        self._best_snapshot = ckpt.get("best_snapshot")
        self.factor_pool = list(ckpt.get("factor_pool", []))
        self._factor_pool_counter = ckpt.get("factor_pool_counter", self._factor_pool_counter)
        self._pool_tokens = dict(ckpt.get("pool_tokens", {}))
        self._elite_pool = list(ckpt.get("elite_pool", []))
        self._elite_counter = ckpt.get("elite_counter", self._elite_counter)
        # 清理旧版无去重逻辑产生的重复条目 (对齐原版 engine.py:1345, 3C 必修 2026-10-19)
        self._elite_pool = self._dedup_elite_pool(self._elite_pool)
        self.restart_count = ckpt.get("restart_count", 0)
        self.training_history = list(ckpt.get("training_history", []))
        self._ckpt_hyperparams = ckpt.get("hyperparams")
        # 恢复 RNG 状态, 使续训后的采样序列与连续训练一致
        # (旧断点没有这两个键, 保持向后兼容)
        if ckpt.get("torch_rng_state") is not None:
            torch.set_rng_state(ckpt["torch_rng_state"])
        if ckpt.get("numpy_rng_state") is not None:
            self._unpack_numpy_rng(ckpt["numpy_rng_state"])
        return ckpt.get("step", 0)
