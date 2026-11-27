// 轮动中心前端逻辑 (P1: 概览 + 概念强度 + 概念生命周期 + 详情)
// 技术栈: Alpine + Plotly + 现有 App 公共层, 不引入新框架。
(function () {
  'use strict';

  // 结构阶段颜色按指定语义: 冰点深蓝、发酵浅绿、主升亮橘黄、高潮大红、分歧淡黄、退潮天蓝
  const STAGES = [
    { key: 'ice',     label: '冰点', color: '#1f4e79' },
    { key: 'ferment', label: '发酵', color: '#9ccf9c' },
    { key: 'advance', label: '主升', color: '#f57c00' },
    { key: 'climax',  label: '高潮', color: '#e53935' },
    { key: 'diverge', label: '分歧', color: '#f7d774' },
    { key: 'ebb',     label: '退潮', color: '#4fc3f7' },
  ];

  // 11 档配色 (2026-11-27 重排): 两个维度同时编码, 色条本身就是一张"位置×活跃"图。
  //   色相 = 位置(低→中→强→高 = 灰蓝 → 钢蓝 → 琥珀橙 → 红 → 紫)
  //   明度 = 活跃(静档压暗偏灰, 动档更亮更饱和)
  // 这样连续几天的状态条能直接看出"往上升还是往下掉", 而不是靠记 11 个名字;
  // 同块内用相邻色相过渡, 避免高位三档糊成一片。
  const HMM_STAGES = [
    // 低位(0-2): 冷蓝, 从"没人管"到"开始有人抢"
    { key: 'ice',         label: '冰点',     color: '#5c6b7a', block: 'low' },
    { key: 'low_shift',   label: '低位异动', color: '#39709c', block: 'low' },
    { key: 'low_start',   label: '低位启动', color: '#2b8fc7', block: 'low' },
    // 中位(3-5): 土黄→琥珀→橙, 缩量是最"闷"的一档, 涨停是最热的一档
    { key: 'mid_shrink',  label: '中位缩量', color: '#b8a06a', block: 'mid' },
    { key: 'mid_diverge', label: '中位分歧', color: '#dfa13a', block: 'mid' },
    { key: 'mid_limit',   label: '中位涨停', color: '#e0761c', block: 'mid' },
    // 强势(6-7): 红, 越强越深
    { key: 'advance',     label: '主升',     color: '#d94a2b', block: 'strong' },
    { key: 'climax',      label: '高潮',     color: '#a21c1c', block: 'strong' },
    // 高位(8-10): 紫, 滞涨(有涨停但60日线先掉) → 横盘(没涨停) → 冲高(加速)
    { key: 'high_stall',  label: '高位滞涨', color: '#8e6bbf', block: 'high' },
    { key: 'high_flat',   label: '高位横盘', color: '#6d5aa8', block: 'high' },
    { key: 'high_spike',  label: '高位冲高', color: '#4a148c', block: 'high' },
  ];
  // 颜色/标签查找表: 两套并集, 页面无需知道当前是哪一套
  const STAGE_LOOKUP = STAGES.concat(HMM_STAGES);

  // 非数值列的语义排序: 数值越小越靠前, 避免按字符串字典序出现"疲软→领先→滞后"这类怪顺序
  const TREND_SORT_RANK = {
    '领先': 0, '改善': 1, '疲软': 2, '滞后': 3,
  };
  const AXIS_TAG_SORT_RANK = {
    '重点观察': 0,
    '风险优先': 1,
    '待确认': 2,
    '事件观察': 3,
    '事件观察(待结构确认)': 4,
    '强度观察': 5,
    '弱势': 6,
    '无事件': 7,
  };
  // 决策标签的展示顺序: 与排序权重一致, 供主表标签筛选条使用
  const AXIS_TAG_ORDER = [
    '重点观察', '风险优先', '待确认', '事件观察',
    '事件观察(待结构确认)', '强度观察', '弱势', '无事件',
  ];
  // 11 档口径的决策标签: Q8 = 结构机会 × 风险三分位, 五档; 顺序即由好到差
  const AXIS_TAG_ORDER_HMM = [
    '强势机会', '机会', '中性观察', '谨慎', '高风险',
  ];
  const AXIS_TAG_SORT_RANK_HMM = {
    '强势机会': 0, '机会': 1, '中性观察': 2, '谨慎': 3, '高风险': 4,
  };
  // 当日爆发: 标签是主值, 分数只在同档内比较
  const DAY_TIER_RANK = {
    burst: 0, rising: 1, steady: 2, fading: 3, dormant: 4,
  };
  // 风险原因: 与后端 M8 风险权重一致, 标签严重度越高越靠前
  const RISK_REASON_WEIGHT = {
    '高位分歧': 4, '成交拥挤': 3, '断板风险': 2,
    '高位板': 1, '广度偏弱': 1,
  };
  // 今日变化: 跳级/反复优先于普通迁移
  const CHANGE_SORT_RANK = { jump: 0, repeat: 1, normal: 2, unknown: 3 };
  // 启动确认: T1 优先于 T2
  const IGNITION_SORT_RANK = { T1: 0, T2: 1 };

  // 详情抽屉指标释义: 悬停标签时展示, 与主表列读法保持同一口径
  const METRIC_HELP = {
    'B1 状态': '结构确认阶段 × 趋势档 × 方向的复合标签；结构来自 state_v2，趋势档按统一分 3 日平滑，方向看趋势状态。',
    '结构 / 趋势档 / 方向': '结构=state_v2 确认阶段；趋势档 <40 弱、40-70 中、>=70 强；方向=领先/改善向上、疲软/滞后向下。',
    '状态天数 / 待确认': '当前 B1 状态连续停留的交易日数；“→”后是待确认的下一个状态。',
    '统一分 / 排名': '统一分 0-100，当日截面常见 20-65，>70 偏强；排名是当日统一分从高到低的名次。',
    '近 3 日排名变化': '↑ 表示名次前进（数字变小），↓ 表示名次后退；对比 3 个交易日前。',
    '近 5 日排名变化': '↑ 表示名次前进，↓ 表示名次后退；对比 5 个交易日前。',
    '强度分位 / 方向': '强度分位是统一分的当日截面百分位；方向是统一分近 3 日变化（走强/走弱/持平）。',
    '当日档位 / 质量': '档位：爆发>走强>平稳>断板>休眠；质量强/中/弱对应 3 日再爆发率 83.4%/69.1%/55.3%。',
    '趋势状态': 'RRG 位置：领先、改善偏强，疲软、滞后偏弱；只描述趋势，不直接给机会。',
    '涨停 / 新首板': '当日涨停家数与首次涨停家数，是 Q5b 当日档位的输入。',
    '连板 / 最高板': '连板家数与概念内最高连板高度；2 板以上偏强。',
    '断板 / 晋级率': '断板家数与昨日涨停今日晋级比例；晋级率越高，接力越强。',
    '上涨占比 / MA20': '成分股上涨占比与站上 MA20 占比；当日截面常见上涨 10-45%、MA20 5-25%。',
    '成交占比 / 拥挤度': '概念成交额占全市场比重与拥挤分位；拥挤度越高，Q4a 风险越大。',
    '龙头 / 成交占比': '概念内最高连板股及其成交额占概念比重；占比过高说明资金集中。',
    '情绪分（S 输入）': '情绪分位，是统一分情绪项的输入；不单独作为判断。',
    '成分股': '概念当前成分股数量，只影响统计口径，不是强弱指标。',
    '广度覆盖': '有行情/广度数据的成分股占比；<60% 时广度指标可能不完整。',
    '组合判断': 'Q8 标签，由机会、强度、风险合成；各标签历史组均收益见主表「列读法」。',
    '机会 O / 来源': '事件门控机会分位，只有 E1/T1T2 事件有值；来源为事件类型，无事件时为“无”。',
    '风险 R / 原因': '风险分位（换手 0.65 + 拥挤 0.35），>=80 为高风险；后面是主要风险标签。',
    '当期启动 / 读法': '当日启动确认概率与读法；T1 强于 T2，未确认时为 0%。',
    '未来启动 / 佐证 v2': '主口径 B1 未来 3 日启动概率 / v2 模型同日对照；佐证不参与排序。',
    '3 日退潮 / 佐证 v2': '主口径 B1 未来 3 日退潮概率 / v2 模型同日对照。',
    '5 日回撤 / 佐证 Q4a': '主口径=波动+拥挤复合分桶校准；佐证=Q4a 风险分箱历史回撤率。',
    '3 日爆发 / 佐证 v3': '主口径 B1 未来 3 日爆发概率 / v3 模型同日对照。',
    '状态迁移': '前一交易日 B1 状态 → 当前状态；用于确认是否刚发生迁移。',
    '轮动排名（旧）': '旧轮动体系字段，不参与当前判断。',
    '强度分（旧）': '旧轮动强度分，不参与当前判断；当前看统一分。',
    '综合分（旧）': '旧轮动综合分，不参与当前判断。',
    '旧综合分': '旧综合分，不参与当前判断。',
    '旧相位': '旧相位标签，不参与当前判断。',
    'v2 状态': 'state_v2 的结构阶段，仅作 B1 对照。',
    '状态分 / 置信度': 'v2 状态模型的状态分与置信度，B1 主口径下不参与判断。',
    '趋势过滤': '旧 RRG MA60 过滤标记，不参与当前判断。',
    'RS-Ratio / RS-Mom': 'RRG 原始输入，只用于生成趋势状态。',
    '趋势分': 'RRG 趋势原始分，只用于生成趋势状态。',
    '动量 Z / 相对强度 Z': '旧因子诊断字段，不参与当前判断。',
    '量能 Z': '旧因子诊断字段，不参与当前判断。',
    'ROC20': '20 日涨幅，旧因子诊断字段。',
    'MA20 斜率 / 加速度': '旧因子诊断字段，不参与当前判断。',
    'MACD 柱 / 变化': '旧因子诊断字段，不参与当前判断。',
  };

  const VIEWS = [
    { key: 'overview',          label: '概览',       disabled: false, desc: '市场状态 + 强势主线 + 发酵/退潮 + 风险' },
    { key: 'concept-strength',  label: '概念强度',   disabled: false, desc: '概念轮动强度热力图与排名变化' },
    { key: 'evaluation',        label: '评估',       disabled: false, desc: '前瞻收益、IC、分组与阶段/置信度诊断' },
  ];

  // Plotly 懒加载: 首屏不再下载图表库, 首次真正需要画图时再注入脚本
  let plotlyPromise = null;
  function ensurePlotly() {
    if (window.Plotly) return Promise.resolve(window.Plotly);
    if (plotlyPromise) return plotlyPromise;
    plotlyPromise = new Promise((resolve, reject) => {
      const script = document.createElement('script');
      script.src = 'https://cdn.plot.ly/plotly-2.35.2.min.js';
      script.async = true;
      script.onload = () => resolve(window.Plotly);
      script.onerror = () => {
        plotlyPromise = null;
        reject(new Error('图表库加载失败'));
      };
      document.head.appendChild(script);
    });
    return plotlyPromise;
  }

  window.rotationHubApp = function () {
    return {
      loading: false,
      taskRunning: false,
      taskMessage: '',
      polling: null,
      statusText: '就绪',
      view: 'overview',
      days: 20,
      endDate: '',
      views: VIEWS,
      stageLegend: STAGES,
      // 当前状态口径是否是 11 档(由后端 state_mode 决定): 详情里的状态条/说明按它切换展示维度
      hmmMode: false,

      overview: {
        date: null,
        market: {},
        counts: { stage_counts: {} },
        strong: [], ferment: [], ebb: [], risk: [],
        suspected_start: [], climax_risk: [],
        start_counts: {}, climax_counts: {},
        recent_ebb_events: [],
        ignition_observations: { items: [], t3_count: 0 },
        market_breadth: { loading: true },
        conclusion: [],
        health: { items: [], warnings: [], loading: true },
      },
      strength: { dates: [], ranks: [], cells: [], table: [], has_data: false, date: null },
      sentiment: { dates: [], concepts: [], cells: [], scatter: [], table: [], has_data: false, date: null },
      // 概念强度/生命周期按视图懒加载, 概览页不再无条件拉两份时间线
      strengthLoaded: false,
      sentimentLoaded: false,
      _timelinePending: {},
      evalData: null,
      evalLoading: false,
      evalHorizon: 5,
      evalTopN: 20,
      evalError: '',
      calibData: null,
      calibLoading: false,
      calibError: '',
      stateData: null,
      stateLoading: false,
      stateError: '',
      stateMinMembers: 10,
      stateTopN: 20,
      stateDays: 60,
      eventsData: null,
      eventsLoading: false,
      eventsError: '',
      eventLive: null,
      eventLiveLoading: false,
      eventLiveError: '',
      acceptance: null,
      acceptanceLoading: false,
      acceptanceError: '',
      riskData: null,
      riskLoading: false,
      riskError: '',
      riskScoreData: null,
      riskScoreLoading: false,
      riskScoreError: '',
      ignitionData: null,
      ignitionLoading: false,
      ignitionError: '',
      mlData: null,
      mlLoading: false,
      mlError: '',
      threeAxisData: null,
      threeAxisLoading: false,
      threeAxisError: '',
      stateCardData: null,
      stateCardLoading: false,
      stateCardError: '',
      stateCardTopN: 20,
      statePriorData: null,
      statePriorLoading: false,
      statePriorError: '',
      startEvalData: null,
      startEvalLoading: false,
      startEvalError: '',
      riskBreakdownData: null,
      riskBreakdownLoading: false,
      riskBreakdownError: '',
      observationData: null,
      observationLoading: false,
      observationError: '',
      modelData: null,
      modelLoading: false,
      modelError: '',
      // M7 退潮模型(e1/e2)重训表单; 生产退潮概率已切 P5(e_v3_10/20), 此区仅保留历史模型运维
      modelForm: { version: 'e3', start: '2026-08-03', end: '', label: 'e_v2' },
      modelAction: '',
      membersData: null,
      membersLoading: false,
      membersError: '',
      membersHotP: 0.1,
      displayGroups: null,
      displayGroupsLoading: false,
      aliasGrouping: false,

      selected: null,
      detail: null,
      detailLoading: false,
      detailTimeline: null,
      detailTimelineLoading: false,
      marketSort: 'unified_rank',
      marketDir: 'asc',
      marketPage: 0,
      marketPageSize: 50,
      // 全市场明细的展示过滤: 只影响前端分页, 不改动后端排序与口径
      marketStageFilter: '',
      marketTagFilter: '',
      marketEventOnly: false,
      // 变化与预测列: 默认全开, 可在「列显示」里按需收起
      marketColOpen: false,
      marketExtraCols: {
        change: true,
        ignition: true,
        start_next3: true,
        next3: true,
        ebb_10d: true,
        drawdown_5d: true,
        burst_3d: true,
        watch: true,
      },
      section3Loaded: false,
      section3Loading: false,
      _section3Observer: null,
      // 事件浏览抽屉: Q6 事件流的全量列表
      eventDrawerOpen: false,
      eventDrawerType: '',
      eventDays: 5,
      eventsData: null,
      eventsLoading: false,
      eventsError: '',
      // 健康/广度异步加载令牌: 切换日期/视图时丢弃过期响应
      _extrasToken: 0,
      overviewMoreOpen: false,
      opsOpen: false,
      evalTab: 'health',
      rowHealthData: null,
      rowHealthLoading: false,
      rowHealthError: '',
      pendingEntity: '',
      pendingEntityDate: '',

      _strengthMap: {},
      _strengthByCode: {},
      _sentimentMap: {},
      _scatterBound: false,

      async init() {
        this._parseUrl();
        await this.loadAll();
        await this.loadStatus();
        if (this.view === 'evaluation') {
          // 评估页按当前 tab 懒加载; 运行健康默认先加载, 研究档案切过去再算
          this.loadEvalTab();
        }
        if (this.pendingEntity) {
          await this.selectConcept(this.pendingEntity, this.pendingEntityDate || this.overview.date);
        }
      },

      _parseUrl() {
        const p = new URLSearchParams(window.location.search);
        const v = p.get('view');
        if (VIEWS.some(x => x.key === v)) this.view = v;
        const d = Number(p.get('days'));
        if ([5, 10, 20].includes(d)) this.days = d;
        this.endDate = p.get('date') || '';
        this.pendingEntity = p.get('entity') || '';
        this.pendingEntityDate = p.get('edate') || '';
      },

      _updateUrl() {
        const p = new URLSearchParams();
        p.set('view', this.view);
        p.set('days', String(this.days));
        if (this.endDate) p.set('date', this.endDate);
        if (this.selected && this.selected.code) {
          p.set('entity', this.selected.code);
          p.set('edate', this.selected.date || '');
        }
        window.history.replaceState(null, '', '?' + p.toString());
      },

      async loadAll() {
        this.loading = true;
        this.statusText = '加载中...';
        try {
          const dateQuery = this.endDate ? `&date=${this.endDate}` : '';
          // 第一段先加载: 概览摘要很小, 先让市场背景与结论显示出来
          const sum = await App.get(
            `/api/rotation-hub/overview?compact=summary${dateQuery}`);
          const resolved = sum && sum.ok !== false && sum.date
            ? sum.date : this.endDate;
          const tableQuery = resolved ? `&date=${resolved}` : '';
          const tbl = await App.get(
            `/api/rotation-hub/overview?compact=table${tableQuery}`);
          const base = sum && sum.ok !== false ? sum : this.emptyOverview();
          this.overview = {
            ...this.emptyOverview(),
            ...base,
            market_table: (tbl && tbl.market_table) || [],
          };
          this.marketPage = 0;
          // 图例由后端给(6 档或 11 档), 页面不写死; 缺失时按 state_mode 回落到对应那套,
          // 再不行才用内置 6 档 —— 否则 11 档数据配 6 档图例, 筛选条只剩"冰点"有计数。
          this.hmmMode = String((this.overview && this.overview.state_mode) || '')
            .indexOf('hmm') === 0;
          if (Array.isArray(this.overview.stage_legend)
              && this.overview.stage_legend.length) {
            this.stageLegend = this.overview.stage_legend.map(s => ({
              ...s,
              color: this.stageColor(s.key),
            }));
          } else if (this.hmmMode) {
            this.stageLegend = HMM_STAGES.map(s => ({
              ...s,
              color: this.stageColor(s.key),
            }));
          } else {
            this.stageLegend = STAGES;
          }
          this.section3Loaded = false;
          this.section3Loading = false;
          // 概念强度/生命周期只在当前视图需要时加载
          this.strengthLoaded = false;
          this.sentimentLoaded = false;
          this.strength = this.emptyStrength();
          this.sentiment = this.emptySentiment();
          if (!this.endDate && this.overview.date) this.endDate = this.overview.date;
          await this._ensureActiveTimeline();
          this._buildMaps();
          this._updateStatusText();
          // 健康/广度冷启动慢, 主表渲染后再异步补, 不阻塞首屏
          this.loadSlowExtras();
          this.$nextTick(() => {
            this.drawScatter();
            this.initSection3Observer();
            if (this.selected) this.drawDetailCharts();
          });
        } catch (e) {
          console.error('加载轮动中心失败:', e);
          this.statusText = '加载失败: ' + e.message;
          App.toast('加载轮动中心失败', 'danger');
        } finally {
          this.loading = false;
        }
      },

      // 首屏渲染后再补健康与广度: 两者冷启动各约 7-10 秒, 不阻塞主内容
      async loadSlowExtras() {
        const token = ++this._extrasToken;
        const date = this.overview.date || this.endDate || '';
        try {
          const dateQuery = date ? `?date=${encodeURIComponent(date)}` : '';
          const [h, b] = await Promise.all([
            App.get('/api/rotation-hub/health'),
            App.get('/api/rotation-hub/market-breadth' + dateQuery),
          ]);
          if (token !== this._extrasToken) return;
          if (h) this.overview.health = h;
          if (b) this.overview.market_breadth = b;
        } catch (e) {
          if (token !== this._extrasToken) return;
          console.warn('加载健康/广度失败:', e);
          this.overview.health = { items: [], warnings: [], loading: false };
          this.overview.market_breadth = { ok: false, loading: false };
        }
      },

      // 当前视图对应的概念维度时间线, 概览页不加载
      async _ensureActiveTimeline() {
        if (this.view === 'concept-strength') await this.ensureTimeline('strength');
        if (this.view === 'concept-sentiment') await this.ensureTimeline('sentiment');
      },

      async ensureTimeline(kind) {
        const flag = kind === 'strength' ? 'strengthLoaded' : 'sentimentLoaded';
        if (this[flag]) return;
        if (this._timelinePending[kind]) return this._timelinePending[kind];
        const view = kind === 'strength' ? 'concept-strength' : 'concept-sentiment';
        const end = this.endDate ? `&end_date=${this.endDate}` : '';
        const url = `/api/rotation-hub/timeline?view=${view}&days=${this.days}${end}`;
        this._timelinePending[kind] = App.get(url)
          .then(res => {
            const data = res && res.ok !== false ? res
              : (kind === 'strength' ? this.emptyStrength() : this.emptySentiment());
            if (kind === 'strength') this.strength = data;
            else this.sentiment = data;
            this[flag] = true;
            this._buildMaps();
            this._updateStatusText();
          })
          .catch(e => {
            console.error('加载' + (kind === 'strength' ? '概念强度' : '概念生命周期') + '失败:', e);
          })
          .finally(() => { this._timelinePending[kind] = null; });
        return this._timelinePending[kind];
      },

      _updateStatusText() {
        const parts = [`数据 ${this.overview.date || '-'}`];
        if (this.strengthLoaded) parts.push(`强度 ${this.strength.dates.length} 日`);
        if (this.sentimentLoaded) parts.push(`生命周期 ${this.sentiment.dates.length} 日`);
        this.statusText = parts.join(' · ');
      },

      emptyOverview() {
        return { date: null, market: {}, market_state: {}, market_regime_xsec: {},
                 counts: { stage_counts: {} }, strong: [], ferment: [], ebb: [], risk: [],
                 suspected_start: [], climax_risk: [], start_counts: {}, climax_counts: {},
                 recent_ebb_events: [], ignition_observations: { items: [], t3_count: 0 },
                 shadow_events: { groups: [], total: 0 }, stage_changes: [],
                 next3_forward: [], ebb_risk_10d: [], shadow_v3: null,
                 top_burst_3d: [], top_drawdown_5d: [],
                 market_table: [], signal_meta: {},
                 market_breadth: { loading: true }, conclusion: [],
                 health: { items: [], warnings: [], loading: true } };
      },

      initSection3Observer() {
        if (this._section3Observer) {
          this._section3Observer.disconnect();
          this._section3Observer = null;
        }
        if (this.section3Loaded) return;
        const el = document.getElementById('hubSection3');
        if (!el) return;
        if (!('IntersectionObserver' in window)) {
          this.loadSection3();
          return;
        }
        this._section3Observer = new IntersectionObserver((entries) => {
          if (entries.some(e => e.isIntersecting)) {
            this.loadSection3();
            if (this._section3Observer) {
              this._section3Observer.disconnect();
              this._section3Observer = null;
            }
          }
        }, { rootMargin: '300px' });
        this._section3Observer.observe(el);
      },

      async loadSection3() {
        if (this.section3Loaded || this.section3Loading) return;
        this.section3Loading = true;
        try {
          const d = this.overview.date ? `&date=${this.overview.date}` : '';
          const data = await App.get(
            `/api/rotation-hub/overview?compact=section3${d}`);
          if (data && data.ok !== false) {
            Object.assign(this.overview, data);
            this.section3Loaded = true;
          } else {
            App.toast('加载变化与事件失败', 'danger');
          }
        } catch (e) {
          App.toast('加载变化与预测失败', 'danger');
        } finally {
          this.section3Loading = false;
        }
      },
      // ---------------- 事件浏览 ----------------
      openEventDrawer(type) {
        this.eventDrawerOpen = true;
        if (type !== undefined) this.eventDrawerType = type || '';
        this.loadEventList();
      },

      closeEventDrawer() {
        this.eventDrawerOpen = false;
      },

      setEventDrawerType(type) {
        this.eventDrawerType = type || '';
        this.loadEventList();
      },

      setEventDays(days) {
        this.eventDays = days;
        this.loadEventList();
      },

      async loadEventList() {
        this.eventsLoading = true;
        this.eventsError = '';
        try {
          const q = [`days=${this.eventDays || 5}`];
          if (this.overview.date) q.push(`date=${this.overview.date}`);
          if (this.eventDrawerType) q.push(`event_type=${this.eventDrawerType}`);
          const data = await App.get('/api/rotation-hub/events?' + q.join('&'));
          if (!data || data.ok === false) {
            throw new Error((data && data.message) || '加载事件失败');
          }
          this.eventsData = data;
        } catch (e) {
          this.eventsError = e.message || '加载事件失败';
        } finally {
          this.eventsLoading = false;
        }
      },

      eventTypeOrder() {
        const order = ['E1', 'E4', 'E2', 'E3', 'B2', 'B1a', 'B3'];
        // E5(破位反转) 只在 11 档事件口径下产生; 六档口径下不显示该筛选项
        if (this.eventTypeCount('E5') > 0 && !order.includes('E5')) order.push('E5');
        return order;
      },

      eventTypeCount(t) {
        const counts = (this.eventsData && this.eventsData.counts) || {};
        return counts[t] || 0;
      },

      eventFilteredTotal() {
        if (this.eventDrawerType) return this.eventTypeCount(this.eventDrawerType);
        return (this.eventsData && this.eventsData.total) || 0;
      },

      eventTypeLabel(t) {
        const map = {
          E1: '首板扩散（观察）',
          E4: '冷区回归（观察）',
          E2: '伪启动警示（反向）',
          E3: '趋势 lagging→improving（观察）',
          B2: '拥挤背离（观察）',
          B1a: '首次高潮（观察）',
          B3: '退潮事件（正式）',
          E5: '破位反转（11 档预警）',
        };
        return map[t] || t;
      },

      eventTypeClass(t) {
        if (t === 'B3') return 'bg-red-100 text-red-700';
        if (t === 'E2') return 'bg-amber-100 text-amber-700';
        if (t === 'E1' || t === 'E4' || t === 'E5') return 'bg-emerald-50 text-emerald-700';
        return 'bg-gray-100 text-gray-600';
      },

      openEventConcept(e) {
        if (!e || !e.concept_code) return;
        this.eventDrawerOpen = false;
        this.selectConcept(e.concept_code, e.trade_date || this.overview.date);
      },

      emptyStrength() {
        return { dates: [], ranks: [], cells: [], table: [], has_data: false, date: null };
      },
      emptySentiment() {
        return { dates: [], concepts: [], cells: [], scatter: [], table: [], has_data: false, date: null };
      },

      _buildMaps() {
        this._strengthMap = {};
        this._strengthByCode = {};
        const cells = this.strength.cells || [];
        const scores = cells.map(c => c.unified_score).filter(v => v !== null && v !== undefined && !isNaN(v));
        const min = scores.length ? Math.min(...scores) : 0;
        const max = scores.length ? Math.max(...scores) : 0;
        cells.forEach(c => {
          let bg = '';
          if (c.unified_score !== null && c.unified_score !== undefined && max > min) {
            const ratio = Math.max(0, Math.min(1, (c.unified_score - min) / (max - min)));
            // 白 → 暖红: 颜色越深强度越高, 同时保持深色文字可读
            const r = 255;
            const g = Math.round(246 - 136 * ratio);
            const b = Math.round(240 - 130 * ratio);
            bg = `background:rgb(${r},${g},${b});`;
          }
          const cell = Object.assign({}, c, { bg });
          this._strengthMap[c.date + '|' + c.rank] = cell;
        });
        // 固定 cohort 的完整历史: 用于 Top 25 状态轨迹矩阵
        const cohort = this.strength.cohort_cells || cells;
        cohort.forEach(c => {
          if (!this._strengthByCode[c.concept_code]) {
            this._strengthByCode[c.concept_code] = {
              code: c.concept_code, name: c.concept_name, days: {},
            };
          }
          this._strengthByCode[c.concept_code].days[c.date] = c;
        });
        this._sentimentMap = {};
        (this.sentiment.cells || []).forEach(c => {
          this._sentimentMap[c.date + '|' + c.concept_code] = c;
        });
      },

      strengthByConcept() {
        const dates = this.strength.dates || [];
        if (!dates.length) return [];
        const latest = dates[dates.length - 1];
        const base = dates.length > 5 ? dates[dates.length - 6] : dates[0];
        return Object.values(this._strengthByCode || {})
          .filter(x => x.days[latest])
          .map(x => {
            const cur = x.days[latest];
            const old = x.days[base];
            const delta = (cur.strength_pct != null && old && old.strength_pct != null)
              ? cur.strength_pct - old.strength_pct : null;
            return {
              code: x.code, name: cur.concept_name || x.name, days: x.days,
              pct: cur.strength_pct, score: cur.unified_score,
              delta5: delta == null ? null : Math.round(delta * 10) / 10,
            };
          })
          .sort((a, b) => (b.pct || 0) - (a.pct || 0))
          .slice(0, 25);
      },

      // 强度页固定 cohort: 最后交易日统一分前 25, 行固定后看历史状态
      strengthCohort() {
        const dates = this.strength.dates || [];
        if (!dates.length) return [];
        const latest = dates[dates.length - 1];
        return Object.values(this._strengthByCode || {})
          .filter(x => x.days[latest])
          .map(x => {
            const cur = x.days[latest];
            return {
              code: x.code,
              name: cur.concept_name || x.name,
              rank: cur.rank,
              days: x.days,
            };
          })
          .sort((a, b) => (a.rank ?? 9999) - (b.rank ?? 9999))
          .slice(0, 25);
      },

      reload() {
        this._updateUrl();
        return this.loadAll();
      },

      setDays(n) {
        this.days = n;
        this.loadAll();
        this._updateUrl();
      },

      switchView(v) {
        if (!VIEWS.some(x => x.key === v)) return;
        this.view = v;
        this._updateUrl();
        this.$nextTick(async () => {
          if (v === 'concept-strength') await this.ensureTimeline('strength');
          if (v === 'concept-sentiment') {
            await this.ensureTimeline('sentiment');
            this.drawScatter();
          }
          if (v === 'evaluation') this.loadEvalTab();
        });
      },

      // 评估页按 tab 懒加载: 运行健康随每日采集更新, 研究档案按需重算
      switchEvalTab(tab) {
        if (this.evalTab === tab) return;
        this.evalTab = tab;
        this.loadEvalTab();
      },

      loadEvalTab() {
        if (this.evalTab === 'health') {
          if (!this.rowHealthData && !this.rowHealthLoading) this.loadRowHealth();
          if (!this.stateCardData && !this.stateCardLoading) this.loadStateCard();
          if (!this.mlData && !this.mlLoading) this.loadMl();
          if (!this.riskData && !this.riskLoading) this.loadEbbRisk();
          if (!this.riskScoreData && !this.riskScoreLoading) this.loadRiskScore();
          if (!this.ignitionData && !this.ignitionLoading) this.loadIgnition();
          if (!this.observationData && !this.observationLoading) this.loadObservation();
          if (!this.modelData && !this.modelLoading) this.loadModels();
          return;
        }
        if (!this.stateData && !this.stateLoading) this.loadStateConsistency();
        if (!this.membersData && !this.membersLoading) this.loadMemberQuality();
        if (!this.eventsData && !this.eventsLoading) this.loadEvents();
        if (!this.threeAxisData && !this.threeAxisLoading) this.loadThreeAxis();
        if (!this.statePriorData && !this.statePriorLoading) this.loadStatePrior();
        if (!this.startEvalData && !this.startEvalLoading) this.loadStartEval();
        if (!this.riskBreakdownData && !this.riskBreakdownLoading) this.loadRiskBreakdown();
        if (!this.evalData && !this.evalLoading) this.loadEvaluation();
      },

      // ---------------- M4 评估 ----------------

      async loadEvaluation(force) {
        this.evalLoading = true;
        this.evalError = '';
        try {
          const p = new URLSearchParams({
            entity_type: 'concept',
            horizon: String(this.evalHorizon),
            top_n: String(this.evalTopN),
          });
          if (this.endDate) p.set('end', this.endDate);
          if (force) p.set('force', 'true');
          const res = await App.get('/api/rotation-hub/evaluation?' + p.toString());
          if (!res || res.ok === false) {
            this.evalData = null;
            this.evalError = (res && res.message) || '评估失败';
            return;
          }
          this.evalData = res;
          await ensurePlotly().catch(() => null);
          this.$nextTick(() => {
            if (!window.RotationEvalCharts) return;
            RotationEvalCharts.drawQuintiles('hubEvalQuintile', res.signals || []);
            RotationEvalCharts.drawFactors('hubEvalFactor', res.factors || []);
          });
        } catch (e) {
          console.error('加载评估失败:', e);
          this.evalData = null;
          this.evalError = e.message || '加载失败';
        } finally {
          this.evalLoading = false;
        }
      },

      setEvalHorizon(h) {
        if (this.evalHorizon === h) return;
        this.evalHorizon = h;
        this.loadEvaluation();
      },

      // ---------------- M2 状态一致性 ----------------

      async loadStateConsistency(force) {
        this.stateLoading = true;
        this.stateError = '';
        try {
          const p = new URLSearchParams({
            min_members: String(this.stateMinMembers),
            top_n: String(this.stateTopN),
            topn_min_members: '20',
            days: String(this.stateDays),
            member_weight: 'true',
          });
          if (this.endDate) p.set('end', this.endDate);
          if (force) p.set('force', 'true');
          const res = await App.get('/api/rotation-hub/evaluation/state?' + p.toString());
          if (!res || res.ok === false) {
            this.stateData = null;
            this.stateError = (res && res.message) || '状态一致性加载失败';
            return;
          }
          this.stateData = res;
          await ensurePlotly().catch(() => null);
          this.$nextTick(() => {
            if (window.RotationEvalCharts && RotationEvalCharts.drawStateTrend) {
              RotationEvalCharts.drawStateTrend('hubStateTrend', res.daily || []);
            }
          });
        } catch (e) {
          console.error('加载状态一致性失败:', e);
          this.stateData = null;
          this.stateError = e.message || '加载失败';
        } finally {
          this.stateLoading = false;
        }
      },

      setStateMinMembers(v) {
        if (this.stateMinMembers === v) return;
        this.stateMinMembers = v;
        this.loadStateConsistency();
      },

      setStateTopN(v) {
        if (this.stateTopN === v) return;
        this.stateTopN = v;
        this.loadStateConsistency();
      },

      setStateDays(v) {
        if (this.stateDays === v) return;
        this.stateDays = v;
        this.loadStateConsistency();
      },

      // ---------------- M5 事件评估 ----------------

      async loadEvents() {
        this.eventsLoading = true;
        this.eventsError = '';
        this.loadEventLive();
        this.loadAcceptance();
        try {
          const res = await App.get('/api/rotation-hub/evaluation/events');
          if (!res || res.ok === false) {
            this.eventsData = null;
            this.eventsError = (res && res.message) || '事件评估加载失败';
            return;
          }
          this.eventsData = res;
        } catch (e) {
          console.error('加载事件评估失败:', e);
          this.eventsData = null;
          this.eventsError = e.message || '加载失败';
        } finally {
          this.eventsLoading = false;
        }
      },

      // 实时口径: 直接按当前状态口径现算, 不读 data/*.json 离线产物
      async loadEventLive() {
        this.eventLiveLoading = true;
        this.eventLiveError = '';
        try {
          const res = await App.get('/api/rotation-hub/evaluation/events-live?days=60');
          if (!res || res.ok === false) {
            this.eventLive = null;
            this.eventLiveError = (res && res.message) || '实时事件评估加载失败';
            return;
          }
          this.eventLive = res;
        } catch (e) {
          console.error('加载实时事件评估失败:', e);
          this.eventLive = null;
          this.eventLiveError = e.message || '加载失败';
        } finally {
          this.eventLiveLoading = false;
        }
      },

      // 每日验收快照(P5 日报版): 最近 N 天滚动指标趋势
      async loadAcceptance() {
        this.acceptanceLoading = true;
        this.acceptanceError = '';
        try {
          const res = await App.get('/api/rotation-hub/acceptance?limit=40');
          if (!res || res.ok === false) {
            this.acceptance = null;
            this.acceptanceError = (res && res.error) || '验收快照加载失败';
            return;
          }
          this.acceptance = res;
        } catch (e) {
          this.acceptance = null;
          this.acceptanceError = e.message || '加载失败';
        } finally {
          this.acceptanceLoading = false;
        }
      },

      async loadThreeAxis() {        this.threeAxisLoading = true;
        this.threeAxisError = '';
        try {
          const p = new URLSearchParams();
          if (this.endDate) p.set('date', this.endDate);
          const res = await App.get('/api/rotation-hub/evaluation/three-axis?' + p.toString());
          if (!res || res.ok === false) {
            this.threeAxisData = res || null;
            this.threeAxisError = (res && res.message) || '三分数据加载失败';
            return;
          }
          this.threeAxisData = res;
        } catch (e) {
          console.error('加载三分数据失败:', e);
          this.threeAxisData = null;
          this.threeAxisError = e.message || '加载失败';
        } finally {
          this.threeAxisLoading = false;
        }
      },

      async loadRowHealth() {
        if (this.rowHealthLoading) return;
        this.rowHealthLoading = true;
        this.rowHealthError = '';
        try {
          const r = await fetch('/api/rotation-hub/evaluation/row-health');
          this.rowHealthData = await r.json();
        } catch (e) {
          this.rowHealthError = String(e);
        } finally {
          this.rowHealthLoading = false;
        }
      },

      // 行级体检结论的视觉分级: 只做颜色映射, 不改变结论文本
      verdictClass(verdict) {
        const v = verdict || '';
        if (v.indexOf('可直接用') >= 0 || v.indexOf('已切') >= 0) {
          return 'hub-status-pill validated';
        }
        if (v.indexOf('需再筛') >= 0) {
          return 'hub-status-pill experimental';
        }
        return 'hub-status-pill';
      },

      async loadStateCard() {
        this.stateCardLoading = true;
        this.stateCardError = '';
        try {
          const p = new URLSearchParams({ top_n: String(this.stateCardTopN) });
          if (this.endDate) p.set('date', this.endDate);
          const res = await App.get('/api/rotation-hub/evaluation/state-card?' + p.toString());
          if (!res || res.ok === false) {
            this.stateCardData = res || null;
            this.stateCardError = (res && res.message) || '状态卡加载失败';
            return;
          }
          this.stateCardData = res;
        } catch (e) {
          console.error('加载状态卡失败:', e);
          this.stateCardData = null;
          this.stateCardError = e.message || '加载失败';
        } finally {
          this.stateCardLoading = false;
        }
      },

      async loadStatePrior() {
        this.statePriorLoading = true;
        this.statePriorError = '';
        try {
          const res = await App.get('/api/rotation-hub/evaluation/state-prior');
          if (!res || res.ok === false) {
            this.statePriorData = res || null;
            this.statePriorError = (res && res.message) || '转移先验加载失败';
            return;
          }
          this.statePriorData = res;
        } catch (e) {
          console.error('加载转移先验失败:', e);
          this.statePriorData = null;
          this.statePriorError = e.message || '加载失败';
        } finally {
          this.statePriorLoading = false;
        }
      },

      async loadStartEval() {
        this.startEvalLoading = true;
        this.startEvalError = '';
        try {
          const res = await App.get('/api/rotation-hub/evaluation/start');
          if (!res || res.ok === false) {
            this.startEvalData = res || null;
            this.startEvalError = (res && res.message) || '启动评估加载失败';
            return;
          }
          this.startEvalData = res;
        } catch (e) {
          console.error('加载启动评估失败:', e);
          this.startEvalData = null;
          this.startEvalError = e.message || '加载失败';
        } finally {
          this.startEvalLoading = false;
        }
      },

      async loadRiskBreakdown() {
        this.riskBreakdownLoading = true;
        this.riskBreakdownError = '';
        try {
          const res = await App.get('/api/rotation-hub/evaluation/risk-breakdown');
          if (!res || res.ok === false) {
            this.riskBreakdownData = res || null;
            this.riskBreakdownError = (res && res.message) || '风险分解加载失败';
            return;
          }
          this.riskBreakdownData = res;
        } catch (e) {
          console.error('加载风险分解失败:', e);
          this.riskBreakdownData = null;
          this.riskBreakdownError = e.message || '加载失败';
        } finally {
          this.riskBreakdownLoading = false;
        }
      },

      async loadObservation() {
        this.observationLoading = true;
        this.observationError = '';
        try {
          const res = await App.get('/api/rotation-hub/evaluation/observation');
          if (!res || res.ok === false) {
            this.observationData = res || null;
            this.observationError = (res && res.message) || '观察期加载失败';
            return;
          }
          this.observationData = res;
        } catch (e) {
          console.error('加载观察期失败:', e);
          this.observationData = null;
          this.observationError = e.message || '加载失败';
        } finally {
          this.observationLoading = false;
        }
      },

      // ---------------- R4.5 ML 可选信号 ----------------

      async loadMl() {
        this.mlLoading = true;
        this.mlError = '';
        try {
          const p = new URLSearchParams({ signal_type: 'start' });
          if (this.endDate) p.set('date', this.endDate);
          const res = await App.get('/api/rotation-hub/evaluation/ml?' + p.toString());
          if (!res || res.ok === false) {
            this.mlData = null;
            this.mlError = (res && res.message) || 'ML 信号加载失败';
            return;
          }
          this.mlData = res;
        } catch (e) {
          console.error('加载 ML 信号失败:', e);
          this.mlData = null;
          this.mlError = e.message || '加载失败';
        } finally {
          this.mlLoading = false;
        }
      },

      // ---------------- M7 退潮风险排序 ----------------

      async loadEbbRisk() {
        this.riskLoading = true;
        this.riskError = '';
        try {
          const p = new URLSearchParams({ top_n: '15' });
          if (this.endDate) p.set('date', this.endDate);
          const res = await App.get('/api/rotation-hub/evaluation/ebb-risk?' + p.toString());
          if (!res || res.ok === false) {
            this.riskData = null;
            this.riskError = (res && res.message) || '退潮风险加载失败';
            return;
          }
          this.riskData = res;
        } catch (e) {
          console.error('加载退潮风险失败:', e);
          this.riskData = null;
          this.riskError = e.message || '加载失败';
        } finally {
          this.riskLoading = false;
        }
      },

      // ---------------- M8 规则风险排序 ----------------

      async loadRiskScore() {
        this.riskScoreLoading = true;
        this.riskScoreError = '';
        try {
          const p = new URLSearchParams({ top_n: '15' });
          if (this.endDate) p.set('date', this.endDate);
          const res = await App.get('/api/rotation-hub/evaluation/risk-score?' + p.toString());
          if (!res || res.ok === false) {
            this.riskScoreData = null;
            this.riskScoreError = (res && res.message) || '规则风险加载失败';
            return;
          }
          this.riskScoreData = res;
        } catch (e) {
          console.error('加载规则风险失败:', e);
          this.riskScoreData = null;
          this.riskScoreError = e.message || '加载失败';
        } finally {
          this.riskScoreLoading = false;
        }
      },

      // ---------------- R4-C 启动确认观察 ----------------

      async loadIgnition() {
        this.ignitionLoading = true;
        this.ignitionError = '';
        try {
          const p = new URLSearchParams();
          if (this.endDate) p.set('date', this.endDate);
          const q = p.toString();
          const res = await App.get('/api/rotation-hub/evaluation/ignition' + (q ? '?' + q : ''));
          if (!res || res.ok === false) {
            this.ignitionData = null;
            this.ignitionError = (res && res.message) || '启动确认加载失败';
            return;
          }
          this.ignitionData = res;
        } catch (e) {
          console.error('加载启动确认失败:', e);
          this.ignitionData = null;
          this.ignitionError = e.message || '加载失败';
        } finally {
          this.ignitionLoading = false;
        }
      },

      // ---------------- M7 模型运维 ----------------

      async loadModels() {
        this.modelLoading = true;
        this.modelError = '';
        try {
          const res = await App.get('/api/rotation-hub/evaluation/model-status');
          if (!res || res.ok === false) {
            this.modelData = null;
            this.modelError = (res && res.message) || '模型状态加载失败';
            return;
          }
          this.modelData = res;
        } catch (e) {
          console.error('加载模型状态失败:', e);
          this.modelData = null;
          this.modelError = e.message || '加载失败';
        } finally {
          this.modelLoading = false;
        }
      },

      async retrainModel() {
        this.modelLoading = true;
        this.modelError = '';
        this.modelAction = '重训中...';
        try {
          const p = new URLSearchParams({
            version: this.modelForm.version,
            start: this.modelForm.start,
            label_version: this.modelForm.label,
          });
          // 训练截止日留空时由后端取最新交易日
          if (this.modelForm.end) p.set('end', this.modelForm.end);
          const res = await App.post('/api/rotation-hub/evaluation/model-retrain?' + p.toString());
          if (!res || res.ok === false) {
            this.modelAction = (res && res.message) || '重训失败';
          } else {
            this.modelAction = `重训完成：${res.model_version}，gate=${res.gate}`;
          }
          await this.loadModels();
        } catch (e) {
          this.modelAction = e.message || '重训失败';
        } finally {
          this.modelLoading = false;
        }
      },

      async promoteModel(version) {
        if (!confirm(`确认激活模型 ${version}？激活后旧 active 会降为 candidate。`)) return;
        this.modelAction = '激活中...';
        try {
          const res = await App.post('/api/rotation-hub/evaluation/model-promote?version=' + version);
          this.modelAction = (res && res.message) || (res && res.ok ? '已激活' : '激活失败');
          await this.loadModels();
        } catch (e) {
          this.modelAction = e.message || '激活失败';
        }
      },

      async rollbackModel(version) {
        if (!confirm(`确认回滚到模型 ${version}？`)) return;
        this.modelAction = '回滚中...';
        try {
          const res = await App.post('/api/rotation-hub/evaluation/model-rollback?version=' + version);
          this.modelAction = (res && res.message) || (res && res.ok ? '已回滚' : '回滚失败');
          await this.loadModels();
        } catch (e) {
          this.modelAction = e.message || '回滚失败';
        }
      },

      // ---------------- M3 成员质量 ----------------

      async loadMemberQuality(force) {
        this.membersLoading = true;
        this.membersError = '';
        try {
          const p = new URLSearchParams({ hot_p: String(this.membersHotP) });
          if (this.endDate) p.set('end', this.endDate);
          if (force) p.set('force', 'true');
          const res = await App.get('/api/rotation-hub/evaluation/members?' + p.toString());
          if (!res || res.ok === false) {
            this.membersData = null;
            this.membersError = (res && res.message) || '成员质量加载失败';
            return;
          }
          this.membersData = res;
        } catch (e) {
          console.error('加载成员质量失败:', e);
          this.membersData = null;
          this.membersError = e.message || '加载失败';
        } finally {
          this.membersLoading = false;
        }
      },

      setMembersHotP(v) {
        if (this.membersHotP === v) return;
        this.membersHotP = v;
        this.loadMemberQuality();
      },

      membersHotShare(bucket) {
        const rows = (this.membersData && this.membersData.summary
          && this.membersData.summary.hot_by_size) || [];
        const hit = rows.find(h => h.bucket === bucket);
        return hit ? hit.hot_share_mean : null;
      },

      async loadCalibration(force) {
        this.calibLoading = true;
        this.calibError = '';
        try {
          const p = new URLSearchParams({
            top_n: String(this.evalTopN),
            train_ratio: '0.7',
          });
          if (this.endDate) p.set('end', this.endDate);
          if (force) p.set('force', 'true');
          const res = await App.get('/api/rotation-hub/evaluation/weights?' + p.toString());
          if (!res || res.ok === false) {
            this.calibData = null;
            this.calibError = (res && res.message) || '校准失败';
            return;
          }
          this.calibData = res;
        } catch (e) {
          console.error('加载权重校准失败:', e);
          this.calibData = null;
          this.calibError = e.message || '加载失败';
        } finally {
          this.calibLoading = false;
        }
      },

      calibWeightRows() {
        if (!this.calibData) return [];
        const labels = [
          ['trend', '趋势权重'],
          ['sentiment', '情绪权重'],
          ['risk', '风险惩罚'],
          ['heat', '情绪-热度'],
          ['breadth', '情绪-广度'],
          ['leader', '情绪-龙头'],
        ];
        return labels.map(([key, label]) => ({
          key, label,
          base: this.calibData.base?.weights?.[key],
          best: this.calibData.best?.weights?.[key],
          changed: this.calibData.base?.weights?.[key] !== this.calibData.best?.weights?.[key],
        }));
      },

      evalHorizonRows() {
        if (!this.evalData) return [];
        const labels = {
          legacy_composite_score: '旧综合分',
          strength_pct: '新强度分位',
          trend_score: '趋势分',
          unified_score: '统一综合分',
        };
        return Object.keys(this.evalData.horizons || {}).map(k => ({
          key: k, label: labels[k] || k, ic: this.evalData.horizons[k],
        }));
      },

      async ensureDisplayGroups() {
        if (!this.aliasGrouping || this.displayGroups || this.displayGroupsLoading) return;
        this.displayGroupsLoading = true;
        try {
          const res = await App.get('/api/rotation-hub/evaluation/display-groups');
          if (res && res.ok !== false) this.displayGroups = res;
        } catch (e) {
          console.error('加载概念归组失败:', e);
        } finally {
          this.displayGroupsLoading = false;
        }
      },

      strengthRows() {
        const rows = this.strength.table || [];
        if (!this.aliasGrouping || !this.displayGroups || !this.displayGroups.mapping) {
          return rows.map(r => Object.assign({}, r, {
            _groupSize: 1, _groupFirst: false, _groupLast: false,
            _groupName: '', _rowClass: '',
          }));
        }
        const mapping = this.displayGroups.mapping;
        const headNames = {};
        (this.displayGroups.groups || []).forEach(g => {
          headNames[g.head] = g.head_name || g.head;
        });
        const groups = {};
        const items = [];
        rows.forEach(r => {
          const head = mapping[r.concept_code];
          if (!head) {
            items.push({ head: '', name: '', members: [r] });
            return;
          }
          if (!groups[head]) {
            groups[head] = { head, name: headNames[head] || head, members: [] };
            items.push(groups[head]);
          }
          groups[head].members.push(r);
        });
        items.forEach(it => it.members.sort((a, b) =>
          (a.unified_rank || 9999) - (b.unified_rank || 9999)));
        items.sort((a, b) =>
          (a.members[0].unified_rank || 9999) - (b.members[0].unified_rank || 9999));

        const out = [];
        items.forEach(it => {
          const size = it.members.length;
          it.members.forEach((m, i) => {
            let cls = '';
            if (size > 1) {
              cls = 'bg-amber-50';
              if (i === 0) cls += ' border-t-2 border-amber-300';
              if (i === size - 1) cls += ' border-b-2 border-amber-300';
            }
            out.push(Object.assign({}, m, {
              _groupSize: size,
              _groupName: size > 1 ? it.name : '',
              _groupFirst: size > 1 && i === 0,
              _groupLast: size > 1 && i === size - 1,
              _rowClass: cls,
            }));
          });
        });
        return out;
      },

      strengthCell(date, rank) {
        return this._strengthMap[date + '|' + rank] || null;
      },

      strengthCellSub(date, rank) {
        const c = this.strengthCell(date, rank);
        if (!c) return '';
        return `${c.trend_state_label || '-'} · 涨停 ${this.fmtNum(c.limit_up_count, 0)} / 最高 ${this.fmtNum(c.highest_board, 0)}`;
      },

      rankPctLabel(rank) {
        const dates = this.strength.dates || [];
        if (!dates.length) return '';
        const c = this.strengthCell(dates[dates.length - 1], rank);
        if (!c || c.rank_pct === null || c.rank_pct === undefined) return '';
        return `分位 ${this.fmtNum(c.rank_pct, 1)}`;
      },

      sentimentCell(date, code) {
        return this._sentimentMap[date + '|' + code] || null;
      },

      sentimentCellSub(date, code) {
        const c = this.sentimentCell(date, code);
        if (!c) return '';
        return `${this.fmtNum(c.limit_up_count, 0)} / ${this.fmtNum(c.highest_board, 0)}`;
      },

      sentimentCellTitle(date, code) {
        const c = this.sentimentCell(date, code);
        if (!c) return '';
        const pr = c.promotion_pct === null || c.promotion_pct === undefined ? '-' : c.promotion_pct + '%';
        const breadth = c.breadth_up_pct === null || c.breadth_up_pct === undefined
          ? '广度缺失'
          : `广 ${c.breadth_up_pct}% (覆盖 ${c.breadth_coverage_pct ?? '-'}%)`;
        const conf = c.confidence_pct === null || c.confidence_pct === undefined
          ? '置信 -' : `置信 ${c.confidence_pct}%`;
        // B1 复合状态只在六档口径下拼进提示; 11 档下不再出现 B1 字样
        const b1 = (!this.hmmMode && c.state_b1_label) ? `B1 ${c.state_b1_label} · ` : '';
        return `${b1}${c.stage_label} · 涨停 ${c.limit_up_count} · 最高 ${c.highest_board} 板 · 晋级 ${pr} · 断板 ${c.break_count} · ${breadth} · ${conf}`;
      },

      setMarketSort(key) {
        this.marketPage = 0;
        if (this.marketSort === key) {
          this.marketDir = this.marketDir === 'asc' ? 'desc' : 'asc';
          return;
        }
        this.marketSort = key;
        // 语义枚举列按“好→差”升序, 数值列按“大→小”降序
        const ascKeys = ['unified_rank', 'concept_name', 'stage',
                         'trend_state', 'axis_tag', 'change', 'ignition'];
        this.marketDir = ascKeys.includes(key) ? 'asc' : 'desc';
      },

      // 标签筛选之前的行: 结构筛选 + 事件筛选, 用于标签计数
      marketRowsBeforeTag() {
        const rows = this.overview.market_table || [];
        return rows.filter(r => {
          if (this.marketStageFilter && r.stage !== this.marketStageFilter) return false;
          if (this.marketEventOnly) {
            // 11 档: 只筛「当日真的触发了事件」; B1: 保留原"有事件机会"语义
            const hasEvent = this.hmmMode
              ? (r.events_n || 0) > 0
              : (r.axis_o_pct != null && r.axis_o_source && r.axis_o_source !== 'none');
            if (!hasEvent) return false;
          }
          return true;
        });
      },

      marketBaseRows() {
        const rows = this.marketRowsBeforeTag();
        if (!this.marketTagFilter) return rows;
        return rows.filter(r => (r.axis_tag || '') === this.marketTagFilter);
      },

      marketAllTotal() {
        return (this.overview.market_table || []).length;
      },

      marketTagTotal() {
        return this.marketRowsBeforeTag().length;
      },

      marketTagCount(tag) {
        return this.marketRowsBeforeTag()
          .filter(r => (r.axis_tag || '') === tag).length;
      },

      marketTagOptions() {
        // 当前选中的标签即使被结构/事件筛选清空, 也保留 chip 以便取消
        // 标签集合随口径变: B1 八个决策标签 / 11 档五个行动标签
        const order = this.hmmMode ? AXIS_TAG_ORDER_HMM : AXIS_TAG_ORDER;
        if (this.hmmMode) {
          // 11 档: 固定展示五档(含当日为 0 的档), 让读者知道标签体系本身,
          // 而不是"今天只出现几种就只显示几个" —— 与状态筛选条(11 档图例)保持一致
          return order.slice();
        }
        return order.filter(
          t => this.marketTagCount(t) > 0 || t === this.marketTagFilter);
      },

      setMarketTag(tag) {
        this.marketTagFilter = tag;
        this.marketPage = 0;
      },

      marketStageCount(stage) {
        return (this.overview.market_table || [])
          .filter(r => r.stage === stage).length;
      },

      setMarketStage(stage) {
        this.marketStageFilter = stage;
        this.marketPage = 0;
      },

      marketTotal() {
        return this.marketBaseRows().length;
      },

      marketPageCount() {
        return Math.max(1, Math.ceil(this.marketTotal() / this.marketPageSize));
      },

      setMarketPage(page) {
        const max = this.marketPageCount() - 1;
        this.marketPage = Math.min(Math.max(0, page), max);
      },

      sortMark(key) {
        return this.marketSort === key ? (this.marketDir === 'asc' ? '▲' : '▼') : '';
      },

      marketRows() {
        const rows = this.marketBaseRows();
        const key = this.marketSort;
        const dir = this.marketDir === 'asc' ? 1 : -1;
        // 结构阶段兜底顺序: 冰点 → 退潮 → 分歧 → 发酵 → 主升 → 高潮
        const stageRank = this.hmmMode
          // 11 档按强弱序: 位置(低→中→高) 再按活跃度, 和状态条的色相顺序一致
          ? { ice: 0, low_shift: 1, low_start: 2, mid_shrink: 3, mid_diverge: 4,
              mid_limit: 5, high_stall: 6, high_flat: 7, advance: 8,
              high_spike: 9, climax: 10 }
          : { ice: 0, ebb: 1, diverge: 2, ferment: 3, advance: 4, climax: 5 };
        rows.sort((a, b) => {
          let va = a[key];
          let vb = b[key];
          if (key === 'stage') {
            // B1 主口径按 12 类展示顺序; 未知结构不参与排序, 始终置底
            const ra = a.state_b1_rank;
            const rb = b.state_b1_rank;
            va = (ra != null && ra < 99) ? ra : (stageRank[a.stage] ?? null);
            vb = (rb != null && rb < 99) ? rb : (stageRank[b.stage] ?? null);
          } else if (key === 'trend_state') {
            // 主表精简响应只带中文标签, 按标签语义排序
            va = TREND_SORT_RANK[a.trend_state_label] ?? null;
            vb = TREND_SORT_RANK[b.trend_state_label] ?? null;
          } else if (key === 'axis_tag') {
            // 标签排序表随口径变: B1 八档 / 11 档五档
            const tr = this.hmmMode ? AXIS_TAG_SORT_RANK_HMM : AXIS_TAG_SORT_RANK;
            va = tr[a.axis_tag] ?? null;
            vb = tr[b.axis_tag] ?? null;
          } else if (key === 'day_strength') {
            // 档位是主值: 爆发 > 走强 > 平稳 > 断板 > 休眠; 同档再比结构分
            const ta = DAY_TIER_RANK[a.day_strength_tier];
            const tb = DAY_TIER_RANK[b.day_strength_tier];
            va = ta == null ? null
              : (4 - ta) * 1000 + (Number(a.day_strength) || 0);
            vb = tb == null ? null
              : (4 - tb) * 1000 + (Number(b.day_strength) || 0);
          } else if (key === 'risk_reason') {
            // 多标签按严重度加权求和, 同分再按 R 风险
            va = (a.risk_labels || []).reduce(
              (s, x) => s + (RISK_REASON_WEIGHT[x] || 0), 0);
            vb = (b.risk_labels || []).reduce(
              (s, x) => s + (RISK_REASON_WEIGHT[x] || 0), 0);
          } else if (key === 'change') {
            va = CHANGE_SORT_RANK[a.change_kind] ?? null;
            vb = CHANGE_SORT_RANK[b.change_kind] ?? null;
          } else if (key === 'ignition') {
            va = IGNITION_SORT_RANK[a.ignition_tier] ?? null;
            vb = IGNITION_SORT_RANK[b.ignition_tier] ?? null;
          }
          const aNull = va === null || va === undefined || va === '';
          const bNull = vb === null || vb === undefined || vb === '';
          if (aNull && bNull) {
            return (a.unified_rank ?? 9999) - (b.unified_rank ?? 9999);
          }
          if (aNull) return 1;
          if (bNull) return -1;
          // 数值列与数值字符串都按大小比较; 其余按中文拼音比较
          const na = Number(va);
          const nb = Number(vb);
          const cmp = (Number.isFinite(na) && Number.isFinite(nb))
            ? na - nb
            : String(va).localeCompare(String(vb), 'zh-Hans-CN');
          if (cmp === 0) {
            // 同值按列内辅助值兜底, 避免翻页时顺序跳动
            if (key === 'stage') {
              return (b.state_b1_days ?? b.stage_days ?? 0)
                - (a.state_b1_days ?? a.stage_days ?? 0);
            }
            if (key === 'risk_reason') {
              return (b.axis_r_pct ?? 0) - (a.axis_r_pct ?? 0);
            }
            if (key === 'breadth_up_pct') {
              return (b.breadth_ma20_pct ?? -1) - (a.breadth_ma20_pct ?? -1);
            }
            return (a.unified_rank ?? 9999) - (b.unified_rank ?? 9999);
          }
          return cmp * dir;
        });
        const size = this.marketPageSize;
        const page = Math.min(this.marketPage, Math.max(0, Math.ceil(rows.length / size) - 1));
        return rows.slice(page * size, (page + 1) * size);
      },

      // Q7 机会来源的读法: 规则合成与事件门控分开显示
      oppSourceLabel(src) {
        const map = {rule: '规则', e1: 'E1', t1t2: 'T1/T2', e4: 'E4', e2: 'E2', e3: 'E3'};
        return map[src] || src || '';
      },

      // 风险原因按严重度排序展示, 与表头排序口径一致
      riskReasonText(r) {
        const labels = (r.risk_labels || []).slice();
        labels.sort((a, b) => (RISK_REASON_WEIGHT[b] || 0)
                             - (RISK_REASON_WEIGHT[a] || 0));
        return labels.join('/') || '-';
      },

      // 统一分箭头的文字解释, 供单元格 title 使用
      strengthDirText(r) {
        const map = {up: '↑ 近3日走强', down: '↓ 近3日走弱', flat: '→ 近3日持平'};
        return map[r.strength_direction] || '-';
      },

      // B1 子字段的文字: 趋势档与方向
      bandName(k) {
        return ({weak: '弱', mid: '中', strong: '强'})[k] || '-';
      },

      dirName(k) {
        return ({up: '向上', down: '向下', flat: '走平'})[k] || '-';
      },

      strengthDirShort(k) {
        return ({up: '走强', down: '走弱', flat: '持平'})[k] || '-';
      },

      // 排名变化: 正数=名次前进(数字变小), 负数=名次后退
      rankChangeText(n) {
        const pts = (this.detailTimeline && this.detailTimeline.points) || [];
        if (!pts.length) return '-';
        const cur = pts.length - 1;
        const prev = Math.max(0, cur - n);
        const a = pts[cur] ? pts[cur].unified_rank : null;
        const b = pts[prev] ? pts[prev].unified_rank : null;
        if (a == null || b == null) return '-';
        const diff = b - a;
        if (diff === 0) return '持平';
        return (diff > 0 ? '↑' : '↓') + Math.abs(diff);
      },

      metricHelp(label) {
        return METRIC_HELP[label] || '';
      },

      // 给抽屉里的指标标签补悬停解释, 与主表列读法保持同一口径
      _applyMetricTips() {
        const root = document.querySelector('.hub-drawer-body');
        if (!root) return;
        root.querySelectorAll('.hub-kv .k').forEach(el => {
          const key = (el.textContent || '').trim();
          const tip = this.metricHelp(key);
          if (tip) {
            el.setAttribute('title', tip);
            el.style.cursor = 'help';
          }
        });
      },

      // 变化与预测列当前显示的列数, 用于表头分组 colspan 与动态最小宽度
      marketExtraColCount() {
        const keys = ['change', 'ignition', 'start_next3', 'next3',
                      'ebb_10d', 'drawdown_5d', 'burst_3d', 'watch'];
        return keys.filter(k => this.marketExtraCols[k]).length;
      },

      // 今日变化: 跳级/反复/普通迁移的文字
      changeKindName(kind) {
        return {jump: '跳级', repeat: '反复', normal: '迁移',
                unknown: '未知'}[kind] || '';
      },

      // 11 档/6 档的强弱序, 供分布文本与图表共用
      stageOrderPairs() {
        return this.hmmMode
          ? [['ice', '冰点'], ['low_shift', '低位异动'], ['low_start', '低位启动'],
             ['mid_shrink', '中位缩量'], ['mid_diverge', '中位分歧'],
             ['mid_limit', '中位涨停'], ['high_stall', '高位滞涨'],
             ['high_flat', '高位横盘'], ['advance', '主升'],
             ['high_spike', '高位冲高'], ['climax', '高潮']]
          : [['ferment', '发酵'], ['advance', '主升'], ['diverge', '分歧'],
             ['climax', '高潮'], ['ebb', '退潮'], ['ice', '冰点']];
      },

      // 任意 {档位: 概率} 字典 → "档 45% · 档 20%" 文本
      distText(dist, limit) {
        const d = dist || {};
        return this.stageOrderPairs()
          .filter(([k]) => d[k] != null)
          .sort((a, b) => (d[b[0]] || 0) - (d[a[0]] || 0))
          .slice(0, limit || 6)
          .map(([k, label]) => label + ' ' + this.fmtPct(d[k], 0))
          .join(' · ');
      },

      // Q2 分布, 供"3日结构/下一日"列悬停; 顺序按当前口径的强弱序排
      next3DistText(r) {
        return this.distText(r.next3_dist, 11);
      },

      // 12 个 B1 状态的逐条读法: 悬停状态单元格时解释当前状态
      stateB1Desc(label) {
        const map = {
          '冰点': '结构冰点 + 趋势弱，无扩散',
          '领先未扩散': '结构冰点，但趋势中/强，趋势先于结构转暖',
          '退潮': '结构退潮 + 趋势弱或方向向下，退潮已确认',
          '结构退潮·趋势未弱': '结构退潮，但趋势中/强且方向未向下，可能只是换挡',
          '分歧': '结构分歧 + 趋势中/强，观察能否转发酵',
          '弱分歧': '结构分歧 + 趋势弱，转退潮风险高',
          '发酵': '结构发酵 + 趋势中/强 + 方向向上，结构趋势同向',
          '结构发酵·趋势不跟': '结构发酵，但趋势弱或方向不向上，持续性存疑',
          '主升': '结构主升 + 趋势强，结构趋势共振',
          '结构强·趋势弱': '结构已主升但趋势弱/中，防冲高回落',
          '高潮': '结构高潮 + 趋势强，强但风险开始累积',
          '结构高潮·趋势背离': '结构高潮但趋势弱/中，优先防退潮',
        };
        return map[label] || '';
      },

      // 跨行读法: 先显示"确认中→X", 再显示评分与阶段的结构性背离
      divergenceLabel(r) {
        // B1 主口径: 待确认项已经是完整复合标签, 直接展示
        const pending = r.state_b1_pending;
        if (pending) {
          return '确认中→' + pending;
        }
        if (this.hmmMode) {
          // 11 档: "低位走强"对应冰点/低位异动/低位启动, "高位风险"对应高位三档
          if (r.stage_score_pct != null && r.stage_score_pct >= 90) {
            if (['ice', 'low_shift', 'low_start'].includes(r.stage)) return '低位走强';
            if (['high_stall', 'high_flat', 'high_spike', 'climax'].includes(r.stage)
                && (r.axis_r_pct || 0) >= 0.8) return '高位风险';
          }
          return '';
        }
        // 回滚到 v2 时使用原始阶段的待确认项
        const pendingV2 = r.stage_pending;
        if (pendingV2 && pendingV2 !== 'unknown') {
          return '确认中→' + this.stageName(pendingV2);
        }
        if (r.stage_score_pct != null && r.stage_score_pct >= 90) {
          if (r.stage === 'ice' || r.stage === 'ebb') return '趋势强·结构弱';
          if (r.stage === 'advance' && (r.axis_r_pct || 0) >= 0.8) return '高位风险';
        }
        return '';
      },

      tagReason(tag) {
        // 11 档口径: Q8 = 结构机会(绝对概率 0.60/0.40 分高低) × 风险三分位
        if (this.hmmMode) {
          const hmm = {
            '强势机会': '结构机会高 + 风险低：该档未来 10 日走高概率高，且风险分位在低位',
            '机会': '结构机会高 + 风险中，或结构机会中 + 风险低',
            '中性观察': '结构机会与风险都不极端，继续观察',
            '谨慎': '结构机会中但风险已高，或机会偏低 + 风险中',
            '高风险': '结构机会低 + 风险高：先控回撤，不追',
          };
          return hmm[tag] || '按 Q7 结构机会、Q4a 风险分位组合';
        }
        const map = {
          '重点观察': '事件机会高 + 强度确认 + 风险不高',
          '风险优先': '事件机会高，但风险分位高，先控回撤',
          '待确认': '事件机会高，强度尚未确认',
          '事件观察': '事件机会中等，继续观察',
          '强度观察': '无事件机会，但强度领先',
          '忽略': '强度低 / 事件内低机会',
          '无事件': '无事件机会，强度中性',
        };
        return map[tag] || '按 Q7 机会、Q5a 强度、Q4a 风险组合';
      },

      tagClass(tag) {
        // 11 档五档标签: 与 B1 的 12 状态色板同一套语义(红=强/橙=机会/灰=中性/琥珀=谨慎/褐红=高风险)
        if (tag === '强势机会') return 'bg-rose-50 text-rose-700';
        if (tag === '机会') return 'bg-amber-50 text-amber-700';
        if (tag === '中性观察') return 'text-gray-500';
        if (tag === '谨慎') return 'bg-orange-50 text-orange-700';
        if (tag === '高风险') return 'bg-stone-100 text-stone-700';
        if (tag === '重点观察') return 'bg-red-100 text-red-700';
        if (tag === '风险优先') return 'bg-amber-100 text-amber-700';
        if (tag === '待确认') return 'bg-blue-50 text-blue-700';
        if (tag === '事件观察') return 'bg-sky-50 text-sky-700';
        if (tag === '强度观察') return 'bg-emerald-50 text-emerald-700';
        if (tag === '忽略') return 'text-gray-400';
        return 'text-gray-500';
      },

      async selectConcept(code, date) {
        if (!code) return;
        const name = this._findName(code);
        this.selected = { code, name, date: date || this.overview.date };
        this.detail = null;
        this.detailTimeline = null;
        this.detailLoading = true;
        this.detailTimelineLoading = true;
        this._updateUrl();
        try {
          const d = this.selected.date ? `&date=${this.selected.date}` : '';
          const tq = `entity_key=${encodeURIComponent(code)}&days=60${d}`;
          const [res, tl] = await Promise.all([
            App.get(`/api/rotation-hub/entity?entity_type=concept&entity_key=${encodeURIComponent(code)}${d}`),
            App.get(`/api/rotation-hub/entity/timeline?${tq}`).catch(() => null),
          ]);
          if (!res || res.ok === false) {
            App.toast((res && res.message) || '加载概念详情失败', 'warn');
            return;
          }
          this.detail = res;
          this.detailTimeline = tl && tl.ok !== false ? tl : null;
          this._markPulses(this.detailTimeline);
          this.$nextTick(() => this.drawDetailCharts());
        } catch (e) {
          console.error('加载概念详情失败:', e);
          App.toast('加载概念详情失败', 'danger');
        } finally {
          this.detailLoading = false;
          this.detailTimelineLoading = false;
        }
      },

      _findName(code) {
        const pools = [
          this.overview.market_table,
          this.overview.strong, this.overview.ferment, this.overview.ebb, this.overview.risk,
          this.strength.table, this.sentiment.table, this.sentiment.concepts,
        ];
        for (const pool of pools) {
          const hit = (pool || []).find(x => x.concept_code === code);
          if (hit) return hit.concept_name;
        }
        return code;
      },

      closeDetail() {
        this.selected = null;
        this.detail = null;
        this.detailTimeline = null;
        this._updateUrl();
      },

      // ---------------- 图表 ----------------

      barPct(v) {
        const x = Number(v || 0) * 100;
        return Math.max(2, Math.min(100, x)) + '%';
      },

      // 概念强度页顶部读数: 只汇总当日表内已有字段, 不新增口径
      strengthSummary() {
        const rows = this.strength.table || [];
        const byConcept = this.strengthByConcept();
        const up = byConcept.filter(x => x.delta5 != null && x.delta5 > 0).length;
        const down = byConcept.filter(x => x.delta5 != null && x.delta5 < 0).length;
        const compared = byConcept.filter(x => x.delta5 != null).length;
        const burst = rows.filter(r => r.day_strength_tier === 'burst').length;
        const vals = rows
          .map(r => Number(r.strength_pct))
          .filter(v => !Number.isNaN(v))
          .sort((a, b) => a - b);
        const median = vals.length ? vals[Math.floor(vals.length / 2)] : null;
        return { up, down, compared, burst, total: byConcept.length, median };
      },

      stageCount(label) {
        const counts = (this.overview.counts && this.overview.counts.stage_counts) || {};
        return counts[label] || 0;
      },

      // 列头格子的注册表元数据: 问题域 -> 主口径算法/可信度/视野
      signalMeta(q) {
        return (this.overview.signal_meta || {})[q] || {};
      },

      signalTitle(q) {
        const m = this.signalMeta(q);
        if (!m.signal_key) return '';
        const parts = [m.label || q, m.signal_key, m.algorithm || '-',
                       m.status || '-'];
        if (m.horizon != null) parts.push(m.horizon + '日');
        if (m.owner_stage) parts.push('来源 ' + m.owner_stage);
        // 有效可信度与上游依赖: 圆点取 status, 这里补充依赖链
        if ((m.depends_on || []).length) parts.push('依赖 ' + m.depends_on.join('/'));
        // 佐证格摘要: 只做说明, 不参与排序
        const sec = (m.secondary || []).map(s => `${s.algorithm}:${s.status}`);
        if (sec.length) parts.push('佐证 ' + sec.join('、'));
        return parts.join(' · ');
      },

      // 详情证据链: 长表信号按问题域分组, 主口径排最前
      evidenceGroups() {
        const rows = (this.detail && this.detail.signals) || [];
        const order = ['Q0', 'Q1', 'Q2', 'Q3a', 'Q3b', 'Q4a', 'Q4b', 'Q4c',
                       'Q5a', 'Q5b', 'Q6', 'Q7', 'Q8', 'Q9'];
        const by = {};
        rows.forEach(s => {
          const q = s.question || '其他';
          (by[q] = by[q] || []).push(s);
        });
        return order.filter(q => by[q]).map(q => ({
          question: q,
          label: by[q][0].label || '',
          items: by[q].slice()
            .sort((a, b) => (b.is_primary ? 1 : 0) - (a.is_primary ? 1 : 0))
            .map(s => ({
            ...s,
            valueText: s.status === 'unavailable'
              ? '无'
              : ((s.value_text != null && s.value_text !== '')
                ? s.value_text
                : (s.value == null ? '无' : this.fmtNum(s.value, 3))),
            detailTitle: [s.signal_key, s.algorithm, s.target,
                          s.horizon != null ? s.horizon + '日' : '',
                          s.status, s.note].filter(Boolean).join(' · '),
          })),
        }));
      },

      // 研究档案块的截止日期: 不同接口字段不同, 统一取第一个可用值
      evalAsOf(data) {
        if (!data) return '-';
        return data.as_of || data.end || data.date
          || (data.range && data.range.end)
          || (data.summary && data.summary.end) || '-';
      },

      stageShare(label) {
        const total = Number(this.overview.counts && this.overview.counts.universe) || 0;
        if (!total) return '0%';
        return Math.max(2, Math.min(100, (this.stageCount(label) / total) * 100)) + '%';
      },

      // 阶段占比的文字读数: 与进度条宽度分开, 避免最小值 2% 被当成真实占比
      stageShareText(label) {
        const total = Number(this.overview.counts && this.overview.counts.universe) || 0;
        if (!total) return '0%';
        return Math.round((this.stageCount(label) / total) * 100) + '%';
      },

      stageColor(stage) {
        const s = STAGE_LOOKUP.find(x => x.key === stage);
        return s ? s.color : '#cbd5e1';
      },

      // B1 状态条拆成三行: 结构色、趋势档、方向各自有独立图例
      b1CellStyle(p) {
        return 'background:' + this.stageColor(p.stage || 'unknown');
      },

      // 1 天脉冲: 前后状态都与它不同; 展示时弱化, 避免轮动条看起来碎
      isPulse(p) {
        return !!(p && p._run_len === 1);
      },

      // 给时间线每个点标出所属连续段长度, 供脉冲弱化使用
      _markPulses(tl) {
        const pts = (tl && tl.points) || [];
        let i = 0;
        while (i < pts.length) {
          let j = i;
          while (j + 1 < pts.length && pts[j + 1].stage === pts[i].stage) j++;
          const len = j - i + 1;
          for (let k = i; k <= j; k++) pts[k]._run_len = len;
          i = j + 1;
        }
      },

      // 趋势 + 方向融合: 色相=方向(红上/灰平/绿下), 深浅=趋势档(弱→强)
      trendDirColor(band, dir) {
        const palette = {
          up:   { weak: '#fca5a5', mid: '#ef4444', strong: '#b91c1c' },
          flat: { weak: '#d1d5db', mid: '#9ca3af', strong: '#4b5563' },
          down: { weak: '#86efac', mid: '#22c55e', strong: '#15803d' },
        };
        const p = palette[dir] || palette.flat;
        return p[band] || '#e5e7eb';
      },

      b1PointTitle(p) {
        // 11 档口径: 方块只代表「档位 + 停留天数」, 没有趋势档/方向(B1 的双轴表述在 11 档下无意义)
        if (this.hmmMode) {
          const raw11 = p.stage_label || p.stage || '';
          const label11 = (!raw11 || raw11 === 'unknown') ? '未识别' : this.stageName(p.stage) || raw11;
          const parts11 = [p.date, label11];
          if (p.stage_days != null) parts11.push('第' + p.stage_days + '天');
          if ((p.events || []).length) parts11.push(p.events.join('/'));
          return parts11.join(' · ');
        }
        const raw = p.state_b1_label || p.stage_label;
        const label = (!raw || raw === 'unknown') ? '未识别' : raw;
        const parts = [p.date, label];
        if (p.trend_band) parts.push('趋势' + this.bandName(p.trend_band));
        if (p.trend_dir) parts.push('方向' + this.dirName(p.trend_dir));
        parts.push('第' + (p.state_b1_days ?? p.stage_days ?? 0) + '天');
        if ((p.events || []).length) parts.push(p.events.join('/'));
        return parts.join(' · ');
      },

      async drawScatter() {
        const el = document.getElementById('hubScatter');
        if (!el) return;
        const points = this.sentiment.scatter || [];
        if (!points.length) {
          if (window.Plotly) Plotly.purge(el);
          return;
        }
        try {
          await ensurePlotly();
        } catch (e) {
          console.warn(e.message);
          return;
        }

        const traces = STAGE_LOOKUP.map(s => {
          const group = points.filter(p => p.stage === s.key);
          if (!group.length) return null;
          return {
            x: group.map(p => p.trend_pct),
            y: group.map(p => p.sentiment_pct),
            text: group.map(p => p.concept_name),
            customdata: group.map(p => [p.concept_code]),
            mode: 'markers',
            type: 'scatter',
            name: s.label,
            marker: {
              color: s.color,
              size: group.map(p => Math.max(6, Math.min(18, 4 + Math.sqrt(Math.max(1, p.member_count || 1)) / 2))),
              opacity: 0.78,
              line: { color: '#ffffff', width: 1 },
            },
            hovertemplate: '%{text}<br>趋势 %{x:.0f} · 情绪 %{y:.0f}<extra>' + s.label + '</extra>',
          };
        }).filter(Boolean);

        const layout = {
          margin: { t: 12, r: 12, b: 36, l: 38 },
          xaxis: { title: { text: '趋势百分位', font: { size: 10 } }, range: [0, 100], gridcolor: 'rgba(0,0,0,0.06)' },
          yaxis: { title: { text: '情绪分', font: { size: 10 } }, range: [0, 100], gridcolor: 'rgba(0,0,0,0.06)' },
          shapes: [
            { type: 'line', x0: 50, x1: 50, y0: 0, y1: 100, line: { color: '#cbd5e1', width: 1, dash: 'dot' } },
            { type: 'line', x0: 0, x1: 100, y0: 50, y1: 50, line: { color: '#cbd5e1', width: 1, dash: 'dot' } },
          ],
          annotations: [
            { x: 78, y: 94, text: '主升共振', showarrow: false, font: { size: 10, color: '#c2410c' } },
            { x: 78, y: 6, text: '高位分歧', showarrow: false, font: { size: 10, color: '#6d28d9' } },
            { x: 22, y: 94, text: '启动 / 情绪先行', showarrow: false, font: { size: 10, color: '#1d4ed8' } },
            { x: 22, y: 6, text: '冰点', showarrow: false, font: { size: 10, color: '#64748b' } },
          ],
          legend: { orientation: 'h', y: 1.12, x: 0.5, xanchor: 'center', font: { size: 10 } },
          paper_bgcolor: 'rgba(0,0,0,0)',
          plot_bgcolor: 'rgba(0,0,0,0)',
          showlegend: true,
        };
        Plotly.react(el, traces, layout, { responsive: true, displayModeBar: false });

        if (!this._scatterBound) {
          el.on('plotly_click', (ev) => {
            const cd = ev.points && ev.points[0] && ev.points[0].customdata;
            if (cd && cd[0]) this.selectConcept(cd[0], this.sentiment.date);
          });
          this._scatterBound = true;
        }
      },

      async drawDetailCharts() {
        if (!this.detail) return;
        const ids = ['hubIndexChart', 'hubTrackStrength', 'hubTrackStart',
                     'hubTrackRisk', 'hubTrackBreadth', 'hubTrackCrowding',
                     'hubSentimentChart'];
        if (!ids.some(id => document.getElementById(id))) return;
        try {
          await ensurePlotly();
        } catch (e) {
          console.warn(e.message);
          return;
        }
        this.$nextTick(() => {
          this._applyMetricTips();
          setTimeout(() => {
            this.drawIndexChart();
            this.drawSentimentChart();
            this.drawTimelineTracks();
          }, 30);
        });
      },

      // 走势区统一日期数组: 状态条、事件行与所有曲线共用
      _timelineDates() {
        const pts = (this.detailTimeline && this.detailTimeline.points) || [];
        return pts.map(p => p.date);
      },

      // 统一横轴: category 按交易日等宽, 缺日/周末不会与状态条错位
      _trackLayout(title, yRange, extra, dates) {
        const ds = (dates && dates.length) ? dates : this._timelineDates();
        const step = Math.max(1, Math.ceil(ds.length / 8));
        const tickvals = ds.filter((_, i) => i % step === 0);
        return Object.assign({
          margin: { t: 18, r: 38, b: 22, l: 34 },
          xaxis: {
            type: 'category', categoryorder: 'array', categoryarray: ds,
            tickmode: 'array', tickvals,
            ticktext: tickvals.map(d => d.slice(5)),
            tickfont: { size: 8 }, showgrid: false,
            range: [-0.5, Math.max(0, ds.length - 0.5)],
          },
          yaxis: { tickfont: { size: 8 }, range: yRange,
                   gridcolor: 'rgba(0,0,0,0.05)' },
          legend: { orientation: 'h', y: 1.2, x: 0, font: { size: 9 } },
          hovermode: 'x unified',
          paper_bgcolor: 'rgba(0,0,0,0)', plot_bgcolor: 'rgba(0,0,0,0)',
          title: { text: title, font: { size: 9 }, x: 0, xanchor: 'left' },
        }, extra || {});
      },

      // 概率类纵轴自适应: P95 定主体, 同时保证最大值不超出上界
      _adaptiveRange(series, minUpper) {
        const vals = [];
        (series || []).forEach(arr => (arr || []).forEach(v => {
          if (v != null && isFinite(v)) vals.push(Number(v));
        }));
        if (!vals.length) return [0, minUpper || 1];
        vals.sort((a, b) => a - b);
        const p95 = vals[Math.min(vals.length - 1,
                                  Math.floor(vals.length * 0.95))];
        const maxV = vals[vals.length - 1];
        // maxV 这一项必须保留, 否则少数尖峰会被裁到上界之外
        const upper = Math.max(minUpper || 0.15, p95 * 1.2,
                               maxV * 1.08 + 0.01);
        return [0, Math.ceil(Math.min(1.05, upper) * 20) / 20];
      },

      drawTimelineTracks() {
        const pts = (this.detailTimeline && this.detailTimeline.points) || [];
        if (!pts.length || typeof Plotly === 'undefined') return;
        const dates = pts.map(p => p.date);
        const score = pts.map(p => p.unified_score);
        const rank = pts.map(p => p.unified_rank);
        const maxRank = Math.max(...rank.filter(v => v != null), 2);

        // 强度 + 统一排名: 排名用反向副轴, 名次越小越靠上
        Plotly.react('hubTrackStrength', [
          { x: dates, y: score, name: '统一分', type: 'scatter',
            mode: 'lines', line: { color: '#2563eb', width: 1.4 } },
          { x: dates, y: rank, name: '统一排名', yaxis: 'y2',
            type: 'scatter', mode: 'lines', connectgaps: false,
            line: { color: '#94a3b8', width: 1, dash: 'dot' } },
        ], this._trackLayout('强度 / 排名（名次越小越靠上）', [0, 100], {
          yaxis2: { overlaying: 'y', side: 'right', range: [maxRank, 1],
                    tickfont: { size: 8 }, showgrid: false,
                    title: { text: '名次', font: { size: 8 } } },
        }), { responsive: true, displayModeBar: false });

        // 未来启动视野取主口径信号, 不写死天数
        const startMeta = this.signalMeta('Q3b') || {};
        const startLabel = startMeta.horizon
          ? ('未来' + startMeta.horizon + '日启动') : '未来启动';
        const now = pts.map(p => p.start_now_primary ?? p.start_now);
        const nowComposite = pts.map(p => p.start_now);
        const next = pts.map(p => p.start_next3_primary ?? p.start_next3);
        Plotly.react('hubTrackStart', [
          { x: dates, y: now, name: '当期启动（E1 0/1）', type: 'scatter',
            mode: 'lines+markers', line: { color: '#dc2626', width: 1.3,
                                           shape: 'hv' },
            marker: { size: 4 } },
          { x: dates, y: nowComposite, name: '当期启动·合成佐证',
            type: 'scatter', mode: 'lines', connectgaps: false,
            line: { color: '#94a3b8', width: 1.1, dash: 'dot' } },
          { x: dates, y: next, name: startLabel, type: 'scatter',
            mode: 'lines', line: { color: '#7c3aed', width: 1.4,
                                   dash: 'dot' } },
        ], this._trackLayout('当期启动（E1 0/1） / 未来启动',
          this._adaptiveRange([now, nowComposite, next], 0.15)),
        { responsive: true, displayModeBar: false });

        // 退潮与回撤主口径视野取注册表
        const ebbMeta = this.signalMeta('Q4b') || {};
        const ebbLabel = ebbMeta.horizon ? ('退潮' + ebbMeta.horizon + '日') : '退潮';
        const ddMeta = this.signalMeta('Q4c') || {};
        const ddLabel = ddMeta.horizon ? ('回撤' + ddMeta.horizon + '日') : '回撤';
        const climax = pts.map(p => p.climax_next3);
        const ebb = pts.map(p => p.ebb_10d);
        const dd = pts.map(p => p.drawdown_5d);
        Plotly.react('hubTrackRisk', [
          { x: dates, y: climax, name: '高潮3日', type: 'scatter',
            mode: 'lines', line: { color: '#ea580c', width: 1.3 } },
          { x: dates, y: ebb, name: ebbLabel, type: 'scatter',
            mode: 'lines', line: { color: '#64748b', width: 1.3 } },
          { x: dates, y: dd, name: ddLabel, type: 'scatter',
            mode: 'lines', line: { color: '#111827', width: 1.3,
                                   dash: 'dash' } },
        ], this._trackLayout('风险概率',
          this._adaptiveRange([climax, ebb, dd], 0.15)),
        { responsive: true, displayModeBar: false });

        // 广度: 上涨占比 / 站上 MA20
        Plotly.react('hubTrackBreadth', [
          { x: dates, y: pts.map(p => p.breadth_up_pct), name: '上涨占比',
            type: 'scatter', mode: 'lines', connectgaps: false,
            line: { color: '#2563eb', width: 1.4 } },
          { x: dates, y: pts.map(p => p.breadth_ma20_pct), name: '站上 MA20',
            type: 'scatter', mode: 'lines', connectgaps: false,
            line: { color: '#f59e0b', width: 1.4 } },
        ], this._trackLayout('广度 %', [0, 100]),
        { responsive: true, displayModeBar: false });

        // 拥挤度 / 成交占比: 风险输入
        const crowd = pts.map(p => (p.crowding_pct == null
          ? null : Number(p.crowding_pct) * 100));
        const amt = pts.map(p => p.amount_ratio_pct);
        const amtVals = amt.filter(v => v != null && isFinite(v));
        const amtMax = amtVals.length
          ? Math.max(5, Math.ceil(Math.max(...amtVals) * 1.2)) : 5;
        Plotly.react('hubTrackCrowding', [
          { x: dates, y: crowd, name: '拥挤度', type: 'scatter',
            mode: 'lines', connectgaps: false,
            line: { color: '#f97316', width: 1.3 } },
          { x: dates, y: amt, name: '成交占比', yaxis: 'y2',
            type: 'scatter', mode: 'lines', connectgaps: false,
            line: { color: '#6366f1', width: 1.2, dash: 'dot' } },
        ], this._trackLayout('拥挤度 % / 成交占比 %', [0, 100], {
          yaxis2: { overlaying: 'y', side: 'right', range: [0, amtMax],
                    tickfont: { size: 8 }, showgrid: false,
                    title: { text: '%', font: { size: 8 } } },
        }), { responsive: true, displayModeBar: false });
      },

      drawIndexChart() {
        const el = document.getElementById('hubIndexChart');
        const rows = (this.detail && this.detail.index) || [];
        if (!el || typeof Plotly === 'undefined' || !rows.length) return;
        const dates = this._timelineDates();
        const map = {};
        rows.forEach(r => { map[String(r.date).slice(0, 10)] = r.close_idx; });
        const useDates = dates.length
          ? dates : rows.map(r => String(r.date).slice(0, 10));
        const y = useDates.map(d => (map[d] == null ? null : map[d]));
        const vals = y.filter(v => v != null && isFinite(v));
        if (!vals.length) return;
        const lo = Math.min(...vals);
        const hi = Math.max(...vals);
        const pad = (hi - lo) * 0.08 || Math.abs(hi) * 0.02 || 1;
        Plotly.react(el, [{
          x: useDates, y, type: 'scatter', mode: 'lines', name: '概念指数',
          connectgaps: false, line: { color: '#059669', width: 1.6 },
        }], this._trackLayout('概念指数', [lo - pad, hi + pad],
          { showlegend: false }, useDates),
        { responsive: true, displayModeBar: false });
      },

      drawSentimentChart() {
        const el = document.getElementById('hubSentimentChart');
        const rows = (this.detail && this.detail.sentiment_history) || [];
        if (!el || typeof Plotly === 'undefined' || !rows.length) return;
        const dates = this._timelineDates();
        const map = {};
        rows.forEach(r => { map[String(r.trade_date).slice(0, 10)] = r; });
        const useDates = dates.length
          ? dates : rows.map(r => String(r.trade_date).slice(0, 10));
        const counts = useDates.map(d => (map[d] ? map[d].limit_up_count : null));
        const boards = useDates.map(d => (map[d] ? map[d].highest_board : null));
        const cVals = counts.filter(v => v != null && isFinite(v));
        const bVals = boards.filter(v => v != null && isFinite(v));
        const cMax = Math.max(5, Math.ceil(Math.max(...cVals, 0) * 1.2 + 1));
        const bMax = Math.max(4, Math.ceil(Math.max(...bVals, 0) + 1));
        Plotly.react(el, [
          { x: useDates, y: counts, type: 'bar', name: '涨停家数',
            marker: { color: 'rgba(59,130,246,0.55)' } },
          { x: useDates, y: boards, type: 'scatter', mode: 'lines+markers',
            name: '最高板', yaxis: 'y2',
            line: { color: '#dc2626', width: 1.6 }, marker: { size: 3 } },
        ], this._trackLayout('涨停家数（柱）/ 最高板（线）', [0, cMax], {
          yaxis2: { overlaying: 'y', side: 'right', range: [0, bMax],
                    tickfont: { size: 8 }, showgrid: false,
                    title: { text: '板', font: { size: 8 } } },
        }, useDates), { responsive: true, displayModeBar: false });
      },

      // ---------------- 状态任务 ----------------

      startPolling() {
        if (this.polling) return;
        this.polling = setInterval(() => this.loadStatus(), 1500);
      },

      stopPolling() {
        if (this.polling) { clearInterval(this.polling); this.polling = null; }
      },

      async loadStatus() {
        const wasRunning = this.taskRunning;
        try {
          const [s, ss] = await Promise.all([
            App.get('/api/rotation-hub/status'),
            App.get('/api/rotation-hub/snapshot-status'),
          ]);
          const stateRunning = !!(s && s.running);
          const snapshotRunning = !!(ss && ss.running);
          const running = stateRunning || snapshotRunning;
          const messages = [];
          if (stateRunning) messages.push(s.message || '状态任务运行中');
          if (snapshotRunning) messages.push(ss.message || '快照任务运行中');
          this.taskRunning = running;
          this.taskMessage = messages.join(' | ');
          if (running) {
            this.startPolling();
          } else {
            this.stopPolling();
            if (wasRunning) {
              await this.loadAll();
            }
          }
        } catch (e) {
          console.error('加载状态失败:', e);
        }
      },

      async _waitRotationDone() {
        for (let i = 0; i < 600; i++) {
          const s = await App.get('/api/concept-rotation/status');
          this.taskMessage = '轮动计算：' + ((s && s.message) || '进行中');
          if (!s || !s.running) {
            if (s && s.last_status === 'error') {
              throw new Error(s.message || '轮动计算失败');
            }
            return s || {};
          }
          await new Promise(resolve => setTimeout(resolve, 1500));
        }
        throw new Error('轮动计算超时');
      },

      async _runRotation(kind) {
        let url;
        if (kind === 'refresh') {
          url = '/api/concept-rotation/refresh' + (this.endDate ? `?date=${this.endDate}` : '');
        } else {
          url = `/api/concept-rotation/rebuild?days=${this.days}`
                + (this.endDate ? `&end_date=${this.endDate}` : '');
        }
        const res = await App.post(url);
        if (!res || res.ok === false) {
          throw new Error((res && (res.error || res.message)) || '轮动计算启动失败');
        }
        this.taskRunning = true;
        this.taskMessage = res.message || '已启动轮动计算';
        return await this._waitRotationDone();
      },

      async refreshToday() {
        try {
          const s = await this._runRotation('refresh');
          const target = this.endDate || (s && s.current_date) || '';
          if (target) this.endDate = target;
          const d = target ? `?date=${target}` : '';
          const [stateRes, snapRes] = await Promise.all([
            App.post('/api/rotation-hub/refresh' + d),
            App.post('/api/rotation-hub/snapshot-refresh' + d),
          ]);
          // 板块成员快照是共享基础设施: 只在最新交易日落一次, 失败不影响概念刷新
          App.post('/api/rotation-hub/sector-membership/snapshot' + d).catch(() => {});
          const ok = [stateRes, snapRes].filter(x => x && x.ok !== false);
          if (!ok.length) {
            this.taskRunning = false;
            App.toast((stateRes && stateRes.error) || (snapRes && snapRes.error) || '状态/快照刷新失败', 'warn');
            return;
          }
          this.taskRunning = true;
          this.taskMessage = '轮动完成，正在刷新状态与统一快照';
          this.startPolling();
          await this.loadStatus();
        } catch (e) {
          this.taskRunning = false;
          App.toast('刷新失败: ' + e.message, 'danger');
        }
      },

      async rebuildState() {
        const end = this.endDate || '最新交易日';
        if (!confirm(`重建 ${end} 往前 ${this.days} 个交易日的轮动、状态和统一快照？`)) return;
        try {
          const s = await this._runRotation('rebuild');
          const target = this.endDate || (s && s.current_date) || '';
          if (target) this.endDate = target;
          // 概念重建在后端已走全链路 (修正指数 -> 轮动 -> 状态 -> 统一快照),
          // 此处不再重复调用状态/快照重建接口, 避免同一区间被计算三遍。
          this.taskRunning = false;
          this.taskMessage = '重建完成（轮动 + 状态 + 统一快照）';
          await this.loadAll();
        } catch (e) {
          this.taskRunning = false;
          App.toast('重建失败: ' + e.message, 'danger');
        }
      },

      // ---------------- 格式化 ----------------

      fmtNum(v, digits) {
        if (v === null || v === undefined || isNaN(v)) return '-';
        return Number(v).toLocaleString('zh-CN', {
          minimumFractionDigits: digits || 0,
          maximumFractionDigits: digits || 0,
        });
      },

      fmtPct(v, digits) {
        if (v === null || v === undefined || isNaN(v)) return '-';
        return (Number(v) * 100).toFixed(digits || 1) + '%';
      },

      fmtStatePoint(v, digits) {
        if (v === null || v === undefined || isNaN(v)) return '-';
        return Number(v).toFixed(digits || 2) + '%';
      },

      // 周频市场环境: 量能分位 + 当日票, 与日频温度并列展示
      xsecNote(s) {
        if (!s || !s.ok) return '';
        const parts = [];
        if (s.amount_pct !== null && s.amount_pct !== undefined) {
          parts.push('量能分位 ' + Number(s.amount_pct).toFixed(2));
        }
        if (s.vote !== null && s.vote !== undefined) {
          const v = Number(s.vote);
          parts.push('当日票 ' + (v > 0 ? '+' : '') + v);
        }
        if (s.stale) parts.push('更新至 ' + s.date);
        return parts.join(' · ');
      },

      stageName(k) {
        const hit = STAGE_LOOKUP.find(x => x.key === k);
        return hit ? hit.label : (k || '-');
      },

      startStateName(k) {
        return ({ confirmed: '已确认', suspected: '疑似', none: '无' })[k] || (k || '-');
      },

      climaxName(k) {
        return ({ high: '高', mid: '中', low: '低' })[k] || (k || '-');
      },

      fmtRet(v, digits) {
        if (v === null || v === undefined || isNaN(v)) return '-';
        return (Number(v) * 100).toFixed(digits || 2) + '%';
      },

      fmtEvalTurnover(top) {
        if (!top || top.avg_turnover === null || top.avg_turnover === undefined) return '-';
        return (Number(top.avg_turnover) * 100).toFixed(1) + '%';
      },

      evalCostNet(top, bps) {
        if (!top || !top.costs) return null;
        const hit = top.costs.find(c => c.cost_bps === bps);
        return hit ? hit.net_excess : null;
      },

      shortDate(d) {
        if (!d) return '';
        return d.slice(5).replace('-', '/');
      },

      topicDays() {
        const items = (this.overview.health && this.overview.health.items) || [];
        const hit = items.find(x => x.source === 'hotspot_topic');
        return hit ? (hit.days || 0) : 0;
      },
    };
  };
})();
