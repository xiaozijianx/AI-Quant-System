// RL 因子挖掘 Alpine.js 逻辑
window.factorRlMining = {
  // ---- RL 强化学习因子挖掘 (阶段6.1 独立引擎, 深度复刻 AlphaMaster) ----
  rlBatchSize: 192,   // = 原版 BATCH_SIZE
  rlTrainSteps: 2000, // 本地保守默认; 原版建议 9000 (55 次重启需要更多步数, config.py TRAIN_STEPS)
  rlMaxLen: 8,
  rlLr: 0.001,
  rlEntropyMax: 1.0,
  rlRebalPeriod: 5,
  rlEliteSize: 60,    // = 原版 ELITE_POOL_SIZE
  rlEliteFrac: 0.25,  // = 原版 ELITE_REPLAY_FRAC
  rlMaxRestarts: 10,  // 本地保守默认; 原版建议 55 (config.py MAX_RESTARTS, 超过后强扰动继续)
  rlRestartNoise: 0.25, // = 原版 RESTART_NOISE
  rlIcWeight: 1.0,
  rlIrWeight: 0.3,
  // 3C 收官再定标 (2026-10-19): 分层/价差 0.2 -> 0.6/0.5, 量测显示原默认下两者
  // 方差占比仅 ~1%/~1.6% (辅助项形同虚设), 抬高后约 ~8%/~10%, IC 仍主导
  rlLayeredWeight: 0.6,
  rlSpreadWeight: 0.5,
  rlParsimony: 0.001,   // 已停用: parsimony 机制已删(原版没有), 键保留仅为兼容旧持久化

  rlMinDailyObs: 5,
  rlMinDailyFrac: 0.3,
  rlMinValidDays: 20,
  rlMinValidDaysFrac: 0.2,
  rlCorrThresh: 0.85,   // 3C 回标定: 对齐原版 CORR_THRESHOLD (config.py:133)
  // 3B-6 暴露惩罚 (默认关): 预置市值/波动/动量/流动性代理进 factor_pool,
  // 复用 corr penalty 给风格暴露型候选打折; 不改因子值
  rlExposurePenalty: false,
  rlExposureThresh: 0.5,  // 暴露阈值: 逐日截面 |corr| 时间中位; 独立于 corr_thresh
  // 板块中性化 (默认关): 按申万二级板块去组均值后再算奖励;
  // 池内只有一个板块时排序不变 (仅耗时增加), 混合池选股时才真正改变奖励口径
  rlIndustryNeutral: false,
  // 末折全量进梯度 (默认关): 在既有 walk-forward 折之后追加一折
  // train=[0, T-持有期)、val=[]，只进奖励梯度、不参与验证与冠军选择。
  // 作用: 现有布局下最近约 5 个月只当验证段、从不进梯度 (训练覆盖约 76%);
  // 打开后这段数据参与拟合，覆盖约 99%。代价: 每步多算一折，训练耗时约 +25%。
  rlExtraFullFold: false,
  // 附加折口径 (仅上面的开关打开时生效):
  //   full   = 全历史再拟合一遍 (尾部数据被稀释, 实际权重约 5%)
  //   tail   = 只覆盖原验证段 (尾部直接占 1/折数 权重, 约 20%)
  //   extend = 从原末折训练块起点覆盖到末端 (尾部权重约 11%)
  rlExtraFoldMode: 'full',
  rlReturnCandidates: 20,
  // ---- 一次大挖掘内的顺序子挖掘 (默认 3 轮) ----
  // 每轮独立随机轨迹, 第 i 轮的库 = 前 i-1 轮交付的因子 (严格串行, 不并发)。
  // 第 1 轮库为空 -> 目标与单次挖掘完全相同 (无损)。
  // 18 窗复核 (2026-11-10): 3 条组合的最差月 -10.5% -> -1.9%、负月 4/18 -> 1/18;
  // 第 4 轮起单因子塌陷、组合回落, 因此默认 3。
  rlSubruns: 3,
  // 正交残差 (默认开): 第 2 轮起改用"扣掉库能解释部分后的收益"作为目标,
  // 让后几轮去找前几轮没解释掉的增量信息。实测把新轮次与库的相关从 0.68~0.78
  // 压到 0.20~0.36。关掉则各轮都在原始收益上挖, 会越挖越同质。
  rlResidualTarget: true,
  // 临时因子库上限 (跨轮去重参考; 超过后按 |train IC| 淘汰)
  rlLibraryMax: 6,
  // 外部因子库表达式 (逗号分隔, 可选)。填了以后第 1 轮就在"扣掉这些因子"的残差目标上挖掘:
  // 库 = 你想避开的已知信号, 挖出来的就是它们的增量。
  // 18 窗实测: 库填 returns(20),ts_Stdev(returns(1),20) 时残差 IC 0.0493,
  // 而不填库(事后对同样两个因子做残差)只有 0.0279。
  rlLibraryExprs: '',
  // 残差库并入 Barra 价量风格 (SIZE/BETA/RESVOL/NONLINEAR_MV/LIQUIDITY, 共 5 条)。
  // 复用 pipeline 里已有的风格面板 (与因子库 BARRA_* 同算子口径), 不依赖表达式解析。
  // 不含 MOMENTUM(504 日): 预热不足会让残差回归隐性只用近期数据。
  rlResidualStyleLib: false,
  // 多头口径 (默认关): 第 4 分量由"多空价差(顶层-底层)"换成"多头超额(顶层-全池均值)"。
  // A 股只能做多, 而实测交付因子的多空价差里 67.8% 来自空头腿 (9.84),
  // 原口径等于把一半以上的奖励付给了拿不到的收益。IC/ICIR/分层单调性口径不变。
  rlRewardLongOnly: false,
  rlUseLord: true,
  // 测试段: 总数据区间最后 N 个交易日, 不参与训练/选择, 只做收尾复核。
  // 21 ≈ 1 个月; 0 = 不留测试段 (全部数据训练)。其余整段按 n_folds 切折。
  rlTestDays: 21,
  rlRandomState: 42,
  rlNIslands: 1,
  rlMigInterval: 100,
  rlUseGpu: false,
  rlNFolds: 5,
  // 训练内验证段长度 (交易日, 0 = 原版口径: 验证段长度 = 训练块长度)。
  // 设短可提高训练覆盖率 (更多数据进梯度), 代价是每折选型样本变少、冠军更噪。
  // 已裁决 (9.62): val=40 与"验证段=训练块(约93日)"打平, 但训练覆盖更高, 故默认 40;
  // val=25 太薄 (分层单调性 0.256 -> 0.056),不回退。
  rlValDays: 40,
  // 训练段与验证段之间的清洗间隔 (交易日)。标签是 5 日未来收益, >=5 即可去重叠;
  // 原版 20 (约一个月, 保守设置), 在布局跨度里只算一次, 不逐折扣。
  rlWfGap: 20,
  rlMinTestT: 2.0,
  rlPermN: 0,
  rlResume: false,
  rlUseBatchVm: false,
  rlMining: false,
  rlResult: null,
  rlProgress: null,
  rlLiveCurve: [],
  rlRestartLog: [],
  rlShowAdvanced: false,

  async runRl() {
    this.rlMining = true;
    this.stopMiningWatcher('rl');
    this.rlResult = null;
    this.rlProgress = null;
    this.rlLiveCurve = [];
    this.rlRestartLog = [];
    try {
      const body = {
        start_date: this.startDate,
        end_date: this.endDate,
        batch_size: this.rlBatchSize,
        train_steps: this.rlTrainSteps,
        max_formula_len: this.rlMaxLen,
        lr: this.rlLr,
        entropy_coeff_max: this.rlEntropyMax,
        rebal_period: this.rlRebalPeriod,
        elite_pool_size: this.rlEliteSize,
        elite_replay_frac: this.rlEliteFrac,
        max_restarts: this.rlMaxRestarts,
        restart_noise: this.rlRestartNoise,
        reward_ic_weight: this.rlIcWeight,
        reward_ir_weight: this.rlIrWeight,
        reward_layered_weight: this.rlLayeredWeight,
        reward_spread_weight: this.rlSpreadWeight,
        // 多头口径: 第 4 分量换成"顶层 - 全池均值"(不奖励空头腿), 见顶部注释
        reward_long_only: this.rlRewardLongOnly,
        // parsimony 已删除(后端拒绝未知键无害, 但不再发送, 见 rl.js 顶部注释)
        min_daily_obs: this.rlMinDailyObs,
        min_daily_frac: this.rlMinDailyFrac,
        min_valid_days: this.rlMinValidDays,
        min_valid_days_frac: this.rlMinValidDaysFrac,
        corr_thresh: this.rlCorrThresh,
        exposure_penalty: this.rlExposurePenalty,
        exposure_thresh: this.rlExposureThresh,
        industry_neutral: this.rlIndustryNeutral,
        extra_full_fold: this.rlExtraFullFold,
        extra_fold_mode: this.rlExtraFoldMode,
        return_candidates: this.rlReturnCandidates,
        // 顺序子挖掘: 总步数平均分给各轮; 第 2 轮起可切换为正交残差目标
        subruns: this.rlSubruns,
        residual_target: this.rlResidualTarget,
        library_max: this.rlLibraryMax,
        // 外部因子库: 非空时第 1 轮即对它们做正交残差 (挖已知信号的增量)
        library_exprs: (this.rlLibraryExprs || '')
          .split(',').map(s => s.trim()).filter(Boolean),
        // 残差库并入 5 条 Barra 价量风格 (与上面表达式库合并)
        residual_style_lib: this.rlResidualStyleLib,
        use_lord: this.rlUseLord,
        test_days: this.rlTestDays,
        val_days: this.rlValDays,
        wf_gap: this.rlWfGap,
        random_state: this.rlRandomState,
        n_islands: this.rlNIslands,
        migration_interval: this.rlMigInterval,
        use_gpu: this.rlUseGpu,
        n_folds: this.rlNFolds,
        min_test_t: this.rlMinTestT,
        perm_n: this.rlPermN,
        resume: this.rlResume,
        use_batch_vm: this.rlUseBatchVm,
      };
      if (this.poolType && this.poolType !== 'active' && this.poolRef) {
        body.pool_type = this.poolType;
        body.pool_ref = this.poolRef;
      } else if (this.stockCodes.length > 0) {
        body.stock_codes = this.stockCodes;
      }
      const r = await this.postSse('/api/factor/mine_rl/stream', body, (ev, data) => {
        if (!data) return;
        if (ev === 'progress') {
          this.rlProgress = data;
          if (!this.rlLiveCurve) this.rlLiveCurve = [];
          this.rlLiveCurve.push({step: data.step, best_score: data.best_score, avg_reward: data.avg_reward, entropy: data.entropy});
          this.$nextTick(() => this.drawRlCurve(this.rlLiveCurve));
        } else if (ev === 'restart') {
          this.rlRestartLog.push(data);
        }
      });
      this.rlResult = r;
      this.$nextTick(() => this.drawRlCurve(r.training_history || []));
    } catch (e) {
      this.showToast('RL挖掘失败: ' + e.message, 'error');
    } finally {
      this.rlMining = false;
      this.rlProgress = null;
    }
  },

  drawRlCurve(curve) {
    if (!curve || !curve.length) return;
    const el = document.getElementById('rl-training-chart');
    if (!el) return;
    const steps = curve.map(d => d.step ?? d.gen ?? 0);
    const data = [
      {type: 'scatter', x: steps, y: curve.map(d => d.best_score), name: 'best_score', mode: 'lines+markers', line: {color: '#3b82f6'}},
      {type: 'scatter', x: steps, y: curve.map(d => d.avg_reward), name: 'avg_reward', mode: 'lines+markers', line: {color: '#10b981'}},
      {type: 'scatter', x: steps, y: curve.map(d => d.entropy), name: 'entropy', mode: 'lines+markers', yaxis: 'y2', line: {color: '#f59e0b'}},
    ];
    const layout = {
      margin: {l: 50, r: 50, t: 10, b: 30},
      yaxis: {title: '得分'},
      yaxis2: {title: '熵', overlaying: 'y', side: 'right'},
      legend: {x: 0.7, y: 0.9},
      showlegend: true,
    };
    if (el.data) {
      Plotly.react('rl-training-chart', data, layout);
    } else {
      Plotly.newPlot('rl-training-chart', data, layout, {responsive: true});
    }
  },

  // 测试段内分段一致性: "2/2 同号"；未评估(窗口数=0)显示 "-"
  fmtSplit(c) {
    if (!c || !c.split_n_windows) return '-';
    const ratio = (c.split_same_sign_ratio == null) ? 0 : c.split_same_sign_ratio;
    const same = Math.round(ratio * c.split_n_windows);
    return same + '/' + c.split_n_windows + ' 同号';
  },

  // 参数预设: 把已验证过的配置组合固化, 避免手调时漏项或配错
  //   推荐  = 9.78/9.79 的结论配置 (3 轮 + 正交残差 + val40/gap20)
  //   单次  = 旧行为 (单次挖掘 + 原版验证段), 用于对照或快速验证
  rlPresets: [
    {key: 'rec', name: '推荐：3 轮 + 正交残差', patch: {
      rlSubruns: 3, rlResidualTarget: true, rlLibraryMax: 6, rlLibraryExprs: '',
      rlResidualStyleLib: false,
      rlValDays: 40, rlWfGap: 20, rlNFolds: 5}},
    {key: 'single', name: '单次挖掘（旧行为）', patch: {
      rlSubruns: 1, rlResidualTarget: false, rlLibraryMax: 6, rlLibraryExprs: '',
      rlResidualStyleLib: false,
      rlValDays: 0, rlWfGap: 20, rlNFolds: 5}},
    {key: 'incr', name: '增量挖掘（Barra 风格+反转）', patch: {
      rlSubruns: 1, rlResidualTarget: true, rlLibraryMax: 6,
      rlLibraryExprs: 'returns(20)', rlResidualStyleLib: true,
      rlValDays: 40, rlWfGap: 20, rlNFolds: 5}},
    {key: 'fast', name: '快速：2 轮 + 正交残差', patch: {
      rlSubruns: 2, rlResidualTarget: true, rlLibraryMax: 6, rlLibraryExprs: '',
      rlResidualStyleLib: false,
      rlValDays: 40, rlWfGap: 20, rlNFolds: 4}},
  ],
  rlPresetSel: '',

  rlApplyPreset() {
    const p = (this.rlPresets || []).find(x => x.key === this.rlPresetSel);
    if (!p) {
      this.showToast('请先选择一个预设', 'error');
      return;
    }
    Object.assign(this, p.patch);
    this.showToast('已应用预设：' + p.name, 'success');
  },

  // ---- 正交残差库: 从因子库勾选 (与手填表达式双向兼容) ----
  rlLibPickerOpen: false,
  rlLibPick: [],
  rlLibSearch: '',

  rlOpenLibPicker() {
    // 打开时按当前表达式反查已勾选的因子, 保证手填与勾选状态一致
    const exprs = (this.rlLibraryExprs || '').split(',').map(s => s.trim()).filter(Boolean);
    this.rlLibPick = (this.factors || [])
      .filter(f => exprs.includes((f.formula || '').trim()))
      .map(f => f.factor_id);
    this.rlLibSearch = '';
    this.rlLibPickerOpen = true;
  },

  rlLibFiltered() {
    const kw = (this.rlLibSearch || '').trim().toLowerCase();
    let arr = this.factors || [];
    if (kw) {
      arr = arr.filter(f => ((f.name || '') + ' ' + (f.formula || '')).toLowerCase().includes(kw));
    }
    return arr.slice(0, 200);
  },

  rlLibToggle(id) {
    const i = this.rlLibPick.indexOf(id);
    if (i >= 0) this.rlLibPick.splice(i, 1);
    else this.rlLibPick.push(id);
  },

  rlLibClear() {
    this.rlLibPick = [];
  },

  rlLibConfirm() {
    const exprs = [];
    for (const id of this.rlLibPick) {
      const f = (this.factors || []).find(x => x.factor_id === id);
      const e = ((f && f.formula) || '').trim();
      if (e && !exprs.includes(e)) exprs.push(e);
    }
    this.rlLibraryExprs = exprs.join(',');
    this.rlLibPickerOpen = false;
    this.showToast('已选 ' + exprs.length + ' 个库因子', 'success');
  },

  // 把本次挖掘每一轮的交付因子批量入库, 并整组带入"多因子分析"。
  // 跳过逐条查重 (会连续等多次 30s), 重复性可事后用候选表的单条入库确认。
  // 衔接方式与原 GP 子页的批量入库一致 (GP 子页已下线): 收集 factor_id -> 去重合并进已选因子
  // -> 切 Tab -> 自动执行数据准备, 不重造多因子合成。
  async rlBatchSaveAndSynth() {
    const subs = (this.rlResult?.subruns || []).filter(s => s.expr);
    if (!subs.length) {
      this.showToast('没有可入库的子挖掘结果', 'error');
      return;
    }
    const savedIds = [];
    for (const s of subs) {
      const c = (this.rlResult?.candidates || []).find(x => x.expr === s.expr);
      if (!c) continue;
      const fid = await this.rlSaveOne(c, true);
      if (fid) savedIds.push(fid);
    }
    if (!savedIds.length) {
      this.showToast('无因子入库成功, 未带入多因子', 'error');
      return;
    }
    for (const fid of savedIds) {
      if (!this.selectedFactors.includes(fid)) this.selectedFactors.push(fid);
    }
    this.showToast('已入库 ' + savedIds.length + ' 个因子并带入多因子分析', 'success');
    this.activeTab = 'multifactor';
    this.$nextTick(async () => {
      if (this.selectedFactors && this.selectedFactors.length) {
        await this.runMultiPrep();
      }
    });
  },

  // 子挖掘结果表里的"入库": 按表达式找回它在候选表里的完整指标再入库,
  // 避免用精简后的子挖掘记录丢掉 OOS/显著性等字段。
  rlSaveSubrun(s) {
    const c = (this.rlResult?.candidates || []).find(x => x.expr === s.expr);
    if (!c) {
      this.showToast('该轮因子未进入候选表（可能被收尾去冗余剔除）', 'error');
      return;
    }
    this.rlSaveOne(c);
  },

  async rlSaveOne(c, skipDup) {
    const factor_id = 'rl_' + Date.now().toString(36) + '_' + Math.random().toString(36).slice(2, 6);
    const desc = ['RL强化学习挖掘复合因子',
                  'RankIC=' + (c.rank_ic != null ? c.rank_ic.toFixed(4) : ''),
                  'ICIR=' + (c.rank_ic_ir != null ? c.rank_ic_ir.toFixed(4) : ''),
                  '方向=' + (c.direction === 1 ? '正向' : '反向'),
                  'OOS=' + (c.oos_ok ? '通过' : '未过')
                    + '(IC=' + (c.test_rank_ic != null ? c.test_rank_ic.toFixed(4) : 'NA')
                    + ' t=' + (c.test_t != null ? c.test_t.toFixed(2) : 'NA') + ')',
                  '分段=' + this.fmtSplit(c),
                  'P值=' + (c.p_value != null ? c.p_value.toFixed(4) : 'NA')].join(' | ');
    const body = {
      factor_id,
      name: 'RL复合_' + c.expr.slice(0, 20),
      expression: c.expr,
      category: '复合',
      description: desc,
      direction: c.direction === -1 ? 'negative' : 'positive',
      is_custom: true,
    };
    try {
      // 入库前查重: 与库内已有因子的最大逐日截面相关超过阈值时让用户确认。
      // 多因子组合的价值取决于互补性, 把同一个东西存多份既不加分还占权重。
      // 批量入库 (skipDup=true) 时跳过, 否则每条约等 30 秒。
      if (!skipDup) {
        try {
          const dup = await this.api('/api/factor/dup_check', {method: 'POST', body: JSON.stringify({
            expression: c.expr,
            pool_type: this.poolType, pool_ref: this.poolRef,
            stock_codes: (this.stockCodes || []),
            start_date: this.startDate, end_date: this.endDate,
            rebal_period: this.rlRebalPeriod,
          })});
          if (dup && (dup.max_abs_corr || 0) > 0.7) {
            const mt = (dup.top || [])[0] || {};
            const ok = window.confirm(
              '该因子与库内「' + (mt.name || mt.factor_id || '未知') + '」的截面相关为 '
              + Number(mt.corr || 0).toFixed(2) + '（共比对 ' + (dup.n_checked || 0) + ' 条），'
              + '可能是重复内容。仍要入库吗？');
            if (!ok) return null;
          }
        } catch (e) {
          // 查重失败不阻塞入库
        }
      }
      await this.api('/api/factor/save', {method: 'POST', body: JSON.stringify(body)});
      this.showToast('已入库: ' + factor_id, 'success');
      this.loadFactors();
      return factor_id;
    } catch (e) {
      this.showToast('入库失败: ' + e.message, 'error');
      return null;
    }
  },
};
