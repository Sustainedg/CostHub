/* CostHub · 看板视图：总览、明细、对账/异常、归档、财务目标、投递记录 */
(function () {
  'use strict';

  var CH = window.CH;
  if (!CH) return;

  var state = CH.state;
  var api = CH.api;
  var ui = CH.ui;
  var filters = CH.filters;
  var utils = CH.utils;
  var meta = CH.meta;
  var esc = utils.escapeHtml;
  var num = utils.num;
  var addIf = utils.addIf;

  var RECORD_COLUMNS = [
    { key: 'date', label: '日期', sortKey: 'date', always: true },
    { key: 'granularity', label: '口径', sortKey: 'granularity', optional: true },
    { key: 'channel', label: '渠道', sortKey: 'channel', optional: true },
    { key: 'account', label: '账号', sortKey: 'account', always: true },
    { key: 'api_key', label: 'Key', sortKey: 'api_key', optional: true },
    { key: 'maas_type', label: '业务类型', sortKey: 'maas_type', optional: true },
    { key: 'name', label: '名称', sortKey: 'name', always: true },
    { key: 'amount', label: '金额', sortKey: 'amount', numeric: true, optional: true },
    { key: 'amount_base', label: '折算金额', sortKey: 'amount_base', numeric: true, always: true },
    { key: 'tax', label: '税', sortKey: 'tax_amount', numeric: true, optional: true }
  ];
  var COLUMN_PREF_KEY = 'costhub.records.columns';

  var searchTimer = null;

  function $(id) { return CH.$(id); }

  function setLoading(viewName, on) {
    var view = $('view-' + viewName);
    if (view) view.classList.toggle('is-loading', !!on);
  }

  function currentView() { return state.currentRoute.view; }

  function recordCols() {
    return RECORD_COLUMNS.filter(function (c) {
      return c.always || state.records.visibleCols[c.key] !== false;
    });
  }

  function loadColumnPrefs() {
    try {
      var raw = window.localStorage.getItem(COLUMN_PREF_KEY);
      if (!raw) return;
      var saved = JSON.parse(raw);
      if (!saved || typeof saved !== 'object') return;
      RECORD_COLUMNS.forEach(function (c) {
        if (!c.always && typeof saved[c.key] === 'boolean') state.records.visibleCols[c.key] = saved[c.key];
      });
    } catch (e) { /* ignore */ }
  }

  function saveColumnPrefs() {
    try { window.localStorage.setItem(COLUMN_PREF_KEY, JSON.stringify(state.records.visibleCols)); } catch (e) { /* ignore */ }
  }

  function pill(text, kind) {
    return '<span class="pill ' + (kind || '') + '">' + esc(text) + '</span>';
  }

  function deltaEl(id, current, previous) {
    var el = $(id);
    if (!el) return;
    if (!state.compare || previous == null || previous === 0) {
      el.textContent = '—';
      el.className = 'delta';
      return;
    }
    var pct = (num(current) - num(previous)) / Math.abs(previous) * 100;
    var up = pct >= 0;
    el.textContent = (up ? '▲ ' : '▼ ') + Math.abs(pct).toFixed(1) + '%';
    el.className = 'delta ' + (up ? 'up' : 'down');
  }

  /* ---- 总览 ---- */

  function fetchSummary() {
    var params = new URLSearchParams();
    params.set('granularity', state.filters.granularity);
    filters.addFilterParams(params);
    return api.fetch(CH.API_BASE + '/summary?' + params.toString());
  }

  function fetchPreviousSummary() {
    var prev = utils.previousRange(filters.apiStart(), filters.apiEnd(), state.filters.granularity);
    if (!prev) return Promise.resolve(null);
    var params = new URLSearchParams();
    params.set('granularity', state.filters.granularity);
    params.set('start', prev.start);
    params.set('end', prev.end);
    var f = state.filters;
    addIf(params, 'account', f.account);
    addIf(params, 'vendor', f.vendor);
    addIf(params, 'category', f.category);
    return api.fetch(CH.API_BASE + '/summary?' + params.toString()).catch(function () { return null; });
  }

  function recordParams(extra) {
    var params = new URLSearchParams();
    filters.addFilterParams(params);
    addIf(params, 'granularity', state.effectiveGranularity);
    addIf(params, 'record_type', state.recordType);
    if (extra) {
      Object.keys(extra).forEach(function (k) { addIf(params, k, extra[k]); });
    }
    return params;
  }

  function refreshData() {
    var view = currentView();
    if (view !== 'overview' && view !== 'records') return Promise.resolve();
    var token = ++state.dashboardToken;
    setLoading(view, true);
    if (view === 'records') showRecordsSkeleton();

    var comparePromise = (view === 'overview' && state.compare) ? fetchPreviousSummary() : Promise.resolve(null);
    return Promise.all([fetchSummary(), comparePromise]).then(function (results) {
      if (token !== state.dashboardToken) return null;
      var data = results[0];
      state.summary = data;
      state.previousSummary = results[1];
      state.effectiveGranularity = String(data.granularity_rows || '').toUpperCase();
      state.recordType = data.record_type || 'detail';
      renderSummary(data);
      if (view === 'overview') {
        renderDeltas();
        renderOverviewCharts(data);
        return loadRecent(token);
      }
      return loadRecords(token);
    }).catch(function (err) {
      if (token !== state.dashboardToken) return;
      ui.showError(err.message || String(err));
      if (view === 'records') {
        var body = $('records-body');
        if (body) body.innerHTML = '';
        var empty = $('records-empty');
        if (empty) {
          empty.textContent = '加载失败：' + (err.message || '未知错误');
          empty.hidden = false;
        }
      }
    }).then(function () {
      if (token === state.dashboardToken) setLoading(view, false);
    });
  }

  function loadRecent(token) {
    var params = recordParams({ limit: 5, offset: 0 });
    return api.fetch(CH.API_BASE + '/records?' + params.toString()).then(function (data) {
      if (token !== state.dashboardToken) return;
      state.recent = Array.isArray(data.items) ? data.items : [];
      state.recentTotal = num(data.total);
      renderRecent();
    });
  }

  function loadRecords(token) {
    var params = recordParams({ limit: state.records.limit, offset: state.records.offset });
    return api.fetch(CH.API_BASE + '/records?' + params.toString()).then(function (data) {
      if (token !== state.dashboardToken) return;
      state.records.items = Array.isArray(data.items) ? data.items : [];
      state.records.total = num(data.total);
      renderRecords();
    });
  }

  function renderSummary(data) {
    var total = data.total || {
      amount: data.total_amount_base,
      pretax_amount: data.total_pretax_base,
      tax_amount: data.total_tax_base
    };
    var cur = data.base_currency || data.currency || 'CNY';
    var granLabel = data.granularity || state.filters.granularity;
    var rtype = data.record_type || 'detail';
    var eff = state.effectiveGranularity || '—';

    var setText = function (id, text) { var el = $(id); if (el) el.textContent = text; };
    setText('kpi-total', utils.fmtMoney(total.amount, cur));
    setText('kpi-pretax', utils.fmtMoney(total.pretax_amount, cur));
    setText('kpi-tax', utils.fmtMoney(total.tax_amount, cur));
    setText('kpi-count', utils.fmtInt(data.count || 0));

    var pillText = rtype + ' · ' + granLabel;
    CH.$$('.kpi .pill').forEach(function (el) {
      if (el.closest && el.closest('[data-kpi="total"]')) el.textContent = pillText;
      else if (el.closest && el.closest('[data-kpi="pretax"]')) el.textContent = rtype + ' · 不含税';
      else if (el.closest && el.closest('[data-kpi="tax"]')) el.textContent = rtype + ' · 税额';
      else if (el.closest && el.closest('[data-kpi="count"]')) el.textContent = rtype;
    });

    var accountCount = Array.isArray(data.by_account) ? data.by_account.length : 0;
    setText('kpi-accounts-text', '共 ' + utils.fmtInt(accountCount) + ' 个账号');

    var scopeText = '实际统计 ' + eff + ' 行 · ' +
      (rtype === 'detail' ? '仅 detail（合计行不参与统计）' : rtype) + ' · ' +
      filters.periodLabel() + ' · 基准币 ' + cur + ' · ' + utils.fmtInt(data.count || 0) + ' 条';
    setText('overview-scope-text', scopeText);
    setText('overview-scope-pill', pillText);

    var rangeLabel = state.filters.granularity === 'MONTH'
      ? '按月 · ' : '按天 · ';
    setText('trend-hint', rangeLabel + '口径 ' + granLabel + '（实际 ' + eff + ' 行）· 基准币 ' + cur + ' · 点击数据点查看明细');

    var series = Array.isArray(data.series) ? data.series : [];
    var spark = series.map(function (s) { return num(s.amount); });
    CH.charts.sparkline($('spark-total'), spark, getComputedStyle(document.documentElement).getPropertyValue('--accent').trim() || '#4f6ef7');
  }

  function renderDeltas() {
    var data = state.summary;
    var prev = state.previousSummary;
    if (!data) return;
    var cur = data.total || {};
    var prevTotal = prev ? (prev.total || {}) : null;
    deltaEl('delta-total', cur.amount, prevTotal ? prevTotal.amount : null);
    deltaEl('delta-pretax', cur.pretax_amount, prevTotal ? prevTotal.pretax_amount : null);
    deltaEl('delta-tax', cur.tax_amount, prevTotal ? prevTotal.tax_amount : null);
    deltaEl('delta-count', data.count, prev ? prev.count : null);
  }

  function renderOverviewCharts(data) {
    if (!data) return;
    var cur = data.base_currency || data.currency || 'CNY';
    var series = Array.isArray(data.series) ? data.series : [];
    var prevSeries = (state.compare && state.previousSummary && Array.isArray(state.previousSummary.series))
      ? state.previousSummary.series : [];
    CH.charts.trend($('chart-trend'), $('empty-trend'), $('fallback-trend'), {
      series: series,
      previousSeries: prevSeries,
      compare: state.compare,
      currency: cur,
      onPoint: function (point) {
        if (point && point.date) drillDate(point.date);
      }
    });

    var vendorItems = (data.by_vendor || []).map(function (it) {
      return { key: it.key, name: meta.vendorName(it.key), value: num(it.amount_base), count: num(it.count) };
    });
    CH.charts.donut($('chart-donut'), $('donut-legend'), $('empty-donut'), $('fallback-donut'), {
      items: vendorItems,
      currency: cur,
      onSelect: function (key) { drillToRecords({ vendor: key }); }
    });

    var accountItems = (data.by_account || []).map(function (it) {
      return { key: it.key, name: it.key || '未命名', value: num(it.amount_base), count: num(it.count) };
    });
    CH.charts.bars($('chart-accounts'), $('empty-accounts'), $('fallback-accounts'), {
      items: accountItems,
      currency: cur,
      onSelect: function (key) { drillToRecords({ account: key }); }
    });
  }

  function renderRecent() {
    var body = $('recent-body'), empty = $('recent-empty');
    if (!body) return;
    var items = state.recent || [];
    if (!items.length) {
      body.innerHTML = '';
      if (empty) empty.hidden = false;
      var hint0 = $('recent-hint');
      if (hint0) hint0.textContent = '最近 0 条 detail';
      return;
    }
    if (empty) empty.hidden = true;
    var hint = $('recent-hint');
    if (hint) hint.textContent = '最近 ' + items.length + ' 条 · 共 ' + utils.fmtInt(state.recentTotal || items.length) + ' 条';
    body.innerHTML = items.map(function (it, idx) {
      var gran = String(it.granularity || '').toUpperCase();
      var pillCls = it.record_type === 'total' ? 'warn' : 'info';
      var recordType = it.record_type === 'total' ? 'total' : 'detail';
      return '<tr class="clickable" data-recent-idx="' + idx + '">' +
        '<td>' + esc(it.period_label || it.date || '') + '</td>' +
        '<td>' + esc(meta.vendorName(it.vendor)) + '</td>' +
        '<td>' + esc(it.account || '') + '</td>' +
        '<td class="record-name" title="' + esc(it.name || it.item || '') + '">' + esc(it.name || it.item || '') + '</td>' +
        '<td class="num">' + esc(utils.fmtMoney(it.amount, it.currency)) + '</td>' +
        '<td class="num">' + esc(utils.fmtMoney(it.amount_base, it.base_currency || '')) + '</td>' +
        '<td>' + pill(gran + (recordType === 'total' ? ' · total' : ''), pillCls) + '</td>' +
        '</tr>';
    }).join('');
  }

  function enterOverview() {
    ui.clearError();
    if (!state.metaLoaded) {
      setLoading('overview', true);
      return meta.ensure().then(function () { setLoading('overview', false); return refreshData(); })
        .catch(function (err) { setLoading('overview', false); ui.showError(err.message); });
    }
    return refreshData();
  }

  function enterRecords() {
    ui.clearError();
    if (!state.metaLoaded) {
      setLoading('records', true);
      return meta.ensure().then(function () { setLoading('records', false); return refreshData(); })
        .catch(function (err) { setLoading('records', false); ui.showError(err.message); });
    }
    return refreshData();
  }

  function drillDate(dateStr) {
    if (!dateStr) return;
    var s = state.filters;
    s.preset = 'custom';
    s.granTouched = true;
    s.fromUrl = true;
    if (s.granularity === 'MONTH') {
      var m = String(dateStr).slice(0, 7);
      if (!utils.isMonthStr(m)) return;
      s.startMonth = m;
      s.endMonth = m;
      s.startDate = utils.monthStartStr(m);
      s.endDate = utils.monthEndStr(m);
    } else {
      if (!utils.isDateStr(dateStr)) return;
      s.startDate = dateStr;
      s.endDate = dateStr;
      s.startMonth = dateStr.slice(0, 7);
      s.endMonth = dateStr.slice(0, 7);
    }
    state.records.offset = 0;
    filters.syncControls();
    CH.router.navigate('records');
  }

  function drillToRecords(overrides) {
    var s = state.filters;
    if (overrides) {
      if (Object.prototype.hasOwnProperty.call(overrides, 'granularity') && overrides.granularity) {
        s.granularity = overrides.granularity;
      }
      if (Object.prototype.hasOwnProperty.call(overrides, 'account')) s.account = overrides.account || '';
      if (Object.prototype.hasOwnProperty.call(overrides, 'vendor')) s.vendor = overrides.vendor || '';
      if (Object.prototype.hasOwnProperty.call(overrides, 'category')) s.category = overrides.category || '';
      if (Object.prototype.hasOwnProperty.call(overrides, 'preset') && overrides.preset) s.preset = overrides.preset;
      if (overrides.startDate) s.startDate = overrides.startDate;
      if (overrides.endDate) s.endDate = overrides.endDate;
      if (overrides.startMonth) s.startMonth = overrides.startMonth;
      if (overrides.endMonth) s.endMonth = overrides.endMonth;
    }
    s.granTouched = true;
    s.fromUrl = true;
    state.records.offset = 0;
    state.records.search = '';
    var search = $('records-search');
    if (search) search.value = '';
    filters.syncControls();
    CH.router.navigate('records');
  }

  /* ---- 明细表 ---- */

  function showRecordsSkeleton() {
    var body = $('records-body');
    if (!body) return;
    var cols = recordCols().length || 10;
    var html = '';
    for (var i = 0; i < 7; i++) {
      html += '<tr class="skeleton-row"><td colspan="' + cols + '"><span class="skeleton-line"></span></td></tr>';
    }
    body.innerHTML = html;
    var empty = $('records-empty');
    if (empty) empty.hidden = true;
  }

  function renderColumnMenu() {
    var menu = $('columns-menu');
    if (!menu) return;
    menu.innerHTML = RECORD_COLUMNS.map(function (c) {
      var checked = c.always || state.records.visibleCols[c.key] !== false;
      return '<label class="column-item' + (c.always ? ' is-locked' : '') + '">' +
        '<input type="checkbox" data-col-key="' + esc(c.key) + '"' + (checked ? ' checked' : '') +
        (c.always ? ' disabled' : '') + '><span>' + esc(c.label) + (c.always ? '（固定）' : '') + '</span></label>';
    }).join('');
  }

  function renderRecordsHead() {
    var head = $('records-head');
    if (!head) return;
    var html = '';
    recordCols().forEach(function (c) {
      var mark = '';
      if (c.sortKey === state.records.sortKey) mark = state.records.sortDir === 'asc' ? '↑' : '↓';
      else mark = '↕';
      html += '<th class="' + (c.numeric ? 'num ' : '') + 'sortable" data-sort="' + esc(c.sortKey) + '">' +
        esc(c.label) + '<span class="sort-mark">' + mark + '</span></th>';
    });
    head.innerHTML = html;
  }

  function recordSearchText(it) {
    return [it.name, it.item, it.account, it.channel, it.source, it.api_key, it.maas_type, it.category, it.vendor, it.transaction_id]
      .filter(Boolean).join(' ').toLowerCase();
  }

  function filteredSortedRecords() {
    var list = state.records.items.map(function (it, idx) { return { it: it, idx: idx }; });
    var q = String(state.records.search || '').trim().toLowerCase();
    if (q) {
      list = list.filter(function (row) { return recordSearchText(row.it).indexOf(q) >= 0; });
    }
    var key = state.records.sortKey;
    if (key) {
      var dir = state.records.sortDir === 'desc' ? -1 : 1;
      var numeric = ['amount', 'amount_base', 'tax_amount'].indexOf(key) >= 0;
      list.sort(function (a, b) {
        var av = a.it[key], bv = b.it[key];
        if (numeric) return (num(av) - num(bv)) * dir || (a.idx - b.idx);
        var as = String(av == null ? '' : av), bs = String(bv == null ? '' : bv);
        var cmp = as.localeCompare(bs, 'zh-CN');
        return cmp * dir || (a.idx - b.idx);
      });
    }
    return list;
  }

  function renderRecords() {
    renderRecordsHead();
    var body = $('records-body');
    var empty = $('records-empty');
    if (!body) return;
    var items = state.records.items || [];
    var rows = filteredSortedRecords();
    var total = num(state.records.total);
    var search = String(state.records.search || '').trim();

    if (!rows.length) {
      body.innerHTML = '';
      if (empty) {
        empty.textContent = items.length ? '当前页没有匹配搜索的记录' : '暂无记录';
        empty.hidden = false;
      }
    } else {
      if (empty) empty.hidden = true;
      body.innerHTML = rows.map(function (row) {
        var it = row.it;
        var gran = String(it.granularity || '').toUpperCase();
        var rtype = it.record_type === 'total' ? 'total' : 'detail';
        var cells = '';
        recordCols().forEach(function (c) {
          if (c.key === 'date') {
            cells += '<td>' + esc(it.period_label || it.date || '') + '</td>';
          } else if (c.key === 'granularity') {
            cells += '<td>' + pill(gran + (rtype === 'total' ? ' · total' : ''), rtype === 'total' ? 'warn' : 'info') + '</td>';
          } else if (c.key === 'channel') {
            cells += '<td>' + esc(it.channel || it.source || '') + '</td>';
          } else if (c.key === 'account') {
            cells += '<td>' + esc(it.account || '') + '</td>';
          } else if (c.key === 'api_key') {
            var key = it.api_key || '';
            cells += '<td class="mono" title="' + esc(key) + '">' + esc(utils.truncate(key || '—', 22)) + '</td>';
          } else if (c.key === 'maas_type') {
            cells += '<td>' + esc(it.maas_type || '—') + '</td>';
          } else if (c.key === 'name') {
            var nm = it.name || it.item || '';
            cells += '<td class="record-name" title="' + esc(nm) + '">' + esc(nm) + '</td>';
          } else if (c.key === 'amount') {
            cells += '<td class="num">' + esc(utils.fmtMoney(it.amount, it.currency)) + '</td>';
          } else if (c.key === 'amount_base') {
            cells += '<td class="num">' + esc(utils.fmtMoney(it.amount_base, it.base_currency || '')) + '</td>';
          } else if (c.key === 'tax') {
            cells += '<td class="num">' + esc(it.tax_amount == null ? '—' : utils.fmtMoney(it.tax_amount, it.currency)) + '</td>';
          }
        });
        return '<tr class="clickable" data-record-idx="' + row.idx + '">' + cells + '</tr>';
      }).join('');
    }

    var countEl = $('records-count');
    if (countEl) {
      countEl.textContent = search
        ? ('本页 ' + rows.length + ' / ' + items.length + ' · 共 ' + utils.fmtInt(total) + ' 条')
        : (utils.fmtInt(total) + ' 条');
    }
    var scopeEl = $('records-scope-hint');
    if (scopeEl) {
      var summary = state.summary;
      var granLabel = summary ? (summary.granularity || state.filters.granularity) : state.filters.granularity;
      var eff = state.effectiveGranularity || '—';
      scopeEl.textContent = '统计口径：' + granLabel + '（实际按 ' + eff + ' 行硬过滤）· ' +
        (state.recordType === 'detail' ? '仅 detail（合计行不参与）' : state.recordType) +
        ' · ' + state.filters.granularity + ' 请求';
    }

    var from = total === 0 ? 0 : state.records.offset + 1;
    var to = Math.min(state.records.offset + items.length, total);
    var info = $('page-info');
    if (info) info.textContent = '第 ' + from + '-' + to + ' 条 / 共 ' + utils.fmtInt(total) + ' 条';
    var prev = $('btn-prev'), next = $('btn-next');
    if (prev) prev.disabled = state.records.offset <= 0;
    if (next) next.disabled = state.records.offset + state.records.limit >= total;
  }

  function openRecordDrawer(it) {
    if (!it) return;
    var cur = it.base_currency || (state.summary && state.summary.base_currency) || 'CNY';
    var gran = String(it.granularity || '').toUpperCase();
    var rtype = it.record_type || 'detail';
    var title = it.name || it.item || '记录详情';
    var sub = [it.period_label || it.date, meta.vendorName(it.vendor), it.account].filter(Boolean).join(' · ');
    var kv = '';
    function row(label, value) {
      kv += '<dt>' + esc(label) + '</dt><dd>' + value + '</dd>';
    }
    function moneyOrDash(v, currency) {
      return v == null ? '—' : esc(utils.fmtMoney(v, currency));
    }
    row('日期', esc(it.period_label || it.date || '—'));
    row('口径', pill(gran + ' · ' + rtype, rtype === 'total' ? 'warn' : 'info'));
    row('供应商', esc(meta.vendorName(it.vendor)));
    row('分类', esc(meta.categoryName(it.category)));
    row('费用类型', esc(it.fee_type || '—'));
    row('渠道', esc(it.channel || it.source || '—'));
    row('账号', esc(it.account || '—'));
    row('交易编号', '<span class="mono">' + esc(it.transaction_id || '—') + '</span>');
    if (it.api_key) row('API Key', '<span class="mono">' + esc(it.api_key) + '</span>');
    if (it.maas_type) row('业务类型', esc(it.maas_type));
    if (it.quantity != null) row('数量', esc(it.quantity) + (it.unit ? ' ' + esc(it.unit) : ''));
    row('原币金额', moneyOrDash(it.amount, it.currency) + '（' + esc(it.currency || '—') + '）');
    if (it.exchange_rate != null) row('汇率', esc(it.exchange_rate));
    row('折算金额', moneyOrDash(it.amount_base, cur) + '（' + esc(cur) + '）');
    row('税额', moneyOrDash(it.tax_amount, it.currency));
    row('不含税金额', moneyOrDash(it.pretax_amount, it.currency));
    if (it.dimensions && Object.keys(it.dimensions).length) {
      row('dimensions', '<pre class="raw">' + esc(utils.prettyJson(it.dimensions)) + '</pre>');
    }
    if (it.attributes && Object.keys(it.attributes).length) {
      row('attributes', '<pre class="raw">' + esc(utils.prettyJson(it.attributes)) + '</pre>');
    }
    if (Array.isArray(it.flags) && it.flags.length) {
      row('flags', it.flags.map(function (f) { return pill(f, 'warn'); }).join(' '));
    }
    if (it.raw && Object.keys(it.raw).length) {
      row('raw JSON', '<pre class="raw">' + esc(utils.prettyJson(it.raw)) + '</pre>');
    }

    var actions = '<div class="form-actions">' +
      (it.account ? '<button type="button" class="btn btn--sm" data-drawer-action="account" data-value="' + esc(it.account) + '">查看该账号明细</button>' : '') +
      (it.vendor ? '<button type="button" class="btn btn--sm" data-drawer-action="vendor" data-value="' + esc(it.vendor) + '">查看该供应商明细</button>' : '') +
      '<button type="button" class="btn btn--sm" data-drawer-action="close">关闭</button></div>';

    ui.openDrawer(title, sub, '<dl class="kv">' + kv + '</dl>' + actions);
  }

  function exportCsv() {
    ui.clearError();
    var params = new URLSearchParams();
    params.set('format', 'csv');
    filters.addFilterParams(params);
    addIf(params, 'granularity', state.effectiveGranularity);
    addIf(params, 'record_type', state.recordType);
    try {
      window.open(CH.API_BASE + '/export?' + params.toString(), '_blank');
      ui.showToast('已开始导出当前口径 CSV');
    } catch (e) {
      ui.showError('无法打开导出链接：' + e.message);
    }
  }

  /* ---- 采集 / 推送任务 ---- */

  function renderCollectResult(data) {
    var results = Array.isArray(data.results) ? data.results : [];
    var agg = { ok: 0, failed: 0, records: 0, inserted: 0, updated: 0, skipped: 0, warnings: 0, errors: 0 };
    results.forEach(function (r) {
      var bad = r.status === 'failed' || r.status === 'error';
      if (bad) agg.failed += 1; else agg.ok += 1;
      agg.records += num(r.records != null ? r.records : r.expense_count);
      agg.inserted += num(r.inserted);
      agg.updated += num(r.updated);
      agg.skipped += num(r.skipped);
      agg.warnings += Array.isArray(r.warnings) ? r.warnings.length : 0;
      agg.errors += Array.isArray(r.errors) ? r.errors.length : 0;
    });
    function card(label, value) {
      return '<div class="task-summary-card"><span>' + esc(label) + '</span><b>' + esc(value) + '</b></div>';
    }
    var html = '<div class="task-summary-grid">' +
      card('采集账号', agg.ok + ' / ' + results.length) +
      card('入库记录', utils.fmtInt(agg.records)) +
      card('新增', utils.fmtInt(agg.inserted)) +
      card('更新', utils.fmtInt(agg.updated)) +
      card('跳过', utils.fmtInt(agg.skipped)) +
      card('告警 / 错误', agg.warnings + ' / ' + agg.errors) +
      '</div>';

    if (!results.length) {
      html += '<p class="settings-form__hint">没有可采集的账号或目标。</p>';
      return html;
    }
    html += '<div class="table-wrap" style="border-top:0;margin-top:0"><table class="task-table"><thead><tr>' +
      '<th>账号</th><th>连接器</th><th>状态</th><th class="num">记录</th><th class="num">新增</th><th class="num">更新</th><th class="num">跳过</th><th>告警</th>' +
      '</tr></thead><tbody>';
    results.forEach(function (r) {
      var bad = r.status === 'failed' || r.status === 'error';
      var warns = Array.isArray(r.warnings) ? r.warnings : [];
      var errs = Array.isArray(r.errors) ? r.errors : [];
      html += '<tr>' +
        '<td>' + esc(r.account || '—') + '</td>' +
        '<td>' + esc(r.connector || '—') + '</td>' +
        '<td>' + pill(bad ? '失败' : '成功', bad ? 'bad' : 'ok') + '</td>' +
        '<td class="num">' + utils.fmtInt(r.records != null ? r.records : r.expense_count) + '</td>' +
        '<td class="num">' + utils.fmtInt(r.inserted) + '</td>' +
        '<td class="num">' + utils.fmtInt(r.updated) + '</td>' +
        '<td class="num">' + utils.fmtInt(r.skipped) + '</td>' +
        '<td>' + utils.fmtInt(warns.length + errs.length) + '</td>' +
        '</tr>';
      if (r.message || warns.length || errs.length) {
        html += '<tr><td colspan="8">';
        if (r.message) html += '<div class="settings-form__hint">' + esc(r.message) + '</div>';
        var shownWarns = warns.filter(function (w) { return w && w !== r.message; });
        var shownErrs = errs.filter(function (e) { return e && e !== r.message; });
        if (shownWarns.length) html += '<ul class="task-notes">' + shownWarns.map(function (w) { return '<li>' + esc(w) + '</li>'; }).join('') + '</ul>';
        if (shownErrs.length) html += '<ul class="task-notes task-error">' + shownErrs.map(function (e) { return '<li>' + esc(e) + '</li>'; }).join('') + '</ul>';
        html += '</td></tr>';
      }
    });
    html += '</tbody></table></div>';
    return html;
  }

  function renderPushResult(data) {
    var ok = data.ok !== false;
    var count = data.count != null ? data.count : (data.pushed != null ? data.pushed : (data.rows != null ? data.rows : 0));
    var skipped = data.skipped != null ? data.skipped : 0;
    function card(label, value) {
      return '<div class="task-summary-card"><span>' + esc(label) + '</span><b>' + value + '</b></div>';
    }
    var html = '<div class="task-summary-grid">' +
      card('状态', pill(ok ? '成功' : '失败', ok ? 'ok' : 'bad')) +
      card('投递条数', esc(utils.fmtInt(count))) +
      card('跳过已投递', esc(utils.fmtInt(skipped))) +
      card('目标', esc(data.integration || data.target || data.target_id || '—')) +
      '</div>';
    if (data.message) html += '<p class="settings-form__hint">' + esc(data.message) + '</p>';
    return html;
  }

  function renderTargetPushResult(data) {
    var ok = data.ok !== false;
    function card(label, value) {
      return '<div class="task-summary-card"><span>' + esc(label) + '</span><b>' + value + '</b></div>';
    }
    return '<div class="task-summary-grid">' +
      card('状态', pill(ok ? '成功' : '失败', ok ? 'ok' : 'bad')) +
      card('目标', esc(data.target_id || data.target || '—')) +
      card('已选记录', esc(utils.fmtInt(data.selected != null ? data.selected : 0))) +
      card('投递条数', esc(utils.fmtInt(data.count || 0))) +
      card('跳过已投递', esc(utils.fmtInt(data.skipped || 0))) +
      '</div>' +
      (data.message ? '<p class="settings-form__hint">' + esc(data.message) + '</p>' : '');
  }

  function doCollect() {
    ui.clearError();
    var f = state.filters;
    var body = { start: filters.apiStart(), end: filters.apiEnd(), granularity: f.granularity };
    if (f.account) body.accounts = [f.account];
    var sub = '范围 ' + filters.periodLabel() + ' · 粒度 ' + f.granularity +
      (f.account ? ' · 账号 ' + f.account : ' · 全部账号');
    var btn = $('btn-collect');
    ui.busy(btn, true);
    ui.runTask({
      title: '立即采集',
      sub: sub,
      run: function () { return api.fetch(CH.API_BASE + '/collect', { method: 'POST', body: body }); },
      render: renderCollectResult,
      after: function () {
        return CH.health.load().then(function () { return CH.router.refreshCurrent(); });
      }
    }).catch(function () {}).then(function () { ui.busy(btn, false); });
  }

  function openPushDialog() {
    var dlg = $('push-dialog');
    if (!dlg) return;
    meta.populateSelects();
    updatePushHint();
    dlg.hidden = false;
    var sink = $('push-sink');
    if (sink && !sink.options.length) {
      ui.showError('未配置任何业务出口（integrations）');
    }
  }

  function updatePushHint() {
    var hint = $('push-hint');
    if (!hint) return;
    var sink = $('push-sink');
    var name = sink ? sink.value : '';
    var f = state.filters;
    var label = name ? (meta.integrationLabel(name) + ' (' + name + ')') : '—';
    var effective = state.effectiveGranularity || f.granularity;
    hint.textContent = '推送目标：' + label +
      ' · 范围 ' + filters.periodLabel() +
      (f.account ? ' · 账号 ' + f.account : ' · 全部账号') +
      (f.vendor ? ' · 供应商 ' + meta.vendorName(f.vendor) : '') +
      ' · 粒度 ' + effective + ' · ' + state.recordType +
      (f.category ? '（分类筛选不参与后端 push 接口）' : '');
  }

  function closePushDialog() {
    var dlg = $('push-dialog');
    if (dlg) dlg.hidden = true;
  }

  function doPushFromDialog() {
    var sink = $('push-sink');
    var name = sink ? sink.value : '';
    if (!name) {
      ui.showError('未配置任何业务出口（integrations）');
      return;
    }
    closePushDialog();
    var body = {
      integration: name,
      start: filters.apiStart(),
      end: filters.apiEnd()
    };
    var f = state.filters;
    if (f.account) body.account = f.account;
    if (f.vendor) body.vendor = f.vendor;
    if (state.effectiveGranularity) body.granularity = state.effectiveGranularity;
    if (state.recordType) body.record_type = state.recordType;
    ui.runTask({
      title: '推送到业务出口',
      sub: '目标：' + name + ' · 范围 ' + filters.periodLabel(),
      run: function () { return api.fetch(CH.API_BASE + '/push', { method: 'POST', body: body }); },
      render: renderPushResult,
      after: function () {
        if (currentView() === 'deliveries' || currentView() === 'targets') return loadDeliveries();
        return null;
      }
    }).catch(function () {});
  }

  /* ---- 对账与异常 ---- */

  function enterReconcile() {
    ui.clearError();
    setLoading('reconcile', true);
    return Promise.all([
      api.fetch(CH.API_BASE + '/reconcile?limit=500'),
      api.fetch(CH.API_BASE + '/anomalies?limit=500')
    ]).then(function (res) {
      state.reconcile = Array.isArray(res[0].items) ? res[0].items : [];
      state.anomalies = Array.isArray(res[1].items) ? res[1].items : [];
      renderReconcileKpis();
      renderReconTable();
      renderAnomalyTable();
      updateNavBadge();
    }).catch(function (err) {
      ui.showError(err.message || String(err));
    }).then(function () { setLoading('reconcile', false); });
  }

  function updateNavBadge() {
    var badge = $('nav-recon-badge');
    if (!badge) return;
    var issues = (state.reconcile || []).filter(function (r) { return r.status && r.status !== 'ok'; }).length +
      (state.anomalies || []).length;
    if (issues > 0) {
      badge.hidden = false;
      badge.textContent = issues > 99 ? '99+' : String(issues);
    } else {
      badge.hidden = true;
    }
  }

  function renderReconcileKpis() {
    var ok = 0, mismatch = 0, missing = 0;
    (state.reconcile || []).forEach(function (r) {
      if (r.status === 'ok') ok += 1;
      else if (r.status === 'missing_total') missing += 1;
      else if (r.status === 'mismatch') mismatch += 1;
    });
    var set = function (id, v) { var el = $(id); if (el) el.textContent = utils.fmtInt(v); };
    set('recon-kpi-ok', ok);
    set('recon-kpi-mismatch', mismatch);
    set('recon-kpi-missing', missing);
    set('recon-kpi-anomalies', (state.anomalies || []).length);
  }

  function reconStatusMeta(status) {
    if (status === 'ok') return { cls: 'ok', text: '一致' };
    if (status === 'mismatch') return { cls: 'bad', text: '不一致' };
    if (status === 'missing_total') return { cls: 'warn', text: '缺合计行' };
    return { cls: 'info', text: status || '未知' };
  }

  function renderReconTable() {
    var body = $('recon-body'), empty = $('recon-empty');
    if (!body) return;
    var filter = state.reconFilter || 'all';
    var rows = (state.reconcile || []).filter(function (r) {
      return filter === 'all' || (r.status || '') === filter;
    });
    if (!rows.length) {
      body.innerHTML = '';
      if (empty) { empty.textContent = '暂无对账结果（先执行一次采集）'; empty.hidden = false; }
      return;
    }
    if (empty) empty.hidden = true;
    body.innerHTML = rows.map(function (r) {
      var total = r.total_amount_base != null ? r.total_amount_base : r.total;
      var detail = r.detail_amount_base != null ? r.detail_amount_base : r.detail;
      var diff = r.diff;
      var cur = (state.summary && state.summary.base_currency) || 'CNY';
      var sm = reconStatusMeta(r.status);
      return '<tr class="clickable" data-recon-account="' + esc(r.account || '') + '" data-recon-period="' + esc(r.period || '') + '" data-recon-gran="' + esc(r.granularity || '') + '">' +
        '<td>' + esc(r.account || '—') + '</td>' +
        '<td>' + esc(r.source || '—') + '</td>' +
        '<td>' + esc(r.period || '—') + '</td>' +
        '<td>' + esc((r.granularity || '').toUpperCase()) + '</td>' +
        '<td class="num">' + esc(utils.fmtMoney(total, cur)) + '</td>' +
        '<td class="num">' + esc(utils.fmtMoney(detail, cur)) + '</td>' +
        '<td class="num">' + esc(diff == null ? '—' : utils.fmtMoney(diff, cur)) + '</td>' +
        '<td>' + pill(sm.text, sm.cls) + '</td>' +
        '<td class="clip" title="' + esc(r.message || '') + '">' + esc(r.message || '—') + '</td>' +
        '</tr>';
    }).join('');
  }

  function renderAnomalyTable() {
    var body = $('anomaly-body'), empty = $('anomaly-empty');
    if (!body) return;
    var items = state.anomalies || [];
    if (!items.length) {
      body.innerHTML = '';
      if (empty) { empty.textContent = '暂无异常记录'; empty.hidden = false; }
      return;
    }
    if (empty) empty.hidden = true;
    body.innerHTML = items.map(function (a, idx) {
      var sev = String(a.severity || 'info').toLowerCase();
      var sevCls = sev === 'warning' ? 'warn' : (sev === 'error' || sev === 'critical' ? 'bad' : 'info');
      var payload = utils.prettyJson(a.payload);
      var canDrill = a.account && a.period;
      var detail = '<td colspan="5">' +
        (payload ? '<pre class="raw">' + esc(payload) + '</pre>' : '<p class="settings-form__hint">该异常没有额外 payload。</p>') +
        (canDrill ? '<div class="form-actions" style="margin-top:10px"><button type="button" class="btn btn--sm" data-anomaly-drill="1" data-account="' + esc(a.account) + '" data-period="' + esc(a.period) + '">查看相关明细</button></div>' : '') +
        '</td>';
      return '<tr class="clickable" data-anomaly-idx="' + idx + '">' +
        '<td>' + pill(a.kind || 'unknown', sevCls) + '</td>' +
        '<td>' + esc(a.severity || 'info') + '</td>' +
        '<td>' + esc(a.period || '—') + '</td>' +
        '<td>' + esc(a.account || '—') + '</td>' +
        '<td class="clip" title="' + esc(a.message || '') + '">' + esc(a.message || '—') + '</td>' +
        '</tr>' +
        '<tr class="detail-row" data-anomaly-detail="' + idx + '" hidden>' + detail + '</tr>';
    }).join('');
  }

  function drillFromReconcile(account, period, granularity) {
    var s = state.filters;
    s.account = account || '';
    s.vendor = '';
    s.category = '';
    s.preset = 'custom';
    s.granTouched = true;
    s.fromUrl = true;
    var g = String(granularity || '').toUpperCase();
    if (g === 'MONTH' || (period && period.length === 7)) {
      var m = String(period || '').slice(0, 7);
      if (utils.isMonthStr(m)) {
        s.granularity = 'MONTH';
        s.startMonth = m;
        s.endMonth = m;
        s.startDate = utils.monthStartStr(m);
        s.endDate = utils.monthEndStr(m);
      }
    } else if (period && utils.isDateStr(period)) {
      s.granularity = 'DAY';
      s.startDate = period;
      s.endDate = period;
      s.startMonth = period.slice(0, 7);
      s.endMonth = period.slice(0, 7);
    }
    state.records.offset = 0;
    state.records.search = '';
    var search = $('records-search');
    if (search) search.value = '';
    filters.syncControls();
    CH.router.navigate('records');
  }

  /* ---- 归档 ---- */

  function enterArchives() {
    ui.clearError();
    setLoading('archives', true);
    return api.fetch(CH.API_BASE + '/archives?limit=200').then(function (data) {
      state.archives = Array.isArray(data.items) ? data.items : [];
      renderArchives();
    }).catch(function (err) {
      ui.showError(err.message || String(err));
    }).then(function () { setLoading('archives', false); });
  }

  function renderArchives() {
    var body = $('archives-body'), empty = $('archives-empty');
    if (!body) return;
    var items = state.archives || [];
    if (!items.length) {
      body.innerHTML = '';
      if (empty) { empty.textContent = '暂无归档记录'; empty.hidden = false; }
      return;
    }
    if (empty) empty.hidden = true;
    body.innerHTML = items.map(function (it, idx) {
      var sha = String(it.sha256 || '');
      return '<tr class="clickable" data-archive-idx="' + idx + '">' +
        '<td>' + esc(it.source || '—') + '</td>' +
        '<td>' + esc(it.account || '—') + '</td>' +
        '<td>' + esc(it.period || '—') + '</td>' +
        '<td>' + esc(String(it.granularity || '').toUpperCase()) + '</td>' +
        '<td>' + pill(it.kind || '—', it.kind === 'normalized' ? 'ok' : 'info') + '</td>' +
        '<td class="num">' + esc(utils.fmtInt(it.record_count)) + '</td>' +
        '<td class="num">' + esc(utils.fmtMoney(it.amount_base, it.currency || '')) + '</td>' +
        '<td class="mono" title="' + esc(sha) + '">' + esc(utils.truncate(sha || '—', 14)) + '</td>' +
        '<td>' + esc(utils.formatDateTime(it.created_at)) + '</td>' +
        '</tr>';
    }).join('');
  }

  function openArchiveDrawer(it) {
    if (!it) return;
    var kv = '';
    function row(label, value) { kv += '<dt>' + esc(label) + '</dt><dd>' + value + '</dd>'; }
    row('来源', esc(it.source || '—'));
    row('账号', esc(it.account || '—'));
    row('周期', esc(it.period || '—'));
    row('粒度', esc(String(it.granularity || '').toUpperCase()));
    row('类型', pill(it.kind || '—', it.kind === 'normalized' ? 'ok' : 'info'));
    row('条数', esc(utils.fmtInt(it.record_count)));
    row('折算金额', esc(utils.fmtMoney(it.amount_base, it.currency || '')));
    row('SHA256', '<span class="mono">' + esc(it.sha256 || '—') + '</span>');
    row('文件路径', '<span class="mono">' + esc(it.file_path || '—') + '</span>');
    row('归档时间', esc(utils.formatDateTime(it.created_at)));
    ui.openDrawer('归档详情', (it.source || '') + ' · ' + (it.period || ''), '<dl class="kv">' + kv + '</dl>');
  }

  /* ---- 财务目标 ---- */

  function csvList(text) {
    return String(text || '').split(',').map(function (x) { return x.trim(); }).filter(function (x) { return x !== ''; });
  }

  function targetScopeText(t) {
    var bits = [];
    var scope = (t && t.scope) || {};
    if (scope.accounts && scope.accounts.length) bits.push('账号:' + scope.accounts.join('/'));
    if (scope.vendors && scope.vendors.length) bits.push('供应商:' + scope.vendors.join('/'));
    if (scope.categories && scope.categories.length) bits.push('分类:' + scope.categories.join('/'));
    if (scope.granularity) bits.push('粒度:' + scope.granularity);
    var rt = scope.record_type === '' || scope.record_type === 'all' ? 'all' : (scope.record_type || 'detail');
    bits.push('记录:' + rt);
    return bits.join('　');
  }

  function loadTargets() {
    return api.fetch(CH.API_BASE + '/targets').then(function (data) {
      state.targetsData = data;
      state.targets = Array.isArray(data.targets) ? data.targets : [];
      if (data.meta) {
        state.targetsMeta = data.meta;
        if (Array.isArray(data.meta.integrations)) state.integrationsMeta = data.meta.integrations;
      }
      renderTargets();
      return data;
    });
  }

  function loadDeliveries() {
    return api.fetch(CH.API_BASE + '/deliveries?limit=100').then(function (data) {
      state.deliveries = Array.isArray(data.items) ? data.items : [];
      renderDeliveries();
      if (currentView() === 'targets') renderTargets();
      return data;
    });
  }

  function enterTargets() {
    ui.clearError();
    setLoading('targets', true);
    return Promise.all([loadTargets(), loadDeliveries()]).catch(function (err) {
      ui.showError(err.message || String(err));
    }).then(function () { setLoading('targets', false); });
  }

  function enterDeliveries() {
    ui.clearError();
    setLoading('deliveries', true);
    return loadDeliveries().catch(function (err) {
      ui.showError(err.message || String(err));
    }).then(function () { setLoading('deliveries', false); });
  }

  function findTarget(id) {
    var items = state.targets || [];
    for (var i = 0; i < items.length; i++) {
      if ((items[i].id || items[i].target_id) === id) return items[i];
    }
    return null;
  }

  function renderTargets() {
    var body = $('targets-body'), empty = $('targets-empty');
    if (!body) return;
    var items = state.targets || [];
    var hint = $('targets-hint');
    if (hint) {
      var file = state.targetsData && state.targetsData.meta && state.targetsData.meta.targets_file;
      hint.textContent = file ? ('目标文件：' + file + '（按 target_id 独立幂等）') : '配置 targets.json 中的多实例财务出口目标。';
    }
    if (!items.length) {
      body.innerHTML = '';
      if (empty) empty.hidden = false;
      return;
    }
    if (empty) empty.hidden = true;
    var lastByTarget = {};
    (state.deliveries || []).forEach(function (d) {
      if (d.target_id && !lastByTarget[d.target_id]) lastByTarget[d.target_id] = d;
    });
    body.innerHTML = items.map(function (t) {
      var id = t.id || t.target_id || '';
      var integration = t.integration || '';
      var mode = (meta.integrationMeta(integration) || {}).delivery_mode || 'append';
      var enabled = t.enabled !== false;
      var last = lastByTarget[id];
      var lastHtml = last
        ? (pill(last.status === 'ok' ? '成功' : '失败', last.status === 'ok' ? 'ok' : 'bad') + ' <span class="hint">' + esc(utils.formatDateTime(last.delivered_at)) + '</span>')
        : '<span class="hint">暂无投递</span>';
      return '<tr data-target-id="' + esc(id) + '">' +
        '<td><b>' + esc(t.name || id) + '</b><div class="hint">' + esc(id) + '</div></td>' +
        '<td>' + esc(meta.integrationLabel(integration)) + ' ' + pill(mode, 'info') + '</td>' +
        '<td class="wrap-cell">' + esc(targetScopeText(t)) + '</td>' +
        '<td>' + lastHtml + '</td>' +
        '<td>' + pill(enabled ? '启用' : '停用', enabled ? 'ok' : '') + '</td>' +
        '<td>' +
        '<div class="form-actions">' +
        '<button type="button" class="btn btn--sm" data-action="edit" data-id="' + esc(id) + '">编辑</button>' +
        '<button type="button" class="btn btn--sm btn--primary" data-action="push" data-id="' + esc(id) + '"' +
        (enabled ? '' : ' disabled title="目标已停用"') + '>立即推送</button>' +
        '<button type="button" class="btn btn--sm btn--danger" data-action="delete" data-id="' + esc(id) + '">删除</button>' +
        '</div></td></tr>';
    }).join('');
  }

  function renderDeliveries() {
    var body = $('deliveries-body'), empty = $('deliveries-empty');
    if (!body) return;
    var items = state.deliveries || [];
    var hint = $('deliveries-hint');
    if (hint) hint.textContent = '最近 ' + items.length + ' 条投递幂等账本日志';
    if (!items.length) {
      body.innerHTML = '';
      if (empty) empty.hidden = false;
      return;
    }
    if (empty) empty.hidden = true;
    body.innerHTML = items.map(function (it) {
      var ok = it.status === 'ok';
      var key = String(it.dedup_key || '');
      return '<tr>' +
        '<td>' + esc(it.target_id || '—') + '</td>' +
        '<td>' + esc(meta.integrationLabel(it.integration || '')) + '</td>' +
        '<td>' + pill(ok ? '成功' : '失败', ok ? 'ok' : 'bad') + '</td>' +
        '<td class="mono" title="' + esc(key) + '">' + esc(utils.truncate(key || '—', 18)) + '</td>' +
        '<td>' + esc(utils.formatDateTime(it.delivered_at)) + '</td>' +
        '<td class="wrap-cell">' + esc(it.message || '—') + '</td>' +
        '</tr>';
    }).join('');
  }

  function renderTargetSchema(integration, values) {
    CH.settings.renderSchemaForm($('target-schema'), meta.integrationSchemaFor(integration), values || {}, []);
  }

  function openTargetForm(t) {
    var wrap = $('target-form-wrap');
    if (!wrap) return;
    state.editingTarget = t ? (t.id || t.target_id) : null;
    wrap.hidden = false;
    var title = $('target-form-title');
    if (title) title.textContent = t ? ('编辑财务目标：' + (t.name || t.id || t.target_id)) : '新增财务目标';
    var idEl = $('target-id');
    if (idEl) {
      idEl.value = t ? (t.id || t.target_id || '') : '';
      idEl.readOnly = !!t;
    }
    var nameEl = $('target-name');
    if (nameEl) nameEl.value = t ? (t.name || '') : '';
    var enabledEl = $('target-enabled');
    if (enabledEl) enabledEl.checked = t ? (t.enabled !== false) : true;
    var intEl = $('target-integration');
    if (intEl) {
      intEl.innerHTML = '';
      (state.integrationsMeta || []).forEach(function (it) {
        if (!it || !it.name) return;
        var opt = document.createElement('option');
        opt.value = it.name;
        opt.textContent = (it.label || it.name) + ' (' + it.name + ')';
        intEl.appendChild(opt);
      });
      if (t && t.integration) intEl.value = t.integration;
    }
    var scope = (t && t.scope) || {};
    var setVal = function (id, v) { var el = $(id); if (el) el.value = v; };
    setVal('target-scope-accounts', (scope.accounts || []).join(', '));
    setVal('target-scope-vendors', (scope.vendors || []).join(', '));
    setVal('target-scope-categories', (scope.categories || []).join(', '));
    setVal('target-scope-granularity', scope.granularity || '');
    setVal('target-scope-record-type', (scope.record_type === '' || scope.record_type === 'all') ? 'all' : (scope.record_type || 'detail'));
    renderTargetSchema(intEl ? intEl.value : '', (t && t.options) || {});
    var hint = $('target-form-hint');
    if (hint) hint.textContent = '敏感字段保持掩码表示不修改；留空表示不启用该配置。';
    try { wrap.scrollIntoView({ behavior: 'smooth', block: 'start' }); } catch (e) { /* ignore */ }
  }

  function closeTargetForm() {
    state.editingTarget = null;
    var wrap = $('target-form-wrap');
    if (!wrap) return;
    wrap.hidden = true;
    var form = $('target-form');
    if (form && typeof form.reset === 'function') form.reset();
    var idEl = $('target-id');
    if (idEl) idEl.readOnly = false;
  }

  function saveTarget(e) {
    if (e) e.preventDefault();
    var id = $('target-id') ? String($('target-id').value || '').trim() : '';
    var integrationEl = $('target-integration');
    var integration = integrationEl ? integrationEl.value : '';
    if (!id) { ui.showError('请填写目标 id'); return; }
    if (!integration) { ui.showError('请选择业务出口'); return; }
    var schemaValues;
    try {
      schemaValues = CH.settings.collectSchemaForm($('target-schema'), meta.integrationSchemaFor(integration));
    } catch (err) {
      ui.showError(err.message);
      return;
    }
    var payload = {
      name: ($('target-name') && String($('target-name').value || '').trim()) || id,
      integration: integration,
      enabled: !!($('target-enabled') && $('target-enabled').checked),
      scope: {
        accounts: csvList($('target-scope-accounts') && $('target-scope-accounts').value),
        vendors: csvList($('target-scope-vendors') && $('target-scope-vendors').value),
        categories: csvList($('target-scope-categories') && $('target-scope-categories').value),
        granularity: ($('target-scope-granularity') && $('target-scope-granularity').value) || '',
        record_type: (($('target-scope-record-type') && $('target-scope-record-type').value) === 'all')
          ? '' : (($('target-scope-record-type') && $('target-scope-record-type').value) || 'detail')
      },
      options: schemaValues
    };
    var btn = $('btn-save-target');
    ui.busy(btn, true);
    api.fetch(CH.API_BASE + '/targets/' + encodeURIComponent(id), { method: 'PUT', body: payload })
      .then(function (data) {
        state.targetsData = data;
        state.targets = Array.isArray(data.targets) ? data.targets : state.targets;
        if (data.meta) state.targetsMeta = data.meta;
        closeTargetForm();
        renderTargets();
        ui.showToast('财务目标已保存', 'ok');
        loadDeliveries().catch(function () {});
      })
      .catch(function (err) { ui.showError(err.message); })
      .then(function () { ui.busy(btn, false); });
  }

  function pushTargetById(id, btn) {
    if (!id) return;
    if (btn) ui.busy(btn, true);
    ui.runTask({
      title: '推送财务目标',
      sub: '目标：' + id + '（按目标 scope 与幂等账本投递）',
      run: function () {
        return api.fetch(CH.API_BASE + '/targets/' + encodeURIComponent(id) + '/push', {
          method: 'POST', body: { dry_run: false, force: false }
        });
      },
      render: renderTargetPushResult,
      after: function () {
        return Promise.all([loadTargets(), loadDeliveries()]);
      }
    }).catch(function () {}).then(function () { if (btn) ui.busy(btn, false); });
  }

  function onTargetListClick(e) {
    var btn = e.target.closest('button[data-action]');
    if (!btn) return;
    var id = btn.getAttribute('data-id');
    var action = btn.getAttribute('data-action');
    if (action === 'edit') {
      openTargetForm(findTarget(id));
    } else if (action === 'push') {
      pushTargetById(id, btn);
    } else if (action === 'delete') {
      ui.confirm('确定删除财务目标「' + id + '」吗？该目标的投递账本不会自动清理。', { title: '删除财务目标', okText: '删除' }).then(function (ok) {
        if (!ok) return;
        api.fetch(CH.API_BASE + '/targets/' + encodeURIComponent(id), { method: 'DELETE' })
          .then(function (data) {
            state.targetsData = data;
            state.targets = Array.isArray(data.targets) ? data.targets : [];
            if (data.meta) state.targetsMeta = data.meta;
            renderTargets();
            ui.showToast('财务目标已删除', 'ok');
            loadDeliveries().catch(function () {});
          })
          .catch(function (err) { ui.showError(err.message); });
      });
    }
  }

  function openNewTargetFor(integration) {
    return CH.dashboard.enterTargetsForPlugin(integration);
  }

  /* ---- 视图注册 ---- */

  CH.views.overview = {
    title: '总览',
    crumb: '工作台 / 总览',
    enter: enterOverview
  };
  CH.views.records = {
    title: '明细记录',
    crumb: '工作台 / 明细记录',
    enter: enterRecords
  };
  CH.views.reconcile = {
    title: '对账与异常',
    crumb: '工作台 / 对账与异常',
    enter: enterReconcile
  };
  CH.views.archives = {
    title: '账单归档',
    crumb: '工作台 / 账单归档',
    enter: enterArchives
  };
  CH.views.targets = {
    title: '财务目标',
    crumb: '分发 / 财务目标',
    enter: enterTargets
  };
  CH.views.deliveries = {
    title: '投递记录',
    crumb: '分发 / 投递记录',
    enter: enterDeliveries
  };

  CH.dashboard = {
    init: function () {
      loadColumnPrefs();
      renderColumnMenu();

      // topbar / filters
      var datePresets = $('date-presets');
      if (datePresets) {
        datePresets.addEventListener('click', function (e) {
          var btn = e.target.closest('button[data-preset]');
          if (!btn) return;
          filters.setPreset(btn.getAttribute('data-preset'));
          CH.app.onFiltersChanged();
        });
      }
      var granSeg = $('gran-seg');
      if (granSeg) {
        granSeg.addEventListener('click', function (e) {
          var btn = e.target.closest('button[data-gran]');
          if (!btn) return;
          filters.setGranularity(btn.getAttribute('data-gran'), { user: true });
          state.records.offset = 0;
          CH.app.onFiltersChanged();
        });
      }
      CH.$$('#custom-range input').forEach(function (input) {
        input.addEventListener('change', function () {
          var s = state.filters;
          s.preset = 'custom';
          s.fromUrl = true;
          s.granTouched = true;
          if (input.id === 'start-date') { s.startDate = input.value; s.startMonth = s.startDate.slice(0, 7); }
          if (input.id === 'end-date') { s.endDate = input.value; s.endMonth = s.endDate.slice(0, 7); }
          if (input.id === 'start-month') { s.startMonth = input.value; s.startDate = utils.monthStartStr(s.startMonth); }
          if (input.id === 'end-month') { s.endMonth = input.value; s.endDate = utils.monthEndStr(s.endMonth); }
          filters.syncControls();
          state.records.offset = 0;
          CH.app.onFiltersChanged();
        });
      });

      var accFilter = $('filter-account');
      var vendorFilter = $('filter-vendor');
      var catFilter = $('filter-category');
      if (accFilter) accFilter.addEventListener('change', function () { state.filters.account = accFilter.value; state.records.offset = 0; CH.app.onFiltersChanged(); });
      if (vendorFilter) vendorFilter.addEventListener('change', function () { state.filters.vendor = vendorFilter.value; state.records.offset = 0; CH.app.onFiltersChanged(); });
      if (catFilter) catFilter.addEventListener('change', function () { state.filters.category = catFilter.value; state.records.offset = 0; CH.app.onFiltersChanged(); });
      var clearBtn = $('btn-clear-filters');
      if (clearBtn) {
        clearBtn.addEventListener('click', function () {
          state.filters.account = '';
          state.filters.vendor = '';
          state.filters.category = '';
          state.records.offset = 0;
          filters.syncControls();
          CH.app.onFiltersChanged();
        });
      }
      var chips = $('filter-chips');
      if (chips) {
        chips.addEventListener('click', function (e) {
          var btn = e.target.closest('button[data-chip-reset]');
          if (!btn) return;
          var key = btn.getAttribute('data-chip-reset');
          var s = state.filters;
          if (key === 'gran') { filters.setGranularity('DAY', { user: true }); }
          else if (key === 'date') { filters.setPreset('30d'); }
          else if (key === 'account') s.account = '';
          else if (key === 'vendor') s.vendor = '';
          else if (key === 'category') s.category = '';
          state.records.offset = 0;
          filters.syncControls();
          CH.app.onFiltersChanged();
        });
      }

      // overview
      CH.$$('.kpi:not(.kpi--static)').forEach(function (k) {
        var open = function () { drillToRecords(); };
        k.addEventListener('click', open);
        k.addEventListener('keydown', function (e) {
          if (e.key === 'Enter' || e.key === ' ') { e.preventDefault(); open(); }
        });
      });
      var compare = $('chk-compare');
      if (compare) {
        compare.checked = state.compare;
        compare.addEventListener('change', function () {
          state.compare = !!compare.checked;
          if (currentView() === 'overview') refreshData();
        });
      }
      var allRecords = $('btn-all-records');
      if (allRecords) allRecords.addEventListener('click', function () {
        state.records.offset = 0;
        CH.router.navigate('records');
      });
      var recentBody = $('recent-body');
      if (recentBody) recentBody.addEventListener('click', function (e) {
        var tr = e.target.closest('tr[data-recent-idx]');
        if (!tr) return;
        var idx = Number(tr.getAttribute('data-recent-idx'));
        openRecordDrawer(state.recent[idx]);
      });

      // records
      var search = $('records-search');
      if (search) {
        search.value = state.records.search || '';
        search.addEventListener('input', function () {
          if (searchTimer) clearTimeout(searchTimer);
          searchTimer = setTimeout(function () {
            state.records.search = search.value.trim();
            renderRecords();
            if (CH.app.syncFiltersToUrl) CH.app.syncFiltersToUrl(true);
          }, 200);
        });
      }
      var columnsBtn = $('btn-columns');
      var columnsMenu = $('columns-menu');
      if (columnsBtn && columnsMenu) {
        columnsBtn.addEventListener('click', function (e) {
          e.stopPropagation();
          columnsMenu.hidden = !columnsMenu.hidden;
        });
        columnsMenu.addEventListener('click', function (e) { e.stopPropagation(); });
        columnsMenu.addEventListener('change', function (e) {
          var cb = e.target.closest('input[data-col-key]');
          if (!cb) return;
          var key = cb.getAttribute('data-col-key');
          var col = RECORD_COLUMNS.filter(function (c) { return c.key === key; })[0];
          if (!col || col.always) return;
          state.records.visibleCols[key] = !!cb.checked;
          saveColumnPrefs();
          renderRecords();
        });
        document.addEventListener('click', function () { if (columnsMenu) columnsMenu.hidden = true; });
      }
      var head = $('records-head');
      if (head) {
        head.addEventListener('click', function (e) {
          var th = e.target.closest('th[data-sort]');
          if (!th) return;
          var key = th.getAttribute('data-sort');
          if (state.records.sortKey === key) {
            state.records.sortDir = state.records.sortDir === 'asc' ? 'desc' : 'asc';
          } else {
            state.records.sortKey = key;
            state.records.sortDir = key === 'date' ? 'desc' : 'asc';
          }
          renderRecords();
          if (CH.app.syncFiltersToUrl) CH.app.syncFiltersToUrl(true);
        });
      }
      var recordsBody = $('records-body');
      if (recordsBody) recordsBody.addEventListener('click', function (e) {
        var tr = e.target.closest('tr[data-record-idx]');
        if (!tr) return;
        var idx = Number(tr.getAttribute('data-record-idx'));
        openRecordDrawer(state.records.items[idx]);
      });
      var pageSize = $('page-size');
      if (pageSize) {
        pageSize.value = String(state.records.limit);
        pageSize.addEventListener('change', function () {
          state.records.limit = Number(pageSize.value) || 100;
          state.records.offset = 0;
          refreshData();
        });
      }
      var prevBtn = $('btn-prev');
      if (prevBtn) prevBtn.addEventListener('click', function () {
        if (state.records.offset <= 0) return;
        state.records.offset = Math.max(0, state.records.offset - state.records.limit);
        refreshData();
      });
      var nextBtn = $('btn-next');
      if (nextBtn) nextBtn.addEventListener('click', function () {
        if (state.records.offset + state.records.limit >= state.records.total) return;
        state.records.offset += state.records.limit;
        refreshData();
      });
      var exportBtn = $('btn-export-csv');
      if (exportBtn) exportBtn.addEventListener('click', exportCsv);
      var openPush = $('btn-open-push');
      if (openPush) openPush.addEventListener('click', openPushDialog);

      // push dialog
      var pushMask = $('push-dialog-mask');
      if (pushMask) pushMask.addEventListener('click', closePushDialog);
      var pushClose = $('push-dialog-close');
      if (pushClose) pushClose.addEventListener('click', closePushDialog);
      var pushCancel = $('btn-push-cancel');
      if (pushCancel) pushCancel.addEventListener('click', closePushDialog);
      var pushConfirm = $('btn-push-confirm');
      if (pushConfirm) pushConfirm.addEventListener('click', doPushFromDialog);
      var sink = $('push-sink');
      if (sink) sink.addEventListener('change', updatePushHint);

      // reconcile
      var reconFilter = $('recon-filter');
      if (reconFilter) {
        reconFilter.addEventListener('click', function (e) {
          var btn = e.target.closest('button[data-status]');
          if (!btn) return;
          state.reconFilter = btn.getAttribute('data-status') || 'all';
          CH.$$('button', reconFilter).forEach(function (b) { b.classList.toggle('active', b === btn); });
          renderReconTable();
        });
      }
      var reconBody = $('recon-body');
      if (reconBody) reconBody.addEventListener('click', function (e) {
        var tr = e.target.closest('tr[data-recon-account]');
        if (!tr) return;
        drillFromReconcile(
          tr.getAttribute('data-recon-account'),
          tr.getAttribute('data-recon-period'),
          tr.getAttribute('data-recon-gran')
        );
      });
      var anomalyBody = $('anomaly-body');
      if (anomalyBody) anomalyBody.addEventListener('click', function (e) {
        var drill = e.target.closest('button[data-anomaly-drill]');
        if (drill) {
          e.stopPropagation();
          drillFromReconcile(
            drill.getAttribute('data-account'),
            drill.getAttribute('data-period'),
            'DAY'
          );
          return;
        }
        var tr = e.target.closest('tr[data-anomaly-idx]');
        if (!tr) return;
        var idx = tr.getAttribute('data-anomaly-idx');
        var detail = anomalyBody.querySelector('tr[data-anomaly-detail="' + idx + '"]');
        if (detail) detail.hidden = !detail.hidden;
      });

      // archives
      var archivesBody = $('archives-body');
      if (archivesBody) archivesBody.addEventListener('click', function (e) {
        var tr = e.target.closest('tr[data-archive-idx]');
        if (!tr) return;
        var idx = Number(tr.getAttribute('data-archive-idx'));
        openArchiveDrawer(state.archives[idx]);
      });

      // targets
      var addTarget = $('btn-add-target');
      if (addTarget) addTarget.addEventListener('click', function () { openTargetForm(null); });
      var targetsBody = $('targets-body');
      if (targetsBody) targetsBody.addEventListener('click', onTargetListClick);
      var targetForm = $('target-form');
      if (targetForm) targetForm.addEventListener('submit', saveTarget);
      var cancelTarget = $('btn-cancel-target');
      if (cancelTarget) cancelTarget.addEventListener('click', closeTargetForm);
      var targetInt = $('target-integration');
      if (targetInt) targetInt.addEventListener('change', function () { renderTargetSchema(targetInt.value, {}); });
      var refreshTargets = $('btn-refresh-targets');
      if (refreshTargets) refreshTargets.addEventListener('click', function () {
        ui.clearError();
        Promise.all([loadTargets(), loadDeliveries()]).then(function () { ui.showToast('财务目标已刷新'); })
          .catch(function (err) { ui.showError(err.message); });
      });
      var goDeliveries = $('btn-targets-go-deliveries');
      if (goDeliveries) goDeliveries.addEventListener('click', function () { CH.router.navigate('deliveries'); });
      var refreshDeliveries = $('btn-refresh-deliveries');
      if (refreshDeliveries) refreshDeliveries.addEventListener('click', function () {
        ui.clearError();
        loadDeliveries().then(function () { ui.showToast('投递记录已刷新'); })
          .catch(function (err) { ui.showError(err.message); });
      });

      // drawer actions
      var drawerBody = $('drawer-body');
      if (drawerBody) drawerBody.addEventListener('click', function (e) {
        var btn = e.target.closest('[data-drawer-action]');
        if (!btn) return;
        var action = btn.getAttribute('data-drawer-action');
        if (action === 'close') { ui.closeDrawer(); return; }
        if (action === 'account') {
          var av = btn.getAttribute('data-value');
          ui.closeDrawer();
          drillToRecords({ account: av, vendor: '', category: '' });
        } else if (action === 'vendor') {
          var vv = btn.getAttribute('data-value');
          ui.closeDrawer();
          drillToRecords({ vendor: vv });
        }
      });
    },

    refreshData: refreshData,
    doCollect: doCollect,
    exportCsv: exportCsv,
    openRecordDrawer: openRecordDrawer,
    enterTargetsForPlugin: function (integration) {
      return CH.router.navigate('targets').then(function () {
        openTargetForm(null);
        var intEl = $('target-integration');
        if (intEl && integration) {
          var exists = Array.prototype.some.call(intEl.options, function (o) { return o.value === integration; });
          if (exists) intEl.value = integration;
        }
        renderTargetSchema(intEl ? intEl.value : integration, {});
      }).catch(function () {});
    },
    openNewTargetFor: openNewTargetFor,
    onThemeChange: function () {
      if (currentView() === 'overview' && state.summary) renderOverviewCharts(state.summary);
    }
  };
})();
