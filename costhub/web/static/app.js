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
    granularity: 'DAY',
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
    connectors: [],
    integrationsMeta: [],
    targets: [],
    targetsData: null,
    charts: { line: null, pie: null, bar: null },
    lastSummary: null,
    user: null,
    settings: null,
    editingAccount: null,
    editingIntegration: null,
    editingTarget: null,
    installedPlugins: [],
    marketplacePlugins: [],
    uploadPluginFile: null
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
    btnPlugins: $('btn-plugins'),
    btnLogout: $('btn-logout'),

    /* 插件市场 */
    pluginsModal: $('plugins-modal'),
    pluginsMask: $('plugins-mask'),
    pluginsClose: $('plugins-close'),
    pluginsTabs: $('plugins-tabs'),
    pluginsHint: $('plugins-hint'),
    pluginKindFilter: $('plugin-kind-filter'),
    btnRefreshPlugins: $('btn-refresh-plugins'),
    installedPluginsList: $('installed-plugins-list'),
    marketQ: $('market-q'),
    marketKind: $('market-kind'),
    btnMarketRefresh: $('btn-market-refresh'),
    marketHint: $('market-hint'),
    marketErrors: $('market-errors'),
    marketplaceList: $('marketplace-list'),
    pluginDropzone: $('plugin-dropzone'),
    pluginFileInput: $('plugin-file-input'),
    btnUploadPlugin: $('btn-upload-plugin'),
    pluginUploadHint: $('plugin-upload-hint'),
    pluginUploadLog: $('plugin-upload-log'),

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
    accConnector: $('acc-connector'),
    accDescription: $('acc-description'),
    accRegion: $('acc-region'),
    accMode: $('acc-mode'),
    accModeEnv: $('acc-mode-env'),
    accModeAkEnv: $('acc-mode-ak-env'),
    accModeAk: $('acc-mode-ak'),
    accModeProfile: $('acc-mode-profile'),
    accModeIni: $('acc-mode-ini'),
    accModeApikey: $('acc-mode-apikey'),
    accModeToken: $('acc-mode-token'),
    accAkEnv: $('acc-ak-env'),
    accSkEnv: $('acc-sk-env'),
    accTokenEnv: $('acc-token-env'),
    accAkIdEnv: $('acc-ak-id-env'),
    accAkSecretEnv: $('acc-ak-secret-env'),
    accSessionTokenEnv: $('acc-session-token-env'),
    accAkId: $('acc-ak-id'),
    accAkSecret: $('acc-ak-secret'),
    accSecurityToken: $('acc-security-token'),
    accProfile: $('acc-profile'),
    accAliyunConfig: $('acc-aliyun-config'),
    accCredentialsFile: $('acc-credentials-file'),
    accProfileName: $('acc-profile-name'),
    accApiKeyEnv: $('acc-api-key-env'),
    accApiKey: $('acc-api-key'),
    accTokenEnvName: $('acc-token-env-name'),
    accTokenValue: $('acc-token-value'),
    accSchema: $('acc-schema'),
    accCollectGranularity: $('acc-collect-granularity'),
    accCollectDimensions: $('acc-collect-dimensions'),
    btnSaveAccount: $('btn-save-account'),
    btnCancelAccount: $('btn-cancel-account'),
    accountFormHint: $('account-form-hint'),

    btnAddIntegration: $('btn-add-integration'),
    integrationsList: $('integrations-list'),
    integrationForm: $('integration-form'),
    integrationFormTitle: $('integration-form-title'),
    integrationName: $('integration-name'),
    integrationEnabled: $('integration-enabled'),
    integrationSchema: $('integration-schema'),
    btnSaveIntegration: $('btn-save-integration'),
    btnCancelIntegration: $('btn-cancel-integration'),
    integrationFormHint: $('integration-form-hint'),

    btnAddTarget: $('btn-add-target'),
    btnRefreshDeliveries: $('btn-refresh-deliveries'),
    targetsList: $('targets-list'),
    targetsHint: $('targets-hint'),
    targetForm: $('target-form'),
    targetFormTitle: $('target-form-title'),
    targetId: $('target-id'),
    targetName: $('target-name'),
    targetIntegration: $('target-integration'),
    targetEnabled: $('target-enabled'),
    targetScopeAccounts: $('target-scope-accounts'),
    targetScopeVendors: $('target-scope-vendors'),
    targetScopeCategories: $('target-scope-categories'),
    targetScopeGranularity: $('target-scope-granularity'),
    targetScopeRecordType: $('target-scope-record-type'),
    targetSchema: $('target-schema'),
    btnSaveTarget: $('btn-save-target'),
    btnCancelTarget: $('btn-cancel-target'),
    targetFormHint: $('target-form-hint'),
    deliveriesList: $('deliveries-list'),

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
          if (res.status === 401 && String(path).indexOf('/api/auth/') !== 0) {
            showGate('login');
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
    bindAuthEvents();
    bindSettingsEvents();
    bindPluginsEvents();
    initDefaults();
    checkAuth();
  }

  /* ---------------- 认证 ---------------- */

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
    if (mode === 'setup' && els.setupUsername) {
      els.setupUsername.focus();
    } else if (els.loginUsername) {
      els.loginUsername.focus();
    }
  }

  function bindAuthEvents() {
    if (els.setupForm) {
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
    }
    if (els.loginForm) {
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
    }
    if (els.btnLogout) {
      els.btnLogout.addEventListener('click', function () {
        apiFetch(API_BASE + '/auth/logout', { method: 'POST' }).catch(function () {}).then(function () {
          state.user = null;
          els.topbarUser.hidden = true;
          els.topbarUsername.textContent = '';
          showGate('login');
        });
      });
    }
    if (els.btnSettings) els.btnSettings.addEventListener('click', openSettings);
    if (els.settingsClose) els.settingsClose.addEventListener('click', closeSettings);
    if (els.settingsMask) els.settingsMask.addEventListener('click', closeSettings);
    document.addEventListener('keydown', function (e) {
      if (e.key === 'Escape' && els.settingsModal && !els.settingsModal.hidden) closeSettings();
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

  function applyDefaultGranularity(g) {
    var value = (g || 'DAY').toUpperCase();
    if (value !== 'DAY' && value !== 'MONTH') value = 'DAY';
    if (state.granularity === value && els.granularity.value === value) return;
    els.granularity.value = value;
    applyGranularity(value, false);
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
      if (meta.default_granularity) {
        applyDefaultGranularity(meta.default_granularity);
      }
      state.connectors = Array.isArray(meta.connectors) ? meta.connectors : [];
      state.connectorMeta = Array.isArray(meta.connectors) ? meta.connectors : [];
      state.integrationsMeta = Array.isArray(meta.integrations) ? meta.integrations : [];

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
      tdDate.textContent = it.period_label || it.date || '';
      tr.appendChild(tdDate);

      var tdGran = document.createElement('td');
      tdGran.textContent = it.granularity_name || (it.granularity || '').toUpperCase();
      if ((it.granularity || '').toUpperCase() === 'MONTH') {
        var badge = document.createElement('span');
        badge.className = 'badge badge--accent';
        badge.textContent = ' 月';
        tdGran.appendChild(badge);
      }
      tr.appendChild(tdGran);

      function textCell(value, title) {
        var td = document.createElement('td');
        td.textContent = value == null ? '' : value;
        if (title) td.title = title;
        tr.appendChild(td);
        return td;
      }

      textCell(it.channel || '');
      textCell(it.account || '');
      textCell(it.api_key || '');
      textCell(it.maas_type || '');
      textCell(it.name || it.item || '');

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

  /* ---------------- 系统设置 ---------------- */

  var MODE_NAMES = {
    env: '环境变量',
    ak_env: 'AccessKey 环境变量',
    ak: 'AccessKey',
    profile: 'CLI profile',
    ini: 'credentials.ini',
    api_key_env: 'API Key 环境变量',
    api_key: 'API Key',
    token_env: 'Token 环境变量',
    token: 'Token',
    none: '未配置凭证'
  };

  function fillInput(el, value) {
    if (el) el.value = value == null ? '' : String(value);
  }

  function valOf(el) {
    return el ? String(el.value || '').trim() : '';
  }

  /* ---------------- 通用 config_schema 动态表单 ---------------- */

  function schemaFieldList(schema) {
    if (!Array.isArray(schema)) return [];
    return schema.filter(function (f) { return f && f.key; });
  }

  function schemaHasValue(values, key) {
    return values && Object.prototype.hasOwnProperty.call(values, key);
  }

  function schemaDefaultValue(item, values) {
    if (schemaHasValue(values, item.key)) return values[item.key];
    if (schemaHasValue(item, 'default')) return item.default;
    return '';
  }

  function syncSecretFieldVisibility(wrap) {
    var modeEl = wrap.querySelector('.schema-secret-mode');
    var direct = wrap.querySelector('[data-schema-input="' + wrap.getAttribute('data-schema-key') + '"]');
    var env = wrap.querySelector('[data-schema-input="' + wrap.getAttribute('data-schema-key') + '_env"]');
    var isEnv = modeEl && modeEl.value === 'env';
    if (direct) direct.hidden = !!isEnv;
    if (env) env.hidden = !isEnv;
  }

  /**
   * 按 config_schema 渲染通用表单（支持 8 种 FieldSchema 类型）。
   * 返回渲染后的字段数量；secret 字段支持切换「直接输入 / 环境变量名」。
   */
  function renderSchemaForm(container, schema, values, skipKeys) {
    if (!container) return 0;
    container.innerHTML = '';
    var skip = {};
    (skipKeys || []).forEach(function (k) { skip[k] = true; });
    var count = 0;
    schemaFieldList(schema).forEach(function (item) {
      if (skip[item.key]) return;
      var type = String(item.type || 'string').toLowerCase();
      var label = item.label || item.key;
      var wrap = document.createElement('div');
      wrap.className = 'field schema-field';
      wrap.setAttribute('data-schema-key', item.key);
      wrap.setAttribute('data-schema-type', type);
      wrap.setAttribute('data-schema-label', label);

      var lab = document.createElement('span');
      lab.className = 'field__label';
      lab.textContent = label + (item.required ? ' *' : '');
      wrap.appendChild(lab);

      var value = schemaDefaultValue(item, values || {});
      var input;
      if (type === 'secret') {
        var envVal = values && values[item.key + '_env'];
        var mode = envVal ? 'env' : 'direct';
        var modeSel = document.createElement('select');
        modeSel.className = 'field__control schema-secret-mode';
        var optDirect = document.createElement('option');
        optDirect.value = 'direct';
        optDirect.textContent = '直接输入密文 / 保持掩码';
        modeSel.appendChild(optDirect);
        if (item.env_fallback) {
          var optEnv = document.createElement('option');
          optEnv.value = 'env';
          optEnv.textContent = '使用环境变量名';
          modeSel.appendChild(optEnv);
        }
        modeSel.value = mode;
        wrap.appendChild(modeSel);

        input = document.createElement('input');
        input.type = 'password';
        input.autocomplete = 'off';
        input.className = 'field__control schema-input';
        input.setAttribute('data-schema-input', item.key);
        input.value = value == null ? '' : String(value);
        input.placeholder = item.placeholder || '留空 / 保持掩码表示不修改';
        wrap.appendChild(input);
        if (item.env_fallback) {
          var envInput = document.createElement('input');
          envInput.type = 'text';
          envInput.className = 'field__control schema-input';
          envInput.setAttribute('data-schema-input', item.key + '_env');
          envInput.value = envVal == null ? '' : String(envVal);
          envInput.placeholder = '环境变量名，如 MY_API_TOKEN';
          wrap.appendChild(envInput);
        }
        modeSel.addEventListener('change', function () { syncSecretFieldVisibility(wrap); });
        syncSecretFieldVisibility(wrap);
      } else if (type === 'select') {
        input = document.createElement('select');
        input.className = 'field__control schema-input';
        input.setAttribute('data-schema-input', item.key);
        var options = Array.isArray(item.options) ? item.options : [];
        options.forEach(function (opt) {
          var val = (opt && typeof opt === 'object') ? opt.value : opt;
          var text = (opt && typeof opt === 'object') ? (opt.label || opt.value) : String(opt);
          if ((val === '' || val == null) && !text) text = '不限制 / 默认';
          var o = document.createElement('option');
          o.value = val == null ? '' : String(val);
          o.textContent = text;
          input.appendChild(o);
        });
        var chosen = value == null ? '' : String(value);
        if (chosen !== '' || options.indexOf('') >= 0) input.value = chosen;
        if (options.indexOf(chosen) < 0 && options.length && chosen === '') {
          input.value = (options[0] && typeof options[0] === 'object')
            ? String(options[0].value) : String(options[0]);
        }
        wrap.appendChild(input);
      } else if (type === 'boolean') {
        input = document.createElement('input');
        input.type = 'checkbox';
        input.setAttribute('data-schema-input', item.key);
        if (value === true || value === 'true' || value === 1 || value === '1') input.checked = true;
        if (value === undefined || value === '') input.checked = !!item.default;
        wrap.className = 'field field--check schema-field';
        wrap.appendChild(input);
      } else if (type === 'number') {
        input = document.createElement('input');
        input.type = 'number';
        input.step = 'any';
        input.className = 'field__control schema-input';
        input.setAttribute('data-schema-input', item.key);
        input.value = value == null ? '' : String(value);
        wrap.appendChild(input);
      } else if (type === 'url') {
        input = document.createElement('input');
        input.type = 'url';
        input.className = 'field__control schema-input';
        input.setAttribute('data-schema-input', item.key);
        input.value = value == null ? '' : String(value);
        input.placeholder = item.placeholder || 'https://...';
        wrap.appendChild(input);
      } else if (type === 'kv_map' || type === 'json') {
        input = document.createElement('textarea');
        input.className = 'field__control field__control--textarea schema-input';
        input.rows = 3;
        input.setAttribute('data-schema-input', item.key);
        if (value && typeof value === 'object') {
          input.value = JSON.stringify(value, null, 2);
        } else if (value != null) {
          input.value = String(value);
        } else {
          input.value = type === 'kv_map' ? '{}' : '[]';
        }
        wrap.appendChild(input);
      } else {
        input = document.createElement('input');
        input.type = 'text';
        input.className = 'field__control schema-input';
        input.setAttribute('data-schema-input', item.key);
        input.value = value == null ? '' : String(value);
        input.placeholder = item.placeholder || '';
        wrap.appendChild(input);
      }
      if (item.description) {
        var hint = document.createElement('span');
        hint.className = 'schema-field__hint';
        hint.textContent = item.description;
        wrap.appendChild(hint);
      }
      container.appendChild(wrap);
      count += 1;
    });
    return count;
  }

  /**
   * 收集通用 Schema 表单的值，返回可直接提交后端的扁平对象。
   * secret 根据「直接输入 / 环境变量名」模式分别提交 key 或 key_env；
   * kv_map / json 自动解析 JSON，非法时抛错由上层 showError。
   */
  function collectSchemaForm(container, schema) {
    var out = {};
    if (!container) return out;
    var wraps = container.querySelectorAll('.schema-field[data-schema-key]');
    Array.prototype.forEach.call(wraps, function (wrap) {
      var key = wrap.getAttribute('data-schema-key');
      var type = wrap.getAttribute('data-schema-type');
      var label = wrap.getAttribute('data-schema-label') || key;
      if (type === 'secret') {
        var modeEl = wrap.querySelector('.schema-secret-mode');
        var direct = wrap.querySelector('[data-schema-input="' + key + '"]');
        var env = wrap.querySelector('[data-schema-input="' + key + '_env"]');
        if (modeEl && modeEl.value === 'env') {
          var envName = env ? String(env.value || '').trim() : '';
          out[key + '_env'] = envName;
          out[key] = '';
        } else {
          out[key] = direct ? direct.value : '';
          if (env && env.value) out[key + '_env'] = '';
        }
        return;
      }
      var input = wrap.querySelector('[data-schema-input="' + key + '"]');
      if (!input) return;
      if (type === 'boolean') {
        out[key] = !!input.checked;
      } else if (type === 'number') {
        var rawNum = String(input.value || '').trim();
        if (rawNum !== '') {
          var n = Number(rawNum);
          if (!isFinite(n)) throw new Error(label + ' 应为数字');
          out[key] = n;
        } else {
          out[key] = null;
        }
      } else if (type === 'kv_map' || type === 'json') {
        var raw = String(input.value || '').trim();
        if (!raw) {
          out[key] = type === 'kv_map' ? {} : [];
          return;
        }
        var parsed;
        try {
          parsed = JSON.parse(raw);
        } catch (err) {
          throw new Error(label + ' 不是合法 JSON');
        }
        if (type === 'kv_map' && (!parsed || typeof parsed !== 'object' || Array.isArray(parsed))) {
          throw new Error(label + ' 应为 JSON 对象');
        }
        out[key] = parsed;
      } else {
        out[key] = input.value;
      }
    });
    return out;
  }

  function openSettings() {
    els.settingsModal.hidden = false;
    switchSettingsTab('config');
    loadSettings();
    loadTargets().catch(function () {});
    loadDeliveries().catch(function () {});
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
    if (!els.settingsTabs) return;
    els.settingsTabs.addEventListener('click', function (e) {
      var btn = e.target.closest('.settings__tab');
      if (btn) {
        var tab = btn.getAttribute('data-tab');
        switchSettingsTab(tab);
        if (tab === 'targets') {
          loadTargets().catch(function () {});
          loadDeliveries().catch(function () {});
        }
      }
    });
    els.cfgForm.addEventListener('submit', saveConfig);
    els.btnAddAccount.addEventListener('click', function () { openAccountForm(null); });
    els.btnCheckAccounts.addEventListener('click', doCheckAccounts);
    els.accountsList.addEventListener('click', onAccountListClick);
    els.accountForm.addEventListener('submit', saveAccount);
    els.btnCancelAccount.addEventListener('click', closeAccountForm);
    els.accMode.addEventListener('change', applyAccountModeVisibility);
    els.accConnector.addEventListener('change', function () {
      applyAccountModeVisibility();
      renderAccountSchema(els.accConnector.value, {});
    });
    els.btnAddIntegration.addEventListener('click', function () { openIntegrationForm(null); });
    els.integrationsList.addEventListener('click', onIntegrationListClick);
    els.integrationForm.addEventListener('submit', saveIntegration);
    els.btnCancelIntegration.addEventListener('click', closeIntegrationForm);
    els.integrationName.addEventListener('change', function () {
      var name = els.integrationName.value;
      var item = findIntegration(name);
      fillIntegrationForm(item);
    });
    if (els.btnAddTarget) {
      els.btnAddTarget.addEventListener('click', function () { openTargetForm(null); });
      els.targetsList.addEventListener('click', onTargetListClick);
      els.targetForm.addEventListener('submit', saveTarget);
      els.btnCancelTarget.addEventListener('click', closeTargetForm);
      els.targetIntegration.addEventListener('change', function () {
        renderTargetSchema(els.targetIntegration.value, {});
      });
      els.btnRefreshDeliveries.addEventListener('click', function () {
        loadTargets().catch(function () {});
        loadDeliveries().catch(function () {});
      });
    }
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

    // 连接器下拉（账号表单）
    var connectors = Array.isArray(meta.connectors) ? meta.connectors : state.connectors;
    if (typeof connectors === 'string') connectors = [];
    els.accConnector.innerHTML = '';
    (connectors || []).forEach(function (c) {
      var name = (c && c.name) ? c.name : c;
      var opt = document.createElement('option');
      opt.value = name;
      opt.textContent = (c && c.label) ? (c.label + ' (' + name + ')') : name;
      els.accConnector.appendChild(opt);
    });
    if (!els.accConnector.children.length) {
      var fallback = document.createElement('option');
      fallback.value = 'aliyun_bailian';
      fallback.textContent = '阿里云百炼 (aliyun_bailian)';
      els.accConnector.appendChild(fallback);
    }
    state.connectors = connectors || [];
    state.connectorMeta = connectors || [];
    state.dimensions = Array.isArray(meta.dimensions) ? meta.dimensions : [];
    if (meta.connector_credential_modes) {
      state.credentialModeMap = meta.connector_credential_modes;
    }
    state.integrationsMeta = Array.isArray(meta.integrations) ? meta.integrations : [];

    renderAccounts(data);
    renderIntegrations(data);

    var u = state.user || {};
    els.securityUserInfo.textContent = '用户名：' + (u.username || '-') +
      '　角色：' + (u.role || 'admin') +
      '　创建时间：' + formatDateTime(u.created_at) +
      '　上次登录：' + formatDateTime(u.last_login_at);
  }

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

  /* 账号管理 */

  function accountDetailText(a) {
    switch (a.credential_mode) {
      case 'env':
        return '环境变量：' + (a.ak_env || '-') + ' / ' + (a.sk_env || '-') +
          (a.token_env ? ' / ' + a.token_env : '');
      case 'ak_env':
        return '环境变量：' + (a.access_key_id_env || '-') + ' / ' +
          (a.access_key_secret_env || '-') +
          (a.session_token_env ? ' / ' + a.session_token_env : '');
      case 'ak':
        return 'AccessKey ID：' + (a.access_key_id_set ? '已配置（脱敏）' : '未配置') +
          '　Secret：' + (a.access_key_secret_set ? '已配置（脱敏）' : '未配置');
      case 'profile':
        return 'aliyun CLI profile：' + (a.profile || '-') +
          (a.aliyun_config_file ? '（' + a.aliyun_config_file + '）' : '');
      case 'ini':
        return 'credentials.ini：' + (a.credentials_file || '-') +
          (a.profile_name ? ' / ' + a.profile_name : '');
      case 'api_key_env':
        return 'API Key 环境变量：' + (a.api_key_env || '-') +
          (a.api_key ? '（已配置脱敏）' : '');
      case 'api_key':
        return 'API Key 环境变量：' + (a.api_key_env || '-') +
          (a.api_key ? '（已配置脱敏）' : '');
      case 'token_env':
        return 'Token 环境变量：' + (a.token_env || '-') +
          (a.token ? '（已配置脱敏）' : '');
      case 'token':
        return 'Token 环境变量：' + (a.token_env || '-') +
          (a.token ? '（已配置脱敏）' : '');
      default:
        return '未配置凭证（采集时会提示凭证不可用）';
    }
  }

  function renderAccounts(data) {
    var items = Array.isArray(data.accounts) ? data.accounts : [];
    els.accountsHint.textContent = '账号文件：' + ((data.meta && data.meta.accounts_file) || '');
    if (!items.length) {
      els.accountsList.innerHTML =
        '<p class="settings-form__hint">还没有账号，点上方「+ 新增账号」添加。</p>';
      return;
    }
    var html = '';
    items.forEach(function (a) {
      html += '<div class="card-item">' +
        '<div class="card-item__head">' +
        '<span class="card-item__name">' + escapeHtml(a.name) + '</span>' +
        (a.default ? '<span class="badge badge--accent">默认</span>' : '') +
        '<span class="badge">' + escapeHtml(a.connector || 'aliyun_bailian') + '</span>' +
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

  function connectorMeta(name) {
    var items = state.connectorMeta || [];
    for (var i = 0; i < items.length; i++) {
      if (items[i] && items[i].name === name) return items[i];
    }
    return null;
  }

  function credentialModesFor(name) {
    var meta = connectorMeta(name);
    var modes = meta && Array.isArray(meta.credential_modes) ? meta.credential_modes : null;
    if ((!modes || !modes.length) && state.credentialModeMap && state.credentialModeMap[name]) {
      modes = state.credentialModeMap[name];
    }
    if (!modes || !modes.length) {
      modes = ['api_key_env', 'api_key', 'token_env', 'token', 'ak_env', 'ak', 'none'];
    }
    var out = [];
    modes.forEach(function (m) {
      var code = (typeof m === 'string') ? m : (m && m.mode);
      var label = (m && typeof m === 'object') ? m.label : '';
      if (code) out.push({ mode: code, label: label || MODE_NAMES[code] || code });
    });
    return out;
  }

  function applyAccountModeVisibility(preferred) {
    var connector = els.accConnector.value || 'aliyun_bailian';
    var allowed = credentialModesFor(connector);
    var current = (typeof preferred === 'string') ? preferred : els.accMode.value;
    els.accMode.innerHTML = '';
    allowed.forEach(function (m) {
      var opt = document.createElement('option');
      opt.value = m.mode;
      opt.textContent = m.label;
      els.accMode.appendChild(opt);
    });
    var valid = false;
    allowed.forEach(function (m) { if (m.mode === current) valid = true; });
    els.accMode.value = valid ? current : (allowed[0] ? allowed[0].mode : 'none');
    var mode = els.accMode.value;
    els.accModeEnv.hidden = mode !== 'env';
    els.accModeAkEnv.hidden = mode !== 'ak_env';
    els.accModeProfile.hidden = mode !== 'profile';
    els.accModeIni.hidden = mode !== 'ini';
    els.accModeAk.hidden = mode !== 'ak';
    els.accModeApikey.hidden = !(mode === 'api_key' || mode === 'api_key_env');
    els.accModeToken.hidden = !(mode === 'token' || mode === 'token_env');
  }

  function accountSchemaFor(connector) {
    var meta = connectorMeta(connector);
    return schemaFieldList(meta && meta.config_schema);
  }

  function accountSchemaValues(acc) {
    var values = {};
    if (!acc) return values;
    Object.keys(acc).forEach(function (k) {
      if (k !== 'options' && k !== 'meta') values[k] = acc[k];
    });
    if (acc.options && typeof acc.options === 'object') {
      Object.keys(acc.options).forEach(function (k) { values[k] = acc.options[k]; });
    }
    return values;
  }

  function connectorDimensionsFor(connector) {
    var meta = connectorMeta(connector) || {};
    if (meta.supports_dimensions === false) return [];
    var dims = meta.dimension_catalog || meta.dimensions || [];
    if (!Array.isArray(dims)) dims = [];
    var out = [];
    dims.forEach(function (d) {
      if (typeof d === 'string') out.push({ code: d, name: d });
      else if (d && d.code) out.push({ code: d.code, name: d.name || d.code });
    });
    return out;
  }

  function renderAccountCollectGranularity(connector, selected) {
    if (!els.accCollectGranularity) return;
    var meta = connectorMeta(connector) || {};
    var caps = meta.capabilities || {};
    var grans = (Array.isArray(caps.granularities) && caps.granularities.length)
      ? caps.granularities : ['DAY', 'MONTH'];
    var current = selected !== undefined
      ? String(selected || '')
      : (els.accCollectGranularity.value || '');
    els.accCollectGranularity.innerHTML = '';
    var auto = document.createElement('option');
    auto.value = '';
    auto.textContent = '跟随全局默认';
    els.accCollectGranularity.appendChild(auto);
    grans.forEach(function (g) {
      var opt = document.createElement('option');
      opt.value = g;
      opt.textContent = '按' + (g === 'MONTH' ? '月' : '天') + ' (' + g + ')';
      els.accCollectGranularity.appendChild(opt);
    });
    els.accCollectGranularity.value = grans.indexOf(current) >= 0 ? current : '';
  }

  function renderAccountCollectDimensions(connector, selected) {
    if (!els.accCollectDimensions) return;
    var chosen = {};
    (selected || []).forEach(function (c) { chosen[c] = true; });
    els.accCollectDimensions.innerHTML = '';
    var dims = connectorDimensionsFor(connector);
    if (!dims.length) {
      els.accCollectDimensions.innerHTML = '<span class="settings-form__hint">该连接器不支持维度分组</span>';
      return;
    }
    dims.forEach(function (d) {
      var label = document.createElement('label');
      label.className = 'checks__item';
      var cb = document.createElement('input');
      cb.type = 'checkbox';
      cb.value = d.code;
      cb.setAttribute('data-collect-dimension', '1');
      cb.checked = !!chosen[d.code];
      label.appendChild(cb);
      var text = document.createElement('span');
      text.textContent = d.name || d.code;
      label.appendChild(text);
      els.accCollectDimensions.appendChild(label);
    });
  }

  function renderAccountSchema(connector, values) {
    var schema = accountSchemaFor(connector);
    // region 已有专用输入框；endpoint 等其余 schema 字段统一动态渲染。
    renderSchemaForm(els.accSchema, schema, values || {}, ['region']);
    renderAccountCollectGranularity(connector, values && values.collect_granularity);
    renderAccountCollectDimensions(connector, (values && values.collect_dimensions) || []);
  }

  function openAccountForm(acc) {
    state.editingAccount = acc ? acc.name : null;
    els.accountForm.hidden = false;
    els.accountFormTitle.textContent = acc ? ('编辑账号：' + acc.name) : '新增账号';
    els.accountFormHint.textContent = acc
      ? '账号名不可修改；敏感字段保持掩码表示不修改'
      : '选择连接器与凭证方式；密钥仅保存在 accounts.json / 环境变量中';
    els.accName.value = acc ? acc.name : '';
    els.accName.readOnly = !!acc;
    var connector = acc ? (acc.connector || 'aliyun_bailian') : 'aliyun_bailian';
    if (els.accConnector.querySelector('option[value="' + connector + '"]')) {
      els.accConnector.value = connector;
    }
    fillInput(els.accDescription, acc ? acc.description : '');
    fillInput(els.accRegion, acc ? acc.region : '');
    var desiredMode = acc ? (acc.credential_mode || '') : '';
    fillInput(els.accAkEnv, acc ? acc.ak_env : '');
    fillInput(els.accSkEnv, acc ? acc.sk_env : '');
    fillInput(els.accTokenEnv, acc ? acc.token_env : '');
    fillInput(els.accAkIdEnv, acc ? acc.access_key_id_env : '');
    fillInput(els.accAkSecretEnv, acc ? acc.access_key_secret_env : '');
    fillInput(els.accSessionTokenEnv, acc ? acc.session_token_env : '');
    fillInput(els.accAkId, acc ? acc.access_key_id : '');
    fillInput(els.accAkSecret, acc ? acc.access_key_secret : '');
    fillInput(els.accSecurityToken, acc ? acc.security_token : '');
    fillInput(els.accProfile, acc ? acc.profile : '');
    fillInput(els.accAliyunConfig, acc ? acc.aliyun_config_file : '');
    fillInput(els.accCredentialsFile, acc ? acc.credentials_file : '');
    fillInput(els.accProfileName, acc ? acc.profile_name : '');
    fillInput(els.accApiKeyEnv, acc ? acc.api_key_env : '');
    fillInput(els.accApiKey, acc ? acc.api_key : '');
    fillInput(els.accTokenEnvName, acc ? acc.token_env : '');
    fillInput(els.accTokenValue, acc ? acc.token : '');
    renderAccountSchema(connector, accountSchemaValues(acc));
    applyAccountModeVisibility(desiredMode);
  }

  function closeAccountForm() {
    state.editingAccount = null;
    els.accountForm.hidden = true;
    els.accountForm.reset();
    els.accName.readOnly = false;
  }

  function saveAccount(e) {
    e.preventDefault();
    var connector = els.accConnector.value || 'aliyun_bailian';
    var schemaValues = {};
    try {
      schemaValues = collectSchemaForm(els.accSchema, accountSchemaFor(connector));
    } catch (err) {
      showError(err.message);
      return;
    }
    var collectDims = [];
    if (els.accCollectDimensions) {
      var boxes = els.accCollectDimensions.querySelectorAll('input[data-collect-dimension]');
      Array.prototype.forEach.call(boxes, function (cb) {
        if (cb.checked) collectDims.push(cb.value);
      });
    }
    var payload = {
      name: valOf(els.accName),
      connector: connector,
      description: valOf(els.accDescription),
      region: valOf(els.accRegion),
      credential_mode: els.accMode.value,
      ak_env: valOf(els.accAkEnv),
      sk_env: valOf(els.accSkEnv),
      token_env: valOf(els.accTokenEnvName) || valOf(els.accTokenEnv),
      access_key_id_env: valOf(els.accAkIdEnv),
      access_key_secret_env: valOf(els.accAkSecretEnv),
      session_token_env: valOf(els.accSessionTokenEnv),
      access_key_id: valOf(els.accAkId),
      access_key_secret: valOf(els.accAkSecret),
      security_token: valOf(els.accSecurityToken),
      profile: valOf(els.accProfile),
      aliyun_config_file: valOf(els.accAliyunConfig),
      credentials_file: valOf(els.accCredentialsFile),
      profile_name: valOf(els.accProfileName),
      api_key_env: valOf(els.accApiKeyEnv),
      api_key: valOf(els.accApiKey),
      token: valOf(els.accTokenValue),
      collect_granularity: valOf(els.accCollectGranularity),
      collect_dimensions: collectDims,
      options: schemaValues
    };
    Object.keys(schemaValues).forEach(function (k) { payload[k] = schemaValues[k]; });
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
          '<span class="check-results__msg">' + escapeHtml(it.source || '') + '</span>' +
          '</div>';
      });
      els.accountsCheck.innerHTML = html;
    }).catch(function (err) {
      els.accountsCheck.textContent = '检查失败：' + err.message;
    });
  }

  /* 业务出口管理 */

  function integrationLabel(name) {
    var items = state.integrationsMeta || [];
    for (var i = 0; i < items.length; i++) {
      if (items[i] && items[i].name === name) return items[i].label || name;
    }
    return name;
  }

  function integrationMeta(name) {
    var items = state.integrationsMeta || [];
    for (var i = 0; i < items.length; i++) {
      if (items[i] && items[i].name === name) return items[i];
    }
    return null;
  }

  function integrationSchemaFor(name) {
    var meta = integrationMeta(name);
    return schemaFieldList(meta && meta.config_schema);
  }

  function integrationDetailText(name, s) {
    s = s || {};
    var bits = [];
    var schema = integrationSchemaFor(name);
    if (schema.length) {
      schema.forEach(function (item) {
        var val = s[item.key];
        var envVal = s[item.key + '_env'];
        if (item.type === 'secret') {
          if (envVal) bits.push((item.label || item.key) + '：环境变量 ' + envVal);
          else if (val) bits.push((item.label || item.key) + '：已配置（脱敏）');
        } else if (val !== undefined && val !== null && val !== '' &&
                   !(Array.isArray(val) && !val.length) &&
                   !(typeof val === 'object' && !Array.isArray(val) && !Object.keys(val).length)) {
          var shown = (typeof val === 'object') ? JSON.stringify(val) : String(val);
          if (shown.length > 60) shown = shown.slice(0, 57) + '...';
          bits.push((item.label || item.key) + '：' + shown);
        }
      });
      if (!bits.length) bits.push('使用默认配置');
      return bits.join('　');
    }
    if (s.path) bits.push('路径：' + s.path);
    if (s.url) bits.push('URL：' + s.url);
    if (s.token_env) bits.push('Token 环境变量：' + s.token_env);
    if (s.api_key_env) bits.push('API Key 环境变量：' + s.api_key_env);
    if (s.token) bits.push('Token：已配置（脱敏）');
    if (s.api_key) bits.push('API Key：已配置（脱敏）');
    if (!bits.length) bits.push('使用默认配置');
    return bits.join('　');
  }

  function renderIntegrations(data) {
    var conf = (data.config && data.config.integrations) || {};
    var metaItems = Array.isArray(data.meta && data.meta.integrations) ? data.meta.integrations : state.integrationsMeta;
    state.integrationsMeta = metaItems || [];
    var names = metaItems.map(function (it) { return it.name; });
    var html = '';
    names.forEach(function (name) {
      var s = conf[name] || {};
      var enabled = s.enabled !== false && Object.keys(conf).indexOf(name) >= 0;
      html += '<div class="card-item">' +
        '<div class="card-item__head">' +
        '<span class="card-item__name">' + escapeHtml(integrationLabel(name)) + '</span>' +
        '<span class="badge">' + escapeHtml(name) + '</span>' +
        '<span class="badge ' + (enabled ? 'badge--ok' : '') + '">' + (enabled ? '启用' : '未启用') + '</span>' +
        '</div>' +
        '<div class="card-item__meta">' + escapeHtml(integrationDetailText(name, s)) + '</div>' +
        '<div class="card-item__actions">' +
        '<button type="button" class="btn btn--sm" data-action="edit" data-name="' + escapeHtml(name) + '">编辑</button>' +
        '<button type="button" class="btn btn--sm btn--danger" data-action="disable" data-name="' + escapeHtml(name) + '">停用</button>' +
        '</div></div>';
    });
    els.integrationsList.innerHTML = html;
  }

  function findIntegration(name) {
    var conf = (state.settings && state.settings.config && state.settings.config.integrations) || {};
    var spec = {};
    Object.keys(conf[name] || {}).forEach(function (k) { spec[k] = conf[name][k]; });
    spec.name = name;
    return spec;
  }

  function onIntegrationListClick(e) {
    var btn = e.target.closest('button[data-action]');
    if (!btn) return;
    var name = btn.getAttribute('data-name');
    var action = btn.getAttribute('data-action');
    if (action === 'edit') {
      openIntegrationForm(findIntegration(name));
    } else if (action === 'disable') {
      if (!window.confirm('确定停用业务出口「' + name + '」吗？')) return;
      apiFetch(API_BASE + '/settings/integrations/' + encodeURIComponent(name), { method: 'DELETE' })
        .then(function (data) {
          state.settings = data;
          renderSettings(data);
          showToast('业务出口已停用');
          loadMeta().catch(function () {});
        })
        .catch(function (err) { showError(err.message); });
    }
  }

  function fillIntegrationForm(item) {
    item = item || {};
    els.integrationEnabled.checked = item.enabled !== false;
    var name = item.name || els.integrationName.value;
    renderSchemaForm(els.integrationSchema, integrationSchemaFor(name), item, []);
  }

  function openIntegrationForm(item) {
    state.editingIntegration = item ? item.name : null;
    els.integrationForm.hidden = false;
    els.integrationFormTitle.textContent = item
      ? ('编辑业务出口：' + integrationLabel(item.name))
      : '编辑业务出口';
    els.integrationFormHint.textContent = '敏感字段保持掩码表示不修改；清空表示移除';
    els.integrationName.innerHTML = '';
    (state.integrationsMeta || []).forEach(function (it) {
      var opt = document.createElement('option');
      opt.value = it.name;
      opt.textContent = (it.label || it.name) + ' (' + it.name + ')';
      els.integrationName.appendChild(opt);
    });
    if (item && item.name) els.integrationName.value = item.name;
    fillIntegrationForm(item || findIntegration(els.integrationName.value));
  }

  function closeIntegrationForm() {
    state.editingIntegration = null;
    els.integrationForm.hidden = true;
    els.integrationForm.reset();
  }

  function saveIntegration(e) {
    e.preventDefault();
    var name = els.integrationName.value;
    if (!name) {
      showError('请选择业务出口');
      return;
    }
    var payload = { name: name, enabled: !!els.integrationEnabled.checked };
    var schemaValues;
    try {
      schemaValues = collectSchemaForm(els.integrationSchema, integrationSchemaFor(name));
    } catch (err) {
      showError(err.message);
      return;
    }
    Object.keys(schemaValues).forEach(function (k) { payload[k] = schemaValues[k]; });
    busy(els.btnSaveIntegration, true);
    apiFetch(API_BASE + '/settings/integrations', { method: 'POST', body: payload })
      .then(function (data) {
        state.settings = data;
        renderSettings(data);
        closeIntegrationForm();
        showToast('业务出口已保存 ✅');
        loadMeta().catch(function () {});
      })
      .catch(function (err) { showError(err.message); })
      .then(function () { busy(els.btnSaveIntegration, false); });
  }

  /* 财务目标（多实例下游出口）管理 */

  function csvList(text) {
    return String(text || '').split(',').map(function (x) { return x.trim(); })
      .filter(function (x) { return x !== ''; });
  }

  function targetScopeText(t) {
    var bits = [];
    var scope = (t && t.scope) || {};
    if (scope.accounts && scope.accounts.length) bits.push('账号:' + scope.accounts.join('/'));
    if (scope.vendors && scope.vendors.length) bits.push('供应商:' + scope.vendors.join('/'));
    if (scope.categories && scope.categories.length) bits.push('分类:' + scope.categories.join('/'));
    if (scope.granularity) bits.push('粒度:' + scope.granularity);
    bits.push('记录:' + (scope.record_type === '' ? 'all' : (scope.record_type || 'detail')));
    return bits.join('　');
  }

  function loadTargets() {
    if (!els.targetsList) return Promise.resolve();
    return apiFetch(API_BASE + '/targets').then(function (data) {
      state.targetsData = data;
      state.targets = Array.isArray(data.targets) ? data.targets : [];
      if (data.meta && Array.isArray(data.meta.integrations)) {
        state.integrationsMeta = data.meta.integrations;
      }
      renderTargets(data);
    }).catch(function (err) { showError(err.message); });
  }

  function renderTargets(data) {
    if (!els.targetsList) return;
    var items = (data && Array.isArray(data.targets)) ? data.targets : (state.targets || []);
    state.targets = items;
    if (els.targetsHint) {
      var file = data && data.meta && data.meta.targets_file;
      els.targetsHint.textContent = file
        ? ('目标文件：' + file + '（按 target_id 独立幂等）')
        : '配置 targets.json 中的多实例财务出口目标。';
    }
    if (!items.length) {
      els.targetsList.innerHTML =
        '<p class="settings-form__hint">还没有财务目标，点上方「+ 新增财务目标」添加。</p>';
      return;
    }
    var html = '';
    items.forEach(function (t) {
      var id = t.id || t.target_id || '';
      var integration = t.integration || '';
      var mode = (integrationMeta(integration) || {}).delivery_mode || 'append';
      var disabled = (t.enabled === false) ? '' : ' badge--ok';
      var pushDisabled = (t.enabled === false)
        ? ' disabled title="目标已停用"' : '';
      html += '<div class="card-item">' +
        '<div class="card-item__head">' +
        '<span class="card-item__name">' + escapeHtml(t.name || id) + '</span>' +
        '<span class="badge">' + escapeHtml(id) + '</span>' +
        '<span class="badge">' + escapeHtml(integrationLabel(integration)) + '</span>' +
        '<span class="badge">' + escapeHtml(mode) + '</span>' +
        '<span class="badge' + disabled + '">' + (t.enabled === false ? '停用' : '启用') + '</span>' +
        '</div>' +
        '<div class="card-item__meta">' +
        escapeHtml(targetScopeText(t)) + '<br>' +
        escapeHtml(integrationDetailText(integration, t.options || {})) +
        '</div>' +
        '<div class="card-item__actions">' +
        '<button type="button" class="btn btn--sm" data-action="edit" data-id="' + escapeHtml(id) + '">编辑</button>' +
        '<button type="button" class="btn btn--sm btn--primary" data-action="push" data-id="' + escapeHtml(id) + '"' + pushDisabled + '>立即推送</button>' +
        '<button type="button" class="btn btn--sm btn--danger" data-action="delete" data-id="' + escapeHtml(id) + '">删除</button>' +
        '</div></div>';
    });
    els.targetsList.innerHTML = html;
  }

  function findTarget(id) {
    var items = (state.targetsData && state.targetsData.targets) || state.targets || [];
    for (var i = 0; i < items.length; i++) {
      if ((items[i].id || items[i].target_id) === id) return items[i];
    }
    return null;
  }

  function renderTargetSchema(integration, values) {
    renderSchemaForm(els.targetSchema, integrationSchemaFor(integration), values || {}, []);
  }

  function openTargetForm(t) {
    if (!els.targetForm) return;
    state.editingTarget = t ? (t.id || t.target_id) : null;
    els.targetForm.hidden = false;
    els.targetFormTitle.textContent = t
      ? ('编辑财务目标：' + (t.name || t.id))
      : '新增财务目标';
    els.targetId.value = t ? (t.id || t.target_id || '') : '';
    els.targetId.readOnly = !!t;
    els.targetName.value = t ? (t.name || '') : '';
    els.targetEnabled.checked = t ? (t.enabled !== false) : true;
    els.targetIntegration.innerHTML = '';
    (state.integrationsMeta || []).forEach(function (it) {
      var opt = document.createElement('option');
      opt.value = it.name;
      opt.textContent = (it.label || it.name) + ' (' + it.name + ')';
      els.targetIntegration.appendChild(opt);
    });
    if (t && t.integration) els.targetIntegration.value = t.integration;
    var scope = (t && t.scope) || {};
    els.targetScopeAccounts.value = (scope.accounts || []).join(', ');
    els.targetScopeVendors.value = (scope.vendors || []).join(', ');
    els.targetScopeCategories.value = (scope.categories || []).join(', ');
    els.targetScopeGranularity.value = scope.granularity || '';
    els.targetScopeRecordType.value = (scope.record_type === '' || scope.record_type === 'all')
      ? 'all' : (scope.record_type || 'detail');
    renderTargetSchema(els.targetIntegration.value || '', (t && t.options) || {});
    els.targetFormHint.textContent = '敏感字段保持掩码表示不修改；留空表示不启用该配置';
  }

  function closeTargetForm() {
    if (!els.targetForm) return;
    state.editingTarget = null;
    els.targetForm.hidden = true;
    els.targetForm.reset();
    els.targetId.readOnly = false;
  }

  function saveTarget(e) {
    e.preventDefault();
    var id = valOf(els.targetId);
    var integration = els.targetIntegration.value;
    if (!id) {
      showError('请填写目标 id');
      return;
    }
    if (!integration) {
      showError('请选择业务出口');
      return;
    }
    var schemaValues;
    try {
      schemaValues = collectSchemaForm(els.targetSchema, integrationSchemaFor(integration));
    } catch (err) {
      showError(err.message);
      return;
    }
    var payload = {
      name: valOf(els.targetName) || id,
      integration: integration,
      enabled: !!els.targetEnabled.checked,
      scope: {
        accounts: csvList(els.targetScopeAccounts.value),
        vendors: csvList(els.targetScopeVendors.value),
        categories: csvList(els.targetScopeCategories.value),
        granularity: els.targetScopeGranularity.value || '',
        record_type: els.targetScopeRecordType.value === 'all' ? '' : els.targetScopeRecordType.value
      },
      options: schemaValues
    };
    busy(els.btnSaveTarget, true);
    apiFetch(API_BASE + '/targets/' + encodeURIComponent(id), { method: 'PUT', body: payload })
      .then(function (data) {
        state.targetsData = data;
        renderTargets(data);
        closeTargetForm();
        showToast('财务目标已保存 ✅');
        loadDeliveries().catch(function () {});
      })
      .catch(function (err) { showError(err.message); })
      .then(function () { busy(els.btnSaveTarget, false); });
  }

  function pushTargetById(id) {
    showToast('正在推送到目标 ' + id + '…');
    apiFetch(API_BASE + '/targets/' + encodeURIComponent(id) + '/push', {
      method: 'POST', body: { dry_run: false, force: false }
    }).then(function (data) {
      showToast('推送完成：投递 ' + (data.count || 0) + ' 条，跳过 ' + (data.skipped || 0) + ' 条');
      loadTargets().catch(function () {});
      loadDeliveries().catch(function () {});
    }).catch(function (err) {
      showError(err.message);
      loadDeliveries().catch(function () {});
    });
  }

  function onTargetListClick(e) {
    var btn = e.target.closest('button[data-action]');
    if (!btn) return;
    var id = btn.getAttribute('data-id');
    var action = btn.getAttribute('data-action');
    if (action === 'edit') {
      openTargetForm(findTarget(id));
    } else if (action === 'push') {
      pushTargetById(id);
    } else if (action === 'delete') {
      if (!window.confirm('确定删除财务目标「' + id + '」吗？')) return;
      apiFetch(API_BASE + '/targets/' + encodeURIComponent(id), { method: 'DELETE' })
        .then(function (data) {
          state.targetsData = data;
          renderTargets(data);
          showToast('财务目标已删除');
          loadDeliveries().catch(function () {});
        })
        .catch(function (err) { showError(err.message); });
    }
  }

  function loadDeliveries() {
    if (!els.deliveriesList) return Promise.resolve();
    return apiFetch(API_BASE + '/deliveries?limit=100').then(function (data) {
      var items = Array.isArray(data.items) ? data.items : [];
      if (!items.length) {
        els.deliveriesList.innerHTML = '<div class="check-results__msg">暂无投递记录</div>';
        return;
      }
      var html = '';
      items.forEach(function (it) {
        var ok = it.status === 'ok';
        html += '<div class="check-results__row">' +
          '<span class="badge ' + (ok ? 'badge--ok' : 'badge--danger') + '">' +
          (ok ? '成功' : '失败') + '</span>' +
          '<span class="check-results__name">' + escapeHtml(it.target_id || '') + '</span>' +
          '<span class="badge">' + escapeHtml(it.integration || '') + '</span>' +
          '<span class="check-results__msg">key=' + escapeHtml(String(it.dedup_key || '').slice(0, 12)) +
          '　' + escapeHtml(it.delivered_at || '') +
          (it.message ? '　' + escapeHtml(it.message) : '') + '</span>' +
          '</div>';
      });
      els.deliveriesList.innerHTML = html;
    }).catch(function (err) {
      els.deliveriesList.textContent = '加载投递记录失败：' + err.message;
    });
  }

  /* ---------------- 插件市场（Phase 5） ---------------- */

  function pluginSourceLabel(source) {
    var map = {
      builtin: '内置',
      marketplace: '市场',
      zip: '本地 ZIP',
      upload: '私有上传',
      entry_points: 'Python 包',
      local: '本地目录'
    };
    return map[source] || (source || '本地');
  }

  function pluginTrustLabel(trust) {
    var map = {
      builtin: '官方内置',
      official: '官方',
      verified: '社区认证',
      community: '社区',
      local: '本地私有'
    };
    return map[trust] || (trust || '本地');
  }

  function pluginKindLabel(kind) {
    if (kind === 'connector') return '数据源';
    if (kind === 'integration') return '财务出口';
    return kind || '';
  }

  function pluginRegisteredName(item) {
    var registered = (item && item.registered) || [];
    if (registered.length) return String(registered[0]);
    return String((item && (item.id || item.plugin_id)) || '');
  }

  function openPluginsModal() {
    if (!els.pluginsModal) return;
    els.pluginsModal.hidden = false;
    switchPluginsTab('installed');
    loadInstalledPlugins();
  }

  function closePluginsModal() {
    if (els.pluginsModal) els.pluginsModal.hidden = true;
  }

  function switchPluginsTab(tab) {
    if (!els.pluginsModal) return;
    var tabs = els.pluginsModal.querySelectorAll('[data-plugin-tab]');
    var panels = els.pluginsModal.querySelectorAll('[data-plugin-panel]');
    Array.prototype.forEach.call(tabs, function (btn) {
      btn.classList.toggle('is-active', btn.getAttribute('data-plugin-tab') === tab);
    });
    Array.prototype.forEach.call(panels, function (panel) {
      panel.hidden = panel.getAttribute('data-plugin-panel') !== tab;
    });
    if (tab === 'installed') loadInstalledPlugins();
    if (tab === 'marketplace') loadMarketplace(false);
  }

  function loadInstalledPlugins() {
    if (!els.installedPluginsList) return Promise.resolve();
    return apiFetch(API_BASE + '/plugins').then(function (data) {
      state.installedPlugins = Array.isArray(data.plugins)
        ? data.plugins
        : (Array.isArray(data.items) ? data.items : []);
      renderInstalledPlugins();
    }).catch(function (err) {
      els.installedPluginsList.innerHTML =
        '<p class="settings-form__hint">加载插件列表失败：' + escapeHtml(err.message) + '</p>';
      showError(err.message);
    });
  }

  function renderInstalledPlugins() {
    if (!els.installedPluginsList) return;
    var kindFilter = els.pluginKindFilter ? els.pluginKindFilter.value : '';
    var items = (state.installedPlugins || []).filter(function (it) {
      return !kindFilter || it.kind === kindFilter;
    });
    if (els.pluginsHint) {
      els.pluginsHint.textContent = '共 ' + items.length + ' 个插件（内置随包提供；外部插件可启停、自检与卸载）';
    }
    if (!items.length) {
      els.installedPluginsList.innerHTML =
        '<p class="settings-form__hint">没有符合条件的插件。</p>';
      return;
    }
    var html = '';
    items.forEach(function (it) {
      var id = it.id || it.plugin_id || '';
      var registered = pluginRegisteredName(it);
      var kind = it.kind || '';
      var status = it.status || 'ok';
      var statusCls = status === 'ok' ? 'badge--ok' : (status === 'error' ? 'badge--danger' : '');
      var statusText = status === 'ok' ? '正常' : (status === 'error' ? '加载失败' : '已停用');
      var enabledText = it.enabled ? '启用' : '停用';
      var versionText = it.version ? ('v' + it.version) : '—';
      var usedBy = Number(it.used_by || 0);
      var refs = Array.isArray(it.references) ? it.references : [];
      var refText = refs.length
        ? refs.map(function (r) { return (r.type || r.kind || '') + ':' + (r.name || ''); }).join('、')
        : '未被账号或财务目标引用';
      var canConfigure = !!it.enabled && status === 'ok';
      html += '<div class="card-item">' +
        '<div class="card-item__head">' +
        '<span class="card-item__name">' + escapeHtml(it.name || id) + '</span>' +
        '<span class="badge badge--accent">' + escapeHtml(pluginKindLabel(kind)) + '</span>' +
        '<span class="badge">' + escapeHtml(id) + '</span>' +
        '<span class="badge">' + escapeHtml(versionText) + '</span>' +
        '<span class="badge">' + escapeHtml(pluginSourceLabel(it.source)) + '</span>' +
        '<span class="badge ' + statusCls + '">' + escapeHtml(statusText) + '</span>' +
        '<span class="badge">' + escapeHtml(pluginTrustLabel(it.trust_level)) + '</span>' +
        '<span class="badge' + (it.enabled ? ' badge--ok' : '') + '">' + enabledText + '</span>' +
        '</div>' +
        '<div class="card-item__meta">' +
        escapeHtml(it.description || '（无描述）') +
        '<br>注册名：' + escapeHtml(registered) +
        '　引用：' + usedBy + ' 处' +
        (refs.length ? '（' + escapeHtml(refText) + '）' : '') +
        '</div>' +
        (it.error ? '<div class="card-item__meta">错误：' + escapeHtml(it.error) + '</div>' : '') +
        '<div class="card-item__actions">' +
        (it.builtin
          ? '<span class="badge">内置插件</span>'
          : '<button type="button" class="btn btn--sm" data-plugin-action="' + (it.enabled ? 'disable' : 'enable') +
            '" data-plugin-id="' + escapeHtml(id) + '">' + (it.enabled ? '停用' : '启用') + '</button>') +
        '<button type="button" class="btn btn--sm" data-plugin-action="check" data-plugin-id="' +
        escapeHtml(id) + '">自检</button>' +
        '<button type="button" class="btn btn--sm" data-plugin-action="configure" data-plugin-kind="' +
        escapeHtml(kind) + '" data-plugin-registered="' + escapeHtml(registered) + '"' +
        (canConfigure ? '' : ' disabled title="插件未启用或加载失败，无法配置"') + '>' +
        (kind === 'connector' ? '去配置账号' : '去配置财务目标') + '</button>' +
        (it.builtin
          ? ''
          : '<button type="button" class="btn btn--sm btn--danger" data-plugin-action="uninstall" data-plugin-id="' +
            escapeHtml(id) + '">卸载</button>') +
        '</div></div>';
    });
    els.installedPluginsList.innerHTML = html;
  }

  function goConfigurePlugin(kind, name) {
    closePluginsModal();
    if (!els.settingsModal) return;
    els.settingsModal.hidden = false;
    if (kind === 'connector') {
      switchSettingsTab('accounts');
      loadTargets().catch(function () {});
      loadSettings().then(function () {
        openAccountForm(null);
        if (els.accConnector) {
          Array.prototype.forEach.call(els.accConnector.options, function (opt) {
            if (opt.value === name) els.accConnector.value = name;
          });
        }
        applyAccountModeVisibility();
        renderAccountSchema(els.accConnector ? els.accConnector.value : name, {});
      }).catch(function () {});
    } else {
      switchSettingsTab('targets');
      loadDeliveries().catch(function () {});
      loadSettings().then(function () {
        return loadTargets();
      }).then(function () {
        openTargetForm(null);
        if (els.targetIntegration) {
          Array.prototype.forEach.call(els.targetIntegration.options, function (opt) {
            if (opt.value === name) els.targetIntegration.value = name;
          });
        }
        renderTargetSchema(els.targetIntegration ? els.targetIntegration.value : name, {});
      }).catch(function () {});
    }
  }

  function onInstalledPluginsClick(e) {
    var btn = e.target.closest('button[data-plugin-action]');
    if (!btn) return;
    var action = btn.getAttribute('data-plugin-action');
    var id = btn.getAttribute('data-plugin-id') || '';
    if (action === 'configure') {
      goConfigurePlugin(
        btn.getAttribute('data-plugin-kind') || '',
        btn.getAttribute('data-plugin-registered') || id
      );
      return;
    }
    if (action === 'enable' || action === 'disable') {
      busy(btn, true);
      apiFetch(API_BASE + '/plugins/' + encodeURIComponent(id) + '/' + action, {
        method: 'POST'
      }).then(function (data) {
        showToast(action === 'enable' ? '插件已启用' : '插件已停用');
        loadInstalledPlugins();
        loadMeta().catch(function () {});
        if (data && data.status === 'error') showError(data.error || '插件加载失败');
      }).catch(function (err) {
        showError(err.message);
      }).then(function () { busy(btn, false); });
      return;
    }
    if (action === 'check') {
      busy(btn, true);
      apiFetch(API_BASE + '/plugins/' + encodeURIComponent(id) + '/check', {
        method: 'POST'
      }).then(function (result) {
        if (result && result.ok) {
          showToast('自检通过：' + id);
        } else {
          var errors = (result && result.errors) || [];
          showError('自检未通过：' + (errors.length ? errors.join('；') : id));
        }
      }).catch(function (err) {
        showError(err.message);
      }).then(function () { busy(btn, false); });
      return;
    }
    if (action === 'uninstall') {
      if (!window.confirm('确定卸载插件「' + id + '」吗？将删除其目录并从注册表摘除。')) return;
      var deletePlugin = function (force, button) {
        busy(button, true);
        apiFetch(
          API_BASE + '/plugins/' + encodeURIComponent(id) + (force ? '?force=1' : ''),
          { method: 'DELETE' }
        ).then(function () {
          busy(button, false);
          showToast('插件已卸载');
          loadInstalledPlugins();
          loadMeta().catch(function () {});
        }).catch(function (err) {
          busy(button, false);
          if (!force && err && err.status === 409 && err.data &&
              Array.isArray(err.data.references)) {
            var lines = err.data.references.map(function (r) {
              return (r.type || r.kind || '引用') + '：' + (r.name || '');
            }).join('\n');
            if (window.confirm('插件仍被以下配置引用：\n' + lines + '\n\n确认强制卸载吗？')) {
              deletePlugin(true, button);
            }
            return;
          }
          showError(err.message);
        });
      };
      deletePlugin(false, btn);
    }
  }

  function loadMarketplace(forceRefresh) {
    if (!els.marketplaceList) return Promise.resolve();
    var params = new URLSearchParams();
    if (els.marketKind && els.marketKind.value) params.set('kind', els.marketKind.value);
    if (els.marketQ && els.marketQ.value.trim()) params.set('q', els.marketQ.value.trim());
    if (forceRefresh) params.set('refresh', '1');
    if (els.marketHint) els.marketHint.textContent = '正在加载市场索引…';
    return apiFetch(API_BASE + '/plugins/marketplace?' + params.toString())
      .then(function (data) {
        state.marketplacePlugins = Array.isArray(data.plugins) ? data.plugins : [];
        renderMarketplace(data);
      }).catch(function (err) {
        if (els.marketHint) els.marketHint.textContent = '市场索引加载失败';
        els.marketplaceList.innerHTML =
          '<p class="settings-form__hint">加载失败：' + escapeHtml(err.message) + '</p>';
        showError(err.message);
      });
  }

  function renderMarketplace(data) {
    if (!els.marketplaceList) return;
    var items = state.marketplacePlugins || [];
    var errors = (data && data.errors) || [];
    if (els.marketErrors) {
      if (errors.length) {
        els.marketErrors.hidden = false;
        els.marketErrors.innerHTML = errors.map(function (err) {
          return '<div class="check-results__row">' +
            '<span class="badge badge--danger">索引源不可达</span>' +
            '<span class="check-results__name">' + escapeHtml(err.url || '') + '</span>' +
            '<span class="check-results__msg">' + escapeHtml(err.message || '') + '</span>' +
            '</div>';
        }).join('');
      } else {
        els.marketErrors.hidden = true;
        els.marketErrors.innerHTML = '';
      }
    }
    if (els.marketHint) {
      var sourceCount = ((data && data.sources) || []).length;
      var cached = data && data.cached ? '（命中缓存）' : '';
      var updated = (data && data.updated_at) ? (' · 索引更新：' + data.updated_at) : '';
      els.marketHint.textContent = '共 ' + items.length + ' 个社区插件 · ' +
        sourceCount + ' 个索引源' + cached + updated;
    }
    if (!items.length) {
      els.marketplaceList.innerHTML =
        '<p class="settings-form__hint">没有匹配的社区插件；可在 config.json 的 plugins.registry_urls 配置市场索引源。</p>';
      return;
    }
    var html = '';
    items.forEach(function (it) {
      var id = it.id || '';
      var trust = it.trust_level || 'community';
      var trustCls = (trust === 'official' || trust === 'verified') ? 'badge--accent' : '';
      var perms = it.permissions && it.permissions.network;
      var networkText = (Array.isArray(perms) && perms.length)
        ? perms.join('、')
        : '无网络权限声明';
      var actionHtml;
      if (it.installed && it.update_available) {
        actionHtml = '<button type="button" class="btn btn--sm btn--primary" data-market-action="install" data-market-id="' +
          escapeHtml(id) + '">升级到 v' + escapeHtml(it.version || '') + '</button>';
      } else if (it.installed) {
        actionHtml = '<button type="button" class="btn btn--sm" disabled>已安装</button>';
      } else {
        actionHtml = '<button type="button" class="btn btn--sm btn--primary" data-market-action="install" data-market-id="' +
          escapeHtml(id) + '">安装</button>';
      }
      html += '<div class="card-item">' +
        '<div class="card-item__head">' +
        '<span class="card-item__name">' + escapeHtml(it.name || id) + '</span>' +
        '<span class="badge badge--accent">' + escapeHtml(pluginKindLabel(it.kind)) + '</span>' +
        '<span class="badge ' + trustCls + '">' + escapeHtml(pluginTrustLabel(trust)) + '</span>' +
        '<span class="badge">v' + escapeHtml(it.version || '?') + '</span>' +
        '</div>' +
        '<div class="card-item__meta">' +
        escapeHtml(it.description || '（无描述）') +
        '<br>ID：' + escapeHtml(id) +
        '　作者：' + escapeHtml(it.author || '—') +
        (it.installed_version ? '　已装：v' + escapeHtml(it.installed_version) : '') +
        '<br><span class="plugin-permissions">网络权限：' + escapeHtml(networkText) + '</span>' +
        '</div>' +
        '<div class="card-item__actions">' +
        actionHtml +
        (it.homepage && /^https?:\/\//i.test(it.homepage)
          ? '<a class="btn btn--sm" href="' + escapeHtml(it.homepage) +
          '" target="_blank" rel="noopener noreferrer">主页</a>' : '') +
        '</div></div>';
    });
    els.marketplaceList.innerHTML = html;
  }

  function installMarketplacePlugin(pluginId, btn) {
    if (!pluginId) return;
    busy(btn, true);
    showToast('正在安装 ' + pluginId + '…');
    apiFetch(API_BASE + '/plugins/install', {
      method: 'POST',
      body: { plugin_id: pluginId }
    }).then(function (data) {
      showToast('插件已安装：' + ((data && data.plugin_id) || pluginId));
      loadInstalledPlugins();
      loadMarketplace(false);
      loadMeta().catch(function () {});
    }).catch(function (err) {
      showError(err.message);
    }).then(function () { busy(btn, false); });
  }

  function setUploadPluginFile(file) {
    if (!els.pluginFileInput || !els.btnUploadPlugin) return;
    if (!file) {
      state.uploadPluginFile = null;
      els.btnUploadPlugin.disabled = true;
      if (els.pluginUploadHint) els.pluginUploadHint.textContent = '请选择 .zip 插件包';
      return;
    }
    if (!/\.zip$/i.test(file.name || '')) {
      state.uploadPluginFile = null;
      els.btnUploadPlugin.disabled = true;
      if (els.pluginUploadHint) els.pluginUploadHint.textContent = '只支持 .zip 插件包';
      showError('只支持 .zip 插件包');
      return;
    }
    state.uploadPluginFile = file;
    els.btnUploadPlugin.disabled = false;
    if (els.pluginUploadHint) {
      els.pluginUploadHint.textContent = '已选择：' + file.name +
        '（' + (Number(file.size || 0) / 1024).toFixed(1) + ' KB）';
    }
  }

  function appendUploadLog(message, kind) {
    if (!els.pluginUploadLog) return;
    els.pluginUploadLog.hidden = false;
    var row = document.createElement('div');
    row.className = 'check-results__row';
    var badge = document.createElement('span');
    badge.className = 'badge ' + (kind === 'error' ? 'badge--danger' : (kind === 'ok' ? 'badge--ok' : ''));
    badge.textContent = kind === 'error' ? '失败' : (kind === 'ok' ? '成功' : '信息');
    var msg = document.createElement('span');
    msg.className = 'check-results__msg';
    msg.textContent = message;
    row.appendChild(badge);
    row.appendChild(msg);
    els.pluginUploadLog.appendChild(row);
  }

  function uploadSelectedPlugin() {
    var file = state.uploadPluginFile;
    if (!file) {
      showError('请先选择 .zip 插件包');
      return;
    }
    if (els.pluginUploadLog) {
      els.pluginUploadLog.innerHTML = '';
      els.pluginUploadLog.hidden = true;
    }
    appendUploadLog('开始上传：' + file.name, 'info');
    appendUploadLog('服务端校验：SHA256 / ZipSlip / AST 导入边界 / API 版本', 'info');
    busy(els.btnUploadPlugin, true);
    var form = new FormData();
    form.append('file', file, file.name);
    fetch(API_BASE + '/plugins/upload', { method: 'POST', body: form })
      .then(function (res) {
        return res.text().then(function (text) {
          var data = null;
          if (text) {
            try { data = JSON.parse(text); } catch (e) { data = null; }
          }
          if (res.status === 401) showGate('login');
          if (!res.ok) {
            var msg = extractDetail(data) || ('HTTP ' + res.status);
            throw new Error(msg);
          }
          return data || {};
        });
      })
      .then(function (data) {
        appendUploadLog(
          '安装成功：' + (data.plugin_id || '') + '（状态：' + (data.status || 'ok') + '）',
          'ok'
        );
        appendUploadLog('已热加载进注册表，可立即在账号 / 财务目标中配置。', 'ok');
        showToast('私有插件已安装 ✅');
        state.uploadPluginFile = null;
        if (els.pluginFileInput) els.pluginFileInput.value = '';
        els.btnUploadPlugin.disabled = true;
        if (els.pluginUploadHint) els.pluginUploadHint.textContent = '上传前会校验 SHA256、ZipSlip、AST 导入边界与 API 版本。';
        loadInstalledPlugins();
        loadMeta().catch(function () {});
      })
      .catch(function (err) {
        appendUploadLog('安装失败：' + err.message, 'error');
        showError(err.message);
      })
      .then(function () { busy(els.btnUploadPlugin, false); });
  }

  function bindPluginsEvents() {
    if (!els.pluginsModal) return;
    if (els.btnPlugins) els.btnPlugins.addEventListener('click', openPluginsModal);
    if (els.pluginsClose) els.pluginsClose.addEventListener('click', closePluginsModal);
    if (els.pluginsMask) els.pluginsMask.addEventListener('click', closePluginsModal);
    if (els.pluginsTabs) {
      els.pluginsTabs.addEventListener('click', function (e) {
        var btn = e.target.closest('[data-plugin-tab]');
        if (btn) switchPluginsTab(btn.getAttribute('data-plugin-tab'));
      });
    }
    if (els.pluginKindFilter) {
      els.pluginKindFilter.addEventListener('change', renderInstalledPlugins);
    }
    if (els.btnRefreshPlugins) {
      els.btnRefreshPlugins.addEventListener('click', function () { loadInstalledPlugins(); });
    }
    if (els.installedPluginsList) {
      els.installedPluginsList.addEventListener('click', onInstalledPluginsClick);
    }
    if (els.btnMarketRefresh) {
      els.btnMarketRefresh.addEventListener('click', function () { loadMarketplace(true); });
    }
    if (els.marketKind) {
      els.marketKind.addEventListener('change', function () { loadMarketplace(false); });
    }
    if (els.marketQ) {
      var searchTimer = null;
      els.marketQ.addEventListener('input', function () {
        if (searchTimer) clearTimeout(searchTimer);
        searchTimer = setTimeout(function () { loadMarketplace(false); }, 280);
      });
    }
    if (els.marketplaceList) {
      els.marketplaceList.addEventListener('click', function (e) {
        var btn = e.target.closest('button[data-market-action="install"]');
        if (!btn) return;
        installMarketplacePlugin(btn.getAttribute('data-market-id') || '', btn);
      });
    }
    if (els.pluginDropzone) {
      ['dragenter', 'dragover'].forEach(function (evt) {
        els.pluginDropzone.addEventListener(evt, function (e) {
          e.preventDefault();
          e.stopPropagation();
          els.pluginDropzone.classList.add('is-dragover');
        });
      });
      ['dragleave', 'drop'].forEach(function (evt) {
        els.pluginDropzone.addEventListener(evt, function (e) {
          e.preventDefault();
          e.stopPropagation();
          els.pluginDropzone.classList.remove('is-dragover');
        });
      });
      els.pluginDropzone.addEventListener('drop', function (e) {
        var files = e.dataTransfer && e.dataTransfer.files;
        if (files && files.length) setUploadPluginFile(files[0]);
      });
      els.pluginDropzone.addEventListener('click', function (e) {
        if (e.target !== els.pluginFileInput && els.pluginFileInput) {
          els.pluginFileInput.click();
        }
      });
    }
    if (els.pluginFileInput) {
      els.pluginFileInput.addEventListener('change', function () {
        var files = els.pluginFileInput.files;
        setUploadPluginFile(files && files.length ? files[0] : null);
      });
    }
    if (els.btnUploadPlugin) {
      els.btnUploadPlugin.addEventListener('click', uploadSelectedPlugin);
    }
    document.addEventListener('keydown', function (e) {
      if (e.key === 'Escape' && els.pluginsModal && !els.pluginsModal.hidden) {
        closePluginsModal();
      }
    });
  }

  /* 修改登录密码 */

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
