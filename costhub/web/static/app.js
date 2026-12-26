/* CostHub · 应用入口：认证、路由、全局筛选与主题/侧边栏 */
(function () {
  'use strict';

  var CH = window.CH;
  if (!CH) return;

  var state = CH.state;
  var api = CH.api;
  var ui = CH.ui;
  var filters = CH.filters;
  var $ = CH.$;

  var lastRoutedHash = null;
  var filterTimer = null;

  /* ---- 主题 ---- */

  function currentTheme() {
    try {
      var saved = window.localStorage.getItem('costhub.theme');
      if (saved === 'dark' || saved === 'light') return saved;
    } catch (e) { /* ignore */ }
    return 'light';
  }

  function applyTheme(theme) {
    var t = theme === 'dark' ? 'dark' : 'light';
    document.documentElement.setAttribute('data-theme', t);
    var btn = $('btn-theme');
    if (btn) {
      var use = btn.querySelector('use');
      if (use) use.setAttribute('href', t === 'dark' ? '#i-sun' : '#i-moon');
      btn.title = t === 'dark' ? '切换到浅色主题' : '切换到深色主题';
      btn.setAttribute('aria-label', btn.title);
    }
    if (CH.dashboard && CH.dashboard.onThemeChange) CH.dashboard.onThemeChange();
  }

  function toggleTheme() {
    var next = currentTheme() === 'dark' ? 'light' : 'dark';
    try { window.localStorage.setItem('costhub.theme', next); } catch (e) { /* ignore */ }
    applyTheme(next);
  }

  /* ---- 侧边栏 ---- */

  function initSidebar() {
    var app = $('app-shell');
    if (!app) return;
    try {
      if (window.localStorage.getItem('costhub.sidebar.collapsed') === '1') {
        app.classList.add('sidebar-collapsed');
      }
    } catch (e) { /* ignore */ }
    var collapse = $('btn-sidebar-collapse');
    if (collapse) {
      collapse.addEventListener('click', function () {
        var collapsed = app.classList.toggle('sidebar-collapsed');
        try { window.localStorage.setItem('costhub.sidebar.collapsed', collapsed ? '1' : '0'); } catch (e) { /* ignore */ }
        setTimeout(function () { CH.charts.resizeAll(); }, 220);
      });
    }
    var menu = $('btn-menu');
    var mask = $('sidebar-mask');
    if (menu) menu.addEventListener('click', function () { app.classList.toggle('sidebar-open'); });
    if (mask) mask.addEventListener('click', function () { app.classList.remove('sidebar-open'); });
    CH.$$('.nav-item').forEach(function (a) {
      a.addEventListener('click', function (e) {
        e.preventDefault();
        var view = a.getAttribute('data-view') || 'overview';
        app.classList.remove('sidebar-open');
        if (view === 'records') state.records.offset = 0;
        CH.router.navigate(view);
      });
    });
  }

  /* ---- 认证 ---- */

  function updateUserUi(user) {
    var name = (user && user.username) || '';
    var usernameEl = $('sidebar-username');
    if (usernameEl) usernameEl.textContent = name || 'admin';
    var roleEl = $('sidebar-role');
    if (roleEl) roleEl.textContent = (user && user.role === 'admin') ? '管理员' : '已登录';
    var avatar = $('sidebar-avatar');
    if (avatar) avatar.textContent = name ? name.slice(0, 2).toUpperCase() : 'AD';
  }

  function showGate(mode) {
    document.body.classList.add('is-gated');
    var gate = $('auth-gate');
    if (gate) gate.hidden = false;
    var setup = $('setup-form'), login = $('login-form');
    if (setup) setup.hidden = mode !== 'setup';
    if (login) login.hidden = mode !== 'login';
    var setupErr = $('setup-error'), loginErr = $('login-error');
    if (setupErr) setupErr.hidden = true;
    if (loginErr) loginErr.hidden = true;
    ['push-dialog', 'task-dialog'].forEach(function (id) {
      var el = $(id);
      if (el) el.hidden = true;
    });
    var confirmDlg = $('confirm-dialog');
    if (confirmDlg && !confirmDlg.hidden) ui.resolveConfirm(false);
    ui.closeDrawer();
    var app = $('app-shell');
    if (app) app.classList.remove('sidebar-open');
    if (mode === 'setup') {
      var su = $('setup-username');
      if (su) su.focus();
    } else {
      var lu = $('login-username');
      if (lu) lu.focus();
    }
  }

  function resetSession() {
    state.user = null;
    state.meta = null;
    state.metaLoaded = false;
    state.metaPromise = null;
    state.summary = null;
    state.previousSummary = null;
    state.effectiveGranularity = '';
    state.records.items = [];
    state.records.total = 0;
    state.records.offset = 0;
    state.records.search = '';
    state.recent = [];
    state.reconcile = [];
    state.anomalies = [];
    state.archives = [];
    state.targets = [];
    state.targetsMeta = null;
    state.deliveries = [];
    state.settings = null;
    state.settingsLoaded = false;
    state.installedPlugins = [];
    state.marketplacePlugins = [];
    state.uploadPluginFile = null;
    state.health = null;
    state.dashboardToken += 1;
    if (CH.charts && CH.charts.disposeAll) CH.charts.disposeAll();
    var logs = $('plugin-upload-log');
    if (logs) logs.innerHTML = '';
    updateUserUi(null);
    lastRoutedHash = null;
  }

  function onLoggedIn(user) {
    state.user = user || null;
    var gate = $('auth-gate');
    if (gate) gate.hidden = true;
    document.body.classList.remove('is-gated');
    updateUserUi(user);
    lastRoutedHash = null;
    if (!location.hash || location.hash === '#' || location.hash === '#/') {
      try { history.replaceState(null, '', '#/overview'); } catch (e) { location.hash = '#/overview'; }
    }
    return CH.meta.load(true)
      .then(function () { return CH.health.load(); })
      .then(function () { return route(true); })
      .catch(function (err) { ui.showError(err.message || String(err)); });
  }

  function checkAuth() {
    return api.fetch(CH.API_BASE + '/auth/status').then(function (st) {
      if (st && st.setup_required) { showGate('setup'); return; }
      if (!st || !st.authenticated) { showGate('login'); return; }
      return onLoggedIn(st.user);
    }).catch(function (err) {
      showGate('login');
      ui.showError(err.message || String(err));
    });
  }

  function bindAuthEvents() {
    var setupForm = $('setup-form');
    if (setupForm) {
      setupForm.addEventListener('submit', function (e) {
        e.preventDefault();
        var errEl = $('setup-error');
        if (errEl) errEl.hidden = true;
        var username = ($('setup-username') && $('setup-username').value || '').trim();
        var pw = ($('setup-pw') && $('setup-pw').value) || '';
        var pw2 = ($('setup-pw2') && $('setup-pw2').value) || '';
        var msg = '';
        if (username.length < 3) msg = '用户名至少 3 位';
        else if (pw.length < 8) msg = '密码至少 8 位';
        else if (pw !== pw2) msg = '两次输入的密码不一致';
        if (msg) {
          if (errEl) { errEl.textContent = msg; errEl.hidden = false; }
          return;
        }
        var btn = $('btn-setup');
        ui.busy(btn, true);
        api.fetch(CH.API_BASE + '/auth/setup', {
          method: 'POST',
          body: { username: username, password: pw, password_confirm: pw2 }
        }).then(function (data) {
          setupForm.reset();
          ui.showToast('管理员账户已创建，欢迎使用', 'ok');
          return onLoggedIn(data.user);
        }).catch(function (err) {
          if (errEl) { errEl.textContent = err.message || String(err); errEl.hidden = false; }
        }).then(function () { ui.busy(btn, false); });
      });
    }
    var loginForm = $('login-form');
    if (loginForm) {
      loginForm.addEventListener('submit', function (e) {
        e.preventDefault();
        var errEl = $('login-error');
        if (errEl) errEl.hidden = true;
        var username = ($('login-username') && $('login-username').value || '').trim();
        var pw = ($('login-pw') && $('login-pw').value) || '';
        if (!username || !pw) {
          if (errEl) { errEl.textContent = '请输入用户名和密码'; errEl.hidden = false; }
          return;
        }
        var btn = $('btn-login');
        ui.busy(btn, true);
        api.fetch(CH.API_BASE + '/auth/login', {
          method: 'POST',
          body: { username: username, password: pw }
        }).then(function (data) {
          loginForm.reset();
          return onLoggedIn(data.user);
        }).catch(function (err) {
          if (errEl) { errEl.textContent = err.message || String(err); errEl.hidden = false; }
        }).then(function () { ui.busy(btn, false); });
      });
    }
    var logout = $('btn-logout');
    if (logout) {
      logout.addEventListener('click', function () {
        ui.confirm('确定退出登录吗？', { title: '退出登录', okText: '退出登录' }).then(function (ok) {
          if (!ok) return;
          api.fetch(CH.API_BASE + '/auth/logout', { method: 'POST' }).catch(function () {}).then(function () {
            resetSession();
            showGate('login');
          });
        });
      });
    }
  }

  /* ---- 路由 ---- */

  function parseHash() {
    var raw = location.hash || '';
    raw = raw.replace(/^#\/?/, '');
    var qi = raw.indexOf('?');
    var path = qi >= 0 ? raw.slice(0, qi) : raw;
    var qs = qi >= 0 ? raw.slice(qi + 1) : '';
    var parts = path.split('/').filter(Boolean);
    return {
      view: parts[0] || 'overview',
      sub: parts.slice(1),
      query: new URLSearchParams(qs)
    };
  }

  function isDataView(view) { return view === 'overview' || view === 'records'; }

  function buildHash(view, opts) {
    opts = opts || {};
    var parts = [view];
    if (opts.sub) parts.push(String(opts.sub));
    var qs = '';
    if (isDataView(view)) {
      qs = filters.toQueryParams({ records: view === 'records' }).toString();
    } else if (opts.query) {
      qs = opts.query.toString();
    }
    return '#/' + parts.join('/') + (qs ? '?' + qs : '');
  }

  function hasFilterQuery(query) {
    return ['gran', 'preset', 'start', 'end', 'start_month', 'end_month', 'account', 'vendor', 'category']
      .some(function (k) { return query.has(k); });
  }

  function syncFiltersToUrl(replace) {
    var view = state.currentRoute.view;
    if (!isDataView(view)) return;
    var hash = buildHash(view);
    try {
      if (replace) history.replaceState(null, '', hash);
      else history.pushState(null, '', hash);
      lastRoutedHash = hash;
    } catch (e) { /* ignore */ }
  }

  function navigate(view, opts) {
    opts = opts || {};
    if (!CH.views[view]) view = 'overview';
    if (view === 'settings' && opts.sub === 'targets') {
      view = 'targets';
      opts = {};
    }
    if (view === 'records' && opts.keepOffset !== true) state.records.offset = 0;
    if (view === 'overview') state.records.offset = 0;
    var hash = buildHash(view, opts);
    if (hash === location.hash) {
      return route(true);
    }
    try {
      history.pushState(null, '', hash);
    } catch (e) {
      location.hash = hash;
      return route(true);
    }
    return route(true);
  }

  function setActiveNav(view) {
    CH.$$('.nav-item').forEach(function (a) {
      a.classList.toggle('active', a.getAttribute('data-view') === view);
    });
  }

  function route(force) {
    var parsed = parseHash();
    var hash = location.hash || '';
    if (!force && hash === lastRoutedHash) return Promise.resolve();
    var view = parsed.view;

    if (view === 'settings') {
      var tab = (parsed.sub && parsed.sub[0]) || parsed.query.get('tab') || 'config';
      if (tab === 'targets') {
        try { history.replaceState(null, '', '#/targets'); } catch (e) { /* ignore */ }
        parsed = { view: 'targets', sub: [], query: new URLSearchParams() };
        view = 'targets';
        hash = '#/targets';
      }
    }
    if (!CH.views[view]) {
      view = 'overview';
      parsed = { view: 'overview', sub: [], query: new URLSearchParams() };
      try { history.replaceState(null, '', '#/overview'); } catch (e) { /* ignore */ }
      hash = '#/overview';
    }
    lastRoutedHash = hash;

    if (isDataView(view)) {
      filters.applyFromQuery(parsed.query);
      if (view === 'records') {
        var q = parsed.query;
        if (q.has('limit')) {
          var lim = Number(q.get('limit'));
          if (isFinite(lim) && lim > 0) state.records.limit = Math.min(5000, Math.max(1, Math.round(lim)));
        }
        if (q.has('offset')) {
          var off = Number(q.get('offset'));
          if (isFinite(off) && off >= 0) state.records.offset = Math.round(off);
        }
        if (q.has('q')) state.records.search = q.get('q') || '';
        if (q.has('sort')) state.records.sortKey = q.get('sort') || '';
        if (q.has('dir')) state.records.sortDir = q.get('dir') === 'desc' ? 'desc' : 'asc';
      }
      filters.syncControls();
      if (!hasFilterQuery(parsed.query)) syncFiltersToUrl(true);
    }

    state.currentRoute = { view: view, sub: parsed.sub || [], query: parsed.query || new URLSearchParams() };
    ui.closeDrawer();

    CH.$$('.view').forEach(function (el) { el.classList.toggle('active', el.getAttribute('data-view') === view); });
    setActiveNav(view);
    var filterbar = $('data-filterbar');
    if (filterbar) filterbar.hidden = !isDataView(view);

    var handler = CH.views[view];
    var title = (handler && handler.title) || view;
    var crumb = (handler && handler.crumb) || title;
    var titleEl = $('page-title');
    if (titleEl) titleEl.textContent = title;
    var crumbEl = $('crumb');
    if (crumbEl) crumbEl.textContent = crumb;

    if (!handler || !handler.enter) return Promise.resolve();
    return Promise.resolve()
      .then(function () { return handler.enter(parsed); })
      .catch(function (err) { ui.showError((err && err.message) || String(err)); })
      .then(function () {
        if (CH.charts && CH.charts.resizeAll) setTimeout(function () { CH.charts.resizeAll(); }, 30);
      });
  }

  function refreshCurrent() {
    var view = state.currentRoute.view || 'overview';
    if (view === 'settings') return CH.settings.refresh();
    if (view === 'plugins') return CH.plugins.refresh();
    var handler = CH.views[view];
    if (handler && handler.enter) return handler.enter(state.currentRoute);
    return Promise.resolve();
  }

  CH.router = {
    navigate: navigate,
    route: route,
    refreshCurrent: refreshCurrent,
    syncFiltersToUrl: syncFiltersToUrl,
    parseHash: parseHash,
    buildHash: buildHash
  };

  /* ---- 筛选变化与刷新 ---- */

  function onFiltersChanged() {
    if (filterTimer) clearTimeout(filterTimer);
    filterTimer = setTimeout(function () {
      filters.syncControls();
      state.records.offset = 0;
      syncFiltersToUrl(true);
      var view = state.currentRoute.view;
      if (isDataView(view) && CH.dashboard && CH.dashboard.refreshData) {
        CH.dashboard.refreshData();
      }
    }, 300);
  }

  CH.app.showGate = showGate;
  CH.app.onFiltersChanged = onFiltersChanged;
  CH.app.syncFiltersToUrl = syncFiltersToUrl;

  /* ---- 全局事件 ---- */

  function bindGlobalEvents() {
    var errClose = $('error-bar-close');
    if (errClose) errClose.addEventListener('click', ui.clearError);
    var drawerClose = $('drawer-close');
    if (drawerClose) drawerClose.addEventListener('click', ui.closeDrawer);
    var drawerMask = $('drawer-mask');
    if (drawerMask) drawerMask.addEventListener('click', ui.closeDrawer);

    var taskClose = $('task-close');
    if (taskClose) taskClose.addEventListener('click', ui.closeTask);
    var taskMask = $('task-dialog-mask');
    if (taskMask) taskMask.addEventListener('click', ui.closeTask);

    var confirmOk = $('confirm-ok');
    if (confirmOk) confirmOk.addEventListener('click', function () { ui.resolveConfirm(true); });
    var confirmCancel = $('confirm-cancel');
    if (confirmCancel) confirmCancel.addEventListener('click', function () { ui.resolveConfirm(false); });
    var confirmClose = $('confirm-close');
    if (confirmClose) confirmClose.addEventListener('click', function () { ui.resolveConfirm(false); });
    var confirmMask = $('confirm-mask');
    if (confirmMask) confirmMask.addEventListener('click', function () { ui.resolveConfirm(false); });

    var refresh = $('btn-refresh');
    if (refresh) {
      refresh.addEventListener('click', function () {
        ui.clearError();
        CH.health.load();
        var p = refreshCurrent();
        if (p && typeof p.then === 'function') {
          p.then(function () { ui.showToast('已刷新'); }).catch(function (err) { ui.showError(err.message || String(err)); });
        }
      });
    }
    var collect = $('btn-collect');
    if (collect) collect.addEventListener('click', function () {
      if (CH.dashboard && CH.dashboard.doCollect) CH.dashboard.doCollect();
    });
    var theme = $('btn-theme');
    if (theme) theme.addEventListener('click', toggleTheme);

    document.addEventListener('keydown', function (e) {
      if (e.key !== 'Escape') return;
      var confirmDlg = $('confirm-dialog');
      if (confirmDlg && !confirmDlg.hidden) { ui.resolveConfirm(false); return; }
      var openDrawer = document.body.classList.contains('drawer-open');
      if (openDrawer) { ui.closeDrawer(); return; }
      var push = $('push-dialog');
      if (push && !push.hidden) { push.hidden = true; return; }
      var task = $('task-dialog');
      if (task && !task.hidden) { ui.closeTask(); return; }
      var app = $('app-shell');
      if (app) app.classList.remove('sidebar-open');
    });

    var resizeTimer = null;
    window.addEventListener('resize', function () {
      if (resizeTimer) clearTimeout(resizeTimer);
      resizeTimer = setTimeout(function () { if (CH.charts) CH.charts.resizeAll(); }, 150);
    });

    window.addEventListener('popstate', function () { route(false); });
    window.addEventListener('hashchange', function () { route(false); });
  }

  function initViews() {
    CH.views.settings = {
      title: '系统设置',
      crumb: '配置 / 系统设置',
      enter: function (parsed) {
        var tab = (parsed.sub && parsed.sub[0]) || (parsed.query && parsed.query.get('tab')) || 'config';
        if (tab === 'targets') return CH.router.navigate('targets');
        return CH.settings.enter(tab);
      }
    };
  }

  function init() {
    initViews();
    applyTheme(currentTheme());
    initSidebar();
    CH.settings.init();
    CH.dashboard.init();
    CH.plugins.init();
    filters.initDefaults();
    bindAuthEvents();
    bindGlobalEvents();
    checkAuth();
  }

  CH.app.init = init;

  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', init);
  } else {
    init();
  }
})();
