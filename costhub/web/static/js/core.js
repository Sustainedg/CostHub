/* CostHub · 前端核心：状态、工具、API、筛选器、UI 基元（原生 JS，零构建） */
(function () {
  'use strict';

  var CH = window.CH = window.CH || {};
  CH.API_BASE = '/api';
  CH.views = CH.views || {};

  var state = CH.state = {
    user: null,
    meta: null,
    metaLoaded: false,
    metaPromise: null,
    accounts: [],
    connectors: [],
    connectorMeta: [],
    integrationsMeta: [],
    vendors: [],
    vendorNames: {},
    categories: [],
    categoryNames: {},
    dimensions: [],
    credentialModeMap: {},
    filters: {
      preset: '30d',
      granularity: 'DAY',
      startDate: '',
      endDate: '',
      startMonth: '',
      endMonth: '',
      account: '',
      vendor: '',
      category: '',
      granTouched: false,
      fromUrl: false
    },
    compare: true,
    summary: null,
    previousSummary: null,
    effectiveGranularity: '',
    recordType: 'detail',
    records: {
      items: [],
      total: 0,
      limit: 100,
      offset: 0,
      search: '',
      sortKey: '',
      sortDir: 'asc',
      visibleCols: { granularity: true, channel: true, api_key: true, maas_type: true, amount: true, tax: true }
    },
    recent: [],
    reconcile: [],
    anomalies: [],
    reconFilter: 'all',
    archives: [],
    targets: [],
    targetsMeta: null,
    deliveries: [],
    settings: null,
    settingsLoaded: false,
    editingAccount: null,
    editingIntegration: null,
    editingTarget: null,
    installedPlugins: [],
    pluginsTab: 'installed',
    marketplacePlugins: [],
    uploadPluginFile: null,
    health: null,
    charts: {},
    dashboardToken: 0,
    currentRoute: { view: 'overview', sub: '', query: new URLSearchParams() }
  };

  CH.$ = function (id) { return document.getElementById(id); };
  CH.$$ = function (sel, root) {
    return Array.prototype.slice.call((root || document).querySelectorAll(sel));
  };

  /* ---- 工具 ---- */
  function num(v) {
    var n = Number(v);
    return isFinite(n) ? n : 0;
  }

  function pad2(n) { return (n < 10 ? '0' : '') + n; }

  function fmtMoney(v, currency) {
    var n = num(v);
    var cur = String(currency || '').toUpperCase();
    var sym = '';
    if (!cur || cur === 'CNY' || cur === 'RMB') sym = '¥';
    else if (cur === 'USD') sym = '$';
    else if (cur === 'EUR') sym = '€';
    else if (cur === 'GBP') sym = '£';
    else if (cur === 'JPY') sym = '¥';
    var text = n.toLocaleString('zh-CN', { minimumFractionDigits: 2, maximumFractionDigits: 2 });
    return sym ? (sym + text) : (cur + ' ' + text);
  }

  function fmtCompactMoney(v, currency) {
    var n = num(v);
    var abs = Math.abs(n);
    var cur = String(currency || '').toUpperCase();
    var sym = (!cur || cur === 'CNY' || cur === 'RMB') ? '¥' : (cur === 'USD' ? '$' : (cur === 'EUR' ? '€' : cur + ' '));
    if (abs >= 100000000) return sym + (n / 100000000).toFixed(1) + '亿';
    if (abs >= 10000) return sym + (n / 10000).toFixed(abs >= 100000 ? 0 : 1) + '万';
    return sym + n.toLocaleString('zh-CN', { maximumFractionDigits: 0 });
  }

  function fmtInt(v) {
    return num(v).toLocaleString('zh-CN');
  }

  function fmtPct(v) {
    var n = Number(v);
    if (!isFinite(n)) return '—';
    return (n >= 0 ? '+' : '') + n.toFixed(1) + '%';
  }

  function escapeHtml(s) {
    return String(s == null ? '' : s)
      .replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;')
      .replace(/"/g, '&quot;').replace(/'/g, '&#39;');
  }

  function formatDateTime(iso) {
    if (!iso) return '—';
    var d = new Date(iso);
    if (isNaN(d.getTime())) return String(iso);
    return d.toLocaleString('zh-CN', { hour12: false });
  }

  function todayUtcDate() {
    var n = new Date();
    return new Date(Date.UTC(n.getFullYear(), n.getMonth(), n.getDate()));
  }

  function dateStr(d) {
    return d.getUTCFullYear() + '-' + pad2(d.getUTCMonth() + 1) + '-' + pad2(d.getUTCDate());
  }

  function todayStr() { return dateStr(todayUtcDate()); }

  function parseDate(s) {
    var m = /^(\d{4})-(\d{2})-(\d{2})$/.exec(String(s || ''));
    if (!m) return null;
    var d = new Date(Date.UTC(Number(m[1]), Number(m[2]) - 1, Number(m[3])));
    if (d.getUTCFullYear() !== Number(m[1]) || d.getUTCMonth() !== Number(m[2]) - 1 || d.getUTCDate() !== Number(m[3])) return null;
    return d;
  }

  function isDateStr(s) { return !!parseDate(s); }

  function isMonthStr(s) { return /^\d{4}-(0[1-9]|1[0-2])$/.test(String(s || '')); }

  function addDaysStr(s, delta) {
    var d = parseDate(s);
    if (!d) return '';
    d.setUTCDate(d.getUTCDate() + delta);
    return dateStr(d);
  }

  function dayDiff(a, b) {
    var da = parseDate(a), db = parseDate(b);
    if (!da || !db) return 0;
    return Math.round((da.getTime() - db.getTime()) / 86400000);
  }

  function monthStartStr(month) {
    return isMonthStr(month) ? month + '-01' : '';
  }

  function monthEndStr(month) {
    var m = /^(\d{4})-(\d{2})$/.exec(String(month || ''));
    if (!m) return '';
    var d = new Date(Date.UTC(Number(m[1]), Number(m[2]), 0));
    return dateStr(d);
  }

  function addMonthsStr(month, delta) {
    var m = /^(\d{4})-(\d{2})$/.exec(String(month || ''));
    if (!m) return '';
    var d = new Date(Date.UTC(Number(m[1]), Number(m[2]) - 1 + delta, 1));
    return d.getUTCFullYear() + '-' + pad2(d.getUTCMonth() + 1);
  }

  function monthDiff(a, b) {
    var ma = /^(\d{4})-(\d{2})$/.exec(String(a || ''));
    var mb = /^(\d{4})-(\d{2})$/.exec(String(b || ''));
    if (!ma || !mb) return 0;
    return (Number(ma[1]) - Number(mb[1])) * 12 + (Number(ma[2]) - Number(mb[2]));
  }

  function previousRange(start, end, granularity) {
    if (!start || !end) return null;
    if (granularity === 'MONTH') {
      var sm = start.slice(0, 7), em = end.slice(0, 7);
      if (!isMonthStr(sm) || !isMonthStr(em)) return null;
      var count = Math.max(1, monthDiff(em, sm) + 1);
      var prevEndMonth = addMonthsStr(sm, -1);
      var prevStartMonth = addMonthsStr(prevEndMonth, -(count - 1));
      return {
        start: monthStartStr(prevStartMonth),
        end: monthEndStr(prevEndMonth),
        startMonth: prevStartMonth,
        endMonth: prevEndMonth
      };
    }
    if (!isDateStr(start) || !isDateStr(end)) return null;
    var days = Math.max(1, dayDiff(end, start) + 1);
    var pEnd = addDaysStr(start, -1);
    var pStart = addDaysStr(pEnd, -(days - 1));
    return { start: pStart, end: pEnd };
  }

  function prettyJson(value) {
    if (value == null || value === '') return '';
    if (typeof value === 'string') {
      try { return JSON.stringify(JSON.parse(value), null, 2); } catch (e) { return value; }
    }
    try { return JSON.stringify(value, null, 2); } catch (e) { return String(value); }
  }

  function truncate(s, max) {
    var text = String(s == null ? '' : s);
    if (text.length <= max) return text;
    return text.slice(0, Math.max(0, max - 1)) + '…';
  }

  CH.utils = {
    num: num,
    fmtMoney: fmtMoney,
    fmtCompactMoney: fmtCompactMoney,
    fmtInt: fmtInt,
    fmtPct: fmtPct,
    escapeHtml: escapeHtml,
    formatDateTime: formatDateTime,
    todayStr: todayStr,
    parseDate: parseDate,
    isDateStr: isDateStr,
    isMonthStr: isMonthStr,
    addDaysStr: addDaysStr,
    dayDiff: dayDiff,
    monthStartStr: monthStartStr,
    monthEndStr: monthEndStr,
    addMonthsStr: addMonthsStr,
    monthDiff: monthDiff,
    previousRange: previousRange,
    prettyJson: prettyJson,
    truncate: truncate
  };

  /* ---- 筛选器 ---- */
  var filters = CH.filters = {};
  function f() { return state.filters; }

  function addIf(params, key, value) {
    if (value !== null && value !== undefined && String(value) !== '') {
      params.set(key, String(value));
    }
  }
  CH.utils.addIf = addIf;

  filters.apiStart = function () {
    var s = state.filters;
    if (s.granularity === 'MONTH') {
      return monthStartStr(s.startMonth) || (isDateStr(s.startDate) ? s.startDate.slice(0, 7) + '-01' : '');
    }
    return s.startDate || monthStartStr(s.startMonth);
  };

  filters.apiEnd = function () {
    var s = state.filters;
    if (s.granularity === 'MONTH') {
      return monthEndStr(s.endMonth) || (isDateStr(s.endDate) ? s.endDate.slice(0, 7) + '-' + monthEndStr(s.endDate.slice(0, 7)).slice(8) : '');
    }
    return s.endDate || monthEndStr(s.endMonth);
  };

  filters.periodLabel = function () {
    var s = state.filters;
    if (s.granularity === 'MONTH') {
      return (s.startMonth || '—') + ' ~ ' + (s.endMonth || '—');
    }
    return (filters.apiStart() || '—') + ' ~ ' + (filters.apiEnd() || '—');
  };

  filters.presetRange = function (preset, granularity) {
    var today = todayStr();
    var start = today, end = today;
    if (preset === '7d') {
      start = addDaysStr(today, -6);
    } else if (preset === '30d') {
      start = addDaysStr(today, -29);
    } else if (preset === 'month') {
      start = today.slice(0, 7) + '-01';
      end = monthEndStr(today.slice(0, 7));
    } else {
      return null;
    }
    return {
      startDate: start,
      endDate: end,
      startMonth: start.slice(0, 7),
      endMonth: end.slice(0, 7)
    };
  };

  function assignRange(r) {
    var s = state.filters;
    s.startDate = r.startDate || '';
    s.endDate = r.endDate || '';
    s.startMonth = r.startMonth || (s.startDate ? s.startDate.slice(0, 7) : '');
    s.endMonth = r.endMonth || (s.endDate ? s.endDate.slice(0, 7) : '');
  }

  filters.setPreset = function (preset, opts) {
    opts = opts || {};
    var s = state.filters;
    if (preset !== 'custom') {
      var r = filters.presetRange(preset, s.granularity);
      if (r) assignRange(r);
    }
    s.preset = preset;
    if (!opts.silent) filters.syncControls();
  };

  filters.setGranularity = function (gran, opts) {
    opts = opts || {};
    gran = String(gran || 'DAY').toUpperCase() === 'MONTH' ? 'MONTH' : 'DAY';
    var s = state.filters;
    var old = s.granularity;
    if (gran === old) {
      if (opts.user) s.granTouched = true;
      if (!opts.silent) filters.syncControls();
      return;
    }
    if (gran === 'MONTH') {
      if (s.startDate) s.startMonth = s.startDate.slice(0, 7);
      if (s.endDate) s.endMonth = s.endDate.slice(0, 7);
    } else {
      if (s.startMonth) s.startDate = monthStartStr(s.startMonth);
      if (s.endMonth) s.endDate = monthEndStr(s.endMonth);
    }
    s.granularity = gran;
    if (s.preset !== 'custom') {
      var r = filters.presetRange(s.preset, gran);
      if (r) assignRange(r);
    }
    if (opts.user) s.granTouched = true;
    if (!opts.silent) filters.syncControls();
  };

  filters.applyDefaultGranularity = function (gran) {
    var g = String(gran || 'DAY').toUpperCase();
    if (g !== 'DAY' && g !== 'MONTH') g = 'DAY';
    var s = state.filters;
    if (s.granTouched || s.fromUrl) return;
    filters.setGranularity(g, { silent: true });
  };

  filters.initDefaults = function () {
    var s = state.filters;
    filters.setGranularity(s.granularity || 'DAY', { silent: true });
    filters.setPreset(s.preset || '30d', { silent: true });
    s.granTouched = false;
    s.fromUrl = false;
    filters.syncControls();
  };

  filters.applyFromQuery = function (query) {
    if (!query) return false;
    var keys = ['gran', 'preset', 'start', 'end', 'start_month', 'end_month', 'account', 'vendor', 'category'];
    var hasAny = false;
    for (var i = 0; i < keys.length; i++) {
      if (query.has(keys[i])) { hasAny = true; break; }
    }
    if (!hasAny) return false;
    var s = state.filters;
    s.fromUrl = true;
    var gran = String(query.get('gran') || '').toUpperCase();
    if (gran === 'DAY' || gran === 'MONTH') {
      s.granularity = gran;
      s.granTouched = true;
    }
    var preset = query.get('preset');
    if (preset === '7d' || preset === '30d' || preset === 'month' || preset === 'custom') s.preset = preset;
    var qStart = query.get('start') || '';
    var qEnd = query.get('end') || '';
    var qStartMonth = query.get('start_month') || '';
    var qEndMonth = query.get('end_month') || '';
    if (s.granularity === 'MONTH') {
      if (isMonthStr(qStartMonth)) s.startMonth = qStartMonth;
      else if (isDateStr(qStart)) s.startMonth = qStart.slice(0, 7);
      if (isMonthStr(qEndMonth)) s.endMonth = qEndMonth;
      else if (isDateStr(qEnd)) s.endMonth = qEnd.slice(0, 7);
      if (s.startMonth) s.startDate = monthStartStr(s.startMonth);
      if (s.endMonth) s.endDate = monthEndStr(s.endMonth);
    } else {
      if (isDateStr(qStart)) s.startDate = qStart;
      else if (isMonthStr(qStartMonth)) s.startDate = monthStartStr(qStartMonth);
      if (isDateStr(qEnd)) s.endDate = qEnd;
      else if (isMonthStr(qEndMonth)) s.endDate = monthEndStr(qEndMonth);
      if (s.startDate) s.startMonth = s.startDate.slice(0, 7);
      if (s.endDate) s.endMonth = s.endDate.slice(0, 7);
    }
    s.account = query.get('account') || '';
    s.vendor = query.get('vendor') || '';
    s.category = query.get('category') || '';
    filters.syncControls();
    return true;
  };

  filters.toQueryParams = function (opts) {
    opts = opts || {};
    var s = state.filters;
    var p = new URLSearchParams();
    p.set('gran', s.granularity);
    p.set('preset', s.preset);
    addIf(p, 'start', filters.apiStart());
    addIf(p, 'end', filters.apiEnd());
    if (s.granularity === 'MONTH') {
      addIf(p, 'start_month', s.startMonth);
      addIf(p, 'end_month', s.endMonth);
    }
    addIf(p, 'account', s.account);
    addIf(p, 'vendor', s.vendor);
    addIf(p, 'category', s.category);
    if (opts.records) {
      addIf(p, 'limit', state.records.limit);
      addIf(p, 'offset', state.records.offset);
      addIf(p, 'q', state.records.search);
      addIf(p, 'sort', state.records.sortKey);
      addIf(p, 'dir', state.records.sortDir);
    }
    return p;
  };

  filters.addFilterParams = function (params, overrides) {
    var s = state.filters;
    var o = overrides || {};
    addIf(params, 'start', o.start !== undefined ? o.start : filters.apiStart());
    addIf(params, 'end', o.end !== undefined ? o.end : filters.apiEnd());
    addIf(params, 'account', o.account !== undefined ? o.account : s.account);
    addIf(params, 'vendor', o.vendor !== undefined ? o.vendor : s.vendor);
    addIf(params, 'category', o.category !== undefined ? o.category : s.category);
    return params;
  };

  function setActiveGroup(container, attr, value) {
    if (!container) return;
    CH.$$('button', container).forEach(function (b) {
      b.classList.toggle('active', b.getAttribute(attr) === value);
      b.setAttribute('aria-pressed', b.getAttribute(attr) === value ? 'true' : 'false');
    });
  }

  filters.syncControls = function () {
    var s = state.filters;
    setActiveGroup(CH.$('date-presets'), 'data-preset', s.preset);
    setActiveGroup(CH.$('gran-seg'), 'data-gran', s.granularity);

    var custom = CH.$('custom-range');
    if (custom) custom.hidden = s.preset !== 'custom';
    var startDate = CH.$('start-date'), endDate = CH.$('end-date');
    var startMonth = CH.$('start-month'), endMonth = CH.$('end-month');
    if (startDate) {
      startDate.classList.toggle('is-hidden', s.granularity === 'MONTH');
      endDate.classList.toggle('is-hidden', s.granularity === 'MONTH');
      startMonth.classList.toggle('is-hidden', s.granularity !== 'MONTH');
      endMonth.classList.toggle('is-hidden', s.granularity !== 'MONTH');
      if (document.activeElement !== startDate) startDate.value = filters.apiStart();
      if (document.activeElement !== endDate) endDate.value = filters.apiEnd();
      if (document.activeElement !== startMonth) startMonth.value = s.startMonth;
      if (document.activeElement !== endMonth) endMonth.value = s.endMonth;
    }

    var acc = CH.$('filter-account');
    var vendor = CH.$('filter-vendor');
    var cat = CH.$('filter-category');
    if (acc) acc.value = s.account || '';
    if (vendor) vendor.value = s.vendor || '';
    if (cat) cat.value = s.category || '';

    var chips = CH.$('filter-chips');
    if (chips) chips.innerHTML = filters.chipsHtml();
  };

  filters.chipsHtml = function () {
    var s = state.filters;
    var esc = escapeHtml;
    var html = '';
    html += '<span class="chip">粒度 <b>' + esc(s.granularity) + '</b>' +
      (s.granularity !== 'DAY' ? '<button type="button" data-chip-reset="gran" aria-label="恢复按天">×</button>' : '') + '</span>';
    html += '<span class="chip">日期 <b>' + esc(filters.periodLabel()) + '</b>' +
      '<button type="button" data-chip-reset="date" aria-label="恢复近30天">×</button></span>';

    var accLabel = s.account || '全部';
    html += '<span class="chip">账号 <b>' + esc(accLabel) + '</b>' +
      (s.account ? '<button type="button" data-chip-reset="account" aria-label="清除账号筛选">×</button>' : '') + '</span>';

    var vendorLabel = s.vendor ? (state.vendorNames[s.vendor] || s.vendor) : '全部';
    html += '<span class="chip">供应商 <b>' + esc(vendorLabel) + '</b>' +
      (s.vendor ? '<button type="button" data-chip-reset="vendor" aria-label="清除供应商筛选">×</button>' : '') + '</span>';

    var catLabel = s.category ? (state.categoryNames[s.category] || s.category) : '全部';
    html += '<span class="chip">分类 <b>' + esc(catLabel) + '</b>' +
      (s.category ? '<button type="button" data-chip-reset="category" aria-label="清除分类筛选">×</button>' : '') + '</span>';
    return html;
  };

  /* ---- UI 基元 ---- */
  var toastTimer = null;
  var confirmResolver = null;

  CH.ui = {
    showError: function (message) {
      var bar = CH.$('error-bar');
      var text = CH.$('error-bar-text');
      if (!bar || !text) { try { window.alert(message); } catch (e) {} return; }
      text.textContent = '操作失败：' + message;
      bar.hidden = false;
      var toast = CH.$('toast');
      if (toast) toast.hidden = true;
    },
    clearError: function () {
      var bar = CH.$('error-bar');
      if (bar) bar.hidden = true;
    },
    showToast: function (message, kind) {
      var el = CH.$('toast');
      var text = CH.$('toast-text');
      if (!el || !text) return;
      text.textContent = message;
      el.className = 'toast' + (kind ? ' toast--' + kind : '');
      el.hidden = false;
      if (toastTimer) clearTimeout(toastTimer);
      toastTimer = setTimeout(function () { el.hidden = true; }, kind === 'error' ? 6000 : 4200);
    },
    busy: function (btn, on) {
      if (!btn) return;
      btn.classList.toggle('is-busy', !!on);
      btn.disabled = !!on;
    },
    openDrawer: function (title, sub, html) {
      var t = CH.$('drawer-title'), s = CH.$('drawer-sub'), b = CH.$('drawer-body');
      if (!t || !b) return;
      t.textContent = title || '详情';
      if (s) s.textContent = sub || '';
      b.innerHTML = html || '';
      var d = CH.$('drawer');
      if (d) d.setAttribute('aria-hidden', 'false');
      document.body.classList.add('drawer-open');
    },
    closeDrawer: function () {
      document.body.classList.remove('drawer-open');
      var d = CH.$('drawer');
      if (d) d.setAttribute('aria-hidden', 'true');
    },
    closeTask: function () {
      var modal = CH.$('task-dialog');
      if (modal && !modal.hidden) {
        if (modal.getAttribute('data-running') === '1') return;
        modal.hidden = true;
        modal.setAttribute('data-running', '0');
      }
    },
    confirm: function (message, opts) {
      opts = opts || {};
      var dlg = CH.$('confirm-dialog');
      if (!dlg) return Promise.resolve(window.confirm(message));
      var titleEl = CH.$('confirm-title');
      var msgEl = CH.$('confirm-message');
      var okBtn = CH.$('confirm-ok');
      var cancelBtn = CH.$('confirm-cancel');
      if (titleEl) titleEl.textContent = opts.title || '确认操作';
      if (msgEl) msgEl.textContent = message || '确定继续吗？';
      if (okBtn) {
        okBtn.textContent = opts.okText || '确认';
        okBtn.className = 'btn ' + (opts.danger === false ? 'btn--primary' : 'btn--danger');
      }
      if (confirmResolver) {
        var previous = confirmResolver;
        confirmResolver = null;
        previous(false);
      }
      dlg.hidden = false;
      return new Promise(function (resolve) {
        confirmResolver = resolve;
        var focusEl = cancelBtn || okBtn;
        if (focusEl) { try { focusEl.focus(); } catch (e) { /* ignore */ } }
      });
    },
    resolveConfirm: function (value) {
      var dlg = CH.$('confirm-dialog');
      if (dlg) dlg.hidden = true;
      if (confirmResolver) {
        var resolver = confirmResolver;
        confirmResolver = null;
        resolver(!!value);
      }
    },
    openTask: function (title, sub) {
      var modal = CH.$('task-dialog');
      if (!modal) return;
      CH.$('task-title').textContent = title || '任务执行中';
      CH.$('task-sub').textContent = sub || '';
      var progress = CH.$('task-progress');
      if (progress) progress.hidden = false;
      var status = CH.$('task-status');
      if (status) status.textContent = '正在处理，请稍候…';
      var result = CH.$('task-result');
      if (result) result.innerHTML = '';
      var close = CH.$('task-close');
      if (close) close.disabled = true;
      modal.hidden = false;
      modal.setAttribute('data-running', '1');
    },
    finishTask: function (html, ok) {
      var modal = CH.$('task-dialog');
      var progress = CH.$('task-progress');
      var result = CH.$('task-result');
      var close = CH.$('task-close');
      if (progress) progress.hidden = true;
      if (result) result.innerHTML = html || '';
      if (close) close.disabled = false;
      if (modal) modal.setAttribute('data-running', '0');
      if (!ok) {
        var status = CH.$('task-status');
        if (status) status.textContent = '执行失败';
      }
    },
    runTask: function (opts) {
      CH.ui.openTask(opts.title, opts.sub);
      return Promise.resolve()
        .then(function () { return opts.run(); })
        .then(function (data) {
          var html = opts.render ? opts.render(data) : '';
          CH.ui.finishTask(html, true);
          if (opts.after) {
            try {
              var ret = opts.after(data);
              if (ret && typeof ret.catch === 'function') ret.catch(function (err) { CH.ui.showError(err.message || String(err)); });
            } catch (err) {
              CH.ui.showError(err.message || String(err));
            }
          }
          return data;
        })
        .catch(function (err) {
          var msg = (err && err.message) ? err.message : String(err);
          CH.ui.finishTask('<p class="task-error">执行失败：' + escapeHtml(msg) + '</p>', false);
          CH.ui.showError(msg);
          throw err;
        });
    }
  };

  /* ---------------------------------------------------------------- API */
  function extractDetail(data) {
    if (!data) return '';
    var d = data.detail != null ? data.detail : data.message;
    if (d == null) return '';
    if (typeof d === 'string') return d;
    try { return JSON.stringify(d); } catch (e) { return String(d); }
  }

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
          if (res.status === 401 && String(path).indexOf('/api/auth/') !== 0) {
            if (CH.app && CH.app.showGate) CH.app.showGate('login');
          }
          var msg = extractDetail(data);
          if (!msg) msg = 'HTTP ' + res.status + ' ' + (res.statusText || '');
          var err = new Error(msg);
          err.status = res.status;
          err.data = data;
          throw err;
        }
        if (data && typeof data === 'object' && data.detail) {
          throw new Error(extractDetail(data) || '未知错误');
        }
        return data || {};
      });
    });
  }

  CH.api = { fetch: apiFetch, extractDetail: extractDetail };

  /* ---- 元数据 ---- */
  var meta = CH.meta = {};

  function fillSelect(el, items, names, placeholder, valueOf, labelOf) {
    if (!el) return;
    el.innerHTML = '';
    var all = document.createElement('option');
    all.value = '';
    all.textContent = placeholder;
    el.appendChild(all);
    (items || []).forEach(function (it) {
      var val = valueOf ? valueOf(it) : (it.code || it.name || it);
      if (!val) return;
      var opt = document.createElement('option');
      opt.value = String(val);
      opt.textContent = labelOf ? labelOf(it) : (names && names[val] ? names[val] : (it.name || String(val)));
      el.appendChild(opt);
    });
  }

  meta.populateSelects = function () {
    var s = state.filters;
    var acc = CH.$('filter-account');
    fillSelect(acc, state.accounts, null, '全部账号',
      function (a) { return a.name; },
      function (a) { return a.description ? (a.name + '（' + a.description + '）') : a.name; });
    if (acc && s.account) {
      var exists = Array.prototype.some.call(acc.options, function (o) { return o.value === s.account; });
      if (!exists) s.account = '';
      acc.value = s.account || '';
    }

    var vendor = CH.$('filter-vendor');
    fillSelect(vendor, state.vendors, state.vendorNames, '全部供应商');
    if (vendor) {
      var vExists = Array.prototype.some.call(vendor.options, function (o) { return o.value === s.vendor; });
      if (!vExists) s.vendor = '';
      vendor.value = s.vendor || '';
    }

    var cat = CH.$('filter-category');
    fillSelect(cat, state.categories, state.categoryNames, '全部分类');
    if (cat) {
      var cExists = Array.prototype.some.call(cat.options, function (o) { return o.value === s.category; });
      if (!cExists) s.category = '';
      cat.value = s.category || '';
    }

    var sink = CH.$('push-sink');
    if (sink) {
      var prev = sink.value;
      sink.innerHTML = '';
      state.integrationsMeta.forEach(function (it) {
        if (!it || !it.name) return;
        var opt = document.createElement('option');
        opt.value = it.name;
        opt.textContent = it.label ? (it.label + ' (' + it.name + ')') : it.name;
        sink.appendChild(opt);
      });
      if (prev) {
        var pExists = Array.prototype.some.call(sink.options, function (o) { return o.value === prev; });
        if (pExists) sink.value = prev;
      }
    }
    var confirmBtn = CH.$('btn-push-confirm');
    if (confirmBtn) confirmBtn.disabled = !state.integrationsMeta.length;
  };

  meta.load = function (force) {
    if (!force && state.metaLoaded && state.meta) return Promise.resolve(state.meta);
    if (!force && state.metaPromise) return state.metaPromise;
    var promise = apiFetch(CH.API_BASE + '/meta').then(function (data) {
      state.meta = data;
      state.metaLoaded = true;
      state.accounts = Array.isArray(data.accounts) ? data.accounts : [];
      state.connectors = Array.isArray(data.connectors) ? data.connectors : [];
      state.connectorMeta = state.connectors.slice();
      state.integrationsMeta = Array.isArray(data.integrations) ? data.integrations : [];
      state.vendors = Array.isArray(data.vendors) ? data.vendors : [];
      state.vendorNames = {};
      state.vendors.forEach(function (v) { if (v && v.code) state.vendorNames[v.code] = v.name || v.code; });
      state.categories = Array.isArray(data.categories) ? data.categories : [];
      state.categoryNames = {};
      state.categories.forEach(function (c) { if (c && c.code) state.categoryNames[c.code] = c.name || c.code; });
      state.dimensions = Array.isArray(data.dimensions) ? data.dimensions : [];
      if (data.default_granularity) filters.applyDefaultGranularity(data.default_granularity);
      meta.populateSelects();
      filters.syncControls();
      return data;
    }).finally(function () {
      if (state.metaPromise === promise) state.metaPromise = null;
    });
    state.metaPromise = promise;
    return promise;
  };

  meta.ensure = function () {
    if (state.metaLoaded && state.meta) return Promise.resolve(state.meta);
    return meta.load(false);
  };

  meta.connectorMeta = function (name) {
    var lists = [state.connectorMeta || [], state.connectors || []];
    if (state.settings && state.settings.meta && Array.isArray(state.settings.meta.connectors)) {
      lists.push(state.settings.meta.connectors);
    }
    for (var l = 0; l < lists.length; l++) {
      for (var i = 0; i < lists[l].length; i++) {
        if (lists[l][i] && lists[l][i].name === name) return lists[l][i];
      }
    }
    return null;
  };

  meta.integrationMeta = function (name) {
    var lists = [state.integrationsMeta || []];
    if (state.targetsMeta && Array.isArray(state.targetsMeta.integrations)) lists.push(state.targetsMeta.integrations);
    if (state.settings && state.settings.meta && Array.isArray(state.settings.meta.integrations)) {
      lists.push(state.settings.meta.integrations);
    }
    for (var l = 0; l < lists.length; l++) {
      for (var i = 0; i < lists[l].length; i++) {
        if (lists[l][i] && lists[l][i].name === name) return lists[l][i];
      }
    }
    return null;
  };

  meta.integrationLabel = function (name) {
    var m = meta.integrationMeta(name);
    return (m && m.label) || name || '';
  };

  meta.integrationSchemaFor = function (name) {
    var m = meta.integrationMeta(name);
    return m && Array.isArray(m.config_schema) ? m.config_schema.filter(function (x) { return x && x.key; }) : [];
  };

  meta.connectorSchemaFor = function (name) {
    var m = meta.connectorMeta(name);
    return m && Array.isArray(m.config_schema) ? m.config_schema.filter(function (x) { return x && x.key; }) : [];
  };

  meta.vendorName = function (code) {
    return state.vendorNames[code] || code || '未知';
  };

  meta.categoryName = function (code) {
    return state.categoryNames[code] || code || '未分类';
  };

  /* ---- 健康检查 ---- */
  CH.health = {
    load: function () {
      return apiFetch(CH.API_BASE + '/health').then(function (h) {
        state.health = h;
        var el = CH.$('last-collect');
        if (el) el.textContent = h && h.last_collect_at ? formatDateTime(h.last_collect_at) : '—';
        return h;
      }).catch(function () {
        var el = CH.$('last-collect');
        if (el) el.textContent = '不可用';
        return null;
      });
    }
  };

  CH.router = CH.router || {};
  CH.app = CH.app || {};
})();
