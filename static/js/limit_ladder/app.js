// 涨停天梯页面逻辑 (概念天梯 / 板块天梯 共用, 由 mode 区分)
// 主结构: 一天一列 -> 列内按板数从高到低 -> 每层按归属分区聚簇
//   mode='concept': 只按概念归属(不回退板块), 同一只股票可出现在最强的 K 个概念分区里
//   mode='sector' : 只按申万二级板块归属
function limitLadderApp(mode) {
    return {
        mode: (mode === 'sector' ? 'sector' : 'concept'),
        // classMode: 概念页可在「概念 / 题材」之间整体切换; 板块页固定 sector
        classMode: (mode === 'sector' ? 'sector' : 'concept'),
        subOpen: false,           // 题材模式: false=子题材索引档(保留板数阶梯) / true=按子题材拆分
        loading: false,
        detailLoading: false,
        days: 5,
        conceptSource: 'loose',   // loose=宽松(原始标签) / strict=强相关 (仅概念页)
        sortMode: 'limit_up',     // limit_up=当日涨停家数 / score=轮动强度得分 / composite=轮动综合得分
        multiK: 2,                // 概念页多归属: 一只股票最多进入最强的 K 个概念分区
        view: 'flat',             // flat=每只股一个方块 / group=同层内按归属分区 / entity=按概念(板块)聚合
        groupMinSize: 2,          // entity 视图: 块内股票数 >= N 才独立成块, 不足的并入"其他"块
        colWidth: 430,            // 列宽: 340 紧凑 / 430 标准 / 560 宽松
        endDate: '',
        columns: [],
        hasData: false,
        statusText: '',
        emptyMessage: '暂无涨停数据, 请先运行「数据采集 -> 龙头数据准备」。',

        // selected.kind: stock | sector | concept
        selected: null,
        crossCode: null,          // 悬停/选中的股票代码, 用于跨列高亮 (看晋级链)
        hotEntity: null,          // 悬停的概念/板块 {kind, name}, 用于高亮属于该主线的全部股票
        hotCodes: null,           // 悬停主线对应的股票代码集合 (hotEntity 变化时预计算, 避免逐块遍历概念数组)
        stockDetail: {},
        history: { dates: [], count: [], max_board: [], has_data: false },

        // ---------------- 状态持久化 (统一存后端) ----------------

        _restoreState() {
            return App.get('/api/page-settings/limit_ladder').then(res => {
                const state = (res && res.data) || {};
                if ([3, 5, 10].includes(Number(state.days))) this.days = Number(state.days);
                if (['loose', 'strict'].includes(state.conceptSource)) this.conceptSource = state.conceptSource;
                if (['limit_up', 'score', 'composite'].includes(state.sortMode)) this.sortMode = state.sortMode;
                if ([1, 2, 3].includes(Number(state.multiK))) this.multiK = Number(state.multiK);
                if (['flat', 'group', 'entity'].includes(state.view)) this.view = state.view;
                if ([1, 2, 3].includes(Number(state.groupMinSize))) this.groupMinSize = Number(state.groupMinSize);
                if ([340, 430, 560].includes(Number(state.colWidth))) this.colWidth = Number(state.colWidth);
                if (state.endDate) this.endDate = state.endDate;
                if (this.classMode !== 'sector') {
                    if (['concept', 'topic'].includes(state.classMode)) {
                        this.classMode = state.classMode;
                        this.mode = state.classMode;
                    }
                    if (typeof state.subOpen === 'boolean') this.subOpen = state.subOpen;
                    // 题材没有轮动得分, 恢复状态时避免停在不可用的排序档
                    if (this.mode === 'topic' && this.sortMode !== 'limit_up') this.sortMode = 'limit_up';
                }
            }).catch(e => {
                console.warn('恢复涨停天梯状态失败:', e);
            });
        },

        _saveState() {
            App.post('/api/page-settings/limit_ladder', {
                days: this.days,
                conceptSource: this.conceptSource,
                sortMode: this.sortMode,
                multiK: this.multiK,
                view: this.view,
                groupMinSize: this.groupMinSize,
                colWidth: this.colWidth,
                endDate: this.endDate,
                classMode: this.classMode,
                subOpen: this.subOpen,
            }).catch(e => {
                console.warn('保存涨停天梯状态失败:', e);
            });
        },

        async init() {
            await this._restoreState();
            this.$watch('days', () => this._saveState());
            this.$watch('conceptSource', () => this._saveState());
            this.$watch('sortMode', () => this._saveState());
            this.$watch('multiK', () => this._saveState());
            this.$watch('view', () => this._saveState());
            this.$watch('groupMinSize', () => this._saveState());
            this.$watch('colWidth', () => this._saveState());
            this.$watch('endDate', () => this._saveState());
            this.$watch('classMode', () => this._saveState());
            this.$watch('subOpen', () => this._saveState());
            this.$watch('hotEntity', () => this._rebuildHotCodes());
            await this.loadMatrix();
        },

        // ---------------- 数据加载 ----------------

        async loadMatrix() {
            this.loading = true;
            try {
                const endParam = this.endDate ? `&end_date=${this.endDate}` : '';
                const res = await App.get(
                    `/api/limit-ladder/matrix?days=${this.days}` +
                    `&concept_source=${this.conceptSource}` +
                    `&mode=${this.mode}&sort_mode=${this.sortMode}&multi_k=${this.multiK}` +
                    `&group_min_size=${this.groupMinSize}` +
                    `${endParam}`
                );
                if (!res.ok) {
                    this.statusText = res.message || '加载失败';
                    this.emptyMessage = res.message || '加载失败';
                    this.hasData = false;
                    return;
                }
                // 列顺序: 最新日期在最左, 向左到右逐渐往回 (后端按升序返回, 这里反转)
                // 板数行固定、概念过滤、主归属聚簇都由后端算好 (rows[].groups[].stocks[])
                this.columns = (res.columns || []).slice().reverse();
                this.hasData = !!res.has_data && this.columns.length > 0;
                this.emptyMessage = res.message || '所选区间内没有涨停记录。';
                this.statusText = this.hasData ? this.rangeText : '';
                // 列数据换了, 悬停主线对应的股票集合要按新数据重建
                this._rebuildHotCodes();
            } catch (e) {
                console.error('加载涨停天梯失败:', e);
                this.statusText = '加载失败';
                this.emptyMessage = '加载失败, 请查看后端日志。';
                this.hasData = false;
            } finally {
                this.loading = false;
            }
        },

        get rangeText() {
            if (!this.columns.length) return '';
            const sorted = this.columns.map(c => c.date).sort();
            return `${sorted[0]} ~ ${sorted[sorted.length - 1]} 共 ${this.columns.length} 个交易日 · 最新在左`;
        },

        setDays(n) { this.days = n; this.loadMatrix(); },
        setConceptSource(s) { this.conceptSource = s; this.loadMatrix(); },
        setSortMode(m) { this.sortMode = m; this.loadMatrix(); },
        setMultiK(k) { this.multiK = k; this.loadMatrix(); },
        setGroupMinSize(n) { this.groupMinSize = n; this.loadMatrix(); },
        setView(v) { this.view = v; },
        setColWidth(w) { this.colWidth = w; },

        // 分类口径整体切换: 概念 <-> 题材 (同一套视图/排序/多归属, 只换分类体系)
        setClassMode(v) {
            if (this.classMode === 'sector') return;
            this.classMode = (v === 'topic' ? 'topic' : 'concept');
            this.mode = this.classMode;
            if (this.mode === 'topic' && this.sortMode !== 'limit_up') {
                this.sortMode = 'limit_up';
            }
            this.subFilter = null;
            this.loadMatrix();
        },
        setSubOpen(open) { this.subOpen = !!open; },

        // 列容器 class (对象形式): 列宽档位 + 分组/父级视图的紧凑样式
        colClass() {
            const cls = {};
            cls['wc' + this.colWidth] = true;
            if (this.view === 'group') cls['v-group'] = true;
            if (this.view === 'entity') cls['v-entity'] = true;
            return cls;
        },

        // 父级块头右侧的数值: 当日涨停家数 / 本块实际股票数 / 最高板 / 排序值
        // 多归属K 下"本块"可能少于"当日", 两个数字都给出, 避免误读成概念只有这么几只
        entityGroupMeta(g) {
            const parts = [];
            if (g.type === 'other' || g.type === 'none') {
                parts.push(g.count + ' 只');
            } else {
                parts.push('当日 ' + g.strength + ' 只', '本块 ' + g.count + ' 只');
            }
            parts.push('最高' + g.highest_board + '板');
            if (g.type === 'concept' && g.members && g.members.length > 1) {
                const subs = g.members.filter(m => m !== g.name);
                if (subs.length) {
                    parts.push('含' + subs.slice(0, 2).join('/') + (subs.length > 2 ? '…' : ''));
                }
            }
            if (g.type !== 'other' && g.type !== 'none') {
                if (this.sortMode === 'limit_up') {
                    parts.push('加权 ' + this.fmt(g.sort_value, 0));
                } else {
                    const label = this.sortMode === 'score' ? '强度' : '综合';
                    parts.push(label + ' ' + this.fmt(g.sort_value, 2));
                }
            }
            return parts.join(' · ');
        },

        // 分区组头右侧的数值: 当日家数 + 当前排序口径的取值
        groupMeta(g) {
            const parts = ['家数 ' + (g.strength ?? 0)];
            if (this.sortMode === 'limit_up') {
                parts.push('加权 ' + this.fmt(g.sort_value, 0));
            } else {
                const label = this.sortMode === 'score' ? '强度' : '综合';
                parts.push(label + ' ' + this.fmt(g.sort_value, 2));
            }
            return parts.join(' · ');
        },

        // 量比热力档: 用方块左侧竖条深浅表示 (精确值在悬停提示与右侧详情里)
        volClass(v) {
            if (v === null || v === undefined || isNaN(v)) return 'vol0';
            const n = Number(v);
            if (n >= 4) return 'vol4';
            if (n >= 2.5) return 'vol3';
            if (n >= 1.5) return 'vol2';
            if (n >= 1) return 'vol1';
            return 'vol0';
        },

        // 方块 class: 必须用"对象"形式返回 (Alpine 的 :class 传数组会被字符串化成 [object Object],
        // 导致 sel / xsel / xent 丢失)。
        // volX = 量比热力档; sel = 你点开的那一天那一次(红); xsel = 同一只股在其它日期(蓝), 便于看晋级链;
        // xent = 属于当前悬停的概念/板块(紫), 便于看"一个主线里当天有哪些涨停股"。
        chipClass(s, date) {
            const cls = {};
            cls[this.volClass(s.volume_ratio)] = true;
            const sameStock = this.selected && this.selected.kind === 'stock' && this.selected.code === s.code;
            if (sameStock && this.selected.date === date) {
                cls.sel = true;
            }
            if (sameStock || this.crossCode === s.code) {
                cls.xsel = true;
            }
            if (this.belongsToHot(s)) {
                cls.xent = true;
            }
            return cls;
        },

        // ---------------- 概念/板块 悬停高亮 ----------------

        // 悬停某个概念/板块: 记录它, 让属于它的股票在整页高亮 (type='none' 是占位分区, 不高亮)
        hoverEntity(kind, name) {
            if (!name || kind === 'none') {
                this.hotEntity = null;
                return;
            }
            this.hotEntity = { kind: kind, name: name };
        },

        // 悬停子题材: 只高亮该题材下属于这个子题材的股票
        hoverSub(topic, sub) {
            if (!sub) {
                this.hotEntity = null;
                return;
            }
            this.hotEntity = { kind: 'sub', name: sub, topic: topic };
        },

        clearEntity() {
            this.hotEntity = null;
        },

        // 悬停主线变化时预计算一次成员代码集合, 避免每个方块都去遍历概念数组
        // (方块数量上百, 原来每次 hover 都要 O(方块 × 概念数) 判断, 会造成明显卡顿)
        _rebuildHotCodes() {
            const h = this.hotEntity;
            if (!h) {
                this.hotCodes = null;
                return;
            }
            const set = new Set();
            for (const col of this.columns) {
                for (const g of (col.entity_groups || [])) {
                    // 题材: 直接取该题材块内的股票 (多归属下同一只股可能出现在多个块)
                    if (h.kind === 'topic') {
                        if (g.type === 'topic' && g.name === h.name) {
                            for (const r of g.rows) for (const s of r.stocks) set.add(s.code);
                        }
                        continue;
                    }
                    // 子题材: 限定在该题材块内, 按后端归并后的子题材桶 (含"其他子题材") 过滤
                    if (h.kind === 'sub') {
                        if (g.type === 'topic' && g.name === h.topic) {
                            for (const r of g.rows) for (const s of r.stocks) {
                                if ((s.sub_bucket || '') === h.name) set.add(s.code);
                            }
                        }
                        continue;
                    }
                    for (const r of g.rows) {
                        for (const s of r.stocks) {
                            if (h.kind === 'sector') {
                                if (s.sector_2 === h.name) set.add(s.code);
                            } else if ((s.clusters || []).indexOf(h.name) >= 0) {
                                set.add(s.code);
                            }
                        }
                    }
                }
            }
            this.hotCodes = set;
        },

        // 该股票是否属于当前悬停的主线 (预计算集合的 O(1) 查询)
        belongsToHot(s) {
            return !!(this.hotCodes && this.hotCodes.has(s.code));
        },

        // 当前悬停的主线是否就是这一个 (用于组头/标签自身的高亮)
        isHotEntity(kind, name) {
            const h = this.hotEntity;
            return !!(h && h.kind === kind && h.name === name);
        },

        // 组头 / 概念标签的 class (对象形式); extra 为基础样式类
        entityTagClass(kind, name, extra) {
            const cls = {};
            if (extra) cls[extra] = true;
            if (this.isHotEntity(kind, name)) cls.hot = true;
            return cls;
        },

        // 子题材索引条: 是否正被悬停 / 对应高亮 class
        isHotSub(topic, name) {
            const h = this.hotEntity;
            return !!(h && h.kind === 'sub' && h.topic === topic && h.name === name);
        },

        subTagClass(topic, name) {
            return { hot: this.isHotSub(topic, name) };
        },

        // 方块悬停提示: 板块 / 全部概念 / 热点簇 / 量比 / 连板 (方块上放不下, 收在这里)
        chipTitle(s) {
            const parts = [];
            if (s.sector_2) parts.push('板块: ' + (s.sector_1 ? s.sector_1 + ' / ' : '') + s.sector_2);
            const cpts = s.concepts || [];
            if (cpts.length) {
                parts.push('概念(' + cpts.length + '): ' +
                    cpts.slice(0, 12).join('、') + (cpts.length > 12 ? ' …' : ''));
            }
            const clusters = s.clusters || [];
            if (clusters.length && clusters.join('|') !== cpts.join('|')) {
                parts.push('热点簇: ' + clusters.join('、'));
            }
            // 题材模式: 题材归属 + 当前所属子题材
            if (this.classMode === 'topic') {
                const tags = s.top_tags || [];
                if (tags.length) parts.push('题材: ' + tags.join('、'));
                if (s.sub_direction) parts.push('子题材: ' + s.sub_direction);
            }
            parts.push('涨幅: ' + this.fmtSign(s.change_pct, 2, '%'));
            if (s.volume_ratio !== null && s.volume_ratio !== undefined) {
                parts.push('量比: ' + s.volume_ratio);
            }
            parts.push('连板: ' + (s.board || 1) + ' 板');
            return parts.join('\n');
        },

        // ---------------- 详情 ----------------

        // 当前点开的股票代码: 让跨列高亮在鼠标移开方块后依然保留 (鼠标只负责临时高亮)
        get selectedCode() {
            return (this.selected && this.selected.kind === 'stock') ? this.selected.code : null;
        },

        get detailTitle() {
            if (!this.selected) return '详情';
            return this.selected.kind === 'stock' ? '个股详情'
                 : (this.selected.kind === 'sector' ? '板块详情'
                    : (this.selected.kind === 'topic' ? '题材详情' : '概念详情'));
        },

        get detailSubtitle() {
            if (!this.selected) return '点击左侧方块或标签';
            return `${this.selected.name} @ ${this.selected.date}`;
        },

        selectStock(stock, date) {
            this.selected = {
                kind: 'stock', code: stock.code, name: stock.name, date: date,
                board: stock.board, change_pct: stock.change_pct,
                volume_ratio: stock.volume_ratio,
                sector_1: stock.sector_1, sector_2: stock.sector_2,
                concepts: stock.concepts || [],
                clusters: stock.clusters || [],
            };
            this.crossCode = stock.code;
            this.loadStockDetail(stock.code, date);
        },

        selectEntity(kind, name, date) {
            if (!name) return;
            this.selected = { kind: kind, name: name, date: date };
            this.loadEntityHistory(kind, name);
        },

        async loadStockDetail(code, date) {
            this.detailLoading = true;
            try {
                const res = await App.get(
                    `/api/dragon-review/stock-detail?code=${encodeURIComponent(code)}&date=${date}`
                );
                if (!res.ok) {
                    App.toast(res.message || '加载个股详情失败', 'warn');
                    return;
                }
                this.stockDetail = res;
                this.$nextTick(() => {
                    this.drawKline(res.quote);
                    setTimeout(() => this.resizeChart('priceChart'), 100);
                });
            } catch (e) {
                console.error('加载个股详情失败:', e);
                App.toast('加载个股详情失败', 'warn');
            } finally {
                this.detailLoading = false;
            }
        },

        async loadEntityHistory(kind, name) {
            this.detailLoading = true;
            this.history = { dates: [], count: [], max_board: [], has_data: false };
            try {
                const res = await App.get(
                    `/api/limit-ladder/entity-history?kind=${kind}` +
                    `&name=${encodeURIComponent(name)}&days=40&concept_source=${this.conceptSource}`
                );
                this.history = res.ok ? res : { dates: [], count: [], max_board: [], has_data: false };
                this.$nextTick(() => {
                    this.drawEntityChart(this.history);
                    setTimeout(() => this.resizeChart('entityChart'), 100);
                });
            } catch (e) {
                console.error('加载主线走势失败:', e);
                App.toast('加载主线走势失败', 'warn');
            } finally {
                this.detailLoading = false;
            }
        },

        // ---------------- 图表 ----------------

        drawEntityChart(h) {
            if (!h || !h.has_data || !h.dates || !h.dates.length) {
                Plotly.purge('entityChart');
                return;
            }
            const dates = h.dates;
            const tickvals = dates.length > 2
                ? [dates[0], dates[Math.floor(dates.length / 2)], dates[dates.length - 1]]
                : dates;
            Plotly.newPlot('entityChart', [
                {
                    x: dates, y: h.count, type: 'bar', name: '涨停家数',
                    marker: { color: 'rgba(59,130,246,0.55)' }, yaxis: 'y'
                },
                {
                    x: dates, y: h.max_board, type: 'scatter', mode: 'lines+markers', name: '最高板',
                    line: { color: '#dc2626', width: 2 }, marker: { size: 5 }, yaxis: 'y2'
                }
            ], {
                autosize: true,
                margin: { t: 24, r: 34, b: 30, l: 34 },
                xaxis: {
                    type: 'category', tickvals: tickvals,
                    ticktext: tickvals.map(d => (d ? d.slice(5) : d)),
                    tickfont: { size: 9 }, showgrid: false
                },
                yaxis: { title: { text: '家数', font: { size: 9 } }, tickfont: { size: 9 }, rangemode: 'tozero' },
                yaxis2: {
                    overlaying: 'y', side: 'right', rangemode: 'tozero',
                    tickfont: { size: 9 }, title: { text: '板', font: { size: 9 } }
                },
                legend: { orientation: 'h', y: 1.14, yref: 'paper', x: 0, xanchor: 'left', font: { size: 9 } },
                bargap: 0.35,
                paper_bgcolor: 'rgba(0,0,0,0)', plot_bgcolor: 'rgba(0,0,0,0)'
            }, { responsive: true, displayModeBar: false });
        },

        drawKline(quote) {
            if (!quote || !quote.ok || !quote.dates || !quote.dates.length) {
                Plotly.purge('priceChart');
                return;
            }
            const n = quote.dates.length;
            const start = Math.max(0, n - 60);
            const dates = quote.dates.slice(start);
            const ohlc = (quote.ohlc || []).slice(start);
            if (!ohlc.length) { Plotly.purge('priceChart'); return; }
            const opens = ohlc.map(x => x[0]);
            const closes = ohlc.map(x => x[1]);
            const lows = ohlc.map(x => x[2]);
            const highs = ohlc.map(x => x[3]);
            const volumes = (quote.volume || []).slice(start);

            const ma = (arr, len) => arr.map((_, i) => {
                if (i < len - 1) return null;
                let s = 0;
                for (let j = i - len + 1; j <= i; j++) s += arr[j];
                return Math.round(s / len * 100) / 100;
            });
            const ma5 = ma(closes, 5);
            const ma10 = ma(closes, 10);

            const tickvals = dates.length > 2
                ? [dates[0], dates[Math.floor(dates.length / 2)], dates[dates.length - 1]]
                : dates;
            const xaxisConfig = {
                type: 'category', tickvals: tickvals,
                ticktext: tickvals.map(d => (d ? d.slice(5) : d)),
                tickangle: 0, tickfont: { size: 9 },
                rangeslider: { visible: false }, showgrid: false
            };

            const traces = [
                {
                    x: dates, open: opens, high: highs, low: lows, close: closes,
                    type: 'candlestick', name: 'K线',
                    increasing: { line: { color: '#ef4444', width: 1 }, fillcolor: '#fecaca' },
                    decreasing: { line: { color: '#22c55e', width: 1 }, fillcolor: '#bbf7d0' },
                    xaxis: 'x2', yaxis: 'y'
                },
                { x: dates, y: ma5, type: 'scatter', mode: 'lines', name: 'MA5',
                  line: { color: '#f59e0b', width: 1.2 }, xaxis: 'x2', yaxis: 'y' },
                { x: dates, y: ma10, type: 'scatter', mode: 'lines', name: 'MA10',
                  line: { color: '#3b82f6', width: 1.2 }, xaxis: 'x2', yaxis: 'y' }
            ];
            if (volumes && volumes.length === dates.length) {
                traces.push({
                    x: dates, y: volumes, type: 'bar', name: '成交量',
                    marker: { color: volumes.map((v, i) =>
                        closes[i] >= opens[i] ? 'rgba(239,68,68,0.5)' : 'rgba(34,197,94,0.5)') },
                    xaxis: 'x', yaxis: 'y2'
                });
            }

            Plotly.newPlot('priceChart', traces, {
                autosize: true,
                margin: { t: 20, r: 16, b: 30, l: 36 },
                xaxis: { ...xaxisConfig, anchor: 'y2', domain: [0, 1] },
                xaxis2: { ...xaxisConfig, anchor: 'y', domain: [0, 1] },
                yaxis: { domain: [0.28, 1], tickfont: { size: 10 }, showgrid: true, gridcolor: 'rgba(0,0,0,0.06)' },
                yaxis2: { domain: [0, 0.22], tickfont: { size: 9 }, showgrid: false },
                legend: { orientation: 'h', y: 1.1, yref: 'paper', x: 0, xanchor: 'left', font: { size: 8 } },
                paper_bgcolor: 'rgba(0,0,0,0)', plot_bgcolor: 'rgba(0,0,0,0)'
            }, { responsive: true, displayModeBar: false });
        },

        resizeChart(elementId) {
            const el = document.getElementById(elementId);
            if (!el) return;
            try { Plotly.Plots.resize(el); } catch (e) { /* 未初始化, 忽略 */ }
        },

        // ---------------- 展示辅助 ----------------

        formatDate(dateStr) {
            if (!dateStr) return '';
            const d = new Date(dateStr);
            return `${d.getMonth() + 1}/${d.getDate()}`;
        },

        // 行标签配色: 6板+(cap) 按高板处理
        levelClass(level, cap) {
            if (cap || level >= 4) return 'high';
            if (level >= 2) return 'mid';
            return 'low';
        },

        fmt(v, digits = 2) {
            if (v === null || v === undefined || isNaN(v)) return '-';
            return Number(v).toFixed(digits);
        },

        fmtSign(v, digits = 2, suffix = '') {
            if (v === null || v === undefined || isNaN(v)) return '-';
            const n = Number(v);
            return (n > 0 ? '+' : '') + n.toFixed(digits) + suffix;
        },

        pnlClass(v) {
            if (v === null || v === undefined || isNaN(v)) return '';
            return Number(v) > 0 ? 'pos' : (Number(v) < 0 ? 'neg' : '');
        }
    };
}
