/* 百炼成本归集看板 —— 前端逻辑（原生 JS，无构建工具） */
(function () {
  'use strict';

  var API_BASE = '/api';

  var state = {
    granularity: 'DAY',
    limit: 100,
    offset: 0,
    accounts: [],
    dimensions: [],
    dimensionNames: {},
    sinks: [],
    webhookSink: null,
    charts: { line: null, pie: null, bar: null },
    lastSummary: null,
    user: null,
    settings: null,
    editingAccount: null,
    editingSink: null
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
    dimension: $('dimension'),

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
    pushHint: $('push-hint'),

    /* 认证 */
    authGate: $('auth-gate'),
    setupForm: $('setup-form'),
    setupUsername: $('setup-username'),
    setupPw: $('setup-pw'),
    setupPw2: $('setup-pw2'),
    setupError: $('setup-error'),
    btnSetup: $('btn-setup'),
    loginForm: $('login-form'),
    loginUsername: $('login-username'),
    loginPw: $('login-pw'),
    loginError: $('login-error'),
    btnLogin: $('btn-login'),
    topbarUser: $('topbar-user'),
    topbarUsername: $('topbar-username'),
    btnSettings: $('btn-settings'),
    btnLogout: $('btn-logout'),

    /* 系统设置 */
    settingsModal: $('settings-modal'),
    settingsMask: $('settings-mask'),
    settingsClose: $('settings-close'),
    settingsTabs: $('settings-tabs'),
    cfgForm: $('config-form'),
    cfgRegion: $('cfg-region'),
    cfgEndpoint: $('cfg-endpoint'),
    cfgLocale: $('cfg-locale'),
    cfgTopNum: $('cfg-top-num'),
    cfgGranularity: $('cfg-granularity'),
    cfgDataStart: $('cfg-data-start'),
    cfgMaxSpanDays: $('cfg-max-span-days'),
    cfgMaxSpanMonths: $('cfg-max-span-months'),
    cfgMaxDrillCalls: $('cfg-max-drill-calls'),
    cfgDbPath: $('cfg-db-path'),
    cfgAccountsFile: $('cfg-accounts-file'),
    cfgServerHost: $('cfg-server-host'),
    cfgServerPort: $('cfg-server-port'),
    cfgDimensions: $('cfg-dimensions'),
    btnSaveConfig: $('btn-save-config'),
    cfgPathHint: $('cfg-path-hint'),

    btnAddAccount: $('btn-add-account'),
    btnCheckAccounts: $('btn-check-accounts'),
    accountsList: $('accounts-list'),
    accountsCheck: $('accounts-check'),
    accountsHint: $('accounts-hint'),
    accountForm: $('account-form'),
    accountFormTitle: $('account-form-title'),
    accName: $('acc-name'),
    accDescription: $('acc-description'),
    accRegion: $('acc-region'),
    accMode: $('acc-mode'),
    accModeEnv: $('acc-mode-env'),
    accModeAk: $('acc-mode-ak'),
    accModeProfile: $('acc-mode-profile'),
    accModeIni: $('acc-mode-ini'),
    accAkEnv: $('acc-ak-env'),
    accSkEnv: $('acc-sk-env'),
    accTokenEnv: $('acc-token-env'),
    accAkId: $('acc-ak-id'),
    accAkSecret: $('acc-ak-secret'),
    accSecurityToken: $('acc-security-token'),
    accProfile: $('acc-profile'),
    accAliyunConfig: $('acc-aliyun-config'),
    accCredentialsFile: $('acc-credentials-file'),
    accProfileName: $('acc-profile-name'),
    btnSaveAccount: $('btn-save-account'),
    btnCancelAccount: $('btn-cancel-account'),
    accountFormHint: $('account-form-hint'),

    btnAddSink: $('btn-add-sink'),
    sinksList: $('sinks-list'),
    sinkForm: $('sink-form'),
    sinkFormTitle: $('sink-form-title'),
    sinkName: $('sink-name'),
    sinkType: $('sink-type'),
    sinkTypeFile: $('sink-type-file'),
    sinkTypeWebhook: $('sink-type-webhook'),
    sinkPath: $('sink-path'),
    sinkUrl: $('sink-url'),
    sinkTimeout: $('sink-timeout'),
    sinkHeaders: $('sink-headers'),
    btnSaveSink: $('btn-save-sink'),
    btnCancelSink: $('btn-cancel-sink'),
    sinkFormHint: $('sink-form-hint'),

    pwdForm: $('pwd-form'),
    pwdOld: $('pwd-old'),
    pwdNew: $('pwd-new'),
    pwdNew2: $('pwd-new2'),
    btnSavePwd: $('btn-save-pwd'),
    pwdHint: $('pwd-hint'),
    securityUserInfo: $('security-user-info')
  };

  /* ---------------- 通用工具 ---------------- */

  var PALETTE = ['#2f6fed', '#00a9a5', '#f2a33c', '#8a63d2', '#e05c7e',
                 '#3aa76d', '#e0703a', '#4a90d9', '#7a8b99', '#c46a3f'];

  function num(v) {
    var n = Number(v);
    return isFinite(n) ? n : 0;
  }

  function fmtMoney(v) {
    return '¥' + num(v).toLocaleString('zh-CN', {
      minimumFractionDigits: 2,
      maximumFractionDigits: 2
    });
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
          if (res.status === 401 && String(path).indexOf('/api/auth/') !== 0) {
            showGate('login');
          }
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

  // 后端把 date 按 YYYY-MM-DD 存库并做字符串比较，所以任何查询都必须传完整日期；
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
    bindAuthEvents();
    bindSettingsEvents();
    initDefaults();
    checkAuth();
  }

  function checkAuth() {
    return apiFetch(API_BASE + '/auth/status').then(function (st) {
      if (st.setup_required) {
        showGate('setup');
        return;
      }
      if (!st.authenticated) {
        showGate('login');
        return;
      }
      onLoggedIn(st.user);
    }).catch(function (err) {
      showGate('login');
      showError(err.message);
    });
  }

  function onLoggedIn(user) {
    state.user = user || null;
    els.authGate.hidden = true;
    document.body.classList.remove('is-gated');
    els.topbarUser.hidden = false;
    els.topbarUsername.textContent = (user && user.username) ? user.username : '';
    loadMeta()
      .then(loadHealth)
      .then(refresh)
      .catch(function (err) { showError(err.message); });
  }

  function showGate(mode) {
    document.body.classList.add('is-gated');
    els.authGate.hidden = false;
    els.settingsModal.hidden = true;
    els.setupForm.hidden = mode !== 'setup';
    els.loginForm.hidden = mode !== 'login';
    els.setupError.hidden = true;
    els.loginError.hidden = true;
    if (mode === 'setup') {
      els.setupUsername.focus();
    } else {
      els.loginUsername.focus();
    }
  }

  function bindAuthEvents() {
    els.setupForm.addEventListener('submit', function (e) {
      e.preventDefault();
      els.setupError.hidden = true;
      var username = (els.setupUsername.value || '').trim();
      var pw = els.setupPw.value || '';
      var pw2 = els.setupPw2.value || '';
      var msg = '';
      if (username.length < 3) msg = '用户名至少 3 位';
      else if (pw.length < 8) msg = '密码至少 8 位';
      else if (pw !== pw2) msg = '两次输入的密码不一致';
      if (msg) {
        els.setupError.textContent = msg;
        els.setupError.hidden = false;
        return;
      }
      busy(els.btnSetup, true);
      apiFetch(API_BASE + '/auth/setup', {
        method: 'POST',
        body: { username: username, password: pw, password_confirm: pw2 }
      }).then(function (data) {
        els.setupForm.reset();
        showToast('管理员账户已创建，欢迎使用 🎉');
        onLoggedIn(data.user);
      }).catch(function (err) {
        els.setupError.textContent = err.message;
        els.setupError.hidden = false;
      }).then(function () { busy(els.btnSetup, false); });
    });

    els.loginForm.addEventListener('submit', function (e) {
      e.preventDefault();
      els.loginError.hidden = true;
      var username = (els.loginUsername.value || '').trim();
      var pw = els.loginPw.value || '';
      if (!username || !pw) {
        els.loginError.textContent = '请输入用户名和密码';
        els.loginError.hidden = false;
        return;
      }
      busy(els.btnLogin, true);
      apiFetch(API_BASE + '/auth/login', {
        method: 'POST',
        body: { username: username, password: pw }
      }).then(function (data) {
        els.loginForm.reset();
        onLoggedIn(data.user);
      }).catch(function (err) {
        els.loginError.textContent = err.message;
        els.loginError.hidden = false;
      }).then(function () { busy(els.btnLogin, false); });
    });

    els.btnLogout.addEventListener('click', function () {
      apiFetch(API_BASE + '/auth/logout', { method: 'POST' }).catch(function () {}).then(function () {
        state.user = null;
        els.topbarUser.hidden = true;
        els.topbarUsername.textContent = '';
        showGate('login');
      });
    });

    els.btnSettings.addEventListener('click', openSettings);
    els.settingsClose.addEventListener('click', closeSettings);
    els.settingsMask.addEventListener('click', closeSettings);
    document.addEventListener('keydown', function (e) {
      if (e.key === 'Escape' && !els.settingsModal.hidden) closeSettings();
    });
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
    // 先用内置默认（DAY），loadMeta 拿到配置后再对齐「默认采集粒度」
    els.granularity.value = state.granularity;
    applyGranularity(state.granularity, false);
  }

  function applyDefaultGranularity(g) {
    var value = (g || 'DAY').toUpperCase();
    if (value !== 'DAY' && value !== 'MONTH') value = 'DAY';
    if (state.granularity === value && els.granularity.value === value) return;
    els.granularity.value = value;
    applyGranularity(value, false);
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
    els.dimension.addEventListener('change', function () { state.offset = 0; refresh(); });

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

  function loadMeta() {
    return apiFetch(API_BASE + '/meta').then(function (meta) {
      state.accounts = Array.isArray(meta.accounts) ? meta.accounts : [];
      // 用配置里的「默认采集粒度」对齐筛选区（用户之后手动改不受影响）
      if (meta.default_granularity) {
        applyDefaultGranularity(meta.default_granularity);
      }
      state.dimensions = Array.isArray(meta.dimensions) ? meta.dimensions : [];
      state.dimensionNames = {};
      state.dimensions.forEach(function (d) {
        if (d && d.code) state.dimensionNames[d.code] = d.name || d.code;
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

      els.dimension.innerHTML = '';
      var allDim = document.createElement('option');
      allDim.value = '';
      allDim.textContent = '全部维度';
      els.dimension.appendChild(allDim);
      state.dimensions.forEach(function (d) {
        var opt = document.createElement('option');
        opt.value = d.code;
        opt.textContent = (d.name || d.code) + '（' + d.code + '）';
        els.dimension.appendChild(opt);
      });

      var sinks = Array.isArray(meta.sinks) ? meta.sinks : [];
      state.sinks = sinks;

      // 推送目标下拉：优先 webhook（对接记账系统），否则用第一个已配置的记账目标
      if (els.pushSink) {
        els.pushSink.innerHTML = '';
        sinks.forEach(function (s) {
          if (!s) { return; }
          var opt = document.createElement('option');
          opt.value = s.name;
          opt.textContent = s.name + '（' + (s.type || 'unknown') + '）';
          els.pushSink.appendChild(opt);
        });
      }
      var preferred = null;
      for (var i = 0; i < sinks.length; i++) {
        if (sinks[i] && (sinks[i].type === 'webhook' || sinks[i].name === 'webhook')) {
          preferred = sinks[i];
          break;
        }
      }
      if (!preferred && sinks.length) { preferred = sinks[0]; }
      state.webhookSink = preferred;

      if (preferred) {
        if (els.pushSink) { els.pushSink.value = preferred.name; }
        els.btnPush.disabled = false;
        els.pushHint.textContent = '推送目标：' + (preferred.name || 'webhook') +
          '（范围 ' + (apiStart() || '全部') + ' ~ ' + (apiEnd() || '全部') + '）';
      } else {
        els.btnPush.disabled = true;
        els.pushHint.textContent = '未配置任何记账目标（sinks），无法推送。';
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
    return Promise.all([
      loadSummary().catch(function (err) { showError(err.message); }),
      loadRecords().catch(function (err) { showError(err.message); })
    ]);
  }

  function loadSummary() {
    var params = new URLSearchParams();
    params.set('granularity', state.granularity);
    addIf(params, 'start', apiStart());
    addIf(params, 'end', apiEnd());
    addIf(params, 'account', els.account.value);
    addIf(params, 'dimension', els.dimension.value);

    return apiFetch(API_BASE + '/summary?' + params.toString()).then(function (data) {
      state.lastSummary = data;
      renderSummary(data);
    });
  }

  function renderSummary(data) {
    var total = data.total || {};
    els.kpiTotal.textContent = fmtMoney(total.amount);
    els.kpiPretax.textContent = fmtMoney(total.pretax_amount);
    els.kpiTax.textContent = fmtMoney(total.tax_amount);

    var count = 0;
    (data.by_account || []).forEach(function (a) { count += num(a.count); });
    if (count) els.kpiRecords.textContent = fmtInt(count);

    els.trendHint.textContent = (data.granularity || state.granularity) +
      ' · ' + (data.start || currentStart() || '—') + ' ~ ' + (data.end || currentEnd() || '—') +
      (data.currency ? ' · ' + data.currency : '');

    renderLineChart(data.series || []);
    renderPieChart(data.by_dimension || []);
    renderBarChart(data.by_account || []);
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

  function renderLineChart(series) {
    var empty = !series || !series.length;
    toggleEmpty(els.emptyLine, els.chartLine, empty);
    if (empty) return;

    var labels = series.map(function (s) { return s.date; });
    var values = series.map(function (s) { return num(s.amount); });

    var chart = getChart('line', els.chartLine);
    if (!chart) {
      fallbackList(els.chartLine, series.map(function (s) {
        return s.date + '　' + fmtMoney(s.amount);
      }));
      return;
    }

    chart.setOption({
      color: PALETTE,
      grid: { left: 56, right: 20, top: 28, bottom: 52 },
      tooltip: {
        trigger: 'axis',
        valueFormatter: function (v) { return fmtMoney(v); }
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
        axisLabel: { color: '#8a929e', formatter: function (v) { return '¥' + v; } },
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

  function renderPieChart(items) {
    var empty = !items || !items.length;
    toggleEmpty(els.emptyPie, els.chartPie, empty);
    if (empty) return;

    var dimCodes = {};
    items.forEach(function (it) { dimCodes[it.dimension || ''] = true; });
    var multiDim = Object.keys(dimCodes).length > 1;

    var sorted = items.slice().sort(function (a, b) { return num(b.amount) - num(a.amount); });
    var top = sorted.slice(0, 10);
    var rest = sorted.slice(10);

    var data = top.map(function (it) {
      var label = it.group_name || it.group_key || '未知';
      if (multiDim && it.dimension) {
        label = (state.dimensionNames[it.dimension] || it.dimension) + ' / ' + label;
      }
      return { name: label, value: num(it.amount) };
    });

    if (rest.length) {
      var restSum = rest.reduce(function (acc, it) { return acc + num(it.amount); }, 0);
      data.push({ name: '其他', value: restSum });
    }

    var chart = getChart('pie', els.chartPie);
    if (!chart) {
      fallbackList(els.chartPie, data.map(function (d) { return d.name + '　' + fmtMoney(d.value); }));
      return;
    }

    chart.setOption({
      color: PALETTE,
      tooltip: { trigger: 'item', valueFormatter: function (v) { return fmtMoney(v); } },
      legend: { type: 'scroll', bottom: 0, textStyle: { color: '#8a929e', fontSize: 11 } },
      series: [{
        name: '维度占比',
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

  function renderBarChart(items) {
    var empty = !items || !items.length;
    toggleEmpty(els.emptyBar, els.chartBar, empty);
    if (empty) return;

    var names = items.map(function (a) { return a.account; });
    var values = items.map(function (a) { return num(a.amount); });

    var chart = getChart('bar', els.chartBar);
    if (!chart) {
      fallbackList(els.chartBar, items.map(function (a) {
        return a.account + '　' + fmtMoney(a.amount);
      }));
      return;
    }

    chart.setOption({
      color: PALETTE,
      grid: { left: 60, right: 16, top: 28, bottom: 40 },
      tooltip: {
        trigger: 'axis',
        axisPointer: { type: 'shadow' },
        valueFormatter: function (v) { return fmtMoney(v); }
      },
      xAxis: {
        type: 'category',
        data: names,
        axisLabel: { color: '#8a929e', hideOverlap: true }
      },
      yAxis: {
        type: 'value',
        axisLabel: { color: '#8a929e', formatter: function (v) { return '¥' + v; } },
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
    addIf(params, 'dimension', els.dimension.value);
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

      var tdChannel = document.createElement('td');
      tdChannel.textContent = it.channel || '';
      tr.appendChild(tdChannel);

      var tdAccount = document.createElement('td');
      tdAccount.textContent = it.account || '';
      tr.appendChild(tdAccount);

      var tdKey = document.createElement('td');
      tdKey.textContent = it.api_key || '';
      tr.appendChild(tdKey);

      var tdMaas = document.createElement('td');
      tdMaas.textContent = it.maas_type || '';
      tr.appendChild(tdMaas);

      var tdName = document.createElement('td');
      tdName.textContent = it.name || '';
      tr.appendChild(tdName);

      // 数据口径：月记录的 date 是当月 1 号，必须标出「整月汇总」，别误读成某一天
      var tdPeriod = document.createElement('td');
      var g = (it.granularity || '').toUpperCase();
      tdPeriod.textContent = it.granularity_name || g || '';
      if (g === 'MONTH') {
        var badge = document.createElement('span');
        badge.className = 'badge badge--accent';
        badge.textContent = '月';
        badge.title = it.period_label || '整月汇总';
        tdPeriod.appendChild(badge);
      } else if (g === 'DAY') {
        var badgeD = document.createElement('span');
        badgeD.className = 'badge';
        badgeD.textContent = '日';
        tdPeriod.appendChild(badgeD);
      }
      tr.appendChild(tdPeriod);

      var tdDate = document.createElement('td');
      tdDate.textContent = it.period_label || it.date || '';
      tr.appendChild(tdDate);

      var tdAmount = document.createElement('td');
      tdAmount.className = 'num';
      tdAmount.textContent = fmtMoney(it.amount);
      tr.appendChild(tdAmount);

      var tdTax = document.createElement('td');
      tdTax.className = 'num';
      tdTax.textContent = fmtMoney(it.tax_amount);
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
    // 采集粒度取筛选区当前选择（用户可见、可改），不再写死 MONTH。
    // 筛选区的默认值来自 config.json 的「默认采集粒度」。
    var body = {
      start: apiStart(),
      end: apiEnd(),
      granularity: els.granularity.value || state.granularity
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
        showToast('采集完成（' + (data.granularity || body.granularity) +
          ' 粒度，成功 ' + ok.length + '/' + results.length + '）' +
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
    try {
      window.open(API_BASE + '/export?' + params.toString(), '_blank');
    } catch (e) {
      showError('无法打开导出链接：' + e.message);
    }
  }

  function doPush() {
    clearError();
    var sinkName = (els.pushSink && els.pushSink.value) ||
      (state.webhookSink && state.webhookSink.name);
    if (!sinkName) {
      showError('未配置任何记账目标（sinks）');
      return;
    }
    busy(els.btnPush, true);
    var body = {
      sink: sinkName,
      start: apiStart(),
      end: apiEnd()
    };
    if (els.account.value) body.account = els.account.value;

    apiFetch(API_BASE + '/push', { method: 'POST', body: body })
      .then(function (data) {
        var pushed = data.pushed != null ? data.pushed : 0;
        showToast('推送成功：' + fmtInt(pushed) + ' 条' + (data.message ? '（' + data.message + '）' : ''));
      })
      .catch(function (err) { showError(err.message); })
      .then(function () { busy(els.btnPush, false); });
  }

  /* ---------------- 系统设置 ---------------- */

  var MODE_NAMES = {
    env: '环境变量',
    ak: 'AccessKey',
    profile: 'aliyun profile',
    ini: 'credentials.ini',
    none: '未配置凭证'
  };

  var SINK_TYPE_NAMES = {
    csv: 'CSV 文件',
    jsonl: 'JSONL 文件',
    stdout: '标准输出',
    webhook: 'Webhook'
  };

  function fillInput(el, value) {
    if (el) el.value = value == null ? '' : String(value);
  }

  function valOf(el) {
    return el ? String(el.value || '').trim() : '';
  }

  function openSettings() {
    els.settingsModal.hidden = false;
    switchSettingsTab('config');
    loadSettings();
  }

  function closeSettings() {
    els.settingsModal.hidden = true;
  }

  function switchSettingsTab(tab) {
    var tabs = els.settingsTabs.querySelectorAll('.settings__tab');
    var panels = els.settingsModal.querySelectorAll('.settings__panel');
    Array.prototype.forEach.call(tabs, function (b) {
      b.classList.toggle('is-active', b.getAttribute('data-tab') === tab);
    });
    Array.prototype.forEach.call(panels, function (p) {
      p.hidden = p.getAttribute('data-panel') !== tab;
    });
  }

  function bindSettingsEvents() {
    els.settingsTabs.addEventListener('click', function (e) {
      var btn = e.target.closest('.settings__tab');
      if (btn) switchSettingsTab(btn.getAttribute('data-tab'));
    });
    els.cfgForm.addEventListener('submit', saveConfig);
    els.btnAddAccount.addEventListener('click', function () { openAccountForm(null); });
    els.btnCheckAccounts.addEventListener('click', doCheckAccounts);
    els.accountsList.addEventListener('click', onAccountListClick);
    els.accountForm.addEventListener('submit', saveAccount);
    els.btnCancelAccount.addEventListener('click', closeAccountForm);
    els.accMode.addEventListener('change', applyAccountModeVisibility);
    els.btnAddSink.addEventListener('click', function () { openSinkForm(null); });
    els.sinksList.addEventListener('click', onSinkListClick);
    els.sinkForm.addEventListener('submit', saveSink);
    els.btnCancelSink.addEventListener('click', closeSinkForm);
    els.sinkType.addEventListener('change', applySinkTypeVisibility);
    els.pwdForm.addEventListener('submit', savePwd);
  }

  function loadSettings() {
    return apiFetch(API_BASE + '/settings').then(function (data) {
      state.settings = data;
      renderSettings(data);
    }).catch(function (err) { showError(err.message); });
  }

  function renderSettings(data) {
    var cfg = data.config || {};
    var meta = data.meta || {};

    fillInput(els.cfgRegion, cfg.region);
    fillInput(els.cfgEndpoint, cfg.endpoint || '');
    fillInput(els.cfgLocale, cfg.locale);
    fillInput(els.cfgTopNum, cfg.top_num);
    fillInput(els.cfgGranularity, cfg.granularity || 'DAY');
    fillInput(els.cfgDataStart, cfg.data_start_date);
    fillInput(els.cfgMaxSpanDays, cfg.max_span_days);
    fillInput(els.cfgMaxSpanMonths, cfg.max_span_months);
    fillInput(els.cfgMaxDrillCalls, cfg.max_drill_calls);
    fillInput(els.cfgDbPath, cfg.db_path);
    fillInput(els.cfgAccountsFile, cfg.accounts_file);
    var srv = cfg.server || {};
    fillInput(els.cfgServerHost, srv.host);
    fillInput(els.cfgServerPort, srv.port);
    els.cfgPathHint.textContent = '配置文件：' + (meta.config_file || '') +
      '　数据库：' + (meta.db_path || '');

    els.cfgDimensions.innerHTML = '';
    var dims = meta.dimensions || [];
    var selected = cfg.dimensions || [];
    dims.forEach(function (d) {
      var label = document.createElement('label');
      label.className = 'checks__item';
      var cb = document.createElement('input');
      cb.type = 'checkbox';
      cb.value = d.code;
      cb.checked = selected.indexOf(d.code) >= 0;
      label.appendChild(cb);
      var text = document.createElement('span');
      text.textContent = d.name || d.code;
      label.appendChild(text);
      var code = document.createElement('span');
      code.className = 'checks__code';
      code.textContent = d.code;
      label.appendChild(code);
      els.cfgDimensions.appendChild(label);
    });

    renderAccounts(data);
    renderSinks(data);

    var u = state.user || {};
    els.securityUserInfo.textContent = '用户名：' + (u.username || '-') +
      '　角色：' + (u.role || 'admin') +
      '　创建时间：' + formatDateTime(u.created_at) +
      '　上次登录：' + formatDateTime(u.last_login_at);
  }

  /* ---------- 采集配置保存 ---------- */

  function saveConfig(e) {
    e.preventDefault();
    var dims = [];
    var boxes = els.cfgDimensions.querySelectorAll('input[type=checkbox]');
    Array.prototype.forEach.call(boxes, function (cb) {
      if (cb.checked) dims.push(cb.value);
    });
    if (!dims.length) {
      showError('至少选择一个采集维度');
      return;
    }
    var payload = {
      region: valOf(els.cfgRegion),
      endpoint: valOf(els.cfgEndpoint),
      locale: valOf(els.cfgLocale),
      top_num: Number(valOf(els.cfgTopNum)),
      granularity: els.cfgGranularity.value,
      data_start_date: valOf(els.cfgDataStart),
      max_span_days: Number(valOf(els.cfgMaxSpanDays)),
      max_span_months: Number(valOf(els.cfgMaxSpanMonths)),
      max_drill_calls: Number(valOf(els.cfgMaxDrillCalls)),
      db_path: valOf(els.cfgDbPath),
      accounts_file: valOf(els.cfgAccountsFile),
      dimensions: dims,
      server: {
        host: valOf(els.cfgServerHost),
        port: Number(valOf(els.cfgServerPort))
      }
    };
    busy(els.btnSaveConfig, true);
    apiFetch(API_BASE + '/settings', { method: 'PUT', body: { config: payload } })
      .then(function (data) {
        state.settings = data;
        renderSettings(data);
        showToast('采集配置已保存 ✅');
        loadMeta().catch(function () {});
        loadHealth().catch(function () {});
      })
      .catch(function (err) { showError(err.message); })
      .then(function () { busy(els.btnSaveConfig, false); });
  }

  /* ---------- 阿里云账号 ---------- */

  function accountDetailText(a) {
    switch (a.credential_mode) {
      case 'env':
        return '环境变量：' + (a.ak_env || '-') + ' / ' + (a.sk_env || '-') +
          (a.token_env ? ' / ' + a.token_env : '');
      case 'ak':
        return 'AccessKey ID：' + (a.access_key_id_set ? '已配置（脱敏）' : '未配置') +
          '　Secret：' + (a.access_key_secret_set ? '已配置（脱敏）' : '未配置');
      case 'profile':
        return 'aliyun CLI profile：' + (a.profile || '-') +
          (a.aliyun_config_file ? '（' + a.aliyun_config_file + '）' : '');
      case 'ini':
        return 'credentials.ini：' + (a.credentials_file || '-') +
          (a.profile_name ? ' / ' + a.profile_name : '');
      default:
        return '未配置凭证（采集时会提示凭证不可用）';
    }
  }

  function renderAccounts(data) {
    var items = Array.isArray(data.accounts) ? data.accounts : [];
    els.accountsHint.textContent = '账号文件：' + ((data.meta && data.meta.accounts_file) || '');
    if (!items.length) {
      els.accountsList.innerHTML =
        '<p class="settings-form__hint">还没有阿里云账号，点上方「+ 新增阿里云账号」添加。</p>';
      return;
    }
    var html = '';
    items.forEach(function (a) {
      html += '<div class="card-item">' +
        '<div class="card-item__head">' +
        '<span class="card-item__name">' + escapeHtml(a.name) + '</span>' +
        (a.default ? '<span class="badge badge--accent">默认</span>' : '') +
        '<span class="badge">' + escapeHtml(MODE_NAMES[a.credential_mode] || a.credential_mode) + '</span>' +
        '</div>' +
        '<div class="card-item__meta">' +
        (a.description ? escapeHtml(a.description) + '<br>' : '') +
        '地域：' + escapeHtml(a.region || '-') + '<br>' +
        escapeHtml(accountDetailText(a)) +
        '</div>' +
        '<div class="card-item__actions">' +
        '<button type="button" class="btn btn--sm" data-action="edit" data-name="' + escapeHtml(a.name) + '">编辑</button>' +
        (a.default ? '' : '<button type="button" class="btn btn--sm" data-action="default" data-name="' + escapeHtml(a.name) + '">设为默认</button>') +
        '<button type="button" class="btn btn--sm btn--danger" data-action="delete" data-name="' + escapeHtml(a.name) + '">删除</button>' +
        '</div>' +
        '</div>';
    });
    els.accountsList.innerHTML = html;
  }

  function findAccount(name) {
    var items = (state.settings && state.settings.accounts) || [];
    var found = null;
    items.forEach(function (a) { if (a.name === name) found = a; });
    return found;
  }

  function onAccountListClick(e) {
    var btn = e.target.closest('button[data-action]');
    if (!btn) return;
    var name = btn.getAttribute('data-name');
    var action = btn.getAttribute('data-action');
    if (action === 'edit') {
      openAccountForm(findAccount(name));
    } else if (action === 'default') {
      apiFetch(API_BASE + '/settings/accounts/default', { method: 'POST', body: { name: name } })
        .then(function (data) {
          state.settings = data;
          renderSettings(data);
          showToast('默认账号已切换为 ' + name);
          loadMeta().catch(function () {});
        })
        .catch(function (err) { showError(err.message); });
    } else if (action === 'delete') {
      if (!window.confirm('确定删除账号「' + name + '」吗？')) return;
      apiFetch(API_BASE + '/settings/accounts/' + encodeURIComponent(name), { method: 'DELETE' })
        .then(function (data) {
          state.settings = data;
          renderSettings(data);
          showToast('账号已删除');
          loadMeta().catch(function () {});
        })
        .catch(function (err) { showError(err.message); });
    }
  }

  function applyAccountModeVisibility() {
    var mode = els.accMode.value;
    els.accModeEnv.hidden = mode !== 'env';
    els.accModeAk.hidden = mode !== 'ak';
    els.accModeProfile.hidden = mode !== 'profile';
    els.accModeIni.hidden = mode !== 'ini';
  }

  function openAccountForm(acc) {
    state.editingAccount = acc ? acc.name : null;
    els.accountForm.hidden = false;
    els.accountFormTitle.textContent = acc ? ('编辑账号：' + acc.name) : '新增账号';
    els.accountFormHint.textContent = acc
      ? '账号名不可修改；AccessKey 等敏感字段保持掩码表示不修改'
      : '推荐使用环境变量方式；密钥仅保存在 accounts.json / 环境变量中';
    els.accName.value = acc ? acc.name : '';
    els.accName.readOnly = !!acc;
    fillInput(els.accDescription, acc ? acc.description : '');
    fillInput(els.accRegion, acc ? acc.region : '');
    els.accMode.value = acc ? acc.credential_mode : 'env';
    fillInput(els.accAkEnv, acc ? acc.ak_env : '');
    fillInput(els.accSkEnv, acc ? acc.sk_env : '');
    fillInput(els.accTokenEnv, acc ? acc.token_env : '');
    fillInput(els.accAkId, acc ? acc.access_key_id : '');
    fillInput(els.accAkSecret, acc ? acc.access_key_secret : '');
    fillInput(els.accSecurityToken, acc ? acc.security_token : '');
    fillInput(els.accProfile, acc ? acc.profile : '');
    fillInput(els.accAliyunConfig, acc ? acc.aliyun_config_file : '');
    fillInput(els.accCredentialsFile, acc ? acc.credentials_file : '');
    fillInput(els.accProfileName, acc ? acc.profile_name : '');
    applyAccountModeVisibility();
    if (els.accountForm.scrollIntoView) {
      els.accountForm.scrollIntoView({ behavior: 'smooth', block: 'nearest' });
    }
  }

  function closeAccountForm() {
    state.editingAccount = null;
    els.accountForm.hidden = true;
    els.accountForm.reset();
    els.accName.readOnly = false;
  }

  function saveAccount(e) {
    e.preventDefault();
    var payload = {
      name: valOf(els.accName),
      description: valOf(els.accDescription),
      region: valOf(els.accRegion),
      credential_mode: els.accMode.value,
      ak_env: valOf(els.accAkEnv),
      sk_env: valOf(els.accSkEnv),
      token_env: valOf(els.accTokenEnv),
      access_key_id: valOf(els.accAkId),
      access_key_secret: valOf(els.accAkSecret),
      security_token: valOf(els.accSecurityToken),
      profile: valOf(els.accProfile),
      aliyun_config_file: valOf(els.accAliyunConfig),
      credentials_file: valOf(els.accCredentialsFile),
      profile_name: valOf(els.accProfileName)
    };
    if (!payload.name) {
      showError('请填写账号名');
      return;
    }
    busy(els.btnSaveAccount, true);
    apiFetch(API_BASE + '/settings/accounts', { method: 'POST', body: payload })
      .then(function (data) {
        state.settings = data;
        renderSettings(data);
        closeAccountForm();
        showToast('账号已保存 ✅');
        loadMeta().catch(function () {});
      })
      .catch(function (err) { showError(err.message); })
      .then(function () { busy(els.btnSaveAccount, false); });
  }

  function doCheckAccounts() {
    els.accountsCheck.hidden = false;
    els.accountsCheck.textContent = '检查中…';
    apiFetch(API_BASE + '/settings/accounts/check').then(function (data) {
      var items = Array.isArray(data.items) ? data.items : [];
      if (!items.length) {
        els.accountsCheck.textContent = '没有可检查的账号';
        return;
      }
      var html = '';
      items.forEach(function (it) {
        html += '<div class="check-results__row">' +
          '<span class="badge ' + (it.ok ? 'badge--ok' : 'badge--danger') + '">' + (it.ok ? '可用' : '不可用') + '</span>' +
          '<span class="check-results__name">' + escapeHtml(it.name) + '</span>' +
          '<span class="check-results__msg">' + escapeHtml(it.source || '') +
          (it.ak_prefix ? '（AK：' + escapeHtml(it.ak_prefix) + '）' : '') + '</span>' +
          '</div>';
      });
      els.accountsCheck.innerHTML = html;
    }).catch(function (err) {
      els.accountsCheck.textContent = '检查失败：' + err.message;
    });
  }

  /* ---------- 记账输出端 ---------- */

  function sinkDetailText(s) {
    if (s.type === 'csv' || s.type === 'jsonl') {
      return '路径：' + (s.path || '-');
    }
    if (s.type === 'webhook') {
      var hdrs = s.headers ? Object.keys(s.headers).join(', ') : '';
      return 'URL：' + (s.url || '-') +
        (s.timeout ? '　超时：' + s.timeout + 's' : '') +
        (hdrs ? '　Headers：' + hdrs : '');
    }
    if (s.type === 'stdout') {
      return '输出到标准输出（调试 / 管道）';
    }
    return '';
  }

  function renderSinks(data) {
    var sinks = (data.config && data.config.sinks) || {};
    var names = Object.keys(sinks);
    if (!names.length) {
      els.sinksList.innerHTML = '';
      return;
    }
    var html = '';
    names.forEach(function (name) {
      var s = sinks[name] || {};
      html += '<div class="card-item">' +
        '<div class="card-item__head">' +
        '<span class="card-item__name">' + escapeHtml(name) + '</span>' +
        '<span class="badge">' + escapeHtml(SINK_TYPE_NAMES[s.type] || s.type || 'unknown') + '</span>' +
        '</div>' +
        '<div class="card-item__meta">' + escapeHtml(sinkDetailText(s)) + '</div>' +
        '<div class="card-item__actions">' +
        '<button type="button" class="btn btn--sm" data-action="edit" data-name="' + escapeHtml(name) + '">编辑</button>' +
        '<button type="button" class="btn btn--sm btn--danger" data-action="delete" data-name="' + escapeHtml(name) + '">删除</button>' +
        '</div></div>';
    });
    els.sinksList.innerHTML = html;
  }

  function findSink(name) {
    var sinks = (state.settings && state.settings.config && state.settings.config.sinks) || {};
    if (!sinks[name]) return null;
    var copy = {};
    Object.keys(sinks[name]).forEach(function (k) { copy[k] = sinks[name][k]; });
    copy.name = name;
    return copy;
  }

  function onSinkListClick(e) {
    var btn = e.target.closest('button[data-action]');
    if (!btn) return;
    var name = btn.getAttribute('data-name');
    var action = btn.getAttribute('data-action');
    if (action === 'edit') {
      openSinkForm(findSink(name));
    } else if (action === 'delete') {
      if (!window.confirm('确定删除输出端「' + name + '」吗？')) return;
      apiFetch(API_BASE + '/settings/sinks/' + encodeURIComponent(name), { method: 'DELETE' })
        .then(function (data) {
          state.settings = data;
          renderSettings(data);
          showToast('输出端已删除');
          loadMeta().catch(function () {});
        })
        .catch(function (err) { showError(err.message); });
    }
  }

  function applySinkTypeVisibility() {
    var t = els.sinkType.value;
    els.sinkTypeFile.hidden = !(t === 'csv' || t === 'jsonl');
    els.sinkTypeWebhook.hidden = t !== 'webhook';
  }

  function headersToText(headers) {
    if (!headers || typeof headers !== 'object') return '';
    return Object.keys(headers).map(function (k) {
      return k + ': ' + headers[k];
    }).join('\n');
  }

  function textToHeaders(text) {
    var out = {};
    String(text || '').split(/\r?\n/).forEach(function (line) {
      var idx = line.indexOf(':');
      if (idx <= 0) return;
      var key = line.slice(0, idx).trim();
      var val = line.slice(idx + 1).trim();
      if (key) out[key] = val;
    });
    return out;
  }

  function openSinkForm(sink) {
    state.editingSink = sink ? sink.name : null;
    els.sinkForm.hidden = false;
    els.sinkFormTitle.textContent = sink ? ('编辑输出端：' + sink.name) : '新增输出端';
    els.sinkFormHint.textContent = sink
      ? '名称不可修改；敏感请求头保持掩码表示不修改'
      : 'CSV / JSONL 落文件，Webhook 推送到外部记账系统';

    var meta = (state.settings && state.settings.meta) || {};
    var types = Array.isArray(meta.sink_types) && meta.sink_types.length
      ? meta.sink_types : ['csv', 'jsonl', 'stdout', 'webhook'];
    els.sinkType.innerHTML = '';
    types.forEach(function (t) {
      var opt = document.createElement('option');
      opt.value = t;
      opt.textContent = (SINK_TYPE_NAMES[t] || t) + ' (' + t + ')';
      els.sinkType.appendChild(opt);
    });

    els.sinkName.value = sink ? sink.name : '';
    els.sinkName.readOnly = !!sink;
    var type = sink ? sink.type : (types.indexOf('webhook') >= 0 ? 'webhook' : (types[0] || 'csv'));
    els.sinkType.value = type;

    var defaultPath = type === 'jsonl' ? 'out/cost.jsonl' : 'out/cost.csv';
    fillInput(els.sinkPath, sink ? (sink.path || defaultPath) : defaultPath);
    fillInput(els.sinkUrl, sink ? (sink.url || '') : '');
    fillInput(els.sinkTimeout, sink && sink.timeout != null ? sink.timeout : '');
    els.sinkHeaders.value = sink && sink.headers ? headersToText(sink.headers) : '';
    applySinkTypeVisibility();
    if (els.sinkForm.scrollIntoView) {
      els.sinkForm.scrollIntoView({ behavior: 'smooth', block: 'nearest' });
    }
  }

  function closeSinkForm() {
    state.editingSink = null;
    els.sinkForm.hidden = true;
    els.sinkForm.reset();
    els.sinkName.readOnly = false;
  }

  function saveSink(e) {
    e.preventDefault();
    var payload = {
      name: valOf(els.sinkName),
      type: els.sinkType.value
    };
    if (!payload.name) {
      showError('请填写输出端名称');
      return;
    }
    if (payload.type === 'csv' || payload.type === 'jsonl') {
      payload.path = valOf(els.sinkPath);
    } else if (payload.type === 'webhook') {
      payload.url = valOf(els.sinkUrl);
      var timeoutVal = valOf(els.sinkTimeout);
      if (timeoutVal !== '') payload.timeout = Number(timeoutVal);
      payload.headers = textToHeaders(els.sinkHeaders.value);
    }
    busy(els.btnSaveSink, true);
    apiFetch(API_BASE + '/settings/sinks', { method: 'POST', body: payload })
      .then(function (data) {
        state.settings = data;
        renderSettings(data);
        closeSinkForm();
        showToast('输出端已保存 ✅');
        loadMeta().catch(function () {});
      })
      .catch(function (err) { showError(err.message); })
      .then(function () { busy(els.btnSaveSink, false); });
  }

  /* ---------- 修改登录密码 ---------- */

  function savePwd(e) {
    e.preventDefault();
    var oldPw = els.pwdOld.value || '';
    var nw = els.pwdNew.value || '';
    var nw2 = els.pwdNew2.value || '';
    if (!oldPw || !nw) {
      showError('请填写原密码和新密码');
      return;
    }
    if (nw.length < 8) {
      showError('新密码至少 8 位');
      return;
    }
    if (nw !== nw2) {
      showError('两次输入的新密码不一致');
      return;
    }
    busy(els.btnSavePwd, true);
    els.pwdHint.textContent = '';
    apiFetch(API_BASE + '/auth/password', {
      method: 'POST',
      body: {
        old_password: oldPw,
        new_password: nw,
        new_password_confirm: nw2
      }
    }).then(function (data) {
      els.pwdForm.reset();
      els.pwdHint.textContent = (data && data.message) || '密码已更新';
      showToast('密码已更新 ✅');
    }).catch(function (err) {
      showError(err.message);
    }).then(function () { busy(els.btnSavePwd, false); });
  }

  /* ---------------- 启动 ---------------- */

  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', init);
  } else {
    init();
  }
})();
