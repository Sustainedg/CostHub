/* CostHub · ECharts 图表封装与统一主题（无构建、本地 ECharts） */
(function () {
  'use strict';

  var CH = window.CH;
  if (!CH) return;

  var PALETTE = ['#4f6ef7', '#35c4a0', '#f59e0b', '#8b5cf6', '#ef4444', '#0ea5e9', '#ec4899', '#84cc16'];
  var charts = {};
  var esc = CH.utils.escapeHtml;

  function cssVar(name, fallback) {
    try {
      var v = getComputedStyle(document.documentElement).getPropertyValue(name);
      if (v && v.trim()) return v.trim();
    } catch (e) { /* ignore */ }
    return fallback;
  }

  function hasEcharts() {
    return typeof window.echarts !== 'undefined' && !!window.echarts;
  }

  function getChart(key, el) {
    if (!hasEcharts() || !el) return null;
    if (charts[key]) {
      var existing = charts[key];
      if (existing && !existing.isDisposed()) return existing;
    }
    if (!el.clientWidth) return null;
    if (window.echarts.getInstanceByDom) {
      var inst = window.echarts.getInstanceByDom(el);
      if (inst) { charts[key] = inst; return inst; }
    }
    charts[key] = window.echarts.init(el);
    return charts[key];
  }

  function disposeAll() {
    Object.keys(charts).forEach(function (k) {
      try { if (charts[k] && !charts[k].isDisposed()) charts[k].dispose(); } catch (e) { /* ignore */ }
    });
    charts = {};
    CH.state.charts = {};
  }

  function resizeAll() {
    Object.keys(charts).forEach(function (k) {
      try {
        if (charts[k] && !charts[k].isDisposed()) charts[k].resize();
      } catch (e) { /* ignore */ }
    });
  }

  function renderFallback(el, lines) {
    if (!el) return;
    var html = '<ul>';
    (lines || []).forEach(function (line) { html += '<li>' + esc(line) + '</li>'; });
    html += '</ul>';
    el.innerHTML = html;
  }

  function showEmpty(container, emptyEl, fallbackEl) {
    if (container) {
      container.style.display = 'none';
      var key = container.id;
      if (key && charts[key]) {
        try { charts[key].clear(); } catch (e) { /* ignore */ }
      }
    }
    if (emptyEl) emptyEl.hidden = false;
    if (fallbackEl) { fallbackEl.hidden = true; fallbackEl.innerHTML = ''; }
  }

  function showChart(container, emptyEl, fallbackEl) {
    if (container) container.style.display = '';
    if (emptyEl) emptyEl.hidden = true;
    if (fallbackEl) { fallbackEl.hidden = true; fallbackEl.innerHTML = ''; }
  }

  function showFallback(container, emptyEl, fallbackEl, lines) {
    if (container) container.style.display = 'none';
    if (emptyEl) emptyEl.hidden = true;
    if (fallbackEl) { fallbackEl.hidden = false; renderFallback(fallbackEl, lines); }
  }

  function fmtLabel(value) {
    var s = String(value || '');
    if (/^\d{4}-\d{2}-01$/.test(s)) return s.slice(0, 7);
    return s;
  }

  function tooltipBox(title, rows) {
    var html = '<div style="font-weight:600;margin-bottom:4px">' + esc(title) + '</div>';
    rows.forEach(function (r) {
      html += '<div style="display:flex;align-items:center;gap:6px;justify-content:space-between;gap:16px">' +
        '<span style="display:inline-flex;align-items:center;gap:5px">' +
        '<i style="width:8px;height:8px;border-radius:50%;background:' + r.color + ';display:inline-block"></i>' +
        esc(r.name) + '</span><b style="font-variant-numeric:tabular-nums">' + esc(r.value) + '</b></div>';
    });
    return html;
  }

  function textColors() {
    return {
      text: cssVar('--text', '#1b2230'),
      soft: cssVar('--soft', '#5d6982'),
      faint: cssVar('--faint', '#8c97ad'),
      line: cssVar('--line', '#e7ebf3'),
      card: cssVar('--card', '#ffffff'),
      accent: cssVar('--accent', '#4f6ef7')
    };
  }

  function lineGradient(color) {
    try {
      if (window.echarts && window.echarts.graphic && window.echarts.graphic.LinearGradient) {
        return new window.echarts.graphic.LinearGradient(0, 0, 0, 1, [
          { offset: 0, color: 'rgba(79,110,247,.24)' },
          { offset: 1, color: 'rgba(79,110,247,0)' }
        ]);
      }
    } catch (e) { /* ignore */ }
    return 'rgba(79,110,247,.14)';
  }

  function sparkline(el, values, color) {
    if (!el) return;
    var vals = (values || []).map(function (v) { return CH.utils.num(v); });
    if (!vals.length) { el.innerHTML = ''; return; }
    var w = 120, h = 32, pad = 3;
    var min = Math.min.apply(null, vals);
    var max = Math.max.apply(null, vals);
    var span = (max - min) || 1;
    var pts = vals.map(function (v, i) {
      var x = vals.length <= 1 ? w / 2 : (i / (vals.length - 1)) * w;
      var y = h - pad - ((v - min) / span) * (h - pad * 2);
      return x.toFixed(1) + ',' + y.toFixed(1);
    }).join(' ');
    var stroke = color || cssVar('--accent', '#4f6ef7');
    el.innerHTML = '<svg viewBox="0 0 ' + w + ' ' + h + '" preserveAspectRatio="none" style="width:100%;height:100%;display:block">' +
      '<polyline points="' + pts + '" fill="none" stroke="' + esc(stroke) + '" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"/></svg>';
  }

  function trend(container, emptyEl, fallbackEl, opts) {
    if (!container) return;
    opts = opts || {};
    var series = Array.isArray(opts.series) ? opts.series : [];
    if (!series.length) {
      showEmpty(container, emptyEl, fallbackEl);
      return;
    }
    var labels = series.map(function (s) { return fmtLabel(s.date || s.period || ''); });
    var values = series.map(function (s) { return CH.utils.num(s.amount); });
    var currency = opts.currency || '';
    var prev = Array.isArray(opts.previousSeries) ? opts.previousSeries : [];
    var compare = !!opts.compare && prev.length > 0;
    var colors = textColors();

    if (!hasEcharts()) {
      showFallback(container, emptyEl, fallbackEl, series.map(function (s) {
        return (s.date || s.period || '') + '　' + CH.utils.fmtMoney(s.amount, currency);
      }));
      return;
    }
    showChart(container, emptyEl, fallbackEl);
    var chart = getChart('chart-trend', container);
    if (!chart) {
      showEmpty(container, emptyEl, fallbackEl);
      return;
    }

    var seriesList = [{
      name: '本期消费',
      type: 'line',
      smooth: 0.25,
      showSymbol: false,
      symbol: 'circle',
      symbolSize: 7,
      data: values,
      lineStyle: { width: 2.5, color: colors.accent },
      itemStyle: { color: colors.accent },
      areaStyle: { color: lineGradient(colors.accent) }
    }];

    if (compare) {
      var prevVals = prev.map(function (s) { return CH.utils.num(s.amount); });
      var aligned = new Array(values.length).fill(null);
      if (prevVals.length === values.length) {
        aligned = prevVals;
      } else if (prevVals.length < values.length) {
        aligned = new Array(values.length - prevVals.length).fill(null).concat(prevVals);
      } else {
        aligned = prevVals.slice(prevVals.length - values.length);
      }
      seriesList.push({
        name: '上期消费',
        type: 'line',
        smooth: 0.25,
        showSymbol: false,
        data: aligned,
        connectNulls: false,
        lineStyle: { width: 1.6, type: 'dashed', color: colors.faint },
        itemStyle: { color: colors.faint }
      });
    }

    var option = {
      animationDuration: 280,
      color: PALETTE,
      grid: { left: 58, right: 20, top: compare ? 36 : 22, bottom: 30, containLabel: false },
      legend: compare ? {
        top: 2, right: 4, itemWidth: 14, itemHeight: 8,
        textStyle: { color: colors.faint, fontSize: 11 },
        data: ['本期消费', '上期消费']
      } : undefined,
      tooltip: {
        trigger: 'axis',
        backgroundColor: colors.card,
        borderColor: colors.line,
        textStyle: { color: colors.text, fontSize: 12 },
        axisPointer: { type: 'line', lineStyle: { color: colors.line, width: 1 } },
        formatter: function (params) {
          if (!params || !params.length) return '';
          var idx = params[0].dataIndex;
          var title = (series[idx] && (series[idx].date || series[idx].period)) || params[0].axisValue;
          var rows = [];
          params.forEach(function (p) {
            if (p.value == null) return;
            rows.push({ name: p.seriesName || '金额', value: CH.utils.fmtMoney(p.value, currency), color: p.color });
          });
          return tooltipBox(title, rows);
        }
      },
      xAxis: {
        type: 'category',
        data: labels,
        boundaryGap: false,
        axisTick: { show: false },
        axisLine: { lineStyle: { color: colors.line } },
        axisLabel: { color: colors.faint, hideOverlap: true, fontSize: 11 }
      },
      yAxis: {
        type: 'value',
        axisLine: { show: false },
        axisTick: { show: false },
        axisLabel: {
          color: colors.faint,
          fontSize: 11,
          formatter: function (v) { return CH.utils.fmtCompactMoney(v, currency); }
        },
        splitLine: { lineStyle: { color: colors.line, type: 'dashed' } }
      },
      dataZoom: [{ type: 'inside', start: 0, end: 100 }],
      series: seriesList
    };

    chart.setOption(option, true);
    chart.off('click');
    chart.on('click', function (p) {
      if (p && p.seriesName === '上期消费') return;
      if (p && p.dataIndex != null && opts.onPoint) opts.onPoint(series[p.dataIndex]);
    });
    try { chart.resize(); } catch (e) { /* ignore */ }
  }

  function donut(container, legendEl, emptyEl, fallbackEl, opts) {
    if (!container) return;
    opts = opts || {};
    var items = (Array.isArray(opts.items) ? opts.items : []).filter(function (it) {
      return it && CH.utils.num(it.value) !== 0;
    }).slice().sort(function (a, b) { return CH.utils.num(b.value) - CH.utils.num(a.value); });
    var currency = opts.currency || '';

    if (!items.length) {
      showEmpty(container, emptyEl, fallbackEl);
      if (legendEl) legendEl.innerHTML = '';
      return;
    }

    var top = items.slice(0, 8);
    var rest = items.slice(8);
    var total = items.reduce(function (sum, it) { return sum + CH.utils.num(it.value); }, 0);
    var chartData = top.map(function (it, i) {
      return {
        key: it.key,
        name: it.name || it.key || '未知',
        value: CH.utils.num(it.value),
        count: it.count,
        itemStyle: { color: PALETTE[i % PALETTE.length], borderRadius: 5, borderColor: cssVar('--card', '#fff'), borderWidth: 2 }
      };
    });
    if (rest.length) {
      var restSum = rest.reduce(function (sum, it) { return sum + CH.utils.num(it.value); }, 0);
      chartData.push({
        key: '__other__',
        name: '其他',
        value: restSum,
        count: rest.reduce(function (sum, it) { return sum + CH.utils.num(it.count || 0); }, 0),
        itemStyle: { color: '#94a3b8', borderRadius: 5, borderColor: cssVar('--card', '#fff'), borderWidth: 2 }
      });
    }

    if (legendEl) {
      var legendRows = chartData.map(function (it, i) {
        var pct = total ? (CH.utils.num(it.value) / total * 100) : 0;
        var color = i < top.length ? PALETTE[i % PALETTE.length] : '#94a3b8';
        return '<div class="legend-row" data-key="' + esc(it.key) + '" title="' + esc(it.name) + '">' +
          '<i style="background:' + color + '"></i>' +
          '<span class="legend-name">' + esc(it.name) + '</span>' +
          '<b>' + esc(CH.utils.fmtMoney(it.value, currency)) + '</b>' +
          '<span class="legend-pct">' + pct.toFixed(1) + '%</span></div>';
      }).join('');
      legendEl.innerHTML = legendRows;
      legendEl.onclick = function (e) {
        var row = e.target.closest ? e.target.closest('[data-key]') : null;
        if (!row) return;
        var key = row.getAttribute('data-key');
        if (key && key !== '__other__' && opts.onSelect) opts.onSelect(key);
      };
    }

    if (!hasEcharts()) {
      showFallback(container, emptyEl, fallbackEl, chartData.map(function (d) {
        return d.name + '　' + CH.utils.fmtMoney(d.value, currency);
      }));
      return;
    }
    showChart(container, emptyEl, fallbackEl);
    var chart = getChart('chart-donut', container);
    if (!chart) {
      showEmpty(container, emptyEl, fallbackEl);
      return;
    }
    var colors = textColors();

    chart.setOption({
      animationDuration: 280,
      color: PALETTE,
      title: {
        text: CH.utils.fmtCompactMoney(total, currency),
        subtext: '总消费',
        left: 'center',
        top: '39%',
        textAlign: 'center',
        textStyle: { color: colors.text, fontSize: 16, fontWeight: 700 },
        subtextStyle: { color: colors.faint, fontSize: 11 },
        itemGap: 2
      },
      tooltip: {
        trigger: 'item',
        backgroundColor: colors.card,
        borderColor: colors.line,
        textStyle: { color: colors.text, fontSize: 12 },
        formatter: function (p) {
          var d = p.data || {};
          return tooltipBox(d.name || p.name, [{
            name: '折算金额',
            value: CH.utils.fmtMoney(p.value, currency),
            color: p.color
          }]);
        }
      },
      series: [{
        name: '供应商占比',
        type: 'pie',
        radius: ['54%', '74%'],
        center: ['50%', '50%'],
        avoidLabelOverlap: true,
        label: { show: false },
        labelLine: { show: false },
        emphasis: { scale: true, scaleSize: 4 },
        data: chartData
      }]
    }, true);
    chart.off('click');
    chart.on('click', function (p) {
      if (p && p.data && p.data.key && p.data.key !== '__other__' && opts.onSelect) {
        opts.onSelect(p.data.key);
      }
    });
    try { chart.resize(); } catch (e) { /* ignore */ }
  }

  function bars(container, emptyEl, fallbackEl, opts) {
    if (!container) return;
    opts = opts || {};
    var items = (Array.isArray(opts.items) ? opts.items : []).filter(function (it) {
      return it && CH.utils.num(it.value) !== 0;
    }).slice().sort(function (a, b) { return CH.utils.num(b.value) - CH.utils.num(a.value); }).slice(0, 10);
    var currency = opts.currency || '';

    if (!items.length) {
      showEmpty(container, emptyEl, fallbackEl);
      return;
    }

    if (!hasEcharts()) {
      showFallback(container, emptyEl, fallbackEl, items.map(function (it) {
        return (it.name || it.key || '未命名') + '　' + CH.utils.fmtMoney(it.value, currency);
      }));
      return;
    }
    showChart(container, emptyEl, fallbackEl);
    var chart = getChart('chart-accounts', container);
    if (!chart) {
      showEmpty(container, emptyEl, fallbackEl);
      return;
    }
    var colors = textColors();
    var names = items.map(function (it) { return String(it.name || it.key || '未命名'); });
    var data = items.map(function (it, i) {
      return {
        value: CH.utils.num(it.value),
        key: it.key,
        name: it.name || it.key,
        itemStyle: { color: PALETTE[i % PALETTE.length], borderRadius: [0, 6, 6, 0] }
      };
    });

    chart.setOption({
      animationDuration: 280,
      color: PALETTE,
      grid: { left: 8, right: 76, top: 10, bottom: 8, containLabel: true },
      tooltip: {
        trigger: 'axis',
        axisPointer: { type: 'shadow' },
        backgroundColor: colors.card,
        borderColor: colors.line,
        textStyle: { color: colors.text, fontSize: 12 },
        formatter: function (params) {
          if (!params || !params.length) return '';
          var p = params[0];
          return tooltipBox(p.name, [{
            name: '折算金额',
            value: CH.utils.fmtMoney(p.value, currency),
            color: p.color
          }]);
        }
      },
      xAxis: { type: 'value', show: false },
      yAxis: {
        type: 'category',
        inverse: true,
        data: names,
        axisLine: { show: false },
        axisTick: { show: false },
        axisLabel: {
          color: colors.soft,
          fontSize: 11.5,
          width: 110,
          overflow: 'truncate'
        }
      },
      series: [{
        name: '账号消费',
        type: 'bar',
        barMaxWidth: 22,
        data: data,
        label: {
          show: true,
          position: 'right',
          color: colors.soft,
          fontSize: 11,
          formatter: function (p) { return CH.utils.fmtCompactMoney(p.value, currency); }
        }
      }]
    }, true);
    chart.off('click');
    chart.on('click', function (p) {
      var item = p && p.dataIndex != null ? items[p.dataIndex] : null;
      if (item && opts.onSelect) opts.onSelect(item.key);
    });
    try { chart.resize(); } catch (e) { /* ignore */ }
  }

  CH.charts = {
    palette: PALETTE,
    hasEcharts: hasEcharts,
    getChart: getChart,
    disposeAll: disposeAll,
    resizeAll: resizeAll,
    sparkline: sparkline,
    trend: trend,
    donut: donut,
    bars: bars
  };
})();
