/* CostHub 费用归集看板 —— 前端逻辑（原生 JS，无构建工具）
 *
 * 数据契约（后端 = costhub/api/app.py）：
 *   GET  /api/meta      -> {accounts, connectors, integrations, vendors, categories, ...}
 *   GET  /api/health    -> {status, records, base_currency, last_collect_at}
 *   GET  /api/summary   -> {total, total_amount_base, by_vendor, by_account, by_category, series, ...}
 *   GET  /api/records   -> {total, items:[{date, account, vendor, category, item, fee_type, amount, amount_base, ...}]}
 *   POST /api/collect   -> {results:[{account, status, records, message}], records}
 *   POST /api/push      -> {integration, ok, count, skipped, message}
 */
(function () {
  'use strict';

  var API_BASE = '/api';

  var state = {
    // 用户「想要」的粒度：DAY / MONTH（可能因为库里没有而被后端回退）
    granularity: 'MONTH',
    // 后端实际统计的行粒度（DAY / MONTH），明细表按它做硬过滤，
    // 保证 KPI 和明细表是同一套数据（架构 §3.2：DAY 与 MONTH 不可相加）
    effectiveGranularity: '',
    // 汇总口径的 record_type（默认 detail），明细表跟着走
    recordType: 'detail',
    limit: 100,
    offset: 0,
    accounts: [],
    vendors: [],
    categories: [],
    vendorNames: {},
    categoryNames: {},
    integrations: [],
    charts: { line: null, pie: null, bar: null },
    lastSummary: null
  };

  var $ = function (id) { return document.getElementById(id); };

  var els = {
    errorBar: $('error-bar'),
    errorText: $('error-bar-text'),
    errorClose: $('error-bar-close'),
    toast: $('toast'),
    toastText: $('toast-text'),
    lastCollect: $('last-collect'),

    granularity: $('granularity'),
    startDate: $('start-date'),
    startMonth: $('start-month'),
    endDate: $('end-date'),
    endMonth: $('end-month'),
    account: $('account'),
    vendor: $('vendor'),
    category: $('category'),

    btnQuery: $('btn-query'),
    btnRefresh: $('btn-refresh'),
    btnCollect: $('btn-collect'),

    kpiTotal: $('kpi-total'),
    kpiPretax: $('kpi-pretax'),
    kpiTax: $('kpi-tax'),
    kpiRecords: $('kpi-records'),

    trendHint: $('trend-hint'),

    chartLine: $('chart-line'),
    chartPie: $('chart-pie'),
    chartBar: $('chart-bar'),
    emptyLine: $('empty-line'),
    emptyPie: $('empty-pie'),
    emptyBar: $('empty-bar'),

    tableBody: $('table-body'),
    tableEmpty: $('table-empty'),
    tableCount: $('table-count'),
    pageSize: $('page-size'),
    btnPrev: $('btn-prev'),
    btnNext: $('btn-next'),
    pageInfo: $('page-info'),

    btnExport: $('btn-export'),
    btnPush: $('btn-push'),
    pushSink: $('push-sink'),
    pushHint: $('push-hint')
  };

  /* ---------------- 通用工具 ---------------- */

  var PALETTE = ['#2f6fed', '#00a9a5', '#f2a33c', '#8a63d2', '#e05c7e',
                 '#3aa76d', '#e0703a', '#4a90d9', '#7a8b99', '#c46a3f'];

  function num(v) {
    var n = Number(v);
    return isFinite(n) ? n : 0;
  }

  function fmtMoney(v, currency) {
    var text = num(v).toLocaleString('zh-CN', {
      minimumFractionDigits: 2,
      maximumFractionDigits: 2
    });
    return (currency ? currency + ' ' : '¥') + text;
  }

  function fmtInt(v) {
    return num(v).toLocaleString('zh-CN');
  }

  function escapeHtml(s) {
    return String(s == null ? '' : s)
      .replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;')
      .replace(/"/g, '&quot;').replace(/'/g, '&#39;');
  }

  function monthToDate(month, edge) {
    if (!month) return '';
    var parts = month.split('-');
    if (parts.length < 2) return month;
    var y = parts[0], m = parts[1];
    if (edge === 'end') {
      var last = new Date(Number(y), Number(m), 0).getDate();
      return y + '-' + m + '-' + String(last).padStart(2, '0');
    }
    return y + '-' + m + '-01';
  }

  function formatDateTime(iso) {
    if (!iso) return '—';
    var d = new Date(iso);
    if (isNaN(d.getTime())) return String(iso);
    return d.toLocaleString('zh-CN', { hour12: false });
  }

  /* ---------------- 错误 / 提示 ---------------- */

  var toastTimer = null;

  function showError(message) {
    els.errorText.textContent = '操作失败：' + message;
    els.errorBar.hidden = false;
    els.toast.hidden = true;
  }

  function clearError() {
    els.errorBar.hidden = true;
  }

  function showToast(message) {
    els.toastText.textContent = message;
    els.toast.hidden = false;
    if (toastTimer) clearTimeout(toastTimer);
    toastTimer = setTimeout(function () { els.toast.hidden = true; }, 4000);
  }

  /* ---------------- API ---------------- */

  function apiFetch(path, options) {
    var opts = options || {};
    var init = { method: opts.method || 'GET', headers: { 'Accept': 'application/json' } };
    if (opts.body !== undefined) {
      init.headers['Content-Type'] = 'application/json';
      init.body = JSON.stringify(opts.body);
    }
    return fetch(path, init).then(function (res) {
      return res.text().then(function (text) {
        var data = null;
        if (text) {
          try { data = JSON.parse(text); } catch (e) { data = null; }
        }
        if (!res.ok) {
          var msg = extractDetail(data);
          if (!msg) msg = 'HTTP ' + res.status + ' ' + (res.statusText || '');
          throw new Error(msg);
        }
        if (data && typeof data === 'object' && data.detail) {
          throw new Error(extractDetail(data) || '未知错误');
        }
        return data || {};
      });
    });
  }

  function extractDetail(data) {
    if (!data) return '';
    var d = data.detail != null ? data.detail : data.message;
    if (d == null) return '';
    if (typeof d === 'string') return d;
    try { return JSON.stringify(d); } catch (e) { return String(d); }
  }

  function addIf(params, key, value) {
    if (value !== null && value !== undefined && String(value) !== '') {
      params.set(key, String(value));
    }
  }

  function currentStart() { return state.granularity === 'MONTH' ? els.startMonth.value : els.startDate.value; }
  function currentEnd() { return state.granularity === 'MONTH' ? els.endMonth.value : els.endDate.value; }

  // 后端把 period 按 YYYY-MM-DD 存库并做字符串比较，所以任何查询都必须传完整日期；
  // MONTH 粒度下把「月」换算成该月的首/末日。
  function apiStart() {
    return state.granularity === 'MONTH' ? monthToDate(currentStart(), 'start') : currentStart();
  }

  function apiEnd() {
    return state.granularity === 'MONTH' ? monthToDate(currentEnd(), 'end') : currentEnd();
  }

  function busy(btn, on) {
    if (!btn) return;
    btn.classList.toggle('is-busy', !!on);
    btn.disabled = !!on;
  }

  /* ---------------- 初始化 ---------------- */

  function init() {
    bindEvents();
    initDefaults();
    loadMeta()
      .then(loadHealth)
      .then(refresh)
      .catch(function (err) { showError(err.message); });
  }

  function initDefaults() {
    var now = new Date();
    var month = now.getFullYear() + '-' + String(now.getMonth() + 1).padStart(2, '0');
    var today = now.getFullYear() + '-' + String(now.getMonth() + 1).padStart(2, '0') +
      '-' + String(now.getDate()).padStart(2, '0');

    els.startMonth.value = month;
    els.endMonth.value = month;
    els.startDate.value = today;
    els.endDate.value = today;
    els.granularity.value = state.granularity;
    applyGranularity(state.granularity, false);
  }

  function bindEvents() {
    els.errorClose.addEventListener('click', clearError);
    els.btnQuery.addEventListener('click', function () { state.offset = 0; refresh(); });
    els.btnRefresh.addEventListener('click', function () { state.offset = 0; refresh(); });
    els.btnCollect.addEventListener('click', doCollect);
    els.btnExport.addEventListener('click', doExport);
    els.btnPush.addEventListener('click', doPush);
    if (els.pushSink) {
      els.pushSink.addEventListener('change', function () {
        var name = els.pushSink.value;
        els.pushHint.textContent = '推送目标：' + name +
          '（范围 ' + (apiStart() || '全部') + ' ~ ' + (apiEnd() || '全部') + '）';
      });
    }

    els.granularity.addEventListener('change', function () {
      applyGranularity(els.granularity.value, true);
      state.offset = 0;
      refresh();
    });

    els.account.addEventListener('change', function () { state.offset = 0; refresh(); });
    els.vendor.addEventListener('change', function () { state.offset = 0; refresh(); });
    els.category.addEventListener('change', function () { state.offset = 0; refresh(); });

    els.pageSize.addEventListener('change', function () {
      state.limit = Number(els.pageSize.value) || 100;
      state.offset = 0;
      loadRecords();
    });
    els.btnPrev.addEventListener('click', function () {
      if (state.offset <= 0) return;
      state.offset = Math.max(0, state.offset - state.limit);
      loadRecords();
    });
    els.btnNext.addEventListener('click', function () {
      state.offset = state.offset + state.limit;
      loadRecords();
    });

    var resizeTimer = null;
    window.addEventListener('resize', function () {
      if (resizeTimer) clearTimeout(resizeTimer);
      resizeTimer = setTimeout(resizeCharts, 150);
    });
  }

  function applyGranularity(g, transfer) {
    state.granularity = g;
    if (g === 'MONTH') {
      if (transfer) {
        if (els.startDate.value) els.startMonth.value = els.startDate.value.slice(0, 7);
        if (els.endDate.value) els.endMonth.value = els.endDate.value.slice(0, 7);
      }
      els.startDate.classList.add('is-hidden');
      els.endDate.classList.add('is-hidden');
      els.startMonth.classList.remove('is-hidden');
      els.endMonth.classList.remove('is-hidden');
    } else {
      if (transfer) {
        if (els.startMonth.value) els.startDate.value = monthToDate(els.startMonth.value, 'start');
        if (els.endMonth.value) els.endDate.value = monthToDate(els.endMonth.value, 'end');
      }
      els.startDate.classList.remove('is-hidden');
      els.endDate.classList.remove('is-hidden');
      els.startMonth.classList.add('is-hidden');
      els.endMonth.classList.add('is-hidden');
    }
  }

  /* ---------------- 元数据 / 健康 ---------------- */

  function fillDictSelect(el, items, names, placeholder) {
    if (!el) return;
    el.innerHTML = '';
    var all = document.createElement('option');
    all.value = '';
    all.textContent = placeholder;
    el.appendChild(all);
    items.forEach(function (it) {
      var opt = document.createElement('option');
      opt.value = it.code;
      opt.textContent = (names[it.code] || it.name || it.code);
      el.appendChild(opt);
    });
  }

  function loadMeta() {
    return apiFetch(API_BASE + '/meta').then(function (meta) {
      state.accounts = Array.isArray(meta.accounts) ? meta.accounts : [];

      state.vendors = Array.isArray(meta.vendors) ? meta.vendors : [];
      state.vendorNames = {};
      state.vendors.forEach(function (v) {
        if (v && v.code) state.vendorNames[v.code] = v.name || v.code;
      });

      state.categories = Array.isArray(meta.categories) ? meta.categories : [];
      state.categoryNames = {};
      state.categories.forEach(function (c) {
        if (c && c.code) state.categoryNames[c.code] = c.name || c.code;
      });

      els.account.innerHTML = '';
      var all = document.createElement('option');
      all.value = '';
      all.textContent = '全部账号';
      els.account.appendChild(all);
      state.accounts.forEach(function (a) {
        var opt = document.createElement('option');
        opt.value = a.name;
        opt.textContent = a.description ? a.name + '（' + a.description + '）' : a.name;
        els.account.appendChild(opt);
      });

      fillDictSelect(els.vendor, state.vendors, state.vendorNames, '全部供应商');
      fillDictSelect(els.category, state.categories, state.categoryNames, '全部分类');

      state.integrations = Array.isArray(meta.integrations) ? meta.integrations : [];

      // 业务出口下拉：默认选第一个（excel 之类的本地导出永远可用）
      if (els.pushSink) {
        els.pushSink.innerHTML = '';
        state.integrations.forEach(function (it) {
          if (!it || !it.name) return;
          var opt = document.createElement('option');
          opt.value = it.name;
          opt.textContent = it.label || it.name;
          els.pushSink.appendChild(opt);
        });
      }
      if (state.integrations.length) {
        els.btnPush.disabled = false;
        var preferred = els.pushSink ? els.pushSink.value : state.integrations[0].name;
        els.pushHint.textContent = '推送目标：' + preferred +
          '（范围 ' + (apiStart() || '全部') + ' ~ ' + (apiEnd() || '全部') + '）';
      } else {
        els.btnPush.disabled = true;
        els.pushHint.textContent = '未配置任何业务出口（integrations），无法推送。';
      }
    });
  }

  function loadHealth() {
    return apiFetch(API_BASE + '/health').then(function (h) {
      if (h && h.last_collect_at) {
        els.lastCollect.textContent = formatDateTime(h.last_collect_at);
      } else {
        els.lastCollect.textContent = '—';
      }
    }).catch(function () {
      els.lastCollect.textContent = '不可用';
    });
  }

  /* ---------------- 汇总 ---------------- */

  function refresh() {
    clearError();
    // 先拿汇总（决定实际用哪套粒度），再按同一套粒度拉明细。
    // 两边口径必须一致，否则 KPI 和明细表会各说各话。
    return loadSummary()
      .catch(function (err) { showError(err.message); })
      .then(function () {
        return loadRecords().catch(function (err) { showError(err.message); });
      });
  }

  function loadSummary() {
    var params = new URLSearchParams();
    params.set('granularity', state.granularity);
    addIf(params, 'start', apiStart());
    addIf(params, 'end', apiEnd());
    addIf(params, 'account', els.account.value);
    addIf(params, 'vendor', els.vendor.value);
    addIf(params, 'category', els.category.value);

    return apiFetch(API_BASE + '/summary?' + params.toString()).then(function (data) {
      state.lastSummary = data;
      // 后端可能把「想要的粒度」回退成另一套（比如要 MONTH 但库里只有 DAY），
      // 明细表必须跟着实际那套走。
      state.effectiveGranularity = (data.granularity_rows || '').toUpperCase();
      state.recordType = data.record_type || 'detail';
      renderSummary(data);
    });
  }

  function renderSummary(data) {
    var total = data.total || {};
    var currency = data.base_currency || data.currency || '';
    els.kpiTotal.textContent = fmtMoney(total.amount, currency);
    els.kpiPretax.textContent = fmtMoney(total.pretax_amount, currency);
    els.kpiTax.textContent = fmtMoney(total.tax_amount, currency);

    var count = 0;
    (data.by_account || []).forEach(function (a) { count += num(a.count); });
    if (count) els.kpiRecords.textContent = fmtInt(count);

    var granLabel = data.granularity || state.granularity;
    var granRows = (data.granularity_rows || '').toUpperCase();
    var granText = granLabel;
    if (granRows && granRows !== granLabel) {
      // 回退场景：要 MONTH 但库里只有 DAY，标签会写成 DAY->MONTH
      granText = granLabel + '（实际按 ' + granRows + ' 行统计）';
    }
    els.trendHint.textContent = granText +
      ' · ' + (data.start || currentStart() || '—') + ' ~ ' + (data.end || currentEnd() || '—') +
      (currency ? ' · ' + currency : '');

    renderLineChart(data.series || [], currency);
    renderPieChart(data.by_vendor || [], currency);
    renderBarChart(data.by_account || [], currency);
  }

  /* ---------------- 图表 ---------------- */

  function hasEcharts() {
    return typeof window.echarts !== 'undefined' && !!window.echarts;
  }

  function getChart(key, el) {
    if (!hasEcharts()) return null;
    if (!state.charts[key]) {
      if (!el || !el.clientWidth) return null;
      state.charts[key] = window.echarts.init(el);
    }
    return state.charts[key];
  }

  function resizeCharts() {
    Object.keys(state.charts).forEach(function (k) {
      if (state.charts[k]) state.charts[k].resize();
    });
  }

  function toggleEmpty(emptyEl, chartEl, isEmpty) {
    emptyEl.hidden = !isEmpty;
    chartEl.style.display = isEmpty ? 'none' : '';
  }

  function fallbackList(el, lines) {
    // 图表库不可用时的兜底：至少把数据完整列出来，不留空白
    var html = '<ul class="chart-fallback">';
    lines.forEach(function (line) {
      html += '<li>' + escapeHtml(line) + '</li>';
    });
    html += '</ul>';
    el.innerHTML = html;
  }

  function renderLineChart(series, currency) {
    var empty = !series || !series.length;
    toggleEmpty(els.emptyLine, els.chartLine, empty);
    if (empty) return;

    var labels = series.map(function (s) { return s.date; });
    var values = series.map(function (s) { return num(s.amount); });

    var chart = getChart('line', els.chartLine);
    if (!chart) {
      fallbackList(els.chartLine, series.map(function (s) {
        return s.date + '　' + fmtMoney(s.amount, currency);
      }));
      return;
    }

    chart.setOption({
      color: PALETTE,
      grid: { left: 56, right: 20, top: 28, bottom: 52 },
      tooltip: {
        trigger: 'axis',
        valueFormatter: function (v) { return fmtMoney(v, currency); }
      },
      xAxis: {
        type: 'category',
        data: labels,
        boundaryGap: false,
        axisLabel: { color: '#8a929e', hideOverlap: true }
      },
      yAxis: {
        type: 'value',
        name: '金额',
        nameTextStyle: { color: '#8a929e' },
        axisLabel: { color: '#8a929e', formatter: function (v) { return currency + v; } },
        splitLine: { lineStyle: { color: 'rgba(140,150,165,.18)' } }
      },
      dataZoom: [
        { type: 'inside', start: 0, end: 100 },
        { type: 'slider', height: 18, bottom: 8, start: 0, end: 100 }
      ],
      series: [{
        name: '消费金额',
        type: 'line',
        smooth: true,
        showSymbol: false,
        data: values,
        areaStyle: { opacity: 0.12 },
        lineStyle: { width: 2 }
      }]
    }, true);
  }

  function renderPieChart(items, currency) {
    var empty = !items || !items.length;
    toggleEmpty(els.emptyPie, els.chartPie, empty);
    if (empty) return;

    var sorted = items.slice().sort(function (a, b) { return num(b.amount_base) - num(a.amount_base); });
    var top = sorted.slice(0, 10);
    var rest = sorted.slice(10);

    var data = top.map(function (it) {
      return {
        name: state.vendorNames[it.key] || it.key || '未知',
        value: num(it.amount_base)
      };
    });

    if (rest.length) {
      var restSum = rest.reduce(function (acc, it) { return acc + num(it.amount_base); }, 0);
      data.push({ name: '其他', value: restSum });
    }

    var chart = getChart('pie', els.chartPie);
    if (!chart) {
      fallbackList(els.chartPie, data.map(function (d) { return d.name + '　' + fmtMoney(d.value, currency); }));
      return;
    }

    chart.setOption({
      color: PALETTE,
      tooltip: { trigger: 'item', valueFormatter: function (v) { return fmtMoney(v, currency); } },
      legend: { type: 'scroll', bottom: 0, textStyle: { color: '#8a929e', fontSize: 11 } },
      series: [{
        name: '供应商占比',
        type: 'pie',
        radius: ['42%', '68%'],
        center: ['50%', '45%'],
        avoidLabelOverlap: true,
        itemStyle: { borderRadius: 3 },
        label: { color: '#8a929e', formatter: '{b}\n{d}%' },
        data: data
      }]
    }, true);
  }

  function renderBarChart(items, currency) {
    var empty = !items || !items.length;
    toggleEmpty(els.emptyBar, els.chartBar, empty);
    if (empty) return;

    var names = items.map(function (a) { return a.key || '未命名'; });
    var values = items.map(function (a) { return num(a.amount_base); });

    var chart = getChart('bar', els.chartBar);
    if (!chart) {
      fallbackList(els.chartBar, items.map(function (a) {
        return (a.key || '未命名') + '　' + fmtMoney(a.amount_base, currency);
      }));
      return;
    }

    chart.setOption({
      color: PALETTE,
      grid: { left: 60, right: 16, top: 28, bottom: 40 },
      tooltip: {
        trigger: 'axis',
        axisPointer: { type: 'shadow' },
        valueFormatter: function (v) { return fmtMoney(v, currency); }
      },
      xAxis: {
        type: 'category',
        data: names,
        axisLabel: { color: '#8a929e', hideOverlap: true }
      },
      yAxis: {
        type: 'value',
        axisLabel: { color: '#8a929e', formatter: function (v) { return currency + v; } },
        splitLine: { lineStyle: { color: 'rgba(140,150,165,.18)' } }
      },
      series: [{
        name: '账号消费',
        type: 'bar',
        barMaxWidth: 42,
        itemStyle: { borderRadius: [3, 3, 0, 0] },
        data: values
      }]
    }, true);
  }

  /* ---------------- 明细 ---------------- */

  function loadRecords() {
    var params = new URLSearchParams();
    addIf(params, 'start', apiStart());
    addIf(params, 'end', apiEnd());
    addIf(params, 'account', els.account.value);
    addIf(params, 'vendor', els.vendor.value);
    addIf(params, 'category', els.category.value);
    // 粒度用「硬过滤」，且必须与汇总实际使用的那一套一致；
    // record_type 同理——汇总默认只算 detail，明细表就不能混进厂商合计行。
    addIf(params, 'granularity', state.effectiveGranularity);
    addIf(params, 'record_type', state.recordType);
    params.set('limit', String(state.limit));
    params.set('offset', String(state.offset));

    return apiFetch(API_BASE + '/records?' + params.toString()).then(function (data) {
      renderRecords(data);
    });
  }

  function renderRecords(data) {
    var items = Array.isArray(data.items) ? data.items : [];
    var total = num(data.total);

    els.tableBody.innerHTML = '';
    els.tableEmpty.hidden = items.length > 0;

    items.forEach(function (it) {
      var tr = document.createElement('tr');

      var tdDate = document.createElement('td');
      tdDate.textContent = it.date || '';
      var g = (it.granularity || '').toUpperCase();
      if (g === 'DAY' || g === 'MONTH') {
        var tag = document.createElement('span');
        tag.className = 'muted';
        tag.textContent = g === 'MONTH' ? ' 月' : ' 日';
        tdDate.appendChild(tag);
        tdDate.title = '粒度：' + g;
      }
      tr.appendChild(tdDate);

      function textCell(value, title) {
        var td = document.createElement('td');
        td.textContent = value == null ? '' : value;
        if (title) td.title = title;
        tr.appendChild(td);
        return td;
      }

      textCell(it.account || '');
      textCell(state.vendorNames[it.vendor] || it.vendor || '', it.vendor || '');
      textCell(state.categoryNames[it.category] || it.category || '', it.category || '');
      textCell(it.item || '');
      textCell(it.fee_type || '');

      var tdAmount = document.createElement('td');
      tdAmount.className = 'num';
      tdAmount.textContent = fmtMoney(it.amount, it.currency);
      tr.appendChild(tdAmount);

      var tdBase = document.createElement('td');
      tdBase.className = 'num';
      tdBase.textContent = fmtMoney(it.amount_base, it.base_currency);
      tr.appendChild(tdBase);

      var tdTax = document.createElement('td');
      tdTax.className = 'num';
      tdTax.textContent = fmtMoney(it.tax_amount, it.currency);
      tr.appendChild(tdTax);

      els.tableBody.appendChild(tr);
    });

    els.kpiRecords.textContent = fmtInt(total);

    var from = total === 0 ? 0 : state.offset + 1;
    var to = Math.min(state.offset + state.limit, total);
    els.tableCount.textContent = fmtInt(total) + ' 条';
    els.pageInfo.textContent = '第 ' + fmtInt(from) + '-' + fmtInt(to) + ' 条 / 共 ' + fmtInt(total) + ' 条';
    els.btnPrev.disabled = state.offset <= 0;
    els.btnNext.disabled = state.offset + state.limit >= total;
  }

  /* ---------------- 采集 / 导出 / 推送 ---------------- */

  function doCollect() {
    clearError();
    busy(els.btnCollect, true);
    var body = {
      start: apiStart(),
      end: apiEnd(),
      granularity: state.granularity
    };
    if (els.account.value) body.accounts = [els.account.value];

    apiFetch(API_BASE + '/collect', { method: 'POST', body: body })
      .then(function (data) {
        var results = Array.isArray(data.results) ? data.results : [];
        var ok = results.filter(function (r) { return r.status !== 'error' && r.status !== 'failed'; });
        var msgs = results.map(function (r) {
          return (r.account || '-') + '：' + (r.records != null ? r.records + ' 条' : '') +
            (r.message ? '（' + r.message + '）' : '');
        });
        showToast('采集完成（成功 ' + ok.length + '/' + results.length + '）' +
          (msgs.length ? '　' + msgs.join('；') : ''));
        return loadHealth().then(function () { return refresh(); });
      })
      .catch(function (err) { showError(err.message); })
      .then(function () { busy(els.btnCollect, false); });
  }

  function doExport() {
    clearError();
    var params = new URLSearchParams();
    params.set('format', 'csv');
    addIf(params, 'start', apiStart());
    addIf(params, 'end', apiEnd());
    addIf(params, 'account', els.account.value);
    addIf(params, 'vendor', els.vendor.value);
    // 导出跟着当前看板口径走：同一套粒度、同一个 record_type
    addIf(params, 'granularity', state.effectiveGranularity);
    addIf(params, 'record_type', state.recordType);
    try {
      window.open(API_BASE + '/export?' + params.toString(), '_blank');
    } catch (e) {
      showError('无法打开导出链接：' + e.message);
    }
  }

  function doPush() {
    clearError();
    var name = (els.pushSink && els.pushSink.value) || '';
    if (!name) {
      showError('未配置任何业务出口（integrations）');
      return;
    }
    busy(els.btnPush, true);
    var body = {
      integration: name,
      start: apiStart(),
      end: apiEnd()
    };
    if (els.account.value) body.account = els.account.value;
    // 推送与看板同口径：只推当前这套粒度的数据，接收方不会拿到 DAY+MONTH 混合
    if (state.effectiveGranularity) body.granularity = state.effectiveGranularity;
    if (state.recordType) body.record_type = state.recordType;

    apiFetch(API_BASE + '/push', { method: 'POST', body: body })
      .then(function (data) {
        var pushed = data.count != null ? data.count : (data.pushed != null ? data.pushed : 0);
        var skipped = data.skipped != null ? data.skipped : 0;
        showToast('推送完成：新增 ' + fmtInt(pushed) + ' 条' +
          (skipped ? '，跳过已投递 ' + fmtInt(skipped) + ' 条' : '') +
          (data.message ? '（' + data.message + '）' : ''));
      })
      .catch(function (err) { showError(err.message); })
      .then(function () { busy(els.btnPush, false); });
  }

  /* ---------------- 启动 ---------------- */

  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', init);
  } else {
    init();
  }
})();
