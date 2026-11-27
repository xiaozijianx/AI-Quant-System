/* PA 价格行为分析页面逻辑
 * 与模板解耦：模板只负责结构，本文件提供 Alpine 组件 paApp()。
 *
 * 数据流：
 *   GET /api/pa-analysis/config   → 模型/周期/默认值
 *   GET /api/pa-analysis/frame    → 图表 + 快照摘要
 *   GET /api/pa-analysis/stream   → SSE：start/frame/event/reasoning/content/result/error/done
 *   GET /api/pa-analysis/records  → 历史记录
 */
function paApp() {
    return {
        showHelp: false,
        // 左栏「高级参数」折叠（P1/IA）：默认收起，只暴露标的 / 周期 / 根数 / 交易倾向
        advSettings: false,
        /** 页面设置抽屉（原「设置」tab 挪出来的，按需打开） */
        settingsOpen: false,
        /** 图表联动：结论区点价位 / 图上点某根 K 线时的选中项 {kind:'support'|…|'bar', value|seq} */
        chartPick: null,
        /** 点中某根 K 线的序号（与价位高亮各自独立，可以同时存在） */
        barSeq: null,
        /** 点中某根 K 线时图下方的读数 */
        barReadout: '',

        // 配置
        cfg: { configured: false, provider: {}, timeframes: [], defaults: {}, bars_by_timeframe: {}, data_sources: {}, stances: [], recent_symbols: [] },

        // 模型选择（页面级，不与会话绑定；数据来自 providers.yaml）
        providers: [],
        selectedProvider: '',

        // 分析版本（6.24 / 6.16）。6.16 由独立 worker 执行；页面其余读接口按目录切。
        profile: '624',
        profileList: [],
        alignment: 'system',

        // Web 设置面板（页面级，不写入上游 settings）
        uiCfg: {
            live_refresh_ms: 3000,
            demo_auto_delay_ms: 1400,
            tree_play_ms: 750,
            context_warning_pct: 80,
            default_bars: 100,
        },
        promptLibrary: [],
        promptName: '',
        promptContent: '',
        promptLoading: false,
        settingsSaving: false,

        // 表单（bars 默认 100，与上游 analysis_bar_count 一致）
        form: { symbol: '600519.SH', timeframe: '1d', bars: 100, stance: 'balanced' },
        // 速度预设：fast / standard / deep（上游 speed_profiles 的 Web 等价物）
        analysisPreset: '',
        analysisThinking: true,
        analysisEffort: '',

        // 股票代码/名称联想
        symbolResults: [],
        symbolOpen: false,
        symbolLoading: false,
        symbolIndex: -1,
        symbolName: '',
        _symbolTimer: null,
        // P2-5 方案 A：结论回写交易计划备注
        writebackSending: false,
        lastWriteback: null,
        // 从其他页面跳转带入的参数（symbol/timeframe/bars 一旦显式给出，就不被 config 默认值覆盖）
        _querySet: {},
        _skipAutoLoad: false,
        origin: '',

        // 增量分析（上游语义：auto 自动 / force 强制）
        incThreshold: 10,       // 自动增量阈值，0 = 关闭自动增量
        requestedMode: 'auto',  // 本次请求的模式
        incInfo: null,          // {available, new_bars, auto, threshold, base:{...}, reason}
        incLoading: false,
        modeUsed: 'auto',       // 本次实际用的模式（服务端可能回落全量）

        // 批量扫描（P2-1）
        scanPools: [{ value: 'manual', label: '手动代码' }, { value: 'active', label: '最近交易日成交额前 N' }],
        scanMax: 120,
        scanForm: { pool: 'active', limit: 20, symbols: '', timeframe: '1d', bars: 100, workers: 1 },
        scanRunning: false,
        scanRows: [],
        scanStats: {},
        scanProgress: { done: 0, total: 0, elapsed: 0 },
        scanErr: '',
        scanEs: null,
        // 收盘后自动任务（P2-2）与续跑（P3-4）
        scanAuto: { enabled: false, time: '15:25' },
        scanResumeId: '',       // 最近一次扫描的 id，用于「只跑没成功的票」
        scanReturn: '',         // 从扫描表点进单票后，记着怎么回去（'scan'）

        // 运行态
        loadingFrame: false,
        analyzing: false,
        elapsed: 0,
        timerId: null,
        error: '',
        streamOpen: false,
        es: null,
        // 等待最新 K 线收盘（上游「等待收盘」开关）
        waitClose: false,
        // 持续跟踪分析（上游 main_window.py:533）：每根新收盘 K 线自动提交
        keepAnalysis: false,
        _keepTimer: null,
        _keepSentinel: 0,
        _keepPolling: false,
        _keepMiss: 0,
        rangeGate: true,
        coherenceOn: false,
        experienceOn: false,
        experienceBusy: false,
        lastExperienceBuild: '',
        validationInfo: {},     // {stage1_retries, stage2_retries, total_retries, stage2_skipped, passed}
        waiting: null,          // {seconds, close_at_text, message, next_day} 或 null
        waitRemain: 0,          // 等待收盘的本地倒计时（秒）；0 = 没在等
        _waitTimer: null,
        notice: '',             // 中性提示（取消 / 已刷新 / 已切换），不要塞进红色 error

        // 图表
        summary: null,
        candles: [],
        snapshotId: '',
        frozen: false,
        frameForm: null,
        frameMeta: null,        // {bars_requested, bars_actual, as_of}：根数口径要能对得上
        historyView: '',        // 非空 = 回看模式（图表按记录日期重建，非当时快照）
        _targetTimer: null,     // 换标的/周期/根数的合并刷新防抖
        warns: [],
        // 实时刷新（上游 RefreshLoop 的 Web 等价物；3 秒轮询，分析/结果期间自动冻结）
        liveChart: false,
        _liveTimer: null,
        _liveBusy: false,

        // 实时流
        events: [],
        logs: { stage1: { reasoning: '', content: '' }, stage2: { reasoning: '', content: '' } },
        liveTab: 'log',
        usage: { input: 0, cached: 0, output: 0 },

        // 结果
        result: null,
        resultReady: false,     // 有新结果但用户不在「诊断」页时，用小红点提示，不抢 tab
        // 阶段 B：把「这一步在做什么、下一步点哪」显性化。只记录呈现所需的进度，
        // 不参与任何判定——业务流仍然是 取图 → 提交 → 阶段一 → 阶段二 → 结论。
        stageSeen: { frame: false, submitted: false, stage1: false, stage2: false, result: false },
        pathNotice: '',         // 进入批量/记录/回放这类支线时的说明（不影响已有结论）
        rowExpand: { bars: false, trace: false, gates: false }, // 长列表默认截断，点「展开全部」看剩余
        activeTab: 'live',
        demoMode: false,
        demoAutoPlay: false,
        demoQueue: [],
        demoIndex: 0,
        _demoNextTimer: null,
        resumeMode: false,
        // 决策树可视化（C6）
        treeView: 'graph',
        treeSummary: null,
        treePlaying: false,
        _treeSvgEl: null,
        _treeViewBox: null,
        _treeBaseViewBox: null,
        _treeTimer: null,
        _treeDrag: null,
        // 成本账本（P3-3）
        cost: null,
        costDays: 30,
        costIncludeHistorical: false,
        costLoading: false,

        // 记录
        records: [],
        recordsLoading: false,

        // 通知通道（上游 C10）
        notifyChannels: [],
        notifyConfigPath: '',
        notifySending: false,
        tradeLogCfg: { enabled: true, min_confidence: 40, notify_enabled: false, notify_channels: ['feishu'] },

        // 原始请求/响应（上游 tab 6）
        rawOpen: false,
        rawRecord: null,
        rawLoading: false,

        // 分析后自由追问（C7）
        chatInfo: {},
        chatMessages: [],
        chatInput: '',
        chatSending: false,
        chatReasoning: '',
        chatContent: '',
        chatErr: '',
        chatTotals: { input: 0, cached: 0, output: 0 },
        _chatAbort: null,

        // 记录检索（P2-6）：过滤条件 + 分页
        recordFilters: { symbol: '', timeframe: '', order_type: '', cycle_position: '', direction: '', date_from: '', date_to: '', keyword: '', include_historical: true },
        recordPage: 0,
        recordPageSize: 30,
        recordTotal: 0,
        recordFacets: {},

        // 内部缓冲（高频增量先入缓冲，定时刷到 Alpine 状态，避免每 token 触发重渲染）
        _buf: { s1r: '', s1c: '', s2r: '', s2c: '' },
        _flushTimer: null,

        // ── 生命周期 ────────────────────────────────────────────────────────
        async init() {
            this.applyQueryParams();
            // 原来 8 个请求串着发：profiles → config → settings → frame → incremental → notify → trade-log，
            // 首屏要等整条链。现在只有 loadConfig 依赖 profiles（要拿版本列表），
            // 取图/UI 设置/通知配置都各自独立，并行发出去；loadFrame 用不到 cfg 也能跑（根数有自己的默认区间兜底）。
            const profiles = this.loadProfiles();
            const configChain = profiles.then(() => Promise.all([this.loadConfig(), this.loadSettings()]));
            this.loadNotifyConfig();
            this.loadTradeLogConfig();
            if (!this._skipAutoLoad) this.loadFrame().then(() => this.loadIncremental());
            await configChain;
            // 拖动窗口时 resize 事件一秒几十次，而 resizeChart 可能整张重画：
            // 合并成「停下来 140ms 后再算一次」，避免拖拽期间卡顿
            window.addEventListener('resize', () => {
                if (this._resizeTimer) clearTimeout(this._resizeTimer);
                this._resizeTimer = setTimeout(() => this.resizeChart(), 140);
            });
        },

        /** 从别的页面跳过来时带的参数：?symbol=600519.SH&timeframe=1d&bars=100&from=dragon */
        applyQueryParams() {
            let qs;
            try {
                qs = new URLSearchParams(window.location.search || '');
            } catch (e) {
                return;
            }
            if (!qs || !Array.from(qs.keys()).length) return;

            const rawSymbol = (qs.get('symbol') || '').trim();
            if (rawSymbol) {
                this.form.symbol = rawSymbol.toUpperCase();
                this._querySet.symbol = true;
            }
            const tf = (qs.get('timeframe') || '').trim().toLowerCase();
            if (tf) {
                this.form.timeframe = this.normalizeTimeframe(tf);
                this._querySet.timeframe = true;
            }
            const bars = parseInt(qs.get('bars') || '', 10);
            if (!isNaN(bars)) {
                const range = (this.cfg && this.cfg.bars_range) || [20, 5000];
                this.form.bars = Math.min(Math.max(bars, range[0]), range[1]);
                this._querySet.bars = true;
            }
            const from = (qs.get('from') || '').trim();
            if (from) this.origin = from;
            // 旧的 ?tab=settings 深链：设置已改成抽屉，这里只负责把它打开
            const tab = (qs.get('tab') || '').trim().toLowerCase();
            if (tab === 'settings') this.settingsOpen = true;
            else if (tab) this.activeTab = tab;
            const autoload = qs.get('autoload');
            if (autoload === '0') this._skipAutoLoad = true;
        },

        /** 读取可选分析版本，并把当前版本同步给 App 的请求封装 */
        async loadProfiles() {
            try {
                const d = await App.get('/api/pa-analysis/profiles');
                this.profileList = (d && d.profiles) || [];
                const ids = this.profileList.map((p) => p.id);
                if (ids.length && !ids.includes(this.profile)) this.profile = ids[0];
            } catch (e) {
                this.profileList = [{ id: '624', label: '6.24 激进但机会多' }];
            }
            window.__PA_PROFILE__ = this.profile;
        },

        /** 切版本：清空上一版的结果/记录/图表，避免把两个版本的数据混着看 */
        async onProfileChange() {
            window.__PA_PROFILE__ = this.profile;
            this.stop();
            this.result = null;
            this.rawRecord = null;
            this.logs = { stage1: { reasoning: '', content: '' }, stage2: { reasoning: '', content: '' } };
            this.events = [];
            this.warns = [];
            this.summary = null;
            this.candles = [];
            this.snapshotId = '';
            this.records = [];
            this.cost = null;
            this.chatMessages = [];
            this.chatInfo = null;
            this.scanRows = [];
            this.scanStats = {};
            this.scanErr = '';
            this.error = '';
            this.activeTab = 'live';
            await this.loadFrame(true);
            this.loadIncremental();
            this.loadRecords();
            this.loadCost();
            this.loadPromptFiles();
        },

        normalizeTimeframe(tf) {
            const map = { d: '1d', day: '1d', daily: '1d', '60m': '1h', '60min': '1h', hour: '1h', h1: '1h', '1h': '1h', '15': '15m', '15min': '15m', '15m': '15m' };
            return map[tf] || '1d';
        },

        get originText() {
            const names = { dragon: '龙头复盘', rotation: '板块轮动', trade_plan: '交易计划', scan: '批量扫描' };
            return names[this.origin] || '';
        },

        /** 清掉跳转带来的上下文，回到默认（最近用过的代码/周期） */
        clearOrigin() {
            this.origin = '';
            this._querySet = {};
            this.form.symbol = '600519.SH';
            this.form.timeframe = this.cfgTimeframeDefault();
            this.form.bars = this.cfgBarsDefault();
            this.loadFrame().then(() => this.loadIncremental());
        },

        cfgTimeframeDefault() {
            const r = (this.cfg && this.cfg.recent_symbols) || [];
            return (r[0] && r[0].timeframe) || (this.cfg.defaults && this.cfg.defaults.timeframe) || '1d';
        },

        cfgBarsDefault() {
            const tf = this.form.timeframe;
            const byTf = (this.cfg && this.cfg.bars_by_timeframe) || {};
            return byTf[tf] || (this.cfg.defaults && this.cfg.defaults.bars) || 100;
        },

        /** 根数的合法区间（真源是后端 bars_range，前端只做提前夹取，避免白跑一次 422） */
        get barsRange() {
            const r = (this.cfg && this.cfg.bars_range) || {};
            return { min: r.min || 20, max: r.max || 500, default: r.default || 100 };
        },

        clampBars(value) {
            const { min, max, default: fallback } = this.barsRange;
            // 输入框被清空时 Number('') === 0，会被夹成下限 20：这里先挡掉
            if (value === '' || value === null || value === undefined) return fallback;
            const n = Math.round(Number(value));
            if (!Number.isFinite(n)) return fallback;
            return Math.min(max, Math.max(min, n));
        },

        /** 只比代码部分：「600519」与「600519.SH」是同一只票（后端会补后缀，用户不一定输全） */
        sameSymbolCode(a, b) {
            const norm = (v) => String(v || '').trim().toUpperCase().split('.')[0];
            const left = norm(a);
            return !!left && left === norm(b);
        },

        /** 通知通道配置状态（飞书 / PushPlus）；未配置时按钮禁用并提示配置文件位置 */
        async loadNotifyConfig() {
            try {
                const d = await App.get('/api/pa-analysis/notify/config');
                this.notifyChannels = (d && d.channels) || [];
                this.notifyConfigPath = (d && d.config_path) || '';
            } catch (e) {
                this.notifyChannels = [];
            }
        },

        async loadTradeLogConfig() {
            try {
                const d = await App.get('/api/pa-analysis/trade-log/config');
                if (d && d.config) this.tradeLogCfg = d.config;
            } catch (e) {
                // 读取失败时保留默认配置（自动通知默认关闭）
            }
        },

        async saveTradeLogConfig() {
            try {
                const d = await App.post('/api/pa-analysis/trade-log/config', this.tradeLogCfg);
                if (d && d.config) this.tradeLogCfg = d.config;
                App.toast(this.tradeLogCfg.notify_enabled ? '下单机会自动推送已开启' : '下单机会自动推送已关闭');
            } catch (e) {
                App.toast('保存自动通知配置失败：' + e);
            }
        },

        get notifyHint() {
            if (!this.notifyChannels.length) return '';
            if (this.notifyChannels.every((c) => !c.configured)) {
                return '未配置：在 ' + (this.notifyConfigPath || 'agent_config/pa_notify.json')
                    + ' 里填 webhook_url / token 并把 enabled 设为 true';
            }
            return '';
        },

        /** 把当前记录的决策推送到指定通道 */
        async sendNotify(channel) {
            const rid = (this.result && this.result.record_id) || '';
            if (!rid) return;
            this.notifySending = true;
            try {
                const d = await App.post('/api/pa-analysis/notify/send', { record_id: rid, channel: channel });
                if (d && d.ok === false) throw new Error(d.message || '推送失败');
                App.toast((d && d.message) || '已推送');
            } catch (e) {
                App.toast('推送失败：' + e);
            } finally {
                this.notifySending = false;
            }
        },

        /** P2-5 方案 A：把结论追加到该股票交易计划的「## 说明」备注 */
        async writeToPlan(planType) {
            const rid = (this.result && this.result.record_id) || '';
            if (!rid) return;
            this.writebackSending = true;
            try {
                const d = await App.post('/api/pa-analysis/writeback', { record_id: rid, plan_type: planType || 'sim' });
                if (d && d.ok === false) throw new Error(d.message || '写入失败');
                App.toast((d && d.message) || '已写入交易计划备注');
                this.lastWriteback = d || null;
            } catch (e) {
                App.toast('写入失败：' + e);
            } finally {
                this.writebackSending = false;
            }
        },

        // ── 配置 ────────────────────────────────────────────────────────────
        async loadConfig() {
            try {
                const data = await App.get('/api/pa-analysis/config');
                if (data && !data.error) {
                    this.cfg = data;
                    this.providers = data.providers || [];
                    this.selectedProvider = (data.provider && data.provider.selected_alias)
                        || data.selected_alias || '';
                    const d = data.defaults || {};
                    if (data.ui && typeof data.ui === 'object') {
                        this.uiCfg = Object.assign({}, this.uiCfg, data.ui);
                    }
                    if (!this._querySet.timeframe) this.form.timeframe = d.timeframe || this.form.timeframe;
                    if (!this._querySet.bars) {
                        // 优先级：页面设置里的 default_bars > 周期默认根数 > 服务端默认
                        const tfBars = (this.cfg.bars_by_timeframe || {})[this.form.timeframe];
                        const seed = Number(this.uiCfg.default_bars) || tfBars || d.bars || this.form.bars;
                        this.form.bars = this.clampBars(seed);
                    }
                    this.form.stance = this.form.stance || d.stance || 'balanced';
                    if (typeof data.incremental_threshold === 'number') {
                        this.incThreshold = data.incremental_threshold;
                    }
                    if (data.policy && typeof data.policy.range_neutral_gate === 'boolean') {
                        this.rangeGate = data.policy.range_neutral_gate;
                    }
                    if (data.validation && typeof data.validation.coherence_checks === 'boolean') {
                        this.coherenceOn = data.validation.coherence_checks;
                    }
                    // 经验库开关与校验开关无关，之前缩进错位导致「校验配置缺失时开关不生效」
                    if (data.experience) {
                        this.experienceOn = !!data.experience.enabled;
                    }
                    if ((data.recent_symbols || []).length) {
                        if (!this._querySet.symbol) {
                            this.form.symbol = data.recent_symbols[0].symbol || this.form.symbol;
                        }
                        if (!this._querySet.timeframe) {
                            this.form.timeframe = data.recent_symbols[0].timeframe || this.form.timeframe;
                        }
                    }
                }
            } catch (e) {
                this.error = '读取页面配置失败：' + e;
            }
        },

        get providerText() {
            const p = this.cfg.provider || {};
            if (p.error) return p.error;
            const model = p.model || '-';
            const alias = p.alias ? '(' + p.alias + ')' : '';
            return model + alias;
        },

        // ── 设置面板 ────────────────────────────────────────────────────────
        async loadSettings() {
            await this.loadUiConfig();
            await this.loadPromptFiles();
        },

        async loadUiConfig() {
            try {
                const data = await App.get('/api/pa-analysis/ui-config');
                if (data && data.config) {
                    this.uiCfg = Object.assign({}, this.uiCfg, data.config);
                }
            } catch (e) {
                this.error = '读取页面设置失败：' + e;
            }
        },

        async saveUiConfig() {
            if (this.settingsSaving) return;
            this.settingsSaving = true;
            try {
                const payload = {};
                Object.keys(this.uiCfg).forEach((key) => {
                    const n = Number(this.uiCfg[key]);
                    if (Number.isFinite(n)) payload[key] = n;
                });
                // 默认根数超出 [20,500] 会被后端拒（或静默夹取），在页面就收敛掉
                if (payload.default_bars !== undefined) {
                    payload.default_bars = this.clampBars(payload.default_bars);
                    this.uiCfg.default_bars = payload.default_bars;
                }
                const data = await App.post('/api/pa-analysis/ui-config', payload);
                if (data && data.config) {
                    this.uiCfg = Object.assign({}, this.uiCfg, data.config);
                }
                if (this.liveChart) {
                    this.stopLiveChart();
                    this.toggleLiveChart();
                }
                App.toast('设置已保存');
            } catch (e) {
                this.error = '保存页面设置失败：' + e;
            } finally {
                this.settingsSaving = false;
            }
        },

        async loadPromptFiles() {
            try {
                const data = await App.get('/api/pa-analysis/prompts?profile=' + encodeURIComponent(this.profile));
                this.promptLibrary = (data && data.items) || [];
                if (this.promptLibrary.length) {
                    const exists = this.promptLibrary.some((item) => item.name === this.promptName);
                    if (!exists) {
                        this.promptName = this.promptLibrary[0].name;
                        await this.openPrompt(this.promptName);
                    }
                } else {
                    this.promptName = '';
                    this.promptContent = '';
                }
            } catch (e) {
                this.error = '读取提示词列表失败：' + e;
            }
        },

        async openPrompt(name) {
            if (!name) return;
            this.promptLoading = true;
            try {
                const data = await App.get(
                    '/api/pa-analysis/prompts/content?profile=' + encodeURIComponent(this.profile)
                    + '&name=' + encodeURIComponent(name)
                );
                this.promptContent = (data && data.content) || '';
                this.promptName = name;
            } catch (e) {
                this.promptContent = '';
                this.error = '读取提示词失败：' + e;
            } finally {
                this.promptLoading = false;
            }
        },

        get providerModel() {
            const p = this.cfg.provider || {};
            return p.model || '-';
        },

        get providerBaseUrl() {
            const p = this.cfg.provider || {};
            return p.base_url || '-';
        },

        get providerEffort() {
            const p = this.cfg.provider || {};
            return p.reasoning_effort || p.effort || '-';
        },

        get providerContext() {
            const p = this.cfg.provider || {};
            const n = Number(p.context_window || 0);
            return n > 0 ? n.toLocaleString('zh-CN') : '-';
        },

        /** 只刷新模型池（在 AI 助手那边新加了模型后，点开下拉就能看到） */
        async refreshProviders() {
            try {
                const data = await App.get('/api/pa-analysis/config');
                if (!data || data.error) return;
                this.providers = data.providers || this.providers;
                if (data.provider) {
                    this.cfg = Object.assign({}, this.cfg, {
                        provider: data.provider,
                        configured: !!data.configured,
                    });
                    this.selectedProvider = data.provider.selected_alias || this.selectedProvider;
                }
            } catch (e) {
                /* 刷新失败不打断操作 */
            }
        },

        get providerHint() {
            if (!this.providers.length) return '（还没读到 providers.yaml 里的模型配置）';
            const cur = this.providers.find((p) => p.alias === this.selectedProvider);
            if (cur && !cur.configured) return '（这个配置没有填 API Key，选它也无法分析）';
            return '';
        },

        /** 全局并发闸：单票分析 / 批量扫描 / 追问共用同一个上限 */
        get concurrencyText() {
            const c = (this.cfg && this.cfg.concurrency) || {};
            if (!c.limit) return '';
            const parts = [`全局并发上限 ${c.limit} 路（单票分析 / 批量扫描 / 追问共用）`];
            if (c.in_use) parts.push(`当前 ${c.in_use} 路在跑`);
            if (c.waiting) parts.push(`${c.waiting} 路排队`);
            return parts.join('，') + '。';
        },

        /** 切换页面使用的模型：只有本页生效，与「AI 助手」的会话选择互不影响 */
        async onProviderChange() {
            try {
                const d = await App.post('/api/pa-analysis/provider', { alias: this.selectedProvider });
                if (d && d.ok === false) throw new Error(d.message || '切换失败');
                this.providers = (d && d.providers) || this.providers;
                if (d && d.provider) {
                    this.cfg = Object.assign({}, this.cfg, {
                        provider: d.provider,
                        configured: !!d.configured,
                    });
                }
                const p = (d && d.provider) || {};
                App.toast('已切换分析模型：' + (p.model || this.selectedProvider));
            } catch (e) {
                App.toast('切换模型失败：' + e);
            }
        },

        get stanceText() {
            const hit = (this.cfg.stances || []).find((s) => s.value === this.form.stance);
            return hit ? hit.label : this.form.stance;
        },

        /** 记录里存的四档倾向值 → 中文标签（老记录可能为空） */
        stanceLabel(value) {
            if (!value) return '--';
            const hit = (this.cfg.stances || []).find((s) => s.value === value);
            return hit ? hit.label : value;
        },

        get dataSourceText() {
            const ds = this.cfg.data_sources || {};
            if (!ds.minute) return '';
            return '日线 ' + (ds.daily || '-') + ' · 分钟 ' + ds.minute;
        },

        /** 周期中文名（数据条用） */
        get timeframeText() {
            const tf = (this.cfg.timeframes || []).find((t) => t.value === this.form.timeframe);
            return tf ? tf.label : (this.form.timeframe || '-');
        },

        /** 「请求 N 根 / 实际 N 根」——两个数不一样时必须说出来 */
        get barsText() {
            const m = this.frameMeta || {};
            const req = Number(m.requested) || 0;
            const act = Number(m.actual) || 0;
            if (!act) return '--';
            return req && act !== req ? `${req} → ${act} 根` : `${act} 根`;
        },

        /** 图表数据条：来源 / 复权 / 数据截止日 / 质检结论，一眼看清「这份数据是什么」 */
        /** 数据源回退链（后端 quality.attempts）：来源为什么从 A 掉到 B */
        get dataAttempts() {
            const q = (this.summary && this.summary.quality) || {};
            return Array.isArray(q.attempts) ? q.attempts : [];
        },

        /** 是不是「主源没拿到、靠回退源凑出来的」这一帧 */
        get dataDegraded() {
            const q = (this.summary && this.summary.quality) || {};
            return !!q.degraded;
        },

        get dataChainText() {
            const rows = this.dataAttempts;
            if (!rows.length) return '';
            const names = { postgres: 'PostgreSQL', qmt: 'miniQMT', akshare: 'AkShare' };
            return rows
                .map((r) => {
                    const label = names[r.source] || r.source;
                    if (r.ok) return label + ' 命中';
                    // 后端的失败原因常自带「miniQMT 不可用: …」前缀，去掉重复的部分再拼
                    const reason = String(r.reason || '')
                        .replace(new RegExp('^' + label + '\\s*不可用\\s*[:：]?\\s*'), '')
                        .trim();
                    return label + ' 不可用' + (reason ? '：' + reason : '');
                })
                .join(' → ');
        },

        get dataMetaText() {
            const s = this.summary || {};
            const q = s.quality || {};
            const parts = [];
            if ((this.frameMeta || {}).source === 'record') parts.push('记录快照');
            if (s.source) parts.push('来源 ' + s.source);
            if (s.adjust) parts.push('复权 ' + s.adjust);
            // 截止取「图上最后一根」：snapshot_ts 是取数时刻，回看时会写成今天（11-16），
            // 与图上最后一根（11-12）自相矛盾
            const xs = (this.candles || []).map((c) => c && c.x).filter(Boolean).sort();
            if (xs.length) parts.push('数据截止 ' + xs[xs.length - 1]);
            else if (s.snapshot_ts_local_ms && window.PAChart) {
                parts.push('数据截止 ' + window.PAChart.fmtTime(s.snapshot_ts_local_ms, this.form.timeframe));
            }
            if (Number(s.gap_days) > 0) parts.push('缺口 ' + s.gap_days + ' 天');
            if (q.blocked) parts.push('质检：已阻断');
            else if (this.warns.length) parts.push('质检：' + this.warns.length + ' 条提示');
            else parts.push('质检：通过');
            return parts.join(' · ');
        },

        /** 回看模式的说明：区分「记录里存的快照」与「按 as_of 重算」两条路径 */
        get historyText() {
            if (!this.historyView) return '';
            const m = this.frameMeta || {};
            if (m.source === 'record') {
                return m.backfilled
                    ? `回看模式：图表用的是事后按 ${this.historyView} 重建并固化的 K 线快照，不是分析当时的内存帧`
                    : `回看模式：图表用的是该记录分析时保存的 K 线快照（截止 ${this.historyView}），与当时的结论是同一帧`;
            }
            return `回看模式：图表按 ${this.historyView} 收盘重建，不是当时冻结的快照`;
        },

        // ── 顶部状态条（P1/IA）：一行回答「现在在看什么、处在哪一步」 ──────────
        /** 图表数据截止（取快照末根时间；没有就退回回看日期） */
        get dataCutoffText() {
            // 以「图上最后一根 K 线」为准：回看时 snapshot_ts 是构建时刻（今天），
            // 会写出「截止 11-16」而图只到 11-12 的自相矛盾
            const xs = (this.candles || []).map((c) => c && c.x).filter(Boolean).sort();
            const lastX = xs.length ? xs[xs.length - 1] : '';
            if (lastX) return lastX + (this.historyView ? '（回看）' : '');
            if (this.historyView) return this.historyView + ' 收盘';
            const s = this.summary || {};
            if (s.snapshot_ts_local_ms && window.PAChart) {
                return window.PAChart.fmtTime(s.snapshot_ts_local_ms, this.form.timeframe);
            }
            return '--';
        },

        /** 当前阶段：取图 / 等收盘 / 分析中 / 出错 / 已有结论 / 就绪 */
        get phase() {
            if (this.loadingFrame) return 'loading';
            if (this.waitRemain > 0) return 'waiting';
            if (this.analyzing) return 'analyzing';
            if (this.error) return 'error';
            if (this.result) return 'done';
            return 'idle';
        },

        get phaseText() {
            switch (this.phase) {
                case 'loading': return '取图中';
                case 'waiting': return '等待收盘';
                case 'analyzing': return '分析中 ' + (this.elapsed || 0) + 's';
                case 'error': return '出错';
                case 'done': return '已有结论';
                default: return '就绪';
            }
        },

        get phaseDotClass() {
            switch (this.phase) {
                case 'loading': return 'bg-sky-500';
                case 'waiting': return 'bg-amber-500 animate-pulse';
                case 'analyzing': return 'bg-sky-500 animate-pulse';
                case 'error': return 'bg-red-500';
                case 'done': return 'bg-emerald-500';
                default: return 'bg-gray-300';
            }
        },

        // ── 阶段 B：流程可见化（只读 stateSeen，不参与业务判定）────────────────
        /** 主干 5 步：取图 → 提交 → 阶段一（含闸门）→ 阶段二 → 结论 */
        get flowSteps() {
            const seen = this.stageSeen || {};
            const hasFrame = (this.candles || []).length > 0;
            const reached = {
                frame: hasFrame || !!seen.frame,
                submitted: !!seen.submitted || !!seen.stage1 || !!seen.stage2,
                stage1: !!seen.stage1,
                stage2: !!seen.stage2,
                result: !!seen.result,
            };
            const steps = [
                { key: 'frame', label: '取图', hint: hasFrame ? (this.barsText || '已取到 K 线') : '等待取到 K 线' },
                { key: 'submitted', label: '提交', hint: this.historyView ? '回看模式不能直接提交' : '点「提交分析」开始' },
                { key: 'stage1', label: '阶段一·诊断', hint: '结尾做闸门判定（触发只出诊断，不进决策）' },
                { key: 'stage2', label: '阶段二·决策', hint: '入场 / 止损 / 目标位' },
                { key: 'result', label: '结论', hint: this.result ? '在「结论 → 总览」' : '等结果落库' },
            ];
            const activeKey = steps.map((s) => s.key).find((k) => !reached[k]) || '';
            return steps.map((s) => {
                let state = reached[s.key] ? 'done' : 'pending';
                if (s.key === activeKey) state = 'active';
                if (!reached.frame && s.key !== 'frame') state = 'pending';
                return Object.assign({}, s, { state });
            });
        },

        get flowActiveText() {
            const st = this.flowSteps.find((s) => s.state === 'active');
            if (st) return '当前：' + st.label + ' —— ' + (st.hint || '');
            if (this.result) return '当前：已完成 —— 结论在「结论 → 总览」';
            return '当前：还没开始 —— 先有图，再提交分析';
        },

        /** 每个状态只高亮一个主按钮（阶段 B：消除「提交分析 / 增量 / 重新取图」同权重） */
        get phaseAction() {
            if (this.loadingFrame) return { key: 'loading', label: '取图中…', note: '正在拉行情' };
            if (this.historyView) return { key: 'exit', label: '退出回看', note: '回看窗口不能直接分析' };
            if (this.analyzing || this.phase === 'waiting') return { key: 'stop', label: '取消分析', note: '模型会在下一个检查点退出' };
            if (!(this.candles || []).length) return { key: 'frame', label: '取图', note: '换股 / 切周期会自动取图' };
            if (this.result && this.resultStale) return { key: 'analyze', label: '重新分析当前标的', note: '图上这份结论来自别的标的/周期' };
            if (this.result && this.resultReady) return { key: 'overview', label: '看新结论', note: '已有结果，切到「总览」' };
            if (this.result) {
                const inc = this.incInfo || {};
                if (inc.available) {
                    return { key: 'incremental', label: '按增量再分析', note: '新增 ' + (inc.new_bars || 0) + ' 根，会复用上次结论' };
                }
                return { key: 'analyze', label: '再分析一次', note: '会重新调用模型并覆盖当前结论' };
            }
            return { key: 'analyze', label: '提交分析', note: '阶段一诊断 → 闸门 → 阶段二决策' };
        },

        runPrimary() {
            const k = this.phaseAction.key;
            if (k === 'loading') return;
            if (k === 'exit') return this.exitHistory();
            if (k === 'stop') return this.stop();
            if (k === 'frame') return this.loadFrame(true);
            if (k === 'overview') { this.activeTab = 'overview'; this.resultReady = false; return; }
            if (k === 'incremental') return this.start('force');
            return this.start('auto');
        },

        /** 提交前预检：这次用哪份数据、走增量还是全量（附理由）、要不要等收盘 */
        get preflight() {
            const inc = this.incInfo || {};
            const base = inc.base || {};
            if (this.historyView) {
                return {
                    symbol: this.targetText,
                    timeframe: this.timeframeText,
                    bars: this.barsText,
                    barsNote: '根数直接决定提示词体积（上限 ' + this.barsRange.max + ' 根）',
                    mode: '不可提交（回看）',
                    why: '当前图是 ' + this.historyView + ' 的回看帧；分析只吃最新已收盘行情，先点「退出回看」',
                    wait: '—',
                };
            }
            const willInc = !!(inc.available && (inc.auto || this.requestedMode === 'force'));
            let mode = '全量';
            if (this.requestedMode === 'full') mode = '全量（手动强制）';
            else if (this.requestedMode === 'force') mode = '增量（手动强制）';
            else if (willInc) mode = '增量（自动）';
            let why;
            if (willInc) {
                const when = String(base.timestamp || '').replace('T', ' ').slice(0, 16);
                why = '新增 ' + (inc.new_bars || 0) + ' 根 ≤ 阈值 ' + (inc.threshold || this.incThreshold)
                    + (when ? '，复用 ' + when + ' 的「' + (base.cycle_position || '上次') + '」结论' : '，复用上次结论')
                    + '；增量会把上次结论当上下文，上次判错会顺着错，拿不准就点「强制全量」';
            } else if (inc.available) {
                why = '新增 ' + (inc.new_bars || 0) + ' 根 > 阈值 ' + (inc.threshold || this.incThreshold)
                    + '，默认走全量；想复用旧结论请点「增量分析」';
            } else {
                why = inc.reason || '没有可复用的历史记录，走全量';
            }
            const wait = this.waitClose
                ? (this.form.timeframe === '1d' ? '是（等 15:00 收盘后再抓数据）' : '是（等当前这根走完再开始）')
                : '否（用最近一根已收盘 K 线）';
            return {
                symbol: this.targetText,
                timeframe: this.timeframeText,
                bars: this.barsText,
                barsNote: '根数直接决定提示词体积（上限 ' + this.barsRange.max + ' 根）',
                mode,
                why,
                wait,
            };
        },

        /** 状态条上的标的名（有名称就「名称 代码」） */
        get targetText() {
            const sym = (this.frameForm && this.frameForm.symbol) || this.form.symbol || '未选标的';
            // 名称只在确认属于这只票时才显示：换标的期间旧名称会串台（贵州茅台 300750.SZ）
            const name = this._symbolNameCode === sym ? (this.symbolName || '') : '';
            if (name && name !== sym) return name + ' ' + sym;
            return sym;
        },

        /** 高级参数收起时，用一行文字交代当前实际生效的口径 */
        get advSummaryText() {
            const pf = (this.profileList || []).find((p) => p.id === this.profile);
            const parts = [
                (pf ? pf.label : ('版本 ' + this.profile)),
                this.alignment === 'system' ? '系统对齐' : (this.alignment === 'native' ? '原生默认' : '自定义口径'),
                '闸门' + (this.rangeGate ? '开' : '关'),
                '校验' + (this.coherenceOn ? '严' : '松'),
                '经验库' + (this.experienceOn ? '注入' : '不注入'),
            ];
            return parts.join(' · ');
        },

        // ── 右栏导航（P1/IA）：13 个平铺 tab → 6 组 + 组内二级 ──────────────
        /** 分组定义：key 是 activeTab 的取值，primary 只换组不换语义 */
        get tabGroups() {
            return [
                { key: 'conclusion', label: '结论', def: 'overview', tabs: [
                    { key: 'overview', label: '总览' },
                    { key: 'live', label: '实时' },
                    { key: 'diag', label: '诊断' },
                    { key: 'decision', label: '决策' },
                    { key: 'tree', label: '决策树' },
                    { key: 'future', label: '未来走势' },
                ] },
                { key: 'evidence', label: '依据', def: 'debug', tabs: [
                    { key: 'debug', label: '调试' },
                    { key: 'compare', label: '对比' },
                ] },
                { key: 'chat', label: '追问', def: 'chat', tabs: [] },
                { key: 'scan', label: '批量', def: 'scan', tabs: [] },
                { key: 'records', label: '记录', def: 'records', tabs: [
                    { key: 'records', label: '历史记录' },
                    { key: 'cost', label: '成本' },
                ] },
            ];
        },

        /** 当前 activeTab 属于哪一组（未知取值退回结论组，避免导航出现「无高亮」） */
        get tabGroup() {
            // 「批量」「追问」这类组本身没有二级页（tabs: []），只能靠 key / def 认领；
            // 否则 activeTab='scan' 会回落到结论组，把「总览/诊断…」那排子页顶出来。
            const g = (this.tabGroups || []).find(
                (x) => x.key === this.activeTab || x.def === this.activeTab || x.tabs.some((t) => t.key === this.activeTab)
            );
            return g ? g.key : 'conclusion';
        },

        /** 当前组内的二级 tab；只有一项时不再渲染二级行 */
        get groupTabs() {
            const g = (this.tabGroups || []).find((x) => x.key === this.tabGroup);
            return g ? g.tabs : [];
        },

        /** 点一级导航：已经在组内就不动，避免把用户正在读的子页顶掉 */
        goGroup(key) {
            const g = (this.tabGroups || []).find((x) => x.key === key);
            if (!g) return;
            if (this.tabGroup === key) return;
            // 阶段 B：批量 / 记录是支线，进去前先说清「不会动当前结论」
            if (key === 'scan') this.pathNotice = '支线：批量扫描。选票 → 扫描 → 点结果行可以进单票；不会动当前已取的图和结论。';
            else if (key === 'records') this.pathNotice = '支线：历史记录。打开一条记录会把图表切到那次分析（回看模式），当前的图会暂时让位。';
            else if (key === 'chat') this.pathNotice = '支线：就上一次结论追问。不会重新取图，也不会改已有结论。';
            else this.pathNotice = '';
            this.selectTab(g.def);
        },

        /** 切子页并跑该页的懒加载（就是原来每个 tab 按钮上挂的那套副作用） */
        selectTab(key) {
            if (key === 'settings') { this.openSettings(); return; }
            // 老链接 / 老书签里的 ?tab=raw：并进「调试」页并直接展开原始区
            if (key === 'raw') {
                this.rawOpen = true;
                key = 'debug';
            }
            this.activeTab = key;
            if (key === 'diag' || key === 'overview') this.resultReady = false;
            else if (key === 'tree') this.openTree();
            else if (key === 'debug' && this.rawOpen) this.loadRaw();
            else if (key === 'chat') this.openChat();
            else if (key === 'scan') this.loadScanPools();
            else if (key === 'records') this.loadRecords();
            else if (key === 'cost') this.openCost();
            else if (key === 'compare') this.$nextTick(() => window.dispatchEvent(new Event('resize')));
        },

        /** 页面设置：现在是抽屉，不再占一个 tab。 */
        openSettings() {
            this.settingsOpen = true;
            this.loadSettings();
        },

        /** 结论与当前图表是不是同一只票/同一个周期——不是就必须显式说出来 */
        /** 演示回放提示：复演历史记录，不是实时分析（否则容易被当成今天的判断） */
        get demoText() {
            if (!this.demoMode) return '';
            const id = (this.result && this.result.record_id) || '';
            const tail = this.demoAutoPlay ? '正在自动连播，单条播完自动切下一条。' : '';
            return '演示回放：正在复演' + (id ? '记录 ' + id : '一条已保存记录')
                + '，不调用模型、不消耗 token；这不是对当前行情的分析。' + tail;
        },

        get resultStale() {
            if (!this.result) return false;
            const ff = this.frameForm || {};
            if (!ff.symbol) return false;
            if (this.result.symbol && this.result.symbol !== ff.symbol) return true;
            if (this.result.timeframe && ff.timeframe && this.result.timeframe !== ff.timeframe) return true;
            // 同样的标的与周期，但结论是在另一个交易日的帧上得出的（退出回看、刷新换帧）
            // 也算「不是同一份数据」——只比标的是审不出来的。
            const resultDay = String(this.result.timestamp || this.result.meta && this.result.meta.timestamp_local_iso || '').slice(0, 10);
            const frameDay = String((this.candles.length && this.candles[this.candles.length - 1].x) || '').slice(0, 10);
            if (resultDay && frameDay && resultDay !== frameDay) return true;
            return false;
        },

        get resultStaleText() {
            if (!this.resultStale) return '';
            const ff = this.frameForm || {};
            const resultDay = String(this.result.timestamp || this.result.meta && this.result.meta.timestamp_local_iso || '').slice(0, 10);
            const frameDay = String((this.candles.length && this.candles[this.candles.length - 1].x) || '').slice(0, 10);
            const when = resultDay && frameDay && resultDay !== frameDay
                ? '（那份结论基于 ' + resultDay + ' 收盘，图上最后一根是 ' + frameDay + '）'
                : '';
            return '下面这份结论来自 ' + (this.result.symbol || '-') + ' ' + (this.result.timeframe || '') + when
                + '，与图表当前标的（' + (ff.symbol || '-') + ' ' + (ff.timeframe || '') + '）不是同一份数据；'
                + '要分析当前标的请点「提交分析」。';
        },

        // ── 阶段 C：解释层（术语就地解释 + 「什么时候不该信」） ──────────────
        /** 术语/口径的解释文本。只描述上游既有语义，不参与任何判定；
         *  同一份文本同时用于指标旁的 ? 提示和「怎么读这一页」。 */
        termText(key) {
            const t = {
                diagConfidence: '诊断信心度：模型对自己这次判断的自评（0-100），不是历史胜率，也不是校准过的概率；它高不代表这次会对。',
                gate: '闸门：阶段一结尾的硬性否决。结果是 wait / unknown 时直接跳过阶段二（不下单、不再调一次模型），不是打分扣分，也不等于看空。',
                tradeConfidence: '交易信心度：阶段二对这笔计划的自评，同样不是胜率；和「预估胜率」是两回事。',
                equation: '交易者方程：按止损距离算的期望值，胜率/回报来自历史样本（样本内口径）。方程通过只说明「数学上划得来」，不是这只票这次的概率。',
                tp: 'TP1 / TP2 是分批减仓的两个目标位（先减一部分、再减剩下的），不是两笔独立交易；到价未成交仍要看盘口。',
                terminal: '结论类型：可能给出「不下单」。这是主动放弃，不是失败；闸门没通过时最常落在这里。',
                incremental: '增量分析：把上一次的结论当上下文接着做，省输出与时间；代价是上次判错会顺着错。拿不准就用「强制全量」。',
                snapshot: '快照：提交分析时冻结这一帧 K 线，让结论和图对应同一份数据；「重新取图」会换一帧，但不会自动重算结论。',
                playback: '回看：图表按历史记录重建成当时的样子；分析只吃最新已收盘行情，所以回看状态下不能提交分析。',
                demo: '演示回放：复演已保存的记录，不调用模型、不消耗 token，用来演示流程，不是对当前行情的判断。',
                degraded: '数据降级：主数据源不可用、退到后备源。日线 PG / miniQMT 是前复权，AkShare 兜底是不复权——复权口径一变，价位与形态都不能直接和历史结论比。',
                gap: '缺口：区间内该票停牌或无成交的那些天，K 线被跳过。时间跨度、趋势连续性都要打折扣。',
                bars: '窗口：喂给模型的 K 线根数。太少（< 60）结构判读不稳，太多只增加提示词体积（上限 500）。',
                scanPool: '批量扫描的「涨停池」按板块阈值筛（主板 ≥9.8%、创业板/科创板 ≥19.6%、北交所 ≥29.4%），只用来圈候选票，不代表已经涨停确认。',
            tradeable: '看最后一根 K 线的状态：停牌=当天没有任何成交；一字板=想买买不到、想卖卖不出；涨停/跌停封板=排队不保证成交；入场价在涨跌停之外=挂不进。结论里的止损与目标位都默认「能按入场价成交」，这一条说明前提是否成立。',
            };
            return t[key] || '';
        },

        /** 本次结论/这张图有哪些地方要打折扣。level: high（别看结论）/ mid（看可以，先确认）/ info（口径提醒） */
        get trustItems() {
            const items = [];
            const push = (level, key, text) => items.push({ level, key, text, tip: this.termText(key) });
            if (this.demoMode) push('high', 'demo', '这是演示回放，不是对当前行情的判断。');
            if (this.historyView) push('high', 'playback', '当前是 ' + this.historyView + ' 的回看帧，不是最新行情。');
            if (this.resultStale) push('high', 'snapshot', this.resultStaleText);
            if (this.exception) {
                push('high', 'terminal',
                    '本次分析未完整完成（' + ((this.exception && this.exception.stage) || '-') + '），结论可能只有一半。');
            }
            const q = (this.summary && this.summary.quality) || {};
            if (q.degraded) {
                push('mid', 'degraded',
                    '数据走了降级源' + (q.source ? '（' + q.source + '）' : '') + '，复权口径可能与历史结论不同。');
            }
            const warns = (this.warns || []).length;
            if (warns) push('mid', 'gap', '数据质检有 ' + warns + ' 条提示（缺口 / 停牌 / 陈旧），先看图确认再信价位。');
            const gapDays = Number((this.summary && this.summary.gap_days) || 0);
            if (gapDays > 0) push('mid', 'gap', '区间内有 ' + gapDays + ' 天没有成交（停牌 / 缺口），趋势判读要打折扣。');
            const incNew = Number((this.result && this.result.incremental_new_bar_count) || 0);
            if (incNew > 0) push('mid', 'incremental', '这份结论是增量分析（新增 ' + incNew + ' 根），继承了上一次的判断。');
            const bars = Number((this.frameForm && this.frameForm.bars) || (this.summary && this.summary.bar_count) || 0);
            if (bars && bars < 60) push('mid', 'bars', '窗口只有 ' + bars + ' 根 K 线，结构判读不稳。');
            const trade = this.execTradeState;
            if (this.result && trade.level === 'block') {
                push('high', 'tradeable', trade.label + '——' + trade.note);
            } else if (this.result && trade.level === 'warn') {
                push('mid', 'tradeable', trade.label + '——' + trade.note);
            }
            if (this.result && this.s1 && this.s1.gate_result && this.s1.gate_result !== 'proceed') {
                push('info', 'gate',
                    '闸门未通过（' + this.gateLabel(this.s1.gate_result) + '），阶段二被跳过——这是硬性否决，不是「再等等看」。');
            }
            return items;
        },

        get trustLevel() {
            const items = this.trustItems;
            if (items.some((x) => x.level === 'high')) return 'high';
            if (items.some((x) => x.level === 'mid')) return 'mid';
            if (items.length) return 'info';
            return '';
        },

        get trustHeadline() {
            const items = this.trustItems;
            if (!items.length) return '未发现需要打折扣的地方';
            const high = items.filter((x) => x.level === 'high').length;
            const mid = items.filter((x) => x.level === 'mid').length;
            if (high) return high + ' 处要先看清';
            if (mid) return mid + ' 处需要打折';
            return items.length + ' 条口径提醒';
        },

        /** 切换周期：根数回到该周期的默认值；出图交给 onTargetChange 统一处理。 */
        onTimeframeChange() {
            const map = this.cfg.bars_by_timeframe || {};
            const target = map[this.form.timeframe];
            if (target) this.form.bars = this.clampBars(target);
            this.snapshotId = '';
            this.incInfo = null;
        },

        // ── 增量分析（上游语义：自动 + 强制） ───────────────────────────────
        /** 执行层闸门开关（写入 agent_config/pa_analysis.json） */
        async onRangeGateChange() {
            try {
                const data = await App.post('/api/pa-analysis/policy', {
                    range_neutral_gate: !!this.rangeGate,
                });
                // 开关写失败时别继续弹「已开启」：把状态回滚成服务端实际值
                if (data && data.ok === false) throw new Error(data.message || '保存失败');
                if (data && data.policy) {
                    this.rangeGate = !!data.policy.range_neutral_gate;
                }
                App.toast(this.rangeGate ? '闸门已开启：区间内无方向将强制不下单' : '闸门已关闭：回到与上游一致的行为');
            } catch (e) {
                App.toast('切换闸门失败：' + e);
            }
        },

        /** 严格一致性校验开关（写入 agent_config/pa_analysis.json） */
        async onCoherenceChange() {
            try {
                const data = await App.post('/api/pa-analysis/validation', {
                    coherence_checks: !!this.coherenceOn,
                });
                if (data && data.ok === false) throw new Error(data.message || '保存失败');
                if (data && data.validation) {
                    this.coherenceOn = !!data.validation.coherence_checks;
                }
                App.toast(this.coherenceOn
                    ? '已开启严格校验：失败会定向重试，可能更慢更贵'
                    : '已关闭严格校验：与上游默认一致');
            } catch (e) {
                App.toast('切换校验强度失败：' + e);
            }
        },

        /** 经验库注入开关（P1-1） */
        async onExperienceChange() {
            try {
                const data = await App.post('/api/pa-analysis/experience', {
                    enabled: !!this.experienceOn,
                });
                if (data && data.ok === false) throw new Error(data.message || '保存失败');
                if (data && data.experience) {
                    this.cfg.experience = data.experience;
                    this.experienceOn = !!data.experience.enabled;
                    if (this.experienceOn && !data.experience.ready) {
                        App.toast('已开启，但同周期位置案例不足 '
                            + (data.experience.min_cases_per_state || 5) + ' 条，暂时不会注入');
                        return;
                    }
                }
                App.toast(this.experienceOn
                    ? '已开启经验库注入：阶段二会附 3 条同状态历史案例'
                    : '已关闭经验库注入');
            } catch (e) {
                App.toast('切换经验库失败：' + e);
            }
        },

        /** 用已有记录重建案例库（完全离线：只读 records + PostgreSQL 日 K） */
        async rebuildExperience() {
            if (this.experienceBusy) return;
            this.experienceBusy = true;
            try {
                const data = await App.post('/api/pa-analysis/experience', { rebuild: true });
                const st = (data && data.experience) || {};
                if (data && data.experience) {
                    this.cfg.experience = data.experience;
                }
                const rb = (data && data.rebuild) || {};
                this.lastExperienceBuild = '写入 ' + (rb.written || 0) + ' 条（成功 '
                    + (rb.success || 0) + ' / 失败 ' + (rb.failure || 0) + '，扫描 '
                    + (rb.scanned || 0) + ' 份记录）';
                App.toast('案例库已重建：' + this.lastExperienceBuild + '；当前共 ' + (st.total || 0) + ' 条');
            } catch (e) {
                App.toast('重建案例库失败：' + e);
            } finally {
                this.experienceBusy = false;
            }
        },

        /** 阈值变化：重算「这次提交会不会自动走增量」 */
        onThresholdChange() {
            this.incInfo = null;
            this.loadIncremental();
        },

        async loadIncremental() {
            if (!this.form.symbol) return;
            this.incLoading = true;
            try {
                const q = new URLSearchParams({
                    symbol: this.form.symbol,
                    timeframe: this.form.timeframe,
                    bars: String(this.clampBars(this.form.bars)),
                    inc_threshold: this.incThreshold,
                });
                if (this.snapshotId) q.set('snapshot_id', this.snapshotId);
                const data = await App.get('/api/pa-analysis/incremental?' + q.toString());
                this.incInfo = data || null;
            } catch (e) {
                this.incInfo = { available: false, reason: '预检失败：' + e };
            } finally {
                this.incLoading = false;
            }
        },

        get incrementalText() {
            if (this.incLoading) return '正在检查上次分析记录…';
            const info = this.incInfo;
            if (!info) return '';
            const base = info.base || {};
            if (info.available) {
                const when = (base.timestamp || '').replace('T', ' ').slice(0, 16);
                const head = '复用 ' + when + ' 的诊断（' + (base.cycle_position || '-') + ' / '
                    + (base.direction || '-') + '）';
                if (info.auto) return head + '，提交分析将自动增量（新增 ' + info.new_bars + ' 根）';
                return head + '，新增 ' + info.new_bars + ' 根超过阈值 '
                    + info.threshold + '，提交分析走全量；要复用请点「增量分析」';
            }
            return info.reason || '';
        },

        get waitingText() {
            const w = this.waiting;
            if (!w || !(w.seconds > 0)) return '';
            return '等待 ' + (w.close_at_text || '收盘') + ' 收盘，还剩 ' + this.fmtDuration(w.seconds);
        },

        get waitCloseHint() {
            if (!this.waitClose) return '';
            if (this.keepAnalysis) return '持续跟踪已锁定等待收盘：每根新 K 线收盘后自动提交';
            const tf = this.form.timeframe;
            if (tf === '1d') return '收盘（15:00）后抓当日 K 线再分析；收盘后立即开始';
            if (tf === '1h') return '等当前 60 分钟走完（10:30 / 11:30 / 14:00 / 15:00）再分析';
            return '等当前 15 分钟走完再分析；午休与收盘后立即开始';
        },

        /** 等待收盘的本地倒计时。
         *  服务端只在开始时推一次「还剩 N 秒」，之后是阻塞 sleep；旧页面因此一直显示
         *  同一个数字，像卡死了。这里按秒自减，并和 waitCloseHint 的「收盘时刻」对齐。 */
        startWaitCountdown(seconds) {
            this.stopWaitCountdown();
            this.waitRemain = Math.max(0, Math.round(Number(seconds) || 0));
            if (!this.waitRemain) return;
            this._waitTimer = setInterval(() => {
                this.waitRemain = Math.max(0, this.waitRemain - 1);
                if (this.waitRemain <= 0) this.stopWaitCountdown();
            }, 1000);
        },

        stopWaitCountdown() {
            if (this._waitTimer) { clearInterval(this._waitTimer); this._waitTimer = null; }
            this.waitRemain = 0;
        },

        /** 倒计时文案：优先用本地剩余秒数，服务端没推时钟时退回 waitingText */
        get waitRemainText() {
            if (this.waitRemain > 0) {
                const at = (this.waiting && this.waiting.close_at_text) || '';
                const phase = (this.waiting && this.waiting.phase_text) || '';
                const tail = phase && phase !== '盘中' ? '（当前' + phase + '）' : '';
                return '等待 ' + at + ' 收盘，还剩 ' + this.fmtDuration(this.waitRemain) + tail + this.waitCalendarNote;
            }
            return this.waitingText;
        },

        /** 集合竞价期间等的是「开盘后那根」：说清楚，免得以为卡住了 */
        get waitPhaseNote() {
            const w = this.waiting || {};
            const phase = w.phase || '';
            if (!this.waitRemain) return '';
            if (phase === 'auction_open') {
                return '开盘集合竞价（9:15–9:25）尚未撮合出开盘价，9:30 开盘后才开始形成当根 K 线。';
            }
            if (phase === 'pre_session') {
                return '开盘价已出（9:25），连续竞价 9:30 开始；当根 K 线从 9:30 起算。';
            }
            if (phase === 'auction_close') {
                return '收盘集合竞价（14:57–15:00）正在进行，15:00 撮合后这根才算收盘。';
            }
            return '';
        },

        /** 跨年那几天交易所日历还没公布时的提示：等待可能白等，但不会算错 K 线 */
        get waitCalendarNote() {
            const cal = this.waiting && this.waiting.calendar;
            if (cal !== 'estimated') return '';
            return '（当天休市安排尚未公布，按「工作日 = 交易日」估算；若当天其实休市，会直接用最新已收盘的 K 线）';
        },

        // ── 持续跟踪分析（P2-1，上游 keep_analysis） ─────────────────────
        /** 开关入口：开启后强制勾选等待收盘，并轮询「最新已收盘 K 线」哨兵。 */
        toggleKeepAnalysis() {
            if (this.keepAnalysis) {
                this.waitClose = true;
                this._keepSentinel = 0;
                this.startKeepPolling();
                this.pushEvent('keep', '持续跟踪已开启：下一根 K 线收盘后自动提交');
            } else {
                this.stopKeepPolling();
                this.pushEvent('keep', '持续跟踪已关闭');
            }
        },

        /** 轮询间隔：刚发现新 K 线后要快，长时间没变化就退避。
         *  每次 bar-status?refresh=true 都会重建整帧（PG 查询 + 指标，实测 200~800ms），
         *  全天固定 2 秒轮询等于让服务端每 2 秒白算一次。 */
        _keepDelayMs() {
            const miss = Math.max(0, Math.min(3, Number(this._keepMiss) || 0));
            return Math.min(15000, 2000 * Math.pow(2, miss));
        },

        startKeepPolling() {
            this.stopKeepPolling();
            this._keepMiss = 0;
            this.pollKeep();
            this._keepTick();
        },

        _keepTick() {
            this._keepTimer = setTimeout(() => {
                this.pollKeep().finally(() => {
                    if (this.keepAnalysis) this._keepTick();
                });
            }, this._keepDelayMs());
        },

        stopKeepPolling() {
            if (this._keepTimer) { clearTimeout(this._keepTimer); this._keepTimer = null; }
            this._keepPolling = false;
        },

        /** 目标（代码/周期/根数）变了：哨兵作废，并**自动刷新图表**。
         *  旧实现只重置哨兵、什么都不取，用户选完股票还得再点一次「拉取 K 线」，
         *  这期间标题写着新票、图还是上一只票的，是页面最反直觉的一处。 */
        onTargetChange() {
            this._keepSentinel = 0;
            this.scanReturn = '';   // 换标的就不是「从扫描表来的」了
            // 标的/周期/根数一变，旧快照立刻作废（服务端快照不校验参数，带旧 id 会拿到别的票的数据）
            this.snapshotId = '';
            this.incInfo = null;
            if (this.keepAnalysis) this.pollKeep();
            this.scheduleTargetRefresh();
        },

        /** 合并刷新：换股 / 切周期 / 改根数常常连着触发，250ms 内只发一次请求。 */
        scheduleTargetRefresh() {
            if (this._targetTimer) clearTimeout(this._targetTimer);
            this._targetTimer = setTimeout(() => {
                this._targetTimer = null;
                this.syncTarget();
            }, 250);
        },

        /** 让图表立刻跟上表单里的标的/周期/根数。 */
        async syncTarget() {
            if (this.analyzing) {
                // 本轮的标的/周期以「开始分析那一刻」为准；图切走会出现「图是 B、结论是 A」
                const cur = (this.frameForm && this.frameForm.symbol) || this.form.symbol;
                this.notice = '分析进行中，图表先保持不动（本轮分析的是 ' + cur + '）；结束后会自动跟上。';
                return;
            }
            const f = this.frameForm || {};
            const sameTarget = !this.historyView
                && !!this.candles.length
                && this.sameSymbolCode(f.symbol, this.form.symbol)
                && f.timeframe === this.form.timeframe
                && Number(f.bars) === Number(this.clampBars(this.form.bars));
            if (sameTarget) {
                // 图已经是这套参数：多半是「手动取图」刚落地又赶上这 250ms 防抖；
                // 再清一次 snapshotId 会让状态条闪一下「未冻结」，也多打一次 /frame
                this.loadIncremental();
                return;
            }
            this.historyView = '';
            this.snapshotId = '';
            this.incInfo = null;
            await this.loadFrame();
            this.loadIncremental();
        },

        /** 输入代码或名称时联想；选中的是带 .SH/.SZ/.BJ 的完整代码。 */
        onSymbolInput() {
            const q = (this.form.symbol || '').trim();
            this.symbolName = '';
            if (this._symbolTimer) clearTimeout(this._symbolTimer);
            if (q.length < 2) {
                this.symbolResults = [];
                this.symbolOpen = false;
                return;
            }
            this._symbolTimer = setTimeout(async () => {
                this.symbolLoading = true;
                try {
                    const d = await App.get('/api/pa-analysis/symbols/search?q='
                        + encodeURIComponent(q) + '&limit=12');
                    // 审核项 M2：晚到的响应不能重开下拉——用户在等结果这段时间里
                    // 可能已经选完、清空或跳到别的票了
                    if ((this.form.symbol || '').trim() !== q) return;
                    this.symbolResults = (d && d.items) || [];
                    this.symbolOpen = this.symbolResults.length > 0;
                    this.symbolIndex = this.symbolResults.length ? 0 : -1;
                } catch (_) {
                    if ((this.form.symbol || '').trim() !== q) return;
                    this.symbolResults = [];
                    this.symbolOpen = false;
                } finally {
                    this.symbolLoading = false;
                }
            }, 180);
        },

        onSymbolFocus() {
            if (this.symbolResults.length) {
                this.symbolOpen = true;
                return;
            }
            const recent = (this.cfg && this.cfg.recent_symbols) || [];
            if (!this.form.symbol && recent.length) {
                this.symbolResults = recent.map((x) => ({
                    code: x.symbol,
                    name: '',
                    sector_1: x.timeframe || '',
                    sector_2: '',
                }));
                this.symbolOpen = true;
                this.symbolIndex = 0;
            }
        },

        pickSymbol(item) {
            if (!item || !item.code) return;
            this.form.symbol = item.code;
            this.symbolName = item.name || '';
            this.symbolOpen = false;
            this.symbolResults = [];
            // 立刻作废旧快照，再自动出图：即便用户 0.2 秒内点「提交分析」，
            // 提交的也是新标的（否则会把上一只票的快照当成本票的行情交给模型）
            this.snapshotId = '';
            this.onTargetChange();
        },

        onSymbolKeydown(event) {
            if (!this.symbolOpen || !this.symbolResults.length) {
                if (event.key === 'Enter') {
                    this.symbolOpen = false;
                    this.onTargetChange();
                }
                return;
            }
            if (event.key === 'ArrowDown') {
                event.preventDefault();
                this.symbolIndex = Math.min(this.symbolIndex + 1, this.symbolResults.length - 1);
            } else if (event.key === 'ArrowUp') {
                event.preventDefault();
                this.symbolIndex = Math.max(this.symbolIndex - 1, 0);
            } else if (event.key === 'Enter') {
                event.preventDefault();
                this.pickSymbol(this.symbolResults[Math.max(this.symbolIndex, 0)]);
            } else if (event.key === 'Escape') {
                this.symbolOpen = false;
            }
        },

        onSymbolBlur() {
            setTimeout(() => { this.symbolOpen = false; }, 150);
        },

        /** 只为了把「600519.SH」显示成「贵州茅台 600519.SH」，失败就算了。 */
        async resolveSymbolName(code) {
            if (!code) return;
            try {
                const d = await App.get('/api/pa-analysis/symbols/search?q='
                    + encodeURIComponent(code) + '&limit=5');
                if (this.form.symbol !== code) return; // 期间又换了标的，这条结果作废
                const items = (d && d.items) || [];
                const hit = items.find((x) => x.code === code);
                this._symbolNameCode = code;
                this.symbolName = (hit && hit.name) || '';
            } catch (_) {
                /* 名称只是装饰 */
            }
        },

        /** 上游 speed_profiles 的 Web 等价：快速/标准/深度。 */
        applyAnalysisPreset(key) {
            const presets = {
                fast: { bars: 50, thinking: false, effort: 'low' },
                standard: { bars: 100, thinking: true, effort: 'high' },
                deep: { bars: 200, thinking: true, effort: 'max' },
            };
            const p = presets[key];
            if (!p) return;
            this.analysisPreset = key;
            this.form.bars = this.clampBars(p.bars);
            this.analysisThinking = p.thinking;
            this.analysisEffort = p.effort;
            this.alignment = 'custom';
            this.onTargetChange();
        },

        onAlignmentChange() {
            if (this.alignment !== 'custom') {
                this.analysisPreset = '';
                this.analysisThinking = true;
                this.analysisEffort = '';
            }
        },

        /**
         * 轮询最新已收盘 K 线；发现比哨兵新就自动提交。
         * 分析进行中只记「有新棒」，等 done 后下一轮轮询再提交——这样分析期间
         * 收盘的 K 线不会被吞掉（与上游 _refresh_keep_analysis_sentinel 同义）。
         */
        async pollKeep() {
            if (!this.keepAnalysis || this._keepPolling) return;
            if (!this.form.symbol) return;
            // 后台标签页里没人看，没必要每轮重建整帧；回到前台会立刻补一轮
            if (typeof document !== 'undefined' && document.hidden) return;
            this._keepPolling = true;
            try {
                const q = new URLSearchParams({
                    symbol: this.form.symbol,
                    timeframe: this.form.timeframe,
                    bars: this.form.bars,
                    // 审核项 P1-5：原来每轮都 refresh=true，等于每 2~15 秒整帧重建；
                    // 改成读缓存（帧缓存 180s，过期时它自己会重建），
                    // 新收盘棒的发现延迟最多 3 分钟，对日线/15m 都可接受。
                    refresh: 'false',
                });
                const d = await App.get('/api/pa-analysis/bar-status?' + q.toString());
                const ts = Number(d && d.latest && d.latest.ts_open) || 0;
                if (!ts) return;
                if (!this._keepSentinel) { this._keepSentinel = ts; return; }
                if (ts <= this._keepSentinel) {
                    // 没有新 K 线：退避到 4s / 8s / 15s，避免全天 2 秒一次重建
                    this._keepMiss = Math.min(3, (Number(this._keepMiss) || 0) + 1);
                    return;
                }
                if (this.analyzing) return;
                // 回看模式下 start() 会被拦下；哨兵若先前进，这一根以后就再也不会触发分析
                if (this.historyView) return;
                this._keepSentinel = ts;
                this._keepMiss = 0;
                this.pushEvent('keep', '持续跟踪：检测到新收盘 K 线，自动提交');
                // 刚收盘的这根不在旧快照里：带旧 snapshot_id 会让服务端拿冻结帧分析，
                // 结果是「哨兵看到新 K 线、分析用的还是旧那一帧」。这里强制重取。
                this.start('auto', { skipWaitClose: true, silent: true, ignoreSnapshot: true });
            } catch (e) {
                // 轮询失败不打扰用户；下一轮继续
            } finally {
                this._keepPolling = false;
            }
        },

        // ── 行情 ────────────────────────────────────────────────────────────
        /** 取 K 线快照并立即画图。
         *  @param force  true = 强制重取（用户点「刷新」）
         *  @param asOf   'YYYY-MM-DD'：历史视角，回看某条记录时按当天窗口重建图
         */
        async loadFrame(force, asOf) {
            if (!this.form.symbol) {
                this.notice = '请先输入股票代码（输入后会自动出图，不必再点按钮）';
                return;
            }
            const bars = this.clampBars(this.form.bars);
            if (bars !== Number(this.form.bars)) this.form.bars = bars;
            const asOfDay = String(asOf || '').slice(0, 10);
            // 实时刷新每 3 秒重画一次，但收盘后数据其实没变：记下「画面上是这份数据」的指纹，
            // 回包相同就不重跑 Plotly.react（一次 50~150ms，还打断 hover）
            const sigBefore = this._chartSig();
            // 连续切换标的时，慢请求可能后到；用 token 丢弃过期响应，避免「图是上一只票的」
            const token = (this._frameToken = (this._frameToken || 0) + 1);
            // 换标的时先把旧名字清掉：补名字的请求万一失败，宁可只显示代码，
            // 也不能挂着上一只票的名字（「贵州茅台 601869.SH」）
            if (this._symbolNameCode !== this.form.symbol) this.symbolName = '';
            this.loadingFrame = true;
            this.error = '';
            // 换标的 / 换周期 / 改根数 = 换了一份数据，进度要从「取图」重新算；
            // 同一个标的的自动刷新（例如分析结束后对齐帧）不动进度，否则刚跑完的结论会被清掉。
            const prevAxis = this.frameForm
                ? this.frameForm.symbol + '|' + this.frameForm.timeframe + '|' + this.frameForm.bars
                : '';
            try {
                const q = new URLSearchParams({
                    symbol: this.form.symbol,
                    timeframe: this.form.timeframe,
                    bars: String(bars),
                    refresh: force ? 'true' : 'false',
                });
                if (asOfDay) q.set('as_of', asOfDay);
                const data = await App.get('/api/pa-analysis/frame?' + q.toString());
                if (token !== this._frameToken) return;
                const msg = data && data.detail
                    ? (typeof data.detail === 'string' ? data.detail : JSON.stringify(data.detail))
                    : '';
                if (msg && !(data && data.summary)) {
                    // 取不到这一帧就是失败：红色提示；上一帧图表保留，不清空（避免用户以为图坏了）
                    this.error = '取行情失败：' + msg;
                    this.notice = '';
                } else if (data && data.summary) {
                    const actual = Number(data.bars_actual || data.summary.bar_count || 0);
                    // 后端会把裸代码补全成 600519.SH：表单跟着对齐，否则「快照复用」「SSE 事件归属」
                    // 这类字符串比较会全部失配（用户手输 600519 时曾导致分析事件被整批丢弃）
                    if (data.summary.symbol && this.form.symbol !== data.summary.symbol) {
                        this.form.symbol = data.summary.symbol;
                    }
                    this.summary = data.summary;
                    this.candles = data.candles || [];
                    // 快照指纹：分析时原样带回，保证图上看到的与模型分析的是同一份 K 线
                    this.snapshotId = data.snapshot_id || '';
                    this.frozen = !!data.frozen;
                    // 记下这份快照对应的参数，改了代码/周期后指纹自动失效
                    this.frameForm = {
                        symbol: data.summary.symbol || this.form.symbol,
                        timeframe: data.summary.timeframe || this.form.timeframe,
                        bars: String(bars),
                    };
                    this.frameMeta = { requested: bars, actual, asOf: data.as_of || asOfDay };
                    // 审核项 B1：自动刷新 / 重新取图 / syncTarget 走的是「最新行情」，
                    // 原来这里会把回看态静默清掉、但结论还留着 → 图是今天、结论是历史，
                    // 而 resultStale 只比标的，等于不报警。这里显式提示一句。
                    const wasHistory = this.historyView;
                    this.historyView = asOfDay;
                    const noticeHistory = !asOfDay && wasHistory && this.result
                        ? `已退出回看，图表切到最新行情；下面这份结论还是 ${wasHistory} 那次的，要分析当前行情请点「提交分析」。`
                        : '';
                    const nextAxis = this.frameForm.symbol + '|' + this.frameForm.timeframe + '|' + this.frameForm.bars;
                    if (prevAxis !== nextAxis) {
                        this.stageSeen = { frame: true, submitted: false, stage1: false, stage2: false, result: false };
                    } else {
                        this.stageSeen.frame = true;
                    }
                    // 数据质检告警：拉图时就提示「这份数据有什么问题」，不必等到分析
                    const q2 = data.quality || (data.summary && data.summary.quality) || {};
                    this.warns = (q2.warnings || []).slice();
                    // 根数口径：别再出现「摘要写 2000、模型只看到 500」的静默夹取
                    this.notice = actual && actual < bars
                        ? `已按 ${actual} 根出图：${this.form.symbol} 在${asOfDay ? ' ' + asOfDay + ' 之前' : '当前'}只有这么多可用 K 线`
                        : noticeHistory;
                    // 审核项 L1：绘图异常不能被外层的 catch 说成「取行情失败」——
                    // 那会把「数据形状不对」伪装成网络错误，排查方向全错
                    if (this._chartSig() !== sigBefore) {
                        try {
                            this.drawChart();
                        } catch (chartErr) {
                            this.error = 'K 线已取到，但图表渲染失败：' + chartErr;
                        }
                    }
                    // 自动加载（上次标的 / 带参跳转）时没有经过联想选择，名称是空的，
                    // 这里补一次；只影响展示，不改变任何分析输入。
                    if (this.frameForm.symbol && this._symbolNameCode !== this.frameForm.symbol) {
                        this.resolveSymbolName(this.frameForm.symbol);
                    }
                }
            } catch (e) {
                if (token === this._frameToken) this.error = '取行情失败：' + e;
            } finally {
                if (token === this._frameToken) this.loadingFrame = false;
            }
        },

        // 用户主动刷新：重建快照（会改变 snapshot_id）
        refreshFrame() {
            return this.loadFrame(true);
        },

        // 实时刷新：每 3 秒重建快照。分析中/已有分析结果时暂停，避免图表与模型看到的数据错位。
        toggleLiveChart() {
            this.stopLiveChart();
            if (!this.liveChart) return;
            if (this.result) {
                this.liveChart = false;
                this.pushEvent('warn', '实时刷新已停止：当前有分析结果，图表保持冻结；点「刷新」可手动更新');
                return;
            }
            this.pollLiveChart();
            this._liveTimer = setInterval(
                () => this.pollLiveChart(),
                Number(this.uiCfg.live_refresh_ms) || 3000
            );
        },

        stopLiveChart() {
            if (this._liveTimer) {
                clearInterval(this._liveTimer);
                this._liveTimer = null;
            }
        },

        async pollLiveChart() {
            if (!this.liveChart || this._liveBusy || this.analyzing || !this.form.symbol) return;
            // 页面在后台标签页时不必每 3 秒重建一次快照（回归/多标签场景下纯属浪费）
            if (typeof document !== 'undefined' && document.hidden) return;
            if (this.result) {
                this.liveChart = false;
                this.stopLiveChart();
                return;
            }
            this._liveBusy = true;
            try {
                // 审核项 P0-2：以前每 3 秒 loadFrame(true)，每次都绕过帧缓存整帧重建
                // （PG 连接 + 指标，100 根 200ms / 500 根 460~800ms → 每分钟 4~16 秒 CPU）。
                // 现在先问轻量哨兵「最新一根换了吗」：命中缓存时是毫秒级；
                // 只有真的出现了新 K 线才强制重取一次。
                const q = new URLSearchParams({
                    symbol: this.form.symbol,
                    timeframe: this.form.timeframe,
                    bars: String(this.clampBars(this.form.bars)),
                    refresh: 'false',
                });
                const d = await App.get('/api/pa-analysis/bar-status?' + q.toString());
                const ts = Number(d && d.latest && d.latest.ts_open) || 0;
                const shown = Number((this.summary && this.summary.snapshot_ts_local_ms) || 0);
                if (ts && shown && ts <= shown) return;
                await this.loadFrame(true);
            } catch (e) {
                // 哨兵失败就退回到直接取图：实时刷新本来就是尽力而为
                try { await this.loadFrame(true); } catch (e2) { /* 下一轮再来 */ }
            } finally {
                this._liveBusy = false;
            }
        },

        // ── 图表 ────────────────────────────────────────────────────────────
        /** 窄屏时图表矮一点：520px 在 1280 宽的机器上会把结论区挤出首屏 */
        chartHeight() {
            const w = (typeof window !== 'undefined' && window.innerWidth) || 1680;
            if (w <= 900) return 340;
            if (w <= 1366) return 420;
            return 520;
        },

        /** 图面上「这份数据」的指纹：根数 + 最后一根的日期/收盘/量 + 标的/周期/根数 + 回看日期 */
        _chartSig() {
            const cs = this.candles || [];
            const last = cs.length ? cs[cs.length - 1] : null;
            const f = this.frameForm || {};
            return [
                cs.length,
                last ? last.x : '',
                last ? last.close : '',
                last ? last.volume : '',
                f.symbol || '',
                f.timeframe || '',
                f.bars || '',
                this.historyView || '',
            ].join('|');
        },

        drawChart() {
            const el = document.getElementById('pa-chart');
            if (!el) return;
            if (typeof Plotly === 'undefined') {
                // 之前是静默 return：图上什么都没有，用户以为「这只票没数据」
                this.error = '图表库 Plotly 未加载（cdn.plot.ly 可能被网络策略拦截），K 线无法显示；分析功能不受影响。';
                return;
            }
            if (!this.candles.length) {
                // 没有新数据时要把旧图擦掉：否则「结论是 B、图还是 A」又回来了
                if (el.data) Plotly.purge(el);
                return;
            }
            // 决策价位线只能画在「它自己那只票」的图上，否则换股后老结论的入场/止损会挂在新生肖上
            const ff = this.frameForm || {};
            const sameSymbol = !!(this.result && this.result.symbol && ff.symbol
                && this.result.symbol === ff.symbol);
            const built = window.PAChart.build(this.candles, sameSymbol ? this.result : null, {
                height: this.chartHeight(), showVolume: true,
                highlight: {
                    kind: sameSymbol && this.chartPick ? this.chartPick.kind : null,
                    value: sameSymbol && this.chartPick ? this.chartPick.value : null,
                    barSeq: this.barSeq,
                },
            });
            if (!built) return;
            // 高度由 resizeChart() 自己算（140ms 防抖），关掉 Plotly 自带的 responsive，
            // 否则一次窗口拖动会被两套机制各重画一次
            const p = App.chart.plotly(el, built.traces, built.layout, { displaylogo: false, responsive: false });
            if (p && typeof p.then === 'function') p.then(() => this._bindChartClick(el));
            else this._bindChartClick(el);
        },

        /** 每次重画都要重挂：Plotly 会丢掉旧监听，反复 on 又会叠加 */
        _bindChartClick(el) {
            if (!el || typeof el.on !== 'function') return;
            if (typeof el.removeAllListeners === 'function') el.removeAllListeners('plotly_click');
            el.on('plotly_click', (ev) => this.onChartClick(ev));
        },

        /** 结构位可能是数组 / 单个字符串 / {low,high}，模板统一先过这里再渲染 */
        levelList(raw) {
            if (raw === null || raw === undefined) return [];
            return Array.isArray(raw) ? raw : [raw];
        },

        levelText(raw) {
            const lv = window.PAChart && window.PAChart.parseLevel ? window.PAChart.parseLevel(raw) : null;
            if (!lv) return '';
            return lv.low === lv.high ? lv.low.toFixed(2) : `${lv.low.toFixed(2)} ~ ${lv.high.toFixed(2)}`;
        },

        levelMid(raw) {
            const lv = window.PAChart && window.PAChart.parseLevel ? window.PAChart.parseLevel(raw) : null;
            return lv ? lv.mid : null;
        },

        /** 某个结构位是否正被高亮（渲染时用 mid 比较，避免对象/字符串混用） */
        isPicked(kind, raw) {
            if (!this.chartPick || this.chartPick.kind !== kind) return false;
            const a = this.levelMid(raw);
            const b = this.levelMid(this.chartPick.value);
            if (a === null || b === null) return false;
            return Math.abs(a - b) < Math.max(0.006, Math.abs(a) * 0.0005);
        },

        /** 结论区里的价位：点一次高亮到图上，再点一次取消 */
        pickLevel(kind, value) {
            if (value === null || value === undefined || value === '') return;
            const cur = this.chartPick;
            const a = cur && cur.kind === kind ? window.PAChart.parseLevel(cur.value) : null;
            const b = window.PAChart.parseLevel(value);
            if (a && b && Math.abs(a.mid - b.mid) < 0.005) {
                this.clearChartPick();
                return;
            }
            this.chartPick = { kind, value };
            this.barReadout = '';
            this.drawChart();
        },

        /** 图上点某根 K 线：圈出来 + 在图下方给出开高低收与量 */
        onChartClick(ev) {
            const pts = (ev && ev.points) || [];
            const hit = pts.find((p) => p && p.data && p.data.type === 'candlestick');
            if (!hit || !hit.customdata) return;
            const seq = Number(hit.customdata[0]);
            if (!Number.isFinite(seq)) return;
            const c = (this.candles || []).find((k) => Number(k.seq) === seq);
            if (!c) return;
            if (Number(this.barSeq) === seq) {
                this.barSeq = null;
                this.barReadout = '';
                this.drawChart();
                return;
            }
            this.barSeq = seq;
            const vol = window.PAChart.fmtVol(c.volume);
            this.barReadout = `第 ${seq} 根 · ${c.x} · 开 ${c.open} / 高 ${c.high} / 低 ${c.low} / 收 ${c.close}`
                + (vol && vol !== '--' ? ` · 量 ${vol}` : '')
                + (c.status ? ` · ${c.status}` : '');
            this.drawChart();
        },

        clearChartPick() {
            this.chartPick = null;
            this.barSeq = null;
            this.barReadout = '';
            this.drawChart();
        },

        resizeChart() {
            const el = document.getElementById('pa-chart');
            if (!el || typeof Plotly === 'undefined' || !el.data) return;
            // 跨过断点时高度也要换：只 resize 不改高度，520px 的图在窄屏里仍是 520px
            const want = this.chartHeight();
            const cur = (el.layout && el.layout.height) || 0;
            if (cur !== want && this.candles.length) {
                this.drawChart();
                return;
            }
            Plotly.Plots.resize(el);
        },

        // ── 分析 ────────────────────────────────────────────────────────────
        /** mode: 'auto' 提交分析（新增≤阈值自动增量）/ 'force' 增量分析（无视阈值）/ 'full' 强制全量
         *  silent：持续跟踪自动触发时不要抢用户的 tab（每根 K 线都跳「实时」很烦） */
        start(mode, { skipWaitClose = false, silent = false, ignoreSnapshot = false } = {}) {
            if (this.analyzing) return;
            if (!this.form.symbol) { this.error = '请先填股票代码'; return; }
            // 回看模式下的图是历史窗口，而分析只能吃最新行情：先让用户明确退出，别悄悄换口径
            if (this.historyView) {
                this.notice = '当前是回看模式（图表按 ' + this.historyView + ' 重建）；分析只基于最新已收盘 K 线，请先点「退出回看」。';
                return;
            }
            // 根数在这里再夹一次：用户可能改完输入框直接点「提交分析」（没触发 change）
            const bars = this.clampBars(this.form.bars);
            const barsClamped = bars !== Number(this.form.bars);
            this.form.bars = bars;
            // 这一轮分析真正发出去的根数：结果帧回来时按它对齐，避免用户中途改根数后
            // 出现「请求 60、实际 100」这种自相矛盾的徽标
            // 模式在确认这一轮真的会跑之后再落地：被回看/analyzing 挡下的调用不该改写预检徽标
            this.requestedMode = (mode === 'force' || mode === 'full') ? mode : 'auto';
            this._sseBars = bars;
            // 事件归属的基准：这一轮提交的是哪只票（用户中途改输入框不影响本轮）
            this._sseSymbol = this.form.symbol;
            this.demoMode = false;
            this.analyzing = true;
            this.error = '';
            this.notice = barsClamped ? '根数已收敛到 ' + bars + ' 根（上限 500：根数直接决定提示词体积）' : '';
            this.resultReady = false;
            this.pathNotice = '';
            this.stageSeen = { frame: false, submitted: false, stage1: false, stage2: false, result: false };
            this.waiting = null;
            this.stopWaitCountdown();
            this.warns = [];
            this.events = [];
            this.logs = { stage1: { reasoning: '', content: '' }, stage2: { reasoning: '', content: '' } };
            this._buf = { s1r: '', s1c: '', s2r: '', s2c: '' };
            this.usage = { input: 0, cached: 0, output: 0 };
            this.result = null;
            this.rawRecord = null;
            if (!silent) this.activeTab = 'live';
            this.elapsed = 0;
            this.timerId = setInterval(() => { this.elapsed += 1; }, 1000);
            this._flushTimer = setInterval(() => this.flushLogs(), 160);

            const q = new URLSearchParams({
                symbol: this.form.symbol,
                timeframe: this.form.timeframe,
                bars: String(bars),
                stance: this.form.stance,
                profile: this.profile,
                alignment: this.alignment,
                thinking: this.analysisThinking ? 'true' : 'false',
                reasoning_effort: this.alignment === 'custom' ? (this.analysisEffort || '') : '',
            });
            // 带上图表侧的冻结指纹；服务端据此复用同一帧，避免「看 A 分析 B」
            // 代码/周期/根数改动后旧快照不再代表当前标的，直接丢弃
            const ff = this.frameForm;
            const sameTarget = ff
                && this.sameSymbolCode(ff.symbol, this.form.symbol)
                && ff.timeframe === this.form.timeframe
                && ff.bars === String(this.form.bars);
            if (!sameTarget || ignoreSnapshot) this.snapshotId = '';
            if (this.snapshotId) q.set('snapshot_id', this.snapshotId);
            // 上游语义：默认 auto（新增 ≤ 阈值自动增量），「增量分析」按钮传 force
            q.set('mode', this.requestedMode || 'auto');
            q.set('inc_threshold', this.incThreshold);
            // 上游「等待最新K线收盘后再提交分析」：勾选后由服务端等边界再抓数据
            // 持续跟踪是「刚检测到新收盘棒」，不能再让服务端等下一根，否则会固定晚一根。
            if (this.waitClose && !skipWaitClose) q.set('wait_close', 'true');
            this.modeUsed = this.requestedMode || 'auto';
            const es = new EventSource('/api/pa-analysis/stream?' + q.toString());
            this.es = es;
            this.streamOpen = true;
            ['start', 'frame', 'event', 'reasoning', 'content', 'result', 'error', 'warn', 'waiting', 'done'].forEach((name) => {
                es.addEventListener(name, (ev) => this.onSse(name, ev));
            });
            es.onerror = () => {
                // done 之后服务端关闭也会触发 onerror，用 streamOpen 区分
                if (this.streamOpen) {
                    this.error = '连接中断（分析可能仍在后台跑，已保存部分记录）';
                    this.finish();
                }
            };
        },

        /** 演示模式（上游 C9）：回放一条已保存记录，不调用模型、不消耗 token */
        async startDemo(recordId, auto = false) {
            if (this.analyzing) return;
            if (!auto) {
                this.demoAutoPlay = false;
                this.demoQueue = [];
                this.demoIndex = 0;
                if (this._demoNextTimer) { clearTimeout(this._demoNextTimer); this._demoNextTimer = null; }
            }
            let rid = recordId || '';
            if (!rid) {
                try {
                    const d = await App.get('/api/pa-analysis/demo/open');
                    if (!d || d.ok === false || !d.record_id) {
                        this.error = (d && (d.message || d.detail)) || '没有可回放的记录，先跑一次真实分析';
                        return;
                    }
                    rid = d.record_id;
                } catch (e) {
                    this.error = '演示回放失败：' + e;
                    return;
                }
            }
            this.analyzing = true;
            this.demoMode = true;
            this.error = '';
            this.waiting = null;
            this.warns = [];
            this.events = [];
            this.logs = { stage1: { reasoning: '', content: '' }, stage2: { reasoning: '', content: '' } };
            this._buf = { s1r: '', s1c: '', s2r: '', s2c: '' };
            this.usage = { input: 0, cached: 0, output: 0 };
            this.result = null;
            this.rawRecord = null;
            this.activeTab = 'live';
            this.stageSeen = { frame: false, submitted: false, stage1: false, stage2: false, result: false };
            this.elapsed = 0;
            this.timerId = setInterval(() => { this.elapsed += 1; }, 1000);
            this._flushTimer = setInterval(() => this.flushLogs(), 160);

            const es = new EventSource('/api/pa-analysis/demo/stream?record_id='
                + encodeURIComponent(rid) + '&speed=2&profile=' + encodeURIComponent(this.profile));
            this.es = es;
            this.streamOpen = true;
            ['start', 'frame', 'event', 'reasoning', 'content', 'result', 'error', 'warn', 'waiting', 'done'].forEach((name) => {
                es.addEventListener(name, (ev) => this.onSse(name, ev));
            });
            es.onerror = () => {
                if (this.streamOpen) {
                    this.error = '回放连接中断';
                    this.finish();
                }
            };
        },

        /** 上游演示模式「自动连播」：按记录列表顺序回放，播完即停。 */
        async startDemoAuto() {
            if (this.analyzing) return;
            try {
                const d = await App.get('/api/pa-analysis/demo/records?limit=20&profile=' + encodeURIComponent(this.profile));
                const items = (d && d.items) || [];
                if (!items.length) {
                    this.error = '没有可回放的记录，先跑一次真实分析';
                    return;
                }
                this.demoQueue = items;
                this.demoIndex = 0;
                this.demoAutoPlay = true;
                await this.startDemo(items[0].record_id, true);
            } catch (e) {
                this.error = '读取演示记录失败：' + e;
            }
        },

        scheduleDemoNext() {
            if (!this.demoAutoPlay || !this.demoQueue.length) return;
            if (this._demoNextTimer) clearTimeout(this._demoNextTimer);
            this._demoNextTimer = setTimeout(() => {
                this._demoNextTimer = null;
                if (!this.demoAutoPlay) return;
                const next = this.demoIndex + 1;
                if (next >= this.demoQueue.length) {
                    this.demoAutoPlay = false;
                    this.demoQueue = [];
                    App.toast('演示连播完成');
                    return;
                }
                this.demoIndex = next;
                this.startDemo(this.demoQueue[next].record_id, true);
            }, Number(this.uiCfg.demo_auto_delay_ms) || 1400);
        },

        stopDemoAuto() {
            this.demoAutoPlay = false;
            this.demoQueue = [];
            this.demoIndex = 0;
            if (this._demoNextTimer) { clearTimeout(this._demoNextTimer); this._demoNextTimer = null; }
        },

        stop() {
            this.stopDemoAuto();
            if (this.es) { this.es.close(); this.es = null; }            this.streamOpen = false;
            this.analyzing = false;
            this.waiting = null;
            this.stopWaitCountdown();
            // 取消是用户的正常操作，走中性提示，不要打成红色错误
            this.notice = '已取消（模型调用会在下一个检查点退出；已生成的记录会保留）';
            this.clearTimers();
        },

        /**
         * 断点续跑（P3-4）：阶段一诊断已在记录里，只重跑阶段二。
         * 与「提交分析」的关键差别：不重发阶段一（省掉阶段一那约 1/3 输入），
         * 结果补回原记录（record_id 不变），不新增一条。
         */
        async resumeRecord(recordId) {
            if (this.analyzing || !recordId) return;
            // 每一轮流都有令牌：上一轮的 finally 不能关掉之后新开的那一轮
            // （原来无令牌时，连着点两次会先把新流的 es 关掉，界面停在「运行中」）
            const token = (this._streamToken = (this._streamToken || 0) + 1);
            try {
                const plan = await App.get('/api/pa-analysis/records/'
                    + encodeURIComponent(recordId) + '/resume-plan');
                const p = (plan && plan.plan) || {};
                if (!plan || plan.ok === false || !p.resumable) {
                    const why = (p && p.reason) || (plan && (plan.message || plan.detail)) || '这条记录不能续跑';
                    this.error = why;
                    App.toast(why);
                    return;
                }
            } catch (e) {
                this.error = '读取续跑计划失败：' + e;
                return;
            }
            this.resumeMode = true;
            this.demoMode = false;
            this.analyzing = true;
            this.error = '';
            this.waiting = null;
            this.warns = [];
            this.events = [];
            this.logs = { stage1: { reasoning: '', content: '' }, stage2: { reasoning: '', content: '' } };
            this._buf = { s1r: '', s1c: '', s2r: '', s2c: '' };
            this.usage = { input: 0, cached: 0, output: 0 };
            this.result = null;
            this.rawRecord = null;
            this.elapsed = 0;
            this.timerId = setInterval(() => { this.elapsed += 1; }, 1000);
            this._flushTimer = setInterval(() => this.flushLogs(), 160);
            this._chatAbort = new AbortController();
            const url = '/api/pa-analysis/records/' + encodeURIComponent(recordId)
                + '/resume?profile=' + encodeURIComponent(this.profile);
            this.streamOpen = true;
            try {
                await this.streamPost(url, {}, {
                    start: (data) => {
                        this.pushEvent('start', '续跑：' + (data.symbol || '') + ' ' + (data.timeframe || '')
                            + '（记录 ' + (data.record_id || '') + '，只重跑阶段二）');
                    },
                    resume: (data) => {
                        this.pushEvent('resume', data.message || '只重跑阶段二');
                        if (data.prompt_cached) this.warns.push('提示词复用记录里的快照（逐字一致）');
                    },
                    event: (data) => this.pushEvent(data.name, data.label),
                    reasoning: (data) => { if (data.stage === 'stage2') this._buf.s2r += data.text; },
                    content: (data) => { if (data.stage === 'stage2') this._buf.s2c += data.text; },
                    warn: (data) => { this.warns.push(data.message || ''); this.pushEvent('warn', data.message || ''); },
                    result: (data) => this.onSse('result', { data: JSON.stringify(data) }),
                    error: (data) => {
                        this.error = data.message || '续跑失败';
                        this.pushEvent('error', this.error);
                    },
                    done: (data) => {
                        this.pushEvent('done', '续跑结束，用时 ' + (data && data.elapsed) + ' 秒');
                        this.loadRecords();
                        this.finish();
                    },
                }, this._chatAbort.signal);
            } catch (e) {
                this.error = '续跑中断：' + e;
            } finally {
                if (token === this._streamToken) {
                    this.resumeMode = false;
                    this.streamOpen = false;
                    this.finish();
                }
            }
        },

        fmtDuration(seconds) {
            const s = Math.max(0, Math.round(Number(seconds) || 0));
            const h = Math.floor(s / 3600);
            const m = Math.floor((s % 3600) / 60);
            const r = s % 60;
            if (h) return h + ' 小时 ' + m + ' 分';
            if (m) return m + ' 分 ' + String(r).padStart(2, '0') + ' 秒';
            return r + ' 秒';
        },

        finish() {
            if (this.es) { this.es.close(); this.es = null; }
            this.streamOpen = false;
            this.analyzing = false;
            this.waiting = null;
            this.stopWaitCountdown();
            this.flushLogs();
            this.clearTimers();
            // 分析期间用户可能改过标的（当时被拦下没换图），结束后把图表补上
            const ff = this.frameForm;
            const moved = !ff
                || !this.sameSymbolCode(ff.symbol, this.form.symbol)
                || ff.timeframe !== this.form.timeframe
                || Number(ff.bars) !== Number(this.form.bars);
            if (moved) this.scheduleTargetRefresh();
            // 持续跟踪：done/取消/失败后都回到轮询；哨兵不变，所以同一根不会重提
            if (this.keepAnalysis && !this.demoMode) {
                setTimeout(() => this.pollKeep(), 400);
            }
        },

        clearTimers() {
            if (this.timerId) { clearInterval(this.timerId); this.timerId = null; }
            if (this._flushTimer) { clearInterval(this._flushTimer); this._flushTimer = null; }
            if (this._targetTimer) { clearTimeout(this._targetTimer); this._targetTimer = null; }
        },

        onSse(name, ev) {
            let data = null;
            try { data = JSON.parse(ev.data); } catch (e) { data = ev.data; }

            // 流是绑在某只票上的：用户中途换了标的（或打开了别的记录）之后，
            // 还在飞的库/演示流不能把旧标的的 K 线写回图表——图标和结论就串台了
            if (data && typeof data === 'object' && name !== 'done' && name !== 'waiting') {
                const evSymbol = data.symbol
                    || (data.summary && data.summary.symbol)
                    || (data.view && data.view.symbol)
                    || '';
                // 只比代码部分：「600519」与「600519.SH」是同一只票，别把自家事件丢掉。
                // 基准用提交时的标的（_sseSymbol），不用可编辑的输入框：分析中改代码框
                // 会让这一轮的 frame/result/error 被整批丢弃，付费结论就静默没了。
                const base = this._sseSymbol || this.form.symbol;
                if (evSymbol && base && !this.sameSymbolCode(evSymbol, base)) return;
            }

            if (name === 'start') {
                const frozenMark = data.frozen ? '（快照已冻结）' : '（快照缺失，已重建）';
                this.stopWaitCountdown();
                this.stageSeen.submitted = true;
                this.snapshotId = data.snapshot_id || this.snapshotId;
                // 持续跟踪：把哨兵定在「本次实际分析到的最新一根」，分析期间
                // 若有新棒收盘，done 后的轮询会发现 ts 更大并再提交一次。
                if (this.keepAnalysis && data.latest_ts_open) {
                    this._keepSentinel = Number(data.latest_ts_open) || this._keepSentinel;
                }
                this.modeUsed = data.mode || 'auto';
                if (data.incremental) this.incInfo = data.incremental;
                if (data.demo) {
                    // 演示模式：回放已保存的记录，不调用模型
                    this.demoMode = true;
                    this.pushEvent('start', '演示回放：' + data.symbol + ' ' + data.timeframe
                        + ' ' + data.bars + ' 根（记录 ' + (data.record_id || '') + '）');
                    return;
                }
                const inc = data.incremental || {};
                const willInc = this.modeUsed === 'force'
                    || (this.modeUsed === 'auto' && inc.available && inc.auto);
                const modeMark = willInc
                    ? '（增量：新增 ' + (inc.new_bars || 0) + ' 根）'
                    : '（全量）';
                this.pushEvent('start', '开始：' + data.symbol + ' ' + data.timeframe + ' ' + data.bars + ' 根' + modeMark + frozenMark);
            } else if (name === 'waiting') {
                // 服务端在等下一根 K 线收盘（上游 gui/main_window.py 的倒计时语义）
                this.waiting = (data && data.seconds > 0) ? data : null;
                if (data && data.seconds > 0) {
                    this.startWaitCountdown(data.seconds);
                    this.pushEvent('waiting', '等待收盘：还剩 ' + this.fmtDuration(data.seconds)
                        + '（' + (data.close_at_text || '') + ' 收盘）');
                } else {
                    this.stopWaitCountdown();
                    if (data && data.message) this.pushEvent('waiting', data.message);
                }
            } else if (name === 'warn') {
                this.warns.push(data.message || '');
                this.pushEvent('warn', data.message || '');
            } else if (name === 'frame') {
                this.stageSeen.frame = true;
                this.summary = data.summary;
                this.candles = data.candles || [];
                this.snapshotId = data.snapshot_id || this.snapshotId;
                this.frozen = !!data.frozen;
                // 服务端推回来的这一帧才是「模型真正看的那份行情」，表单与徽标都按它对齐。
                // frameForm.bars 只表示「请求的根数」（用于 axes 对齐/判断 moved）；
                // 实际根数放 frameMeta.actual —— 两者混用会让 finish() 误判「换过标的」。
                if (data.summary) {
                    this.frameForm = {
                        symbol: data.summary.symbol || this.form.symbol,
                        timeframe: data.summary.timeframe || this.form.timeframe,
                        bars: String(this._sseBars || data.summary.bar_count || this.form.bars),
                    };
                    this.frameMeta = {
                        requested: Number(this._sseBars) || Number(data.summary.bar_count) || 0,
                        actual: Number(data.summary.bar_count || 0),
                        asOf: '',
                    };
                }
                this.historyView = '';
                this.drawChart();
            } else if (name === 'event') {
                const nm = String((data && data.name) || '');
                if (nm.indexOf('Stage1') === 0) this.stageSeen.stage1 = true;
                if (nm.indexOf('Stage2') === 0) { this.stageSeen.stage1 = true; this.stageSeen.stage2 = true; }
                if (nm === 'RecordSaved') this.stageSeen.stage2 = true;
                this.pushEvent(data.name, data.label);
            } else if (name === 'reasoning') {
                if (data.stage === 'stage2') this._buf.s2r += data.text; else this._buf.s1r += data.text;
            } else if (name === 'content') {
                if (data.stage === 'stage2') this._buf.s2c += data.text; else this._buf.s1c += data.text;
            } else if (name === 'result') {
                this.result = data.view || null;
                this.stageSeen = { frame: true, submitted: true, stage1: true, stage2: true, result: true };
                this.validationInfo = (data.view && data.view.validation) || {};
                this.treeSummary = null;
                this.$nextTick(() => { if (this.activeTab === 'tree') this.drawTree(); });
                // 断点续跑（P3-4）：只重跑了阶段二，用量是「旧总量 + 本次增量」
                if (data.resumed) {
                    const d = ((data.resume_usage || {}).delta) || {};
                    const calls = (data.resume_usage || {}).calls || 0;
                    App.toast('续跑完成：本次 ' + (d.prompt_tokens || 0) + ' 输入 / '
                        + (d.completion_tokens || 0) + ' 输出 token' + (calls > 1 ? '（含 ' + calls + ' 次调用）' : ''));
                }
                if (data.resume_error) this.error = data.resume_error;
                const u = (data.view && data.view.usage) || {};
                this.usage = { input: u.input || 0, cached: u.cached || 0, output: u.output || 0 };
                // 新一轮分析 = 新的追问锚点（上游：每次分析成功后重建 FreeChatSession）
                const v = data.view || {};
                this.chatInfo = {
                    record_id: v.record_id || '',
                    symbol: v.symbol || '',
                    timeframe: v.timeframe || '',
                    cycle_position: (v.stage1 || {}).cycle_position || '',
                    direction: (v.stage1 || {}).direction || '',
                    order_type: (v.stage2 || {}).order_type || '',
                };
                this.chatMessages = [];
                this.chatErr = '';
                // 不抢用户的 tab：在看实时日志就顺手落到「总览」，在别处就给个小圆点提示
                if (this.activeTab === 'live' || this.activeTab === '') {
                    this.activeTab = 'overview';
                    this.resultReady = false;
                } else {
                    this.resultReady = true;
                }
                this.stopWaitCountdown();
                this.drawChart();
            } else if (name === 'error') {
                if (data.kind === 'cancelled') {
                    // 用户主动取消不是故障，别打进红色 error
                    this.notice = data.message || '已取消';
                    this.pushEvent('error', this.notice);
                } else {
                    this.error = data.message || '分析失败';
                    if (data.kind === 'busy') {
                        // 并发闸排队超时：不是分析失败，是没抢到槽位
                        this.error = data.message || '当前分析已满，请稍后再试';
                        App.toast(this.error);
                    }
                    this.pushEvent('error', this.error);
                }
            } else if (name === 'done') {
                this.stopWaitCountdown();
                this.pushEvent('done', '结束，用时 ' + (data && data.elapsed !== undefined ? data.elapsed : this.elapsed) + ' 秒');
                this.finish();
                if (this.demoMode && this.demoAutoPlay) this.scheduleDemoNext();
            }
        },

        pushEvent(name, label) {
            const t = new Date();
            const ts = [t.getHours(), t.getMinutes(), t.getSeconds()].map((v) => String(v).padStart(2, '0')).join(':');
            this.events.push({ name: name, label: label, ts: ts });
            // 审核项 P1-6：一轮分析几百条事件，全天不停跑会一直涨；只留最近 400 条
            if (this.events.length > 400) this.events = this.events.slice(-400);
            this.$nextTick(() => {
                const box = document.getElementById('pa-event-log');
                if (box) box.scrollTop = box.scrollHeight;
            });
        },

        /** 推理流上限：留最后 240k 字符（约 60 页），超了从头部丢，避免整串复制 */
        _trimLiveLog() {
            const cap = 240000;
            ['stage1', 'stage2'].forEach((k) => {
                const cur = this.logs[k];
                if (cur.reasoning && cur.reasoning.length > cap) cur.reasoning = '…（前文已省略）…\n' + cur.reasoning.slice(-cap);
                if (cur.content && cur.content.length > cap) cur.content = '…（前文已省略）…\n' + cur.content.slice(-cap);
            });
        },

        flushLogs() {
            if (this._buf.s1r) { this.logs.stage1.reasoning += this._buf.s1r; this._buf.s1r = ''; }
            if (this._buf.s1c) { this.logs.stage1.content += this._buf.s1c; this._buf.s1c = ''; }
            if (this._buf.s2r) { this.logs.stage2.reasoning += this._buf.s2r; this._buf.s2r = ''; }
            if (this._buf.s2c) { this.logs.stage2.content += this._buf.s2c; this._buf.s2c = ''; }
            this._trimLiveLog();
        },

        get liveText() {
            if (this.liveTab === 'stage1') return this.logs.stage1.reasoning + '\n\n' + this.logs.stage1.content;
            if (this.liveTab === 'stage2') return this.logs.stage2.reasoning + '\n\n' + this.logs.stage2.content;
            return '';
        },

        // ── 记录 ────────────────────────────────────────────────────────────
        async loadRecords() {
            this.recordsLoading = true;
            try {
                const q = new URLSearchParams();
                q.set('limit', String(this.recordPageSize));
                q.set('offset', String(this.recordPage * this.recordPageSize));
                const f = this.recordFilters;
                ['symbol', 'timeframe', 'order_type', 'cycle_position', 'direction', 'date_from', 'date_to', 'keyword'].forEach((k) => {
                    if (f[k]) q.set(k, f[k]);
                });
                q.set('include_historical', f.include_historical === false ? 'false' : 'true');
                const data = await App.get('/api/pa-analysis/records?' + q.toString());
                this.records = (data && data.items) || [];
                this.recordTotal = (data && data.total) || 0;
                this.recordFacets = (data && data.facets) || {};
            } catch (e) {
                this.error = '读取记录失败：' + e;
            } finally {
                this.recordsLoading = false;
            }
        },

        applyRecordFilters() {
            this.recordPage = 0;
            this.loadRecords();
        },

        resetRecordFilters() {
            this.recordFilters = { symbol: '', timeframe: '', order_type: '', cycle_position: '', direction: '', date_from: '', date_to: '', keyword: '', include_historical: true };
            this.recordPage = 0;
            this.loadRecords();
        },

        nextRecordPage() {
            if ((this.recordPage + 1) * this.recordPageSize < this.recordTotal) {
                this.recordPage += 1;
                this.loadRecords();
            }
        },

        prevRecordPage() {
            if (this.recordPage > 0) {
                this.recordPage -= 1;
                this.loadRecords();
            }
        },

        recordFacet(field) {
            const list = (this.recordFacets || {})[field];
            return Array.isArray(list) ? list : [];
        },

        get recordPageCount() {
            return Math.max(1, Math.ceil(this.recordTotal / this.recordPageSize));
        },

        get recordRangeText() {
            if (!this.recordTotal) return '共 0 条';
            const start = this.recordPage * this.recordPageSize + 1;
            const end = Math.min(this.recordTotal, start + this.records.length - 1);
            return '共 ' + this.recordTotal + ' 条 · 第 ' + start + '-' + end + ' 条';
        },

        /** 本页有多少条带 K 线快照：带快照的回看才是「当时那一帧」，没带的按交易日重算 */
        get recordSnapshotText() {
            const rows = this.records || [];
            if (!rows.length) return '';
            const withSnap = rows.filter((r) => r.has_snapshot).length;
            if (!withSnap) return 'K 线快照 0/' + rows.length;
            return 'K 线快照 ' + withSnap + '/' + rows.length;
        },

        async openRecord(id) {
            // 审核项 H2：分析还在跑时打开记录，旧 SSE 的 frame/result 晚到会把回看帧
            // 覆盖成「旧标的的图 + 这条记录的结论」，这里直接挡掉并说明原因。
            if (this.analyzing) {
                this.notice = '正在分析中：先点「取消分析」，再打开历史记录，否则这一轮的 K 线和结论会和记录串在一起。';
                return;
            }
            // 打开记录是「读」不是「复演」：把演示态收掉，否则状态条会一直挂着「演示回放」
            this.demoMode = false;
            this.demoAutoPlay = false;
            if (this._demoNextTimer) { clearTimeout(this._demoNextTimer); this._demoNextTimer = null; }
            // 单条记录可达 1MB，读盘要几百毫秒到几秒；这期间别让人以为图已经换好了
            this.loadingFrame = true;
            this.notice = '';
            this.error = '';
            try {
                // slim=1：只回 view（结论/快照），不带 raw —— 单条 raw 里 stage2_messages 就占 400KB，
                // 打开记录用不上；「调试」页要原始 prompt 时 loadRaw() 会再单独取一次全量
                const data = await App.get('/api/pa-analysis/records/' + encodeURIComponent(id) + '?slim=1');
                if (data && data.found) {
                    this.result = data.view;
                    this.validationInfo = (data.view && data.view.validation) || {};
                    this.treeSummary = null;
                    this.$nextTick(() => { if (this.activeTab === 'tree') this.drawTree(); });
                    const u = (data.view && data.view.usage) || {};
                    this.usage = { input: u.input || 0, cached: u.cached || 0, output: u.output || 0 };
                    this.form.symbol = (data.view && data.view.symbol) || this.form.symbol;
                    this.form.timeframe = (data.view && data.view.timeframe) || this.form.timeframe;
                    // 增量预检是按「当前标的」算的，换了标的就是过期信息，清掉重取
                    this.incInfo = null;
                    this.chatInfo = {
                        record_id: id,
                        symbol: (data.view && data.view.symbol) || '',
                        timeframe: (data.view && data.view.timeframe) || '',
                        cycle_position: ((data.view && data.view.stage1) || {}).cycle_position || '',
                        direction: ((data.view && data.view.stage1) || {}).direction || '',
                        order_type: ((data.view && data.view.stage2) || {}).order_type || '',
                    };
                    this.chatMessages = [];
                    this.chatErr = '';
                    this.activeTab = 'overview';
                    this.resultReady = false;
                    // 记录本身就是「走完 5 步」的产物，进度条直接标满
                    this.stageSeen = { frame: true, submitted: true, stage1: true, stage2: true, result: true };
                    // 图表必须跟着记录走：旧实现只换了表单和结论，图还是上一只票的，
                    // 于是出现「图是 A、结论是 B」。
                    const v = data.view || {};
                    if (v.bar_count) this.form.bars = this.clampBars(v.bar_count);
                    this.snapshotId = '';   // 记录里的快照早已过期，不能拿去提交分析
                    const snap = v.frame_snapshot || null;
                    if (snap && (snap.candles || []).length) {
                        // 新记录：图直接用分析当时存下的那一帧，不再按 as_of 用今天的数据源重算
                        const bars = Number(snap.bars) || snap.candles.length;
                        this.form.symbol = snap.symbol || v.symbol || this.form.symbol;
                        this.form.timeframe = snap.timeframe || v.timeframe || this.form.timeframe;
                        this.form.bars = this.clampBars(bars);
                        // 快照里的涨跌停参考价单独存放，并回摘要：A 股可执行性小节要用
                        this.summary = Object.assign({}, snap.summary || {}, snap.limits || {});
                        this.candles = snap.candles;
                        this.frozen = true;
                        this.warns = ((this.summary || {}).quality || {}).warnings || [];
                        this.frameForm = {
                            symbol: this.form.symbol,
                            timeframe: this.form.timeframe,
                            bars: String(bars),
                        };
                        this.frameMeta = {
                            requested: bars,
                            actual: snap.candles.length,
                            asOf: snap.as_of || String(v.timestamp || '').slice(0, 10),
                            source: 'record',
                            backfilled: !!snap.backfilled,
                            savedAt: snap.saved_at || '',
                        };
                        this.historyView = this.frameMeta.asOf;
                        if (!this.symbolName) this.resolveSymbolName(this.form.symbol);
                        this.drawChart();
                        this.notice = snap.backfilled
                            ? '历史回看：图表用的是事后按 ' + this.frameMeta.asOf + ' 重建并固化的 K 线快照（'
                                + snap.candles.length + ' 根）；不是分析当时的内存帧，复权口径可能与当日略有差异。'
                            : '历史回看：直接用该记录分析时保存的 K 线快照（'
                                + snap.candles.length + ' 根'
                                + (snap.saved_at ? '，存于 ' + snap.saved_at : '')
                                + '）；图表与当时的结论是同一帧。';
                    } else {
                        const asOf = String(v.timestamp || '').slice(0, 10);
                        const tf = String(v.timeframe || this.form.timeframe || '1d');
                        await this.loadFrame(false, asOf);
                        this.notice = asOf
                            ? '历史回看：结论来自 ' + asOf + ' 的记录，图表按该日收盘重建（这条记录没有存 K 线快照）'
                            : '';
                        // 分钟线只能走 miniQMT：本机没装/没启动时重建不出图，直接说明白，
                        // 别让用户对着「取行情失败」猜
                        if (this.error && tf !== '1d') {
                            this.error = '';
                            // 图必须清空：留着上一只票的 K 线，就成了「结论 600584、图 601869」
                            this.candles = [];
                            this.summary = null;
                            this.frameMeta = null;
                            this.frameForm = null;
                            this.frozen = false;
                            this.warns = [];
                            this.historyView = asOf;
                            this.drawChart();
                            this.notice = '这条是 ' + tf + ' 分钟线记录，图表需要用 miniQMT 行情重建；'
                                + '当前环境拿不到分钟数据，所以只保留结论，不重建图。';
                        }
                    }
                } else {
                    this.error = '记录不存在：' + id;
                }
            } catch (e) {
                this.error = '读取记录失败：' + e;
            } finally {
                this.loadingFrame = false;
            }
        },

        /** 读取记录原文（prompt 与响应），对应上游「原始」tab；已加载则不再重复请求 */
        async loadRaw(force) {
            const id = (this.result && this.result.record_id) || '';
            if (!id) { this.rawRecord = null; return; }
            if (!force && this.rawRecord && this.rawRecord._id === id) return;
            this.rawLoading = true;
            try {
                const data = await App.get('/api/pa-analysis/records/' + encodeURIComponent(id));
                const raw = (data && data.found && data.raw) || null;
                if (raw) raw._id = id;
                this.rawRecord = raw;
            } catch (e) {
                this.error = '读取原始记录失败：' + e;
            } finally {
                this.rawLoading = false;
            }
        },

        /** 退出历史回看，回到「最新行情」视图（提交分析前的必经动作） */
        async exitHistory() {
            this.historyView = '';
            this.notice = '';
            this.snapshotId = '';
            await this.loadFrame(true);
            this.loadIncremental();
        },

        // ── 分析后自由追问（C7） ────────────────────────────────────────────

        /** 打开某条记录上的追问会话：记录摘要 + 已归档的轮次 */
        async openChat(id) {
            const rid = id || (this.chatInfo && this.chatInfo.record_id) || (this.result && this.result.record_id) || '';
            if (!rid) return;
            if (this.chatInfo && this.chatInfo.record_id === rid && this.chatMessages.length) return;
            try {
                const data = await App.post('/api/pa-analysis/chat/open', { record_id: rid, profile: this.profile });
                if (data && data.ok === false) throw new Error(data.message || '打开失败');
                this.chatInfo = data || {};
                this.chatMessages = (data && data.history) || [];
                this.chatErr = '';
                this.chatTotals = { input: 0, cached: 0, output: 0 };
                this._scrollChat();
            } catch (e) {
                this.chatInfo = { record_id: rid };
                this.chatMessages = [];
                this.chatErr = '打开追问会话失败：' + e;
            }
        },

        /** 发送一轮追问（SSE over fetch：frame / start / reasoning / content / reply / error / done） */
        async sendChat() {
            const text = (this.chatInput || '').trim();
            const rid = (this.chatInfo && this.chatInfo.record_id) || '';
            if (!rid || !text || this.chatSending) return;
            this.chatInput = '';
            this.chatErr = '';
            this.chatSending = true;
            this.chatReasoning = '';
            this.chatContent = '';
            this.chatMessages.push({ role: 'user', content: text });
            this._scrollChat();
            const ctrl = (typeof AbortController !== 'undefined') ? new AbortController() : null;
            this._chatAbort = ctrl;
            try {
                await this.streamPost('/api/pa-analysis/chat/send', { record_id: rid, message: text, profile: this.profile }, {
                    frame: (d) => {
                        // 与上游 snapshot_klines_for_followup 一致：这一轮先把图表刷新并冻结。
                        // frameForm/frameMeta 也要跟着走，否则状态条与「结论是否过期」的判断
                        // 还停在追问之前的帧上。
                        this.summary = d.summary;
                        this.candles = d.candles || [];
                        this.snapshotId = d.snapshot_id || this.snapshotId;
                        this.frozen = !!d.frozen;
                        if (d.summary) {
                            this.frameForm = {
                                symbol: d.summary.symbol || this.form.symbol,
                                timeframe: d.summary.timeframe || this.form.timeframe,
                                bars: String(d.summary.bar_count || this.form.bars),
                            };
                            this.frameMeta = {
                                requested: Number(this.form.bars) || 0,
                                actual: Number(d.summary.bar_count || 0),
                                asOf: '',
                            };
                        }
                        this.historyView = '';
                        this.drawChart();
                    },
                    start: () => { this._scrollChat(); },
                    warn: (d) => { this.warns.push(d.message || ''); },
                    reasoning: (d) => { this.chatReasoning += d.text || ''; this._scrollChat(); },
                    content: (d) => { this.chatContent += d.text || ''; this._scrollChat(); },
                    reply: (d) => {
                        this.chatMessages.push({
                            role: 'assistant',
                            content: d.content || '',
                            reasoning: d.reasoning || '',
                            usage: d.usage || {},
                        });
                        if (d.totals) this.chatTotals = d.totals;
                        this.chatReasoning = '';
                        this.chatContent = '';
                        this._scrollChat();
                    },
                    error: (d) => { this.chatErr = d.message || '追问失败'; },
                    done: () => { this.chatSending = false; this._scrollChat(); },
                }, ctrl ? ctrl.signal : undefined);
            } catch (e) {
                if (String(e && e.name) === 'AbortError') this.chatErr = '已停止';
                else this.chatErr = '追问失败：' + e;
            } finally {
                this.chatSending = false;
                this._chatAbort = null;
                this._scrollChat();
            }
        },

        stopChat() {
            if (this._chatAbort) this._chatAbort.abort();
        },

        /** POST + 读流解析 SSE（EventSource 只支持 GET，追问要带消息体） */
        async streamPost(url, body, handlers, signal) {
            const resp = await fetch(url, {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify(body || {}),
                signal: signal,
            });
            if (!resp.ok) {
                let msg = 'HTTP ' + resp.status;
                try { msg = (await resp.text()).slice(0, 400); } catch (e) { /* ignore */ }
                throw new Error(msg);
            }
            if (!resp.body) throw new Error('当前浏览器不支持流式响应');
            const reader = resp.body.getReader();
            const decoder = new TextDecoder('utf-8');
            let buf = '';
            for (;;) {
                const { value, done } = await reader.read();
                if (done) break;
                buf += decoder.decode(value, { stream: true });
                let idx;
                while ((idx = buf.indexOf('\n\n')) >= 0) {
                    const chunk = buf.slice(0, idx);
                    buf = buf.slice(idx + 2);
                    let evName = 'message';
                    let dataLine = '';
                    for (const line of chunk.split('\n')) {
                        if (line.startsWith('event:')) evName = line.slice(6).trim();
                        else if (line.startsWith('data:')) dataLine += line.slice(5).trim();
                    }
                    if (dataLine && handlers[evName]) {
                        let payload = dataLine;
                        try { payload = JSON.parse(dataLine); } catch (e) { /* 原样传字符串 */ }
                        try { handlers[evName](payload); } catch (e) { console.error(e); }
                    }
                }
            }
        },

        _scrollChat() {
            // 每个 token 一次 $nextTick + 强制 scroll 会把渲染打满（长回复时卡顿）；
            // 合并成 120ms 一次，视觉上仍然跟手。
            if (this._chatScrollTimer) return;
            this._chatScrollTimer = setTimeout(() => {
                this._chatScrollTimer = null;
                this.$nextTick(() => {
                    const box = document.getElementById('pa-chat-log');
                    if (box) box.scrollTop = box.scrollHeight;
                });
            }, 120);
        },

        /** 重发上一条：丢弃上一次的思考内容，用相同参数强制全量重跑（上游「重发」语义） */
        resend() {            if (this.analyzing) return;
            this.rawRecord = null;
            this.start('full');
        },

        // ── 批量扫描（P2-1） ────────────────────────────────────────────────
        get scanPct() {
            const p = this.scanProgress || {};
            if (!p.total) return 0;
            return Math.min(100, Math.round(((p.done || 0) / p.total) * 100));
        },

        async loadScanPools() {
            try {
                const d = await App.get('/api/pa-analysis/scan/pools');
                if (d && d.pools && d.pools.length) {
                    this.scanPools = d.pools;
                    this.scanMax = d.max_symbols || 120;
                }
            } catch (e) {
                this.scanErr = '读取股票池失败：' + e;
            }
            this.loadScanConfig();
        },

        async loadScanConfig() {
            try {
                const d = await App.get('/api/pa-analysis/scan/config');
                const cfg = (d && d.config) || {};
                this.scanAuto.enabled = !!cfg.enabled;
                this.scanAuto.time = cfg.time || '15:25';
                if (cfg.pool) this.scanForm.pool = cfg.pool;
                if (cfg.timeframe) this.scanForm.timeframe = cfg.timeframe;
                if (cfg.bars) this.scanForm.bars = cfg.bars;
                if (cfg.limit) this.scanForm.limit = cfg.limit;
                if (typeof cfg.symbols === 'string' && cfg.symbols) this.scanForm.symbols = cfg.symbols;
                this.scanResumeId = (d && d.resume_available) || '';
            } catch (e) {
                // 老版本后端没有 /scan/config，静默降级
            }
        },

        async saveScanAuto() {
            try {
                const body = {
                    enabled: !!this.scanAuto.enabled,
                    time: this.scanAuto.time,
                    pool: this.scanForm.pool,
                    symbols: this.scanForm.symbols,
                    limit: this.scanForm.limit,
                    timeframe: this.scanForm.timeframe,
                    bars: this.clampBars(this.scanForm.bars),
                    stance: this.form.stance,
                    workers: this.profile === '616' ? 1 : this.scanForm.workers,
                    profile: this.profile,
                    alignment: this.alignment,
                };
                const d = await App.post('/api/pa-analysis/scan/config', body);
                if (!d || !d.ok) throw new Error((d && d.message) || '保存失败');
                App.toast(this.scanAuto.enabled
                    ? `已启用：每交易日 ${this.scanAuto.time} 自动扫描 ${this.scanForm.limit} 只`
                    : '已关闭自动扫描');
            } catch (e) {
                this.scanErr = '保存自动任务失败：' + e;
            }
        },

        startScan(resume) {
            if (this.scanRunning) return;
            if (!resume && this.scanForm.pool === 'manual' && !this.scanForm.symbols.trim()) {
                this.scanErr = '手动模式请先填代码';
                return;
            }
            this.scanRunning = true;
            this.scanErr = '';
            this.scanRows = [];
            this.scanStats = {};
            this.scanProgress = { done: 0, total: 0, elapsed: 0 };
            const q = new URLSearchParams({
                pool: this.scanForm.pool,
                symbols: this.scanForm.symbols,
                limit: this.scanForm.limit,
                timeframe: this.scanForm.timeframe,
                bars: this.scanForm.bars,
                stance: this.form.stance,
                workers: this.profile === '616' ? 1 : this.scanForm.workers,
                profile: this.profile,
                alignment: this.alignment,
            });
            if (resume && this.scanResumeId) q.set('resume', this.scanResumeId);
            const es = new EventSource('/api/pa-analysis/scan/stream?' + q.toString());
            this.scanEs = es;
            es.addEventListener('start', (ev) => {
                const d = JSON.parse(ev.data || '{}');
                this.scanProgress = { done: 0, total: d.total || 0, elapsed: 0 };
                if (d.scan_id) this.scanResumeId = d.scan_id;
            });
            es.addEventListener('item', (ev) => {
                const d = JSON.parse(ev.data || '{}');
                // 服务端每条只推这一条（全量在 summary 里给一次），这里按代码追加/覆盖
                if (d.row && d.row.symbol) {
                    const list = (this.scanRows || []).slice();
                    const hit = list.findIndex((r) => r && r.symbol === d.row.symbol);
                    if (hit >= 0) list[hit] = d.row; else list.push(d.row);
                    this.scanRows = list;
                } else if (d.rows) {
                    this.scanRows = d.rows;
                }
                this.scanProgress = { ...this.scanProgress, done: d.done || 0, total: d.total || 0 };
            });
            es.addEventListener('progress', (ev) => {
                const d = JSON.parse(ev.data || '{}');
                this.scanProgress = { done: d.done || 0, total: d.total || 0, elapsed: d.elapsed || 0 };
            });
            es.addEventListener('summary', (ev) => {
                const d = JSON.parse(ev.data || '{}');
                this.scanRows = d.rows || this.scanRows;
                this.scanStats = d.stats || {};
            });
            es.addEventListener('error', (ev) => {
                // 服务端的业务错误事件带 data；连接级错误由 onerror 处理
                if (ev && ev.data) {
                    try {
                        const d = JSON.parse(ev.data);
                        this.scanErr = d.message || '扫描失败';
                    } catch (_) { this.scanErr = '扫描失败'; }
                }
            });
            es.addEventListener('done', () => {
                if (this.scanEs) { this.scanEs.close(); this.scanEs = null; }
                this.scanRunning = false;
                App.toast('批量扫描完成');
            });
            es.onerror = () => {
                if (this.scanRunning) {
                    this.scanErr = '连接中断（已完成的票仍保留）';
                    this.scanRunning = false;
                    if (this.scanEs) { this.scanEs.close(); this.scanEs = null; }
                }
            };
        },

        stopScan() {
            if (this.scanEs) { this.scanEs.close(); this.scanEs = null; }
            this.scanRunning = false;
            this.scanErr = '已取消：正在跑的这一只票会在下一个流式片段退出（不是跑完），未开始的票不再提交；已完成的票保留在扫描记录里，可「续跑未完成的票」补齐。';
        },

        async loadLastScan() {
            try {
                const d = await App.get('/api/pa-analysis/scan/last');
                if (!d || !d.found) { App.toast('还没有扫描结果'); return; }
                this.scanRows = d.rows || [];
                this.scanStats = d.stats || {};
                this.scanProgress = { done: (d.rows || []).length, total: (d.rows || []).length, elapsed: 0 };
                this.scanForm.timeframe = d.timeframe || this.scanForm.timeframe;
                this.scanForm.bars = d.bars || this.scanForm.bars;
                if (d.scan_id) this.scanResumeId = d.scan_id;
                App.toast('已载入 ' + (d.scan_id || '上次结果'));
            } catch (e) {
                this.scanErr = '载入失败：' + e;
            }
        },

        // 扫描表里点一行：有记录就直接回看那一次分析，没有记录就先把图取出来
        async openScanRow(row) {
            if (!row || !row.symbol) return;
            if (row.record_id) {
                this.scanReturn = 'scan';   // 打开后给一条「返回批量扫描」，别让用户找不到那张表
                await this.openRecord(row.record_id);
                return;
            }
            const tf = row.timeframe || this.scanForm.timeframe || '1d';
            if (row.status && row.status !== 'ok') {
                // skip/error 行本来就没通过数据预检，拉图只会再报一次同样的错；
                // 留在表里把原因说清楚，比跳到一张空图有用
                this.scanReturn = '';
                this.notice = '这一行是「' + row.status + '」' + (row.error ? '：' + row.error : '')
                    + '。扫描时就被数据预检挡下了，没有记录也没有图；修好代码/换个池子再扫，'
                    + '或者在上方直接填代码手动取图。';
                return;
            }
            this.scanReturn = 'scan';
            this.form.symbol = row.symbol;
            this.form.timeframe = tf;
            this.form.bars = this.clampBars(this.scanForm.bars || this.form.bars);
            this.symbolName = '';
            this._symbolNameCode = '';
            this.snapshotId = '';
            this.incInfo = null;
            this.historyView = '';
            this.error = '';
            this.notice = '';
            try {
                await this.loadFrame();
                this.loadIncremental();
            } catch (e) {
                // loadFrame 自己会写 error，这里只保证不把异常抛到控制台
            }
            this.activeTab = 'overview';
            if (!this.error) {
                this.notice = '这条结果没有关联记录（可能只跑到阶段一），已按 ' + row.symbol
                    + ' ' + this.timeframeText + ' 取图；要结论请点「提交分析」。';
            }
        },

        // ── 展示辅助 ────────────────────────────────────────────────────────
        positionLabel(v) {
            const map = {
                spike: '尖峰', micro_channel: '微型通道', tight_channel: '窄通道',
                normal_channel: '正常通道', broad_channel: '宽通道', trending_tr: '趋势型交易区间',
                trading_range: '交易区间', extreme_tr: '极端交易区间', unknown: '未知/不明确',
            };
            return map[v] || v || '--';
        },

        directionLabel(v) {
            const map = { bullish: '看涨', bearish: '看跌', neutral: '中性' };
            return map[v] || v || '--';
        },

        gateLabel(v) {
            const map = { proceed: '放行（继续决策）', wait: '等待（不下单）', unknown: '不明确（不下单）' };
            return map[v] || v || '--';
        },

        gateClass(v) {
            if (v === 'proceed') return 'badge-success';
            if (v === 'wait') return 'badge-warning';
            return 'badge-info';
        },

        outcomeLabel(v) {
            const map = { trade: '给出可执行交易', wait: '等待更好位置', reject: '拒绝交易' };
            return map[v] || v || '--';
        },

        outcomeClass(v) {
            if (v === 'trade') return 'badge-success';
            if (v === 'wait') return 'badge-warning';
            return 'badge-danger';
        },

        fmtPrice(v) {
            if (v === null || v === undefined || v === '') return '--';
            const n = Number(v);
            return Number.isFinite(n) ? n.toFixed(2) : String(v);
        },

        fmtNum(v, digits) {
            if (v === null || v === undefined || v === '') return '--';
            const n = Number(v);
            if (!Number.isFinite(n)) return String(v);
            return n.toFixed(digits === undefined ? 2 : digits);
        },

        fmtInt(v) {
            const n = Number(v || 0);
            return Number.isFinite(n) ? n.toLocaleString('zh-CN') : '0';
        },

        fmtPct(v) {
            if (v === null || v === undefined || v === '') return '--';
            const n = Number(v);
            if (!Number.isFinite(n)) return String(v);
            return `${(n * 100).toFixed(n >= 0.1 ? 0 : 1)}%`;
        },

        get cfgError() {
            const p = this.cfg.provider || {};
            return p.error || '';
        },

        get patternLabels() {
            return ((this.result && this.result.stage1 && this.result.stage1.detected_patterns) || []);
        },

        get s1() { return (this.result && this.result.stage1) || {}; },
        get s2() { return (this.result && this.result.stage2) || {}; },
        get exception() { return (this.result && this.result.exception) || null; },
        get strategyFiles() { return (this.result && this.result.strategy_files_used) || []; },
        get experienceFiles() { return (this.result && this.result.experience_loaded) || []; },
        // 长列表截断：默认只看前 N 条，但必须让用户知道总数、能展开全部（P0）
        get barRowTotal() { return (this.s1.bar_by_bar_summary || []).length; },
        get traceRowTotal() { return (this.s2.decision_trace || []).length; },
        get gateRowTotal() { return (this.s1.gate_trace || []).length; },
        get barRows() {
            const rows = this.s1.bar_by_bar_summary || [];
            return this.rowExpand.bars ? rows : rows.slice(0, 30);
        },
        get traceRows() {
            const rows = this.s2.decision_trace || [];
            return this.rowExpand.trace ? rows : rows.slice(0, 40);
        },
        get gateRows() {
            const rows = this.s1.gate_trace || [];
            return this.rowExpand.gates ? rows : rows.slice(0, 40);
        },
        toggleRows(key) {
            if (!(key in this.rowExpand)) return;
            this.rowExpand[key] = !this.rowExpand[key];
        },
        rowCountText(shown, total) {
            return '已显示 ' + shown + ' / 共 ' + total + ' 条';
        },

        // ── 可执行性（P0）：只做下单前的机械换算，不改阶段二结论 ──────────────
        roundTick(v) {
            const n = Number(v);
            if (v === null || v === undefined || v === '' || !Number.isFinite(n) || n <= 0) return null;
            return Math.round(Number((n * 100).toFixed(6))) / 100;
        },
        get execEntry() { return this.roundTick(this.s2.entry_price); },
        get execLotCost() {
            const e = this.execEntry;
            return e === null ? null : Math.round(e * 100 * 100) / 100;
        },
        get execLimitPct() {
            const v = this.summary && this.summary.limit_pct;
            const n = Number(v);
            return v === null || v === undefined || !Number.isFinite(n) ? null : n;
        },
        get execLimitUp() {
            const v = this.summary && this.summary.limit_up;
            const n = Number(v);
            return v === null || v === undefined || !Number.isFinite(n) || n <= 0 ? null : n;
        },
        get execLimitDown() {
            const v = this.summary && this.summary.limit_down;
            const n = Number(v);
            return v === null || v === undefined || !Number.isFinite(n) || n <= 0 ? null : n;
        },
        get execLastCloseText() {
            const v = this.summary && this.summary.last_close;
            return v === null || v === undefined ? '—' : this.fmtPrice(v);
        },
        get execEntryText() { return this.execEntry === null ? '—' : this.fmtPrice(this.execEntry); },
        get execLotCostText() {
            const c = this.execLotCost;
            if (c === null) return '—';
            return '¥' + c.toLocaleString('zh-CN', { minimumFractionDigits: 2, maximumFractionDigits: 2 });
        },
        get execLimitText() {
            const up = this.execLimitUp;
            const down = this.execLimitDown;
            if (up === null || down === null) return '—';
            const pct = this.execLimitPct;
            return this.fmtPrice(up) + ' / ' + this.fmtPrice(down) + (pct === null ? '' : '（±' + pct + '%）');
        },
        get execToUpText() {
            const e = this.execEntry;
            const up = this.execLimitUp;
            if (e === null || up === null) return '—';
            return this.execDistText(up - e, (up - e) / e * 100);
        },
        get execToDownText() {
            const e = this.execEntry;
            const down = this.execLimitDown;
            if (e === null || down === null) return '—';
            return this.execDistText(e - down, (e - down) / e * 100);
        },
        execDistText(diff, pct) {
            const d = Math.round(diff * 100) / 100;
            const p = Math.round(pct * 100) / 100;
            return d.toFixed(2) + '（' + p.toFixed(2) + '%）';
        },
        get execTargetsText() {
            const rows = [
                ['止损', this.roundTick(this.s2.stop_loss_price)],
                ['TP1', this.roundTick(this.s2.take_profit_price)],
                ['TP2', this.roundTick(this.s2.take_profit_price_2)],
            ];
            return rows.map(([k, v]) => k + ' ' + (v === null ? '—' : this.fmtPrice(v))).join(' · ');
        },
        get execOutsideLimit() {
            const e = this.execEntry;
            const up = this.execLimitUp;
            const down = this.execLimitDown;
            if (e === null || up === null || down === null) return false;
            return e > up + 1e-9 || e < down - 1e-9;
        },

        // ── 阶段 A：把「能不能成交」写进结论本身 ──────────────────────────────
        // 只读页面已有字段：最后一根 K 线的 status（与提示词里的「状态」列同源）、
        // 涨跌停参考（summary.limits）、阶段二入场价。不新增任何判定。
        get lastBarStatus() {
            const arr = this.candles || [];
            const last = arr.length ? arr[arr.length - 1] : null;
            return (last && last.status) || '';
        },
        get execTradeState() {
            const st = this.lastBarStatus;
            const e = this.execEntry;
            const up = this.execLimitUp;
            const down = this.execLimitDown;
            if (!this.result) return { level: 'idle', label: '', note: '' };
            if (st === '停牌') {
                return {
                    level: 'block',
                    label: '不可成交（停牌）',
                    note: '最后一根是停牌补行：当天没有任何成交，复牌后才谈得上买卖；这份结论只能当复牌后的预案。',
                };
            }
            if (st === '一字涨停') {
                return {
                    level: 'block',
                    label: '不可买入（一字板）',
                    note: '开盘即封涨停、全天没打开过；挂单基本排不上，止损/TP 也都只是“假设买得到”时的推演。',
                };
            }
            if (st === '一字跌停') {
                return {
                    level: 'warn',
                    label: '难以卖出（一字跌停）',
                    note: '全天封在跌停，有持仓也排不到卖单；这个位置新开仓更不合适。',
                };
            }
            if (st === '涨停') {
                return {
                    level: 'warn',
                    label: '买入要排队（涨停）',
                    note: '收盘封在涨停、盘中打开过；打开时可以买，但排队不保证成交，仓位要按“可能买不到”准备。',
                };
            }
            if (st === '跌停') {
                return {
                    level: 'warn',
                    label: '卖出要排队（跌停）',
                    note: '收盘封在跌停、盘中打开过；要卖出得在打开时挂单，成交价可能更差。',
                };
            }
            if (e !== null && up !== null && e > up + 1e-9) {
                return {
                    level: 'block',
                    label: '入场价挂不进（高于涨停）',
                    note: '按最新收盘推算的涨停是 ' + this.fmtPrice(up) + '，入场价在它之上，当天不可能以该价成交。',
                };
            }
            if (e !== null && down !== null && e < down - 1e-9) {
                return {
                    level: 'block',
                    label: '入场价挂不进（低于跌停）',
                    note: '按最新收盘推算的跌停是 ' + this.fmtPrice(down) + '，入场价在它之下，当天不可能以该价成交。',
                };
            }
            return {
                level: 'ok',
                label: '按价位可成交',
                note: '最近一根正常交易，按入场价挂单即可；整手 100 股，价格按 0.01 取整。',
            };
        },
        get execT1Text() {
            const e = this.execEntry;
            const head = this.historyView
                ? 'T+1：回看 ' + this.historyView + ' 的这次分析，当天买入同样要等下一交易日才能卖。'
                : 'T+1：今天买入，最早下一交易日才能卖出。';
            const tail = e === null ? '' : ' 入场价 ' + this.fmtPrice(e) + ' 已按 0.01 取整。';
            return head + tail + ' 以上不含佣金、印花税与滑点。';
        },

        // ── 决策树可视化（C6，Web 版重画；上游是 PyQt 动画） ─────────────────
        // 数据只来自已落盘的 gate_trace / decision_trace，不改一处后端逻辑：
        // 阶段一是闸门链（跑不跑阶段二），阶段二是决策链（怎么下单），
        // 两条链用 answer 着色、跳过的节点画灰虚线，末端接 terminal。
        openTree() {
            this.activeTab = 'tree';
            this.$nextTick(() => this.drawTree());
        },

        _treeNodes() {
            const pick = (arr, prefix) => (arr || []).map((n, i) => ({
                id: String((n && n.node_id) || (prefix + (i + 1))),
                section: String((n && n.section) || ''),
                q: String((n && n.question) || '').trim(),
                a: String((n && n.answer) || '').trim(),
                bars: String((n && n.bar_range) || '').trim(),
                skipped: !!(n && n.skipped),
            }));
            // 注意：record_to_view 里 stage2.terminal 是字符串（outcome），不是对象
            const t = this.s2.terminal;
            return {
                gate: pick(this.s1.gate_trace, 'G'),
                dec: pick(this.s2.decision_trace, 'D'),
                terminal: t ? (typeof t === 'string' ? { outcome: t } : t) : null,
                gateResult: String(this.s1.gate_result || ''),
            };
        },

        drawTree() {
            const host = this.$refs && this.$refs.treeGraph;
            if (!host) return;
            this.stopTreePlay();
            const model = this._treeNodes();
            const columns = [];
            if (model.gate.length) columns.push({ title: '阶段一 · 市场诊断闸门', nodes: model.gate });
            if (model.dec.length) columns.push({ title: '阶段二 · 交易决策链', nodes: model.dec });
            if (!columns.length) {
                host.innerHTML = '<div class="text-xs text-gray-400 py-8 text-center">暂无决策链（阶段一闸门未通过时只有闸门链）</div>';
                this.treeSummary = null;
                return;
            }
            host.innerHTML = this._treeSvg(columns, model.terminal);
            this._bindTree(host);
            const skipped = model.gate.concat(model.dec).filter(n => n.skipped).length;
            this.treeSummary = {
                gate: model.gate.length,
                dec: model.dec.length,
                skipped,
                result: model.gateResult,
            };
        },

        // P4：SVG 决策树滚轮缩放 / 拖拽平移 / 双击复位 / 播放高亮。
        // 不引入第三方库，也不改 tree_trace 数据；只操作已经生成的 SVG。
        _bindTree(host) {
            const svg = host.querySelector('svg');
            if (!svg) return;
            this._treeSvgEl = svg;
            const vb = svg.viewBox.baseVal;
            this._treeBaseViewBox = { x: vb.x, y: vb.y, w: vb.width, h: vb.height };
            this._treeViewBox = { ...this._treeBaseViewBox };
            svg.style.cursor = 'grab';
            svg.style.touchAction = 'none';

            svg.addEventListener('wheel', (e) => {
                if (!this._treeViewBox || !this._treeBaseViewBox) return;
                e.preventDefault();
                const rect = svg.getBoundingClientRect();
                if (!rect.width || !rect.height) return;
                const px = (e.clientX - rect.left) / rect.width;
                const py = (e.clientY - rect.top) / rect.height;
                const cur = this._treeViewBox;
                const base = this._treeBaseViewBox;
                const mx = cur.x + px * cur.w;
                const my = cur.y + py * cur.h;
                const factor = Math.exp((e.deltaY > 0 ? 1 : -1) * 0.18);
                const nw = Math.min(Math.max(cur.w * factor, base.w * 0.35), base.w * 2.5);
                const nh = nw * (base.h / base.w);
                this._treeViewBox = { x: mx - px * nw, y: my - py * nh, w: nw, h: nh };
                this._treeClampViewBox();
                this._treeApplyViewBox();
            }, { passive: false });

            svg.addEventListener('pointerdown', (e) => {
                if (e.button !== 0 || this.treePlaying) return;
                this._treeDrag = {
                    id: e.pointerId,
                    x: e.clientX,
                    y: e.clientY,
                    vb: { ...this._treeViewBox },
                };
                svg.setPointerCapture(e.pointerId);
                svg.style.cursor = 'grabbing';
            });
            svg.addEventListener('pointermove', (e) => {
                const d = this._treeDrag;
                if (!d || d.id !== e.pointerId) return;
                const rect = svg.getBoundingClientRect();
                if (!rect.width || !rect.height) return;
                const dx = (e.clientX - d.x) / rect.width * d.vb.w;
                const dy = (e.clientY - d.y) / rect.height * d.vb.h;
                this._treeViewBox = { x: d.vb.x - dx, y: d.vb.y - dy, w: d.vb.w, h: d.vb.h };
                this._treeClampViewBox();
                this._treeApplyViewBox();
            });
            const endDrag = (e) => {
                if (!this._treeDrag) return;
                if (e && this._treeDrag.id !== e.pointerId) return;
                this._treeDrag = null;
                svg.style.cursor = 'grab';
            };
            svg.addEventListener('pointerup', endDrag);
            svg.addEventListener('pointercancel', endDrag);
            svg.addEventListener('dblclick', () => this.resetTree());
        },

        _treeApplyViewBox() {
            const svg = this._treeSvgEl;
            const vb = this._treeViewBox;
            if (!svg || !vb) return;
            svg.setAttribute('viewBox', `${vb.x} ${vb.y} ${vb.w} ${vb.h}`);
        },

        _treeClampViewBox() {
            const vb = this._treeViewBox;
            const base = this._treeBaseViewBox;
            if (!vb || !base) return;
            const minX = base.x - vb.w * 0.25;
            const maxX = base.x + base.w - vb.w * 0.75;
            const minY = base.y - vb.h * 0.25;
            const maxY = base.y + base.h - vb.h * 0.75;
            vb.x = maxX > minX ? Math.min(Math.max(vb.x, minX), maxX) : base.x + (base.w - vb.w) / 2;
            vb.y = maxY > minY ? Math.min(Math.max(vb.y, minY), maxY) : base.y + (base.h - vb.h) / 2;
        },

        _treeCenterOn(node) {
            if (!node || !this._treeViewBox || !this._treeBaseViewBox) return;
            const b = node.getBBox();
            const vb = this._treeViewBox;
            vb.x = b.x + b.width / 2 - vb.w / 2;
            vb.y = b.y + b.height / 2 - vb.h / 2;
            this._treeClampViewBox();
            this._treeApplyViewBox();
        },

        stopTreePlay() {
            if (this._treeTimer) {
                clearTimeout(this._treeTimer);
                this._treeTimer = null;
            }
            this.treePlaying = false;
            if (this._treeSvgEl) {
                this._treeSvgEl.querySelectorAll('g[data-pa-step].is-active')
                    .forEach(g => g.classList.remove('is-active'));
            }
        },

        playTree() {
            const svg = this._treeSvgEl;
            if (!svg) return;
            this.stopTreePlay();
            const nodes = Array.from(svg.querySelectorAll('g[data-pa-step]'));
            if (!nodes.length) return;
            this.treePlaying = true;
            let i = 0;
            const tick = () => {
                if (!this.treePlaying) return;
                if (i >= nodes.length) {
                    this.treePlaying = false;
                    this._treeTimer = null;
                    return;
                }
                const g = nodes[i++];
                g.classList.add('is-active');
                this._treeCenterOn(g);
                this._treeTimer = setTimeout(tick, Number(this.uiCfg.tree_play_ms) || 750);
            };
            tick();
        },

        resetTree() {
            this.stopTreePlay();
            if (this._treeBaseViewBox) {
                this._treeViewBox = { ...this._treeBaseViewBox };
                this._treeApplyViewBox();
            }
        },

        _treeSvg(columns, terminal) {
            const esc = (s) => String(s).replace(/&/g, '&amp;').replace(/</g, '&lt;')
                .replace(/>/g, '&gt;').replace(/"/g, '&quot;');
            const NODE_W = 268, COL_GAP = 56, PAD = 20, TOP = 46, GAP_Y = 14;
            const answerColor = (a) => {
                if (a.indexOf('是') === 0) return '#059669';
                if (a.indexOf('否') === 0) return '#e11d48';
                if (a.indexOf('不适用') === 0) return '#94a3b8';
                if (a.indexOf('等待') === 0) return '#d97706';
                return '#64748b';
            };
            const wrap = (text, limit) => {
                const lines = [];
                let rest = text;
                while (rest.length > limit && lines.length < 3) {
                    lines.push(rest.slice(0, limit));
                    rest = rest.slice(limit);
                }
                if (rest) lines.push(lines.length >= 3 ? rest.slice(0, limit - 1) + '…' : rest);
                return lines.length ? lines : ['（空）'];
            };
            // 长链不排成一整列（18 个节点会有 1500px 高），每列最多 9 个节点、均分成若干列向右折行
            const PER_COL = 9;
            const layout = [];
            columns.forEach((col) => {
                const total = col.nodes.length;
                const parts_n = Math.max(1, Math.ceil(total / PER_COL));
                const size = Math.ceil(total / parts_n);
                const chunks = [];
                for (let i = 0; i < total; i += size) chunks.push(col.nodes.slice(i, i + size));
                chunks.forEach((nodes, k) => {
                    layout.push({
                        title: chunks.length > 1 ? `${col.title}（${k + 1}/${chunks.length}）` : col.title,
                        nodes,
                    });
                });
            });

            const parts = [];
            let maxH = 0;
            let step = 0;
            layout.forEach((col, ci) => {
                const x = PAD + ci * (NODE_W + COL_GAP);
                parts.push(`<text x="${x}" y="24" class="pa-tree-col">${esc(col.title)}</text>`);
                let y = TOP;
                const ys = [];
                col.nodes.forEach((n, i) => {
                    const lines = wrap(n.q, 15);
                    const h = 34 + lines.length * 17 + 24;
                    const color = answerColor(n.a);
                    const dash = n.skipped ? ' stroke-dasharray="5 4"' : '';
                    const op = n.skipped ? ' opacity="0.45"' : '';
                    parts.push(`<g${op} data-pa-step="${step++}">`);
                    parts.push(`<rect x="${x}" y="${y}" width="${NODE_W}" height="${h}" rx="10" class="pa-tree-node" stroke="${n.skipped ? '#cbd5e1' : '#dbeafe'}"${dash}/>`);
                    parts.push(`<text x="${x + 12}" y="${y + 20}" class="pa-tree-id">${esc(n.id)}${n.bars ? ' · ' + esc(n.bars) : ''}</text>`);
                    lines.forEach((ln, li) => {
                        parts.push(`<text x="${x + 12}" y="${y + 42 + li * 17}" class="pa-tree-q">${esc(ln)}</text>`);
                    });
                    const chipY = y + h - 22;
                    parts.push(`<rect x="${x + 12}" y="${chipY}" width="46" height="18" rx="9" fill="${color}" opacity="0.12"/>`);
                    parts.push(`<text x="${x + 35}" y="${chipY + 13}" class="pa-tree-ans" fill="${color}" text-anchor="middle">${esc(n.a || '-')}</text>`);
                    if (n.skipped) {
                        parts.push(`<text x="${x + NODE_W - 12}" y="${chipY + 13}" class="pa-tree-skip" text-anchor="end">已跳过</text>`);
                    }
                    if (i < col.nodes.length - 1) {
                        const dashLine = (n.a.indexOf('否') === 0 || n.a.indexOf('不适用') === 0) ? ' stroke-dasharray="4 4"' : '';
                        parts.push(`<line x1="${x + NODE_W / 2}" y1="${y + h}" x2="${x + NODE_W / 2}" y2="${y + h + GAP_Y}" stroke="${color}" stroke-width="1.5"${dashLine}/>`);
                        parts.push(`<polygon points="${x + NODE_W / 2 - 4},${y + h + GAP_Y - 5} ${x + NODE_W / 2 + 4},${y + h + GAP_Y - 5} ${x + NODE_W / 2},${y + h + GAP_Y}" fill="${color}"/>`);
                    }
                    parts.push('</g>');
                    ys.push({ y, h, color });
                    y += h + GAP_Y;
                });
                // 折行到下一列：从本列最后一个节点底部绕到下一列顶部
                if (ci < layout.length - 1) {
                    const last = ys[ys.length - 1];
                    const nx = PAD + (ci + 1) * (NODE_W + COL_GAP) + NODE_W / 2;
                    const fromX = x + NODE_W / 2;
                    const midY = last.y + last.h + 14;
                    parts.push(`<path d="M${fromX},${last.y + last.h} V${midY} H${nx} V${TOP - 12}" fill="none" stroke="${last.color}" stroke-width="1.5" stroke-dasharray="3 4" marker-end="url(#paArrow)"/>`);
                }
                maxH = Math.max(maxH, y);
            });
            if (terminal) {
                const x = PAD + layout.length * (NODE_W + COL_GAP);
                const outcome = String(terminal.outcome || '');
                const color = outcome === 'trade' ? '#059669' : (outcome === 'wait' ? '#d97706' : '#94a3b8');
                const label = outcome === 'trade' ? '下单' : (outcome === 'wait' ? '等待' : (outcome === 'reject' ? '拒绝' : outcome || '终态'));
                parts.push(`<g data-pa-step="${step++}">`);
                parts.push(`<text x="${x}" y="24" class="pa-tree-col">终态</text>`);
                parts.push(`<rect x="${x}" y="${TOP}" width="150" height="58" rx="10" class="pa-tree-node" stroke="${color}"/>`);
                parts.push(`<text x="${x + 16}" y="${TOP + 24}" class="pa-tree-id">${esc(String(terminal.node_id || ''))}</text>`);
                parts.push(`<text x="${x + 16}" y="${TOP + 46}" class="pa-tree-ans" fill="${color}" style="font-size:14px;">${esc(label)}</text>`);
                parts.push('</g>');
                maxH = Math.max(maxH, TOP + 58);
            }
            const width = PAD * 2 + layout.length * NODE_W + Math.max(layout.length - 1, 0) * COL_GAP + (terminal ? 170 : 0);
            const height = Math.max(maxH + PAD, 220);
            return `<svg viewBox="0 0 ${width} ${height}" width="100%" height="${Math.min(height, 620)}" preserveAspectRatio="xMinYMin meet" xmlns="http://www.w3.org/2000/svg">` +
                `<defs><marker id="paArrow" markerWidth="8" markerHeight="8" refX="6" refY="3" orient="auto"><path d="M0,0 L6,3 L0,6 z" fill="#cbd5e1"/></marker></defs>` +
                parts.join('') + '</svg>';
        },

        // ── 成本账本（P3-3） ─────────────────────────────────────────────────
        // 只统计 token，不折算金额；默认排除历史视角记录（回放/对照实验）。
        openCost() {
            this.activeTab = 'cost';
            if (!this.cost) this.loadCost();
            this.$nextTick(() => this.drawCostChart());
        },

        async loadCost() {
            this.costLoading = true;
            try {
                const q = new URLSearchParams({
                    days: String(this.costDays || 30),
                    include_historical: this.costIncludeHistorical ? 'true' : 'false',
                });
                const data = await App.get('/api/pa-analysis/cost?' + q.toString());
                this.cost = data || null;
                this.$nextTick(() => this.drawCostChart());
            } catch (e) {
                App.toast('成本统计失败：' + (e && e.message ? e.message : e));
            } finally {
                this.costLoading = false;
            }
        },

        onCostFilterChange() {
            this.cost = null;
            this.loadCost();
        },

        drawCostChart() {
            const el = this.$refs && this.$refs.costChart;
            if (!el || typeof Plotly === 'undefined' || !this.cost) return;
            const rows = this.cost.daily || [];
            const xs = rows.map(r => r.date);
            const cached = rows.map(r => r.cached || 0);
            const fresh = rows.map(r => Math.max(0, (r.input || 0) - (r.cached || 0)));
            const out = rows.map(r => r.output || 0);
            const traces = [
                { x: xs, y: cached, name: '输入·缓存命中', type: 'bar', marker: { color: '#93c5fd' } },
                { x: xs, y: fresh, name: '输入·新鲜', type: 'bar', marker: { color: '#2563eb' } },
                { x: xs, y: out, name: '输出', type: 'bar', marker: { color: '#f59e0b' } },
            ];
            App.chart.plotly(el, traces, {
                barmode: 'stack',
                margin: { l: 56, r: 16, t: 16, b: 40 },
                xaxis: { type: 'category', tickfont: { size: 10 } },
                yaxis: { title: { text: 'token', font: { size: 11 } }, tickformat: '~s' },
                legend: { orientation: 'h', y: 1.12, x: 0 },
                hovermode: 'x unified',
                paper_bgcolor: 'rgba(0,0,0,0)',
                plot_bgcolor: 'rgba(0,0,0,0)',
            }, { displayModeBar: false, responsive: true });
        },

        fmtToken(n) {
            const v = Number(n || 0);
            if (v >= 1e8) return (v / 1e8).toFixed(2) + ' 亿';
            if (v >= 1e4) return (v / 1e4).toFixed(1) + ' 万';
            return String(v);
        },

        // ── 成本（上游「实时」tab 的 token 进度条） ──────────────────────────
        get contextWindow() {
            const p = this.cfg.provider || {};
            const n = Number(p.context_window || 0);
            return Number.isFinite(n) && n > 0 ? n : 0;
        },

        get tokenPct() {
            const cw = this.contextWindow;
            if (!cw) return 0;
            return Math.min(100, (Number(this.usage.input || 0) / cw) * 100);
        },

        get tokenColor() {
            if (this.tokenPct >= 95) return '#dc2626';
            if (this.tokenPct >= (Number(this.uiCfg.context_warning_pct) || 80)) return '#d97706';
            return '#059669';
        },

        get tokenTextClass() {
            if (this.tokenPct >= 95) return 'text-red-600';
            if (this.tokenPct >= (Number(this.uiCfg.context_warning_pct) || 80)) return 'text-amber-600';
            return 'text-emerald-600';
        },

        // ── 校验过程（P1-5） ────────────────────────────────────────────────
        get validationText() {
            const v = this.validationInfo || {};
            if (!v || v.total_retries === undefined) return '校验：未记录（这条记录早于 P1-5）';
            if (v.passed === false) return '校验未通过（分析以失败告终）';
            if (v.total_retries === 0) return '一次通过（未触发重试）';
            return '重试 ' + v.total_retries + ' 次后通过';
        },

        get validationBadgeClass() {
            const v = this.validationInfo || {};
            if (!v || v.total_retries === undefined) return 'badge-info';
            if (v.passed === false) return 'badge-danger';
            return v.total_retries === 0 ? 'badge-success' : 'badge-warning';
        },

        get coherenceOnText() {
            const on = !!(this.cfg && this.cfg.validation && this.cfg.validation.coherence_checks);
            return on
                ? '当前开启「严格一致性校验」：跨字段一致性 / trace 与 K 线 / 订单与 trace 都会卡'
                : '当前关闭「严格一致性校验」（与上游默认一致）';
        },

        /** 经验库状态文案：库里多少条、哪些周期位置够 5 条 */
        get experienceText() {
            const ex = (this.cfg && this.cfg.experience) || {};
            const total = ex.total || 0;
            if (!total) return '库里还没有案例，点「重建案例库」从历史记录生成';
            const ready = (ex.ready_states || []).length;
            const min = ex.min_cases_per_state || 5;
            if (!ready) return '共 ' + total + ' 条，但没有哪个周期位置够 ' + min + ' 条，暂不注入';
            return '共 ' + total + ' 条；可注入 ' + ready + ' 个状态（各 ≥' + min + ' 条）';
        },

        // ── 交易者方程（上游「决策」tab） ────────────────────────────────────
        get equation() { return (this.result && this.result.equation) || null; },

        get equationNote() {
            const eq = this.equation;
            if (!eq) return '';
            if (!eq.risk || eq.risk <= 0) return '没有给出止损距离，无法计算交易者方程';
            if (!eq.consistent) return '方向与价位不自洽（多头应 止损<入场<止盈），该建议不可直接执行';
            const rr = Number(eq.rr || 0);
            const rr2 = eq.rr_tp2 === null || eq.rr_tp2 === undefined ? null : Number(eq.rr_tp2);
            const tail = rr2 === null ? '' : '；到 TP2 约 ' + rr2.toFixed(2) + 'R（TP2 不计入方程）';
            if (rr >= 1.0) return 'TP1 回报 ' + rr.toFixed(2) + 'R，达到 1R 下限' + tail;
            return 'TP1 回报仅 ' + rr.toFixed(2) + 'R，低于 1R 下限' + tail;
        },

        // ── 未来走势预期（上游 tab 5；默认关闭，可能为空） ────────────────────
        get nextCycle() { return (this.result && this.result.next_cycle_prediction) || null; },
        get nextBar() { return (this.result && this.result.next_bar_prediction) || null; },

        get nextBarText() {
            const nb = this.nextBar;
            if (!nb) return '';
            const parts = [];
            if (nb.direction) parts.push('方向 ' + this.directionLabel(nb.direction));
            if (nb.probability !== undefined && nb.probability !== null) parts.push('概率 ' + nb.probability + '%');
            if (nb.reasoning) parts.push(String(nb.reasoning));
            return parts.join(' · ') || JSON.stringify(nb);
        },

        get cycleProbList() {
            const nc = this.nextCycle;
            if (!nc || !nc.probabilities) return [];
            return Object.keys(nc.probabilities)
                .map((k) => ({
                    key: k,
                    label: this.positionLabel(k),
                    pct: Math.round(Number(nc.probabilities[k]) || 0),
                    tone: k === nc.cycle ? 'text-blue-600 font-medium' : 'text-gray-500',
                }))
                .sort((a, b) => b.pct - a.pct);
        },

        // ── 调试（上游 tab 7） ──────────────────────────────────────────────
        get promptFiles() {
            return (this.result && this.result.prompt_files) || { stage1: [], stage2: [] };
        },

        // ── 原始（上游 tab 6） ──────────────────────────────────────────────
        get rawMessages() {
            const r = this.rawRecord;
            if (!r) return [];
            const out = [];
            const collect = (msgs, stage) => {
                (msgs || []).forEach((m) => {
                    const role = (m && m.role) || '?';
                    if (role === 'system' && stage === 'stage2') return;   // 阶段二 system 与阶段一相同，不重复展示
                    out.push({
                        role: role,
                        title: '阶段' + stage + ' · ' + role,
                        text: typeof m.content === 'string' ? m.content : JSON.stringify(m.content, null, 2),
                    });
                });
            };
            collect(r.stage1_messages, '一');
            collect(r.stage2_messages, '二');
            return out;
        },

        get rawResponses() {
            const r = this.rawRecord;
            if (!r) return [];
            const out = [];
            const push = (resp, stage) => {
                if (!resp) return;
                if (resp.reasoning_content) {
                    out.push({ title: '阶段' + stage + ' 思考', text: String(resp.reasoning_content) });
                }
                if (resp.content) {
                    out.push({ title: '阶段' + stage + ' 正文', text: String(resp.content) });
                }
            };
            push(r.stage1_response, '一');
            push(r.stage2_response, '二');
            return out;
        },
    };
}
