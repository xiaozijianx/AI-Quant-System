// 共享图表语法：主图与对比页只负责提供数据，不再各自维护一份 Plotly 逻辑。
// 依赖全局 Plotly；candles 统一为
//   {x, seq, open, high, low, close, volume, ema20, closed, status}
// status ∈ 停牌 / 涨停 / 跌停 / 一字涨停 / 一字跌停 / 空串（与提示词「状态」列同源）。
(function () {
    'use strict';

    function fmtTime(ms, timeframe) {
        const t = new Date(Number(ms));
        if (!Number.isFinite(t.getTime())) return '';
        if (!timeframe || timeframe === '1d') return t.toISOString().slice(0, 10);
        const mm = String(t.getUTCMonth() + 1).padStart(2, '0');
        const dd = String(t.getUTCDate()).padStart(2, '0');
        const hh = String(t.getUTCHours()).padStart(2, '0');
        const mi = String(t.getUTCMinutes()).padStart(2, '0');
        return `${mm}-${dd} ${hh}:${mi}`;
    }

    function asArray(raw) {
        if (raw === null || raw === undefined) return [];
        return Array.isArray(raw) ? raw : [raw];
    }

    function parseLevel(raw) {
        if (raw === null || raw === undefined || raw === '') return null;
        const positive = (v) => {
            const n = num(v);
            return n !== null && n > 0 ? n : null;
        };
        const span = (low, high, label) => ({
            low,
            high,
            mid: (low + high) / 2,
            label: label || (low === high ? low.toFixed(2) : `${low.toFixed(2)} ~ ${high.toFixed(2)}`),
        });
        // 模型偶尔把结构位写成 {low,high} / {price} / [low,high]：按对象取数，
        // 不能进下面 replace 正则，否则会被拼成 0 或 265268。
        if (typeof raw === 'object') {
            const pairs = [];
            asArray(raw).forEach((item) => {
                if (item && typeof item === 'object') {
                    const low = positive(item.low !== undefined ? item.low : item.min);
                    const high = positive(item.high !== undefined ? item.high : item.max);
                    const mid = positive(item.price !== undefined ? item.price : item.value);
                    if (low !== null && high !== null) pairs.push([Math.min(low, high), Math.max(low, high)]);
                    else if (mid !== null) pairs.push([mid, mid]);
                    return;
                }
                const one = positive(item);
                if (one !== null) pairs.push([one, one]);
            });
            if (!pairs.length) return null;
            return span(
                Math.min(...pairs.map((p) => p[0])),
                Math.max(...pairs.map((p) => p[1]))
            );
        }
        const text = String(raw).trim();
        const m = text.match(/(\d+(?:\.\d+)?)\s*[-~至]\s*(\d+(?:\.\d+)?)/);
        if (m) {
            const a = Number(m[1]);
            const b = Number(m[2]);
            if (!(a > 0) || !(b > 0)) return null;
            return span(Math.min(a, b), Math.max(a, b), text);
        }
        // 单个数字必须锚定：原来的「剥掉非数字字符」会把 "12.3.4"、"停牌" 变成 0，
        // 于是价目栏出现「入场 0.00」，pickLevel 还会把多个脏值当作同一价位。
        const single = text.match(/^-?\d+(?:\.\d+)?$/);
        const v = single ? Number(single[0]) : positive(text.match(/-?\d+(?:\.\d+)?/)?.[0]);
        return v !== null && v > 0 ? span(v, v, text) : null;
    }

    function num(v) {
        if (v === null || v === undefined || v === '') return null;
        const n = Number(v);
        return Number.isFinite(n) ? n : null;
    }

    /** 成交量：手/股数字太大，压成 万 / 亿，避免悬停框被撑破。 */
    function fmtVol(v) {
        const n = num(v);
        if (n === null) return '--';
        if (n >= 1e8) return (n / 1e8).toFixed(2) + '亿';
        if (n >= 1e4) return (n / 1e4).toFixed(1) + '万';
        return String(Math.round(n));
    }

    function fmtPct(v) {
        const n = num(v);
        if (n === null) return '--';
        return (n > 0 ? '+' : '') + n.toFixed(2) + '%';
    }

    /**
     * @param {Array} candles  旧→新的 K 线
     * @param {Object|null} result  分析结论（画支撑/阻力/入场/止损）
     * @param {Object} options  height / nticks / tickangle / showVolume
     */
    function build(candles, result, options) {
        const opts = options || {};
        const rows = Array.isArray(candles) ? candles : [];
        if (!rows.length) return null;
        const x = rows.map((c) => c.x);
        const ema = rows.map((c) => num(c.ema20));
        const hasEma = ema.some((v) => v !== null);

        // 涨跌幅按「上一根收盘」现算：日线就是涨跌幅，分钟线是本根内变动。
        const pct = rows.map((c, i) => {
            if (i === 0) return null;
            const prev = num(rows[i - 1].close);
            const cur = num(c.close);
            if (!prev || cur === null) return null;
            return (cur / prev - 1) * 100;
        });
        const status = rows.map((c) => String(c.status || ''));

        const traces = [{
            type: 'candlestick',
            name: 'K 线',
            x,
            open: rows.map((c) => c.open),
            high: rows.map((c) => c.high),
            low: rows.map((c) => c.low),
            close: rows.map((c) => c.close),
            // customdata: [序号, 涨跌幅, 成交量, 状态]
            customdata: rows.map((c, i) => [c.seq, fmtPct(pct[i]), fmtVol(c.volume), status[i]]),
            increasing: { line: { color: '#e11d48', width: 1 }, fillcolor: '#e11d48' },
            decreasing: { line: { color: '#059669', width: 1 }, fillcolor: '#059669' },
            hovertemplate: '第 %{customdata[0]} 根 · %{x}<br>'
                + '开 %{open}　高 %{high}<br>'
                + '低 %{low}　收 %{close}<br>'
                + '涨跌 %{customdata[1]}　量 %{customdata[2]}<br>'
                + '%{customdata[3]}<extra></extra>',
        }];
        if (hasEma) {
            traces.push({
                type: 'scatter', mode: 'lines', name: 'EMA20', x,
                y: ema,
                line: { color: '#f59e0b', width: 1.4 }, hoverinfo: 'skip',
            });
        }

        // 成交量副图（A 股必看）：与主图共用 x 轴，颜色跟涨跌一致。
        const volumes = rows.map((c) => num(c.volume));
        const hasVolume = (opts.showVolume !== false) && volumes.some((v) => v !== null && v > 0);
        if (hasVolume) {
            traces.push({
                type: 'bar',
                name: '成交量',
                x,
                y: volumes,
                yaxis: 'y2',
                marker: {
                    color: rows.map((c) => (num(c.close) >= num(c.open) ? 'rgba(225,29,72,0.45)' : 'rgba(5,150,105,0.45)')),
                    line: { width: 0 },
                },
                hoverinfo: 'skip',
            });
        }

        const unclosed = rows
            .map((c, i) => (c.closed === false ? { x: x[i], y: c.close, seq: c.seq } : null))
            .filter(Boolean);
        if (unclosed.length) {
            traces.push({
                type: 'scatter', mode: 'markers+text', name: '未收盘',
                x: unclosed.map((u) => u.x), y: unclosed.map((u) => u.y),
                text: unclosed.map(() => '未收盘'), textposition: 'top center',
                textfont: { size: 9, color: '#64748b' },
                customdata: unclosed.map((u) => [u.seq]),
                marker: {
                    symbol: 'circle-open', size: 11, color: '#64748b',
                    line: { width: 1.5, color: '#64748b' },
                },
                hovertemplate: '第 %{customdata[0]} 根<br>未收盘<br>收 %{y}<extra></extra>',
            });
        }

        // 状态标记：涨停/跌停/一字板/停牌。
        // 停牌补行 O=H=L=C 几何上就是一根十字星，只靠蜡烛图必然被误读成「窄幅整理」，
        // 所以这里给独立标记；一字板额外标「一」，因为它在图上和十字星几乎一样。
        const mark = { up: [], down: [], halt: [] };
        rows.forEach((c, i) => {
            const s = status[i];
            if (!s) return;
            const high = num(c.high);
            const low = num(c.low);
            if (s === '停牌') {
                // 停牌补行的 close 可能缺：y=0 会进 autorange，把整个价格轴拽到 0
                const close = num(c.close);
                if (close !== null) mark.halt.push({ x: x[i], y: close, i });
            } else if (s.indexOf('涨停') >= 0 && high !== null) {
                mark.up.push({ x: x[i], y: high, one: s === '一字涨停', i });
            } else if (s.indexOf('跌停') >= 0 && low !== null) {
                mark.down.push({ x: x[i], y: low, one: s === '一字跌停', i });
            }
        });
        // 500 根时一根约 1.5px，20 连板会挤成一条色带、标记互相盖住；
        // 连续的同类状态合并成一个标记，用「×N」说明持续几根（i 是行号，天然有序）。
        const collapseRuns = (items) => {
            const out = [];
            items.forEach((m) => {
                const last = out[out.length - 1];
                if (last && m.i === last.iEnd + 1) {
                    last.iEnd = m.i;
                    last.run += 1;
                    return;
                }
                out.push({ ...m, iEnd: m.i, run: 1 });
            });
            return out;
        };
        const pushMarks = (items, symbol, color, pos, withText) => {
            const merged = collapseRuns(items);
            if (!merged.length) return;
            const offset = pos === 'top' ? 1.004 : 0.996;
            traces.push({
                type: 'scatter', mode: withText ? 'markers+text' : 'markers', name: '状态',
                x: merged.map((m) => m.x),
                y: merged.map((m) => m.y * offset),
                text: merged.map((m) => {
                    if (!withText) return '';
                    const tag = m.one ? '一' : '';
                    return m.run > 1 ? `${tag}×${m.run}` : tag;
                }),
                textposition: pos === 'top' ? 'top center' : 'bottom center',
                textfont: { size: 9, color },
                marker: { symbol, size: 8, color, line: { width: 0 } },
                hoverinfo: 'skip',
            });
        };
        pushMarks(mark.up, 'triangle-up', '#be123c', 'top', true);
        pushMarks(mark.down, 'triangle-down', '#047857', 'bottom', true);
        pushMarks(mark.halt, 'square', '#94a3b8', 'top', false);

        const shapes = [];
        const annotations = [];
        // 标签分两栏、按价位排序后竖向错开：入场/止损/TP 常常挤在 3% 的区间里，
        // 直接按 y 画会叠成一坨看不清（颜色区分线，错开保证可读）
        const leftLabels = [];
        const rightLabels = [];
        // 刻度自适应：根数越多刻度越稀，标签越长越倾斜，避免 100 根时日期挤成一团
        const barCount = candles.length;
        // 一条 "2026-08-03" 约占 70px：反倒是根数少的时候刻度容易挤，按根数分档取 5~8 个
        const autoTicks = barCount <= 30 ? 5 : barCount <= 60 ? 7 : barCount <= 120 ? 8 : 6;
        const autoAngle = barCount > 15 ? -30 : 0;
        const s1 = (result && result.stage1) || {};
        const s2 = (result && result.stage2) || {};
        // 与结论区联动：点某个价位/某根 K 线时只把命中的那条画粗、标亮
        const hi = opts.highlight || null;
        const hiMid = (() => {
            if (!hi || hi.kind === 'bar') return null;
            const lv = parseLevel(hi.value);
            return lv ? lv.mid : null;
        })();
        const matchesHi = (kind, mid) => {
            if (!hi || hi.kind !== kind || hiMid === null) return false;
            return Math.abs(hiMid - mid) < Math.max(0.006, Math.abs(mid) * 0.0005);
        };

        const addStructure = (raw, kind, idx) => {
            const lv = parseLevel(raw);
            if (!lv) return;
            const hot = matchesHi(kind, lv.mid);
            const color = kind === 'support' ? '#16a34a' : '#dc2626';
            const fill = kind === 'support' ? 'rgba(22,163,74,0.10)' : 'rgba(220,38,38,0.10)';
            const base = kind === 'support' ? '支撑' : '阻力';
            const label = idx === 0 ? base : `${base}${idx + 1}`;
            if (lv.high > lv.low) {
                shapes.push({
                    type: 'rect', xref: 'paper', x0: 0, x1: 1, y0: lv.low, y1: lv.high,
                    fillcolor: hot ? (kind === 'support' ? 'rgba(22,163,74,0.22)' : 'rgba(220,38,38,0.22)') : fill,
                    line: { color, width: hot ? 2 : 0.8, dash: 'dot' }, layer: 'below',
                });
            } else {
                shapes.push({
                    type: 'line', xref: 'paper', x0: 0, x1: 1, y0: lv.mid, y1: lv.mid,
                    line: { color, width: hot ? 3 : 1, dash: 'dot' },
                });
            }
            leftLabels.push({ y: lv.mid, text: `${label} ${lv.label}`, color, hot });
        };
        // 旧记录/616 版本可能把 levels 写成单个字符串而不是数组，
        // 直接 .slice().forEach() 会抛 TypeError 把整张图打断（只剩旧帧）。
        asArray(s1.support_levels).slice(0, 3).forEach((lv, i) => addStructure(lv, 'support', i));
        asArray(s1.resistance_levels).slice(0, 3).forEach((lv, i) => addStructure(lv, 'resistance', i));

        const addLine = (price, color, label, key) => {
            if (price === null || price === undefined || price === '') return;
            const n = Number(price);
            if (!Number.isFinite(n)) return;
            const hot = matchesHi(key, n);
            shapes.push({
                type: 'line', xref: 'paper', x0: 0, x1: 1, y0: n, y1: n,
                line: { color, width: hot ? 3 : 1, dash: 'dot' },
            });
            rightLabels.push({ y: n, text: `${label} ${n.toFixed(2)}`, color, hot });
        };
        addLine(s2.entry_price, '#2563eb', '入场', 'entry');
        addLine(s2.stop_loss_price, '#dc2626', '止损', 'stop');
        addLine(s2.take_profit_price, '#059669', 'TP1', 'tp1');
        addLine(s2.take_profit_price_2, '#047857', 'TP2', 'tp2');

        // 点某根 K 线时给它套一个圈，避免在 100 根里找「第几根」靠数
        if (hi && hi.barSeq !== null && hi.barSeq !== undefined) {
            const hit = rows.findIndex((c) => Number(c.seq) === Number(hi.barSeq));
            if (hit >= 0) {
                traces.push({
                    type: 'scatter', mode: 'markers', name: '选中',
                    x: [x[hit]], y: [num(rows[hit].high) !== null ? num(rows[hit].high) * 1.012 : num(rows[hit].close)],
                    marker: { symbol: 'circle-open', size: 18, color: '#2563eb', line: { width: 2 } },
                    hoverinfo: 'skip', showlegend: false,
                });
                annotations.push({
                    x: x[hit], y: num(rows[hit].high) !== null ? num(rows[hit].high) * 1.012 : num(rows[hit].close),
                    xanchor: 'center', yanchor: 'bottom',
                    text: `#${rows[hit].seq}`, showarrow: false,
                    font: { size: 11, color: '#ffffff' },
                    bgcolor: '#2563eb', borderpad: 3,
                });
            }
        }

        // 价位挤在一起时，标签画在各自的价位上必然叠成一坨（入场/止损/TP 常在 3% 内）。
        // 改成两侧的「价目栏」：按价格从高到低等距排，颜色对得上线，看图只认颜色与数字。
        const emitLabels = (items, side) => {
            const list = items.slice().sort((a, b) => b.y - a.y);
            const n = list.length;
            const stepPx = 18;
            const half = ((n - 1) * stepPx) / 2;
            // 有成交量副图时价格区只占上方 72%，价目栏要落在价格区自己的中线上
            const ladderY = hasVolume ? 0.28 + 0.72 / 2 : 0.5;
            list.forEach((it, i) => {
                annotations.push({
                    // yref 必须显式写 paper：只写 xref 时 y 会被当成价格坐标，把 y 轴拉到 0 附近
                    xref: 'paper', yref: 'paper',
                    x: side === 'left' ? 0 : 1,
                    xanchor: side === 'left' ? 'right' : 'left',
                    xshift: side === 'left' ? -6 : 6,
                    y: ladderY,
                    yanchor: 'middle',
                    yshift: half - i * stepPx,
                    text: it.text, showarrow: false,
                    font: { size: it.hot ? 11 : 10, color: it.hot ? '#ffffff' : it.color },
                    bgcolor: it.hot ? it.color : 'rgba(255,255,255,0.85)',
                    borderpad: 2,
                });
            });
        };
        emitLabels(leftLabels, 'left');
        emitLabels(rightLabels, 'right');

        const step = rows.length > 60 ? 10 : 5;
        rows.forEach((c, i) => {
            const seq = Number(c.seq);
            if (!Number.isFinite(seq) || seq % step !== 1) return;
            // 补行/第三方源的 high 可能是 null，写成 y=0 会参与 autorange 把价格轴拉下去
            const high = num(c.high);
            if (high === null) return;
            annotations.push({
                x: x[i], y: high * 1.001, xanchor: 'center', yanchor: 'bottom',
                text: `#${seq}`, showarrow: false,
                font: { size: 9, color: '#94a3b8' },
            });
        });

        return {
            traces,
            layout: {
                height: opts.height || 520,
                // 倾斜的日期标签比水平标签高，底部留白要跟着加，否则会被裁掉
                margin: (() => {
                    const m = Object.assign({ l: 56, r: 12, t: 24, b: autoAngle ? 58 : 40 }, opts.margin || {});
                    if (leftLabels.length) m.l = Math.max(m.l, 86);
                    if (rightLabels.length) m.r = Math.max(m.r, 78);
                    return m;
                })(),
                showlegend: false,
                // 点 K 线/价位会整张 react；没有 uirevision 时用户的缩放/平移每次都被重置。
                // 换标的或周期时要重置视图，所以由调用方把标的+周期拼进来。
                uirevision: opts.uirevision || 'pa-chart',
                paper_bgcolor: opts.transparent ? 'rgba(0,0,0,0)' : undefined,
                plot_bgcolor: opts.transparent ? 'rgba(0,0,0,0)' : undefined,
                xaxis: {
                    type: 'category',
                    // 100 根 K 线配 12 个 10 字长的日期刻度会重叠成「026-08-05」：
                    // 让刻度数随根数收敛，长标签再给一点角度
                    nticks: opts.nticks || autoTicks,
                    tickangle: opts.tickangle !== undefined ? opts.tickangle : autoAngle,
                    tickfont: opts.tickfont,
                    rangeslider: { visible: false },
                    anchor: hasVolume ? 'y2' : 'y',
                },
                yaxis: hasVolume
                    ? { domain: [0.28, 1], autorange: true, tickfont: opts.tickfont, gridcolor: opts.gridcolor }
                    : { autorange: true, tickfont: opts.tickfont, gridcolor: opts.gridcolor },
                ...(hasVolume ? {
                    yaxis2: {
                        domain: [0, 0.2],
                        // 原来 ×4 的余量让最高柱只占副图 1/4、刻度变成真实量的 4 倍；
                        // 1.1 倍刚好留出柱顶空间，刻度仍然是真实成交量。
                        range: [0, Math.max(1, ...volumes.filter((v) => v !== null)) * 1.1],
                        showgrid: false,
                        nticks: 2,
                        tickfont: { size: 9 },
                        zeroline: false,
                    },
                } : {}),
                shapes,
                annotations,
                hovermode: 'x unified',
            },
        };
    }

    window.PAChart = { fmtTime, parseLevel, fmtVol, fmtPct, build };
})();
