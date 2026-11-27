/* PA 双版本并排对比（P1 前端 MVP）
 *
 * 独立 Alpine 组件，挂在「对比」tab 内，不改 app.js 的单版本状态机。
 * 数据流：
 *   GET  /api/pa-analysis/profiles          -> 版本与能力矩阵
 *   POST /api/pa-analysis/compare/frame     -> 一次取帧 + compare_id
 *   GET  /api/pa-analysis/compare/stream    -> 双 worker SSE
 *   GET  /api/pa-analysis/compare/{id}      -> 回看（页面暂未用）
 */
function paCompare() {
    const API = '/api/pa-analysis';

    return {
        profiles: [],
        profileA: '616',
        profileB: '624',
        mode: 'compare',
        symbol: '600519.SH',
        timeframe: '1d',
        bars: 100,
        stance: 'balanced',
        asOf: '',
        alignment: 'system',

        loading: false,
        running: false,
        err: '',
        compareId: '',
        frame: null,
        panes: {},
        diff: [],
        metrics: null,
        es: null,
        _syncLock: false,
        _hoverX: null,
        _hoverKey: null,
        _hoverTimer: null,

        // P5-2 批量对比：串行、硬上限、不会自动重试。
        batchSymbols: '',
        batchDates: '',
        batchRows: [],
        batchRunning: false,
        batchStop: false,
        _batchEs: null,
        _batchCancel: null,

        async init() {
            try {
                const res = await fetch(`${API}/profiles`);
                const data = await res.json();
                this.profiles = Array.isArray(data.profiles) ? data.profiles : [];
            } catch (e) {
                this.profiles = [
                    { id: '616', label: '6.16 稳但机会少', capabilities: { native_prompt_set: '6.16' } },
                    { id: '624', label: '6.24 激进但机会多', capabilities: { native_prompt_set: '6.24' } },
                ];
            }
            const ids = this.profiles.map(p => p.id);
            this.profileA = ids.includes('616') ? '616' : (ids[0] || '624');
            this.profileB = ids.includes('624') ? '624' : (ids[1] || this.profileA);
            this.ensurePanes();
            // 口径/模式/标的/周期变化时清掉上一轮结果，避免把旧图当新结果。
            for (const expr of ['mode', 'profileA', 'profileB', 'symbol', 'timeframe', 'asOf', 'alignment']) {
                this.$watch(expr, () => this.resetCompare());
            }
        },

        resetCompare() {
            if (this.running || this.batchRunning) return;
            this.closeStream();
            // 换标的后旧图还在画布上（panes 清空但 Plotly 没 purge），会被当成新结果
            const els = document.querySelectorAll('.pa-compare-chart');
            els.forEach((el) => {
                if (el && el.data && window.Plotly) window.Plotly.purge(el);
            });
            this.compareId = '';
            this.frame = null;
            this.diff = [];
            this.metrics = null;
            this.err = '';
            this.panes = {};
            this.ensurePanes();
        },

        ensurePanes() {
            for (const pid of this.activeProfiles) {
                if (!this.panes[pid]) {
                    this.panes[pid] = { view: null, text: '', events: [], status: '待运行', error: '' };
                }
            }
        },

        get activeProfiles() {
            const list = this.mode === 'compare' ? [this.profileA, this.profileB] : [this.profileA];
            return list.filter((pid, i) => pid && list.indexOf(pid) === i);
        },

        get canRun() {
            return !this.running && !this.loading && this.symbol.trim()
                && !(this.mode === 'compare' && this.profileA === this.profileB);
        },

        get reportUrl() {
            return this.compareId
                ? `${API}/compare/${encodeURIComponent(this.compareId)}/report`
                : '#';
        },

        reportUrlFor(compareId) {
            return compareId
                ? `${API}/compare/${encodeURIComponent(compareId)}/report`
                : '#';
        },

        get batchSymbolList() {
            return [...new Set(String(this.batchSymbols || '')
                .split(/[\s,;，、]+/).map(s => s.trim()).filter(Boolean))];
        },

        get batchDateList() {
            return [...new Set(String(this.batchDates || '')
                .split(/[\s,;，、]+/).map(s => s.trim()).filter(Boolean))];
        },

        get batchTooLarge() {
            return this.batchSymbolList.length > 3
                || this.batchDateList.length > 2
                || this.batchSymbolList.length * Math.max(1, this.batchDateList.length) > 4;
        },

        get batchItems() {
            if (this.batchTooLarge) return [];
            const dates = this.batchDateList.length ? this.batchDateList : [''];
            const out = [];
            for (const symbol of this.batchSymbolList) {
                for (const asOf of dates) out.push({ symbol, asOf });
            }
            return out;
        },

        get batchCalls() {
            return this.batchItems.length * this.activeProfiles.length;
        },

        get batchTotalUsage() {
            return this.batchRows.reduce((sum, row) => sum + (Number(row.usage) || 0), 0);
        },

        profileLabel(pid) {
            const p = this.profiles.find(x => x.id === pid);
            return p ? p.label : pid;
        },

        profileCaps(pid) {
            const p = this.profiles.find(x => x.id === pid);
            return (p && p.capabilities) || {};
        },

        paneMetric(pid) {
            return (this.metrics && this.metrics.panes && this.metrics.panes[pid]) || null;
        },

        pane(pid) {
            if (!this.panes[pid]) {
                this.panes[pid] = { view: null, text: '', events: [], status: '待运行', error: '' };
            }
            return this.panes[pid];
        },

        key(pid) {
            return String(pid).replace(/[^0-9A-Za-z_-]/g, '_');
        },

        fmtVal(v) {
            if (v === null || v === undefined || v === '') return '—';
            if (typeof v === 'object') return JSON.stringify(v);
            return String(v);
        },

        fmtNum(v) {
            if (v === null || v === undefined || v === '') return '—';
            const n = Number(v);
            return Number.isFinite(n) ? n.toFixed(2) : String(v);
        },

        fmtInt(v) {
            if (v === null || v === undefined || v === '') return '0';
            const n = Number(v);
            return Number.isFinite(n) ? Math.round(n).toLocaleString('en-US') : String(v);
        },

        fmtTime(ms) {
            return window.PAChart ? window.PAChart.fmtTime(ms, this.timeframe) : '';
        },

        async run() {
            if (!this.canRun) return;
            this.err = '';
            this.running = true;
            this.loading = true;
            this.diff = [];
            this.metrics = null;
            this.compareId = '';
            this.frame = null;
            this.panes = {};
            this.ensurePanes();
            for (const pid of this.activeProfiles) {
                this.panes[pid] = { view: null, text: '', events: [], status: '取帧中…', error: '' };
            }
            this.closeStream();
            try {
                const res = await fetch(`${API}/compare/frame`, {
                    method: 'POST',
                    headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify({
                        symbol: this.symbol.trim(),
                        timeframe: this.timeframe,
                        bars: Number(this.bars) || 100,
                        stance: this.stance,
                        as_of: (this.asOf || '').trim(),
                        profiles: this.activeProfiles,
                        alignment: this.alignment,
                    }),
                });
                const data = await res.json().catch(() => ({}));
                if (!res.ok || !data.ok) {
                    throw new Error(data.error || `取帧失败（HTTP ${res.status}）`);
                }
                this.compareId = data.compare_id || '';
                this.asOf = data.as_of || this.asOf;
                this.frame = data.frame || null;
                for (const pid of this.activeProfiles) {
                    this.pane(pid).status = '等待 worker…';
                }
                this.$nextTick(() => this.drawAll());
                this.openStream();
            } catch (e) {
                this.err = e && e.message ? e.message : String(e);
                this.running = false;
                for (const pid of this.activeProfiles) this.pane(pid).status = '失败';
            } finally {
                this.loading = false;
            }
        },

        openStream() {
            if (!this.compareId) return;
            const es = new EventSource(`${API}/compare/stream?compare_id=${encodeURIComponent(this.compareId)}`);
            this.es = es;
            const names = ['start', 'profile', 'reasoning', 'content', 'event', 'result', 'error', 'done'];
            for (const name of names) {
                es.addEventListener(name, (ev) => {
                    let data = {};
                    try { data = JSON.parse(ev.data || '{}'); } catch (e) { data = {}; }
                    this.onEvent(name, data);
                });
            }
            es.onerror = () => {
                // 断流后不把 running 落回 false，面板会一直显示「运行中」，按钮也点不动
                if (this.running) {
                    this.err = this.err || 'SSE 连接中断；可重试或查看服务端日志。';
                    this.running = false;
                    this.closeStream();
                }
            };
        },

        closeStream() {
            if (this.es) {
                this.es.close();
                this.es = null;
            }
        },

        stop() {
            this.closeStream();
            this.running = false;
            for (const pid of this.activeProfiles) {
                if (this.pane(pid).status !== '完成') this.pane(pid).status = '已停止';
            }
        },

        // P5-2：批量对比按“一个组合跑完再跑下一个”串行执行。
        // 硬上限 3 标的 × 2 日期 / 4 组合；单项失败即停，避免无意义烧 token。
        async startBatch() {
            if (this.batchRunning) return;
            const items = this.batchItems;
            if (!items.length) {
                this.err = this.batchTooLarge
                    ? '批量超限：最多 3 个标的 × 2 个日期，合计 4 个组合。'
                    : '请先填写批量标的。';
                return;
            }
            if (!this.activeProfiles.length) {
                this.err = '请先选择版本。';
                return;
            }
            if (this.mode === 'compare' && this.profileA === this.profileB) {
                this.err = '双版本模式需要选择两个不同版本。';
                return;
            }
            const profiles = [...this.activeProfiles];
            this.err = '';
            this.batchStop = false;
            this.batchRunning = true;
            this.batchRows = items.map((item, index) => ({
                index: index + 1,
                symbol: item.symbol,
                asOf: item.asOf,
                status: '待运行',
                compareId: '',
                error: '',
                metrics: null,
                usage: 0,
            }));
            for (const row of this.batchRows) {
                if (this.batchStop) {
                    if (row.status === '待运行') row.status = '已停止';
                    continue;
                }
                row.status = '取帧…';
                try {
                    const done = await this._batchOne(row, profiles);
                    const status = String(done.status || (done.ok ? 'done' : 'failed'));
                    row.compareId = done.compare_id || row.compareId;
                    row.metrics = done.metrics || null;
                    row.usage = this._batchUsage(done.results);
                    if (status === 'done' && done.ok !== false) {
                        row.status = '完成';
                        continue;
                    }
                    row.status = status === 'partial' ? '部分完成' : '失败';
                    const errs = done.errors && typeof done.errors === 'object'
                        ? Object.values(done.errors).filter(Boolean).join('；')
                        : '';
                    row.error = errs || `对比状态：${status}`;
                } catch (e) {
                    row.status = this.batchStop ? '已停止' : '失败';
                    row.error = e && e.message ? e.message : String(e);
                    if (this.batchStop) {
                        for (const rest of this.batchRows) {
                            if (rest.status === '待运行') rest.status = '已停止';
                        }
                    }
                }
                // 单项失败/部分完成即停，不继续烧 token。
                break;
            }
            this.batchRunning = false;
            this._batchEs = null;
            this._batchCancel = null;
        },

        stopBatch() {
            this.batchStop = true;
            if (this._batchCancel) this._batchCancel();
            if (this._batchEs) this._batchEs.close();
        },

        async _batchOne(row, profiles) {
            const res = await fetch(`${API}/compare/frame`, {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({
                    symbol: row.symbol,
                    timeframe: this.timeframe,
                    bars: Number(this.bars) || 100,
                    stance: this.stance,
                    as_of: row.asOf || '',
                    profiles,
                    alignment: this.alignment,
                }),
            });
            const data = await res.json().catch(() => ({}));
            if (!res.ok || !data.ok) {
                throw new Error(data.error || `取帧失败（HTTP ${res.status}）`);
            }
            row.compareId = data.compare_id || '';
            return await new Promise((resolve, reject) => {
                let settled = false;
                let timer = null;
                const finish = (fn, arg) => {
                    if (settled) return;
                    settled = true;
                    if (timer) clearTimeout(timer);
                    if (this._batchEs) {
                        this._batchEs.close();
                        this._batchEs = null;
                    }
                    fn(arg);
                };
                const es = new EventSource(`${API}/compare/stream?compare_id=${encodeURIComponent(row.compareId)}`);
                this._batchEs = es;
                this._batchCancel = () => finish(reject, new Error('已停止'));
                timer = setTimeout(() => finish(reject, new Error('批量单项超时（15 分钟）')), 15 * 60 * 1000);
                es.addEventListener('done', (ev) => {
                    let done = {};
                    try { done = JSON.parse(ev.data || '{}'); } catch (e) { done = {}; }
                    finish(resolve, done);
                });
                es.addEventListener('error', (ev) => {
                    let payload = {};
                    try { payload = JSON.parse(ev.data || '{}'); } catch (e) { payload = {}; }
                    if (payload.message) finish(reject, new Error(payload.message));
                });
                es.onerror = () => {
                    setTimeout(() => {
                        if (!settled) finish(reject, new Error('SSE 连接中断'));
                    }, 800);
                };
            });
        },

        _batchUsage(results) {
            if (!results || typeof results !== 'object') return 0;
            return Object.values(results).reduce((sum, view) => {
                const usage = (view && view.usage) || {};
                const total = usage.total ?? usage.total_tokens ?? 0;
                return sum + (Number(total) || 0);
            }, 0);
        },

        onEvent(name, data) {
            if (name === 'start') {
                this.running = true;
                if (data.as_of) this.asOf = data.as_of;
                if (data.alignment) this.alignment = data.alignment;
                return;
            }
            if (name === 'profile') {
                const pid = data.profile;
                if (!pid) return;
                const p = this.pane(pid);
                p.status = data.phase === 'done' ? (data.ok ? '完成' : '失败') : '运行中…';
                return;
            }
            if (name === 'result') {
                const pid = data.profile;
                if (!pid) return;
                const p = this.pane(pid);
                p.view = data.view || null;
                p.status = '完成';
                this.$nextTick(() => this.drawPane(pid));
                return;
            }
            if (name === 'error') {
                const pid = data.profile;
                if (!pid) {
                    this.err = data.message || '对比失败';
                    return;
                }
                const p = this.pane(pid);
                p.error = data.message || 'worker 失败';
                p.status = '失败';
                return;
            }
            if (name === 'done') {
                this.running = false;
                this.loading = false;
                this.closeStream();
                // 页面只展示“不同/缺失”，same 留在报告与 metrics 里。
                this.diff = Array.isArray(data.diff)
                    ? data.diff.filter(d => d && d.kind !== 'same')
                    : [];
                this.metrics = data.metrics || null;
                if (data.errors && typeof data.errors === 'object') {
                    for (const pid of Object.keys(data.errors)) {
                        this.pane(pid).error = data.errors[pid] || this.pane(pid).error;
                    }
                }
                if (data.results) {
                    for (const pid of Object.keys(data.results)) {
                        this.pane(pid).view = data.results[pid];
                        this.pane(pid).status = '完成';
                    }
                }
                this.$nextTick(() => this.drawAll());
                return;
            }
            // reasoning / content / event
            const pid = data.profile;
            if (!pid) return;
            const p = this.pane(pid);
            if (name === 'event') {
                p.events.push(data.label || data.name || '');
                if (p.events.length > 60) p.events.shift();
                return;
            }
            const text = String(data.text || '');
            if (text) {
                p.text += text;
                if (p.text.length > 24000) p.text = p.text.slice(-20000);
            }
        },

        drawAll() {
            for (const pid of this.activeProfiles) this.drawPane(pid);
        },

        drawPane(pid) {
            if (!this.frame || !window.Plotly) return;
            const el = document.getElementById(`pa-cmp-chart-${this.key(pid)}`);
            if (!el) return;
            const bars = (this.frame.bars || []).slice().reverse();
            if (!bars.length) return;
            const view = this.pane(pid).view || {};
            const ema = ((this.frame.indicators && this.frame.indicators.ema20) || []).slice().reverse();
            const candles = bars.map((b, i) => ({
                x: this.fmtTime(b.ts_open), seq: b.seq,
                open: b.open, high: b.high, low: b.low, close: b.close,
                ema20: ema[i], closed: b.closed,
            }));
            const built = window.PAChart.build(candles, view, {
                height: 320,
                margin: { l: 44, r: 12, t: 10, b: 26 },
                nticks: 8, tickangle: -30, tickfont: { size: 9 },
                transparent: true, gridcolor: '#eef1f5',
            });
            if (!built) return;
            Plotly.react(el, built.traces, built.layout, { displayModeBar: false, responsive: true });
            // 保存基础 shapes/annotations：hover 十字线不能把 S/R、决策线、序号注释覆盖掉。
            el._paBaseShapes = (built.layout.shapes || []).map((s) => ({ ...s }));
            el._paBaseAnnotations = (built.layout.annotations || []).map((a) => ({ ...a }));
            this._bindChart(pid);
        },

        // P4-2：双图共享缩放 + 共享十字光标。
        // 只同步用户手势产生的 x/y range；形状（十字线）更新不参与同步，避免回环。
        _chartEl(pid) {
            return document.getElementById(`pa-cmp-chart-${this.key(pid)}`);
        },

        _bindChart(pid) {
            const el = this._chartEl(pid);
            if (!el || !el.on || el._paSyncBound) return;
            el._paSyncBound = true;
            el.on('plotly_relayout', (ev) => this._onChartRelayout(pid, ev || {}));
            el.on('plotly_hover', (ev) => this._onChartHover(pid, ev || {}));
            el.on('plotly_unhover', () => this._scheduleClearHover());
        },

        _onChartRelayout(pid, ev) {
            if (this._syncLock) return;
            const x0 = ev['xaxis.range[0]'];
            const x1 = ev['xaxis.range[1]'];
            const y0 = ev['yaxis.range[0]'];
            const y1 = ev['yaxis.range[1]'];
            const xArr = Array.isArray(ev['xaxis.range']) ? ev['xaxis.range']
                : (x0 !== undefined && x1 !== undefined ? [x0, x1] : null);
            const yArr = Array.isArray(ev['yaxis.range']) ? ev['yaxis.range']
                : (y0 !== undefined && y1 !== undefined ? [y0, y1] : null);
            const xAuto = ev['xaxis.autorange'] === true;
            const yAuto = ev['yaxis.autorange'] === true;
            if (!xAuto && !xArr && !yAuto && !yArr) return;

            this._syncLock = true;
            for (const other of this.activeProfiles) {
                if (other === pid) continue;
                const el = this._chartEl(other);
                if (!el || !window.Plotly) continue;
                const upd = {};
                if (xAuto) upd['xaxis.autorange'] = true;
                else if (xArr) upd['xaxis.range'] = xArr;
                if (yAuto) upd['yaxis.autorange'] = true;
                else if (yArr) upd['yaxis.range'] = yArr;
                if (Object.keys(upd).length) Plotly.relayout(el, upd);
            }
            setTimeout(() => { this._syncLock = false; }, 120);
        },

        _onChartHover(pid, ev) {
            const pts = ev.points || [];
            const pt = pts.length ? pts[0] : null;
            const x = pt ? pt.x : undefined;
            if (x === undefined || x === null) return;
            const price = pt ? Number(pt.y) : NaN;
            const y = Number.isFinite(price) ? price : null;
            const key = `${x}|${y === null ? '' : y}`;
            if (key === this._hoverKey) return;
            this._hoverKey = key;
            this._hoverX = x;
            if (this._hoverTimer) {
                clearTimeout(this._hoverTimer);
                this._hoverTimer = null;
            }
            const shape = {
                type: 'line', x0: x, x1: x, y0: 0, y1: 1, yref: 'paper',
                line: { color: '#94a3b8', width: 1, dash: 'dot' },
            };
            const label = y === null ? null : {
                x, y, xref: 'x', yref: 'y',
                text: this.fmtNum(y),
                showarrow: false,
                xanchor: 'left', yanchor: 'bottom', xshift: 4,
                bgcolor: '#111827', bordercolor: '#111827', borderpad: 3,
                font: { color: '#ffffff', size: 10 },
                opacity: 0.95,
            };
            for (const other of this.activeProfiles) {
                const el = this._chartEl(other);
                if (!el || !window.Plotly) continue;
                const baseShapes = el._paBaseShapes || [];
                const baseAnnotations = el._paBaseAnnotations || [];
                const upd = { shapes: [...baseShapes, shape] };
                upd.annotations = label ? [...baseAnnotations, label] : baseAnnotations;
                Plotly.relayout(el, upd);
            }
        },

        _scheduleClearHover() {
            if (this._hoverTimer) clearTimeout(this._hoverTimer);
            this._hoverTimer = setTimeout(() => {
                this._hoverTimer = null;
                this._hoverX = null;
                this._hoverKey = null;
                for (const pid of this.activeProfiles) {
                    const el = this._chartEl(pid);
                    if (!el || !window.Plotly) continue;
                    Plotly.relayout(el, {
                        shapes: el._paBaseShapes || [],
                        annotations: el._paBaseAnnotations || [],
                    });
                }
            }, 80);
        },
    };
}
