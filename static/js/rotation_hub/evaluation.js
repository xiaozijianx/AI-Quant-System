// 轮动中心评估视图图表 (M4)
// 只做展示: 分组收益与因子 IC, 数据来自 /api/rotation-hub/evaluation。
(function () {
  'use strict';

  const COLORS = {
    unified_score: '#2563eb',
    legacy_composite_score: '#94a3b8',
  };

  function pct(v) {
    return v === null || v === undefined ? 0 : v * 100;
  }

  function drawQuintiles(elId, signals) {
    const el = document.getElementById(elId);
    if (!el || typeof Plotly === 'undefined') return;
    const picks = (signals || []).filter(s => COLORS[s.signal]);
    if (!picks.length) { Plotly.purge(el); return; }
    const groups = (picks[0].quintiles && picks[0].quintiles.groups) || [];
    const x = groups.map(g => 'Q' + g.group);
    if (!x.length) { Plotly.purge(el); return; }
    const traces = picks.map(s => ({
      x,
      y: ((s.quintiles && s.quintiles.groups) || []).map(g => pct(g.mean_return)),
      type: 'bar',
      name: s.label,
      marker: { color: COLORS[s.signal] },
      text: ((s.quintiles && s.quintiles.groups) || []).map(g => pct(g.mean_return).toFixed(2) + '%'),
      textposition: 'outside',
      cliponaxis: false,
    }));
    Plotly.react(el, traces, {
      margin: { t: 16, r: 12, b: 32, l: 44 },
      barmode: 'group',
      yaxis: { title: { text: '平均收益 %', font: { size: 10 } }, tickfont: { size: 9 }, gridcolor: 'rgba(0,0,0,0.06)' },
      xaxis: { tickfont: { size: 10 } },
      legend: { orientation: 'h', y: 1.12, x: 0.5, xanchor: 'center', font: { size: 10 } },
      paper_bgcolor: 'rgba(0,0,0,0)', plot_bgcolor: 'rgba(0,0,0,0)',
    }, { responsive: true, displayModeBar: false });
  }

  function drawFactors(elId, factors) {
    const el = document.getElementById(elId);
    if (!el || typeof Plotly === 'undefined') return;
    const rows = (factors || []).filter(f => f.mean_ic !== null && f.mean_ic !== undefined);
    if (!rows.length) { Plotly.purge(el); return; }
    const sorted = rows.slice().sort((a, b) => a.mean_ic - b.mean_ic);
    Plotly.react(el, [{
      x: sorted.map(f => f.mean_ic),
      y: sorted.map(f => f.label),
      type: 'bar',
      orientation: 'h',
      marker: { color: sorted.map(f => f.mean_ic >= 0 ? '#059669' : '#dc2626') },
      text: sorted.map(f => f.mean_ic.toFixed(3)),
      textposition: 'outside',
      cliponaxis: false,
      hovertemplate: '%{y}<br>IC %{x:.4f}<extra></extra>',
    }], {
      margin: { t: 12, r: 36, b: 28, l: 96 },
      xaxis: { title: { text: 'Rank IC', font: { size: 10 } }, tickfont: { size: 9 }, gridcolor: 'rgba(0,0,0,0.06)', zeroline: true },
      yaxis: { tickfont: { size: 10 } },
      paper_bgcolor: 'rgba(0,0,0,0)', plot_bgcolor: 'rgba(0,0,0,0)',
    }, { responsive: true, displayModeBar: false });
  }

  function drawStateTrend(elId, daily) {
    const el = document.getElementById(elId);
    if (!el || typeof Plotly === 'undefined') return;
    const rows = (daily || []).filter(d => d && d.trade_date);
    if (!rows.length) { Plotly.purge(el); return; }
    const dates = rows.map(d => d.trade_date.slice(5));
    const parts = [
      ['composite', '综合分', '#111827', 2.6],
      ['limitup_leader', '涨停/龙头', '#f97316', 1.2],
      ['breadth_return', '涨跌/广度', '#2563eb', 1.2],
      ['stage_separation', '阶段区分', '#8b5cf6', 1.2],
      ['rank_stability', '排名稳定', '#059669', 1.2],
      ['coverage', '覆盖/解释', '#64748b', 1.2],
    ];
    const traces = parts.map(([key, label, color, width]) => ({
      x: dates,
      y: rows.map(d => key === 'composite'
        ? (d.composite == null ? null : d.composite)
        : ((d.components && d.components[key] == null) ? null : d.components[key] * 100)),
      type: 'scatter',
      mode: 'lines',
      name: label,
      line: { color, width },
      hovertemplate: '%{x}<br>' + label + ' %{y:.1f}<extra></extra>',
    }));
    Plotly.react(el, traces, {
      margin: { t: 16, r: 12, b: 32, l: 40 },
      yaxis: { title: { text: '分数 0~100', font: { size: 10 } }, range: [0, 100],
               tickfont: { size: 9 }, gridcolor: 'rgba(0,0,0,0.06)' },
      xaxis: { tickfont: { size: 9 }, tickangle: -30 },
      legend: { orientation: 'h', y: 1.15, x: 0.5, xanchor: 'center', font: { size: 9 } },
      hovermode: 'x unified',
      paper_bgcolor: 'rgba(0,0,0,0)', plot_bgcolor: 'rgba(0,0,0,0)',
    }, { responsive: true, displayModeBar: false });
  }

  window.RotationEvalCharts = { drawQuintiles, drawFactors, drawStateTrend };
})();
