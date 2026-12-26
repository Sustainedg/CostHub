/* CostHub · 插件市场（已安装 / 社区市场 / 上传私有插件） */
(function () {
  'use strict';

  var CH = window.CH;
  if (!CH) return;

  var state = CH.state;
  var api = CH.api;
  var ui = CH.ui;
  var esc = CH.utils.escapeHtml;
  var marketTimer = null;

  function $(id) { return CH.$(id); }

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

  function switchTab(tab) {
    tab = (tab === 'marketplace' || tab === 'upload') ? tab : 'installed';
    state.pluginsTab = tab;
    var tabs = $('plugins-tabs');
    if (tabs) {
      CH.$$('button[data-plugin-tab]', tabs).forEach(function (b) {
        b.classList.toggle('active', b.getAttribute('data-plugin-tab') === tab);
      });
    }
    CH.$$('#view-plugins [data-plugin-panel]').forEach(function (p) {
      p.hidden = p.getAttribute('data-plugin-panel') !== tab;
    });
    var crumb = $('crumb');
    if (crumb) crumb.textContent = '配置 / 插件市场 / ' + ({
      installed: '已安装',
      marketplace: '社区市场',
      upload: '上传私有插件'
    }[tab] || '已安装');
  }

  function enter(tab) {
    switchTab(tab);
    if (state.pluginsTab === 'installed') return loadInstalledPlugins();
    if (state.pluginsTab === 'marketplace') return loadMarketplace(false);
    return Promise.resolve();
  }

  function loadInstalledPlugins() {
    var list = $('installed-plugins-list');
    if (!list) return Promise.resolve();
    list.innerHTML = '<div class="skeleton-line" style="height:28px;margin:8px 0"></div><div class="skeleton-line" style="height:28px;margin:8px 0"></div><div class="skeleton-line" style="height:28px;margin:8px 0"></div>';
    return api.fetch(CH.API_BASE + '/plugins').then(function (data) {
      state.installedPlugins = Array.isArray(data.plugins)
        ? data.plugins
        : (Array.isArray(data.items) ? data.items : []);
      renderInstalledPlugins();
    }).catch(function (err) {
      list.innerHTML = '<p class="settings-form__hint">加载插件列表失败：' + esc(err.message) + '</p>';
      ui.showError(err.message);
    });
  }

  function renderInstalledPlugins() {
    var list = $('installed-plugins-list');
    if (!list) return;
    var kindEl = $('plugin-kind-filter');
    var kindFilter = kindEl ? kindEl.value : '';
    var items = (state.installedPlugins || []).filter(function (it) {
      return !kindFilter || it.kind === kindFilter;
    });
    var hint = $('plugins-hint');
    if (hint) hint.textContent = '共 ' + items.length + ' 个插件（内置随包提供；外部插件可启停、自检与卸载）';
    if (!items.length) {
      list.innerHTML = '<p class="settings-form__hint">没有符合条件的插件。</p>';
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
        '<span class="card-item__name">' + esc(it.name || id) + '</span>' +
        '<span class="badge badge--accent">' + esc(pluginKindLabel(kind)) + '</span>' +
        '<span class="badge">' + esc(id) + '</span>' +
        '<span class="badge">' + esc(versionText) + '</span>' +
        '<span class="badge">' + esc(pluginSourceLabel(it.source)) + '</span>' +
        '<span class="badge ' + statusCls + '">' + esc(statusText) + '</span>' +
        '<span class="badge">' + esc(pluginTrustLabel(it.trust_level)) + '</span>' +
        '<span class="badge' + (it.enabled ? ' badge--ok' : '') + '">' + enabledText + '</span>' +
        '</div>' +
        '<div class="card-item__meta">' +
        esc(it.description || '（无描述）') +
        '<br>注册名：' + esc(registered) +
        '　引用：' + usedBy + ' 处' +
        (refs.length ? '（' + esc(refText) + '）' : '') +
        '</div>' +
        (it.error ? '<div class="card-item__meta">错误：' + esc(it.error) + '</div>' : '') +
        '<div class="card-item__actions">' +
        (it.builtin
          ? '<span class="badge">内置插件</span>'
          : '<button type="button" class="btn btn--sm" data-plugin-action="' + (it.enabled ? 'disable' : 'enable') +
            '" data-plugin-id="' + esc(id) + '">' + (it.enabled ? '停用' : '启用') + '</button>') +
        '<button type="button" class="btn btn--sm" data-plugin-action="check" data-plugin-id="' +
        esc(id) + '">自检</button>' +
        '<button type="button" class="btn btn--sm" data-plugin-action="configure" data-plugin-kind="' +
        esc(kind) + '" data-plugin-registered="' + esc(registered) + '"' +
        (canConfigure ? '' : ' disabled title="插件未启用或加载失败，无法配置"') + '>' +
        (kind === 'connector' ? '去配置账号' : '去配置财务目标') + '</button>' +
        (it.builtin
          ? ''
          : '<button type="button" class="btn btn--sm btn--danger" data-plugin-action="uninstall" data-plugin-id="' +
            esc(id) + '">卸载</button>') +
        '</div></div>';
    });
    list.innerHTML = html;
  }

  function goConfigurePlugin(kind, name) {
    if (kind === 'connector') {
      CH.settings.openNewAccountFor(name);
    } else {
      CH.dashboard.openNewTargetFor(name);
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
      ui.busy(btn, true);
      api.fetch(CH.API_BASE + '/plugins/' + encodeURIComponent(id) + '/' + action, { method: 'POST' })
        .then(function (data) {
          ui.showToast(action === 'enable' ? '插件已启用' : '插件已停用', 'ok');
          loadInstalledPlugins();
          CH.meta.load(true).catch(function () {});
          if (data && data.status === 'error') ui.showError(data.error || '插件加载失败');
        })
        .catch(function (err) { ui.showError(err.message); })
        .then(function () { ui.busy(btn, false); });
      return;
    }
    if (action === 'check') {
      ui.busy(btn, true);
      api.fetch(CH.API_BASE + '/plugins/' + encodeURIComponent(id) + '/check', { method: 'POST' })
        .then(function (result) {
          if (result && result.ok) {
            ui.showToast('自检通过：' + id, 'ok');
          } else {
            var errors = (result && result.errors) || [];
            ui.showError('自检未通过：' + (errors.length ? errors.join('；') : id));
          }
        })
        .catch(function (err) { ui.showError(err.message); })
        .then(function () { ui.busy(btn, false); });
      return;
    }
    if (action === 'uninstall') {
      var deletePlugin = function (force, button) {
        ui.busy(button, true);
        api.fetch(
          CH.API_BASE + '/plugins/' + encodeURIComponent(id) + (force ? '?force=1' : ''),
          { method: 'DELETE' }
        ).then(function () {
          ui.busy(button, false);
          ui.showToast('插件已卸载', 'ok');
          loadInstalledPlugins();
          CH.meta.load(true).catch(function () {});
        }).catch(function (err) {
          ui.busy(button, false);
          if (!force && err && err.status === 409 && err.data && Array.isArray(err.data.references)) {
            var lines = err.data.references.map(function (r) {
              return (r.type || r.kind || '引用') + '：' + (r.name || '');
            }).join('\n');
            ui.confirm('插件仍被以下配置引用：\n' + lines + '\n\n确认强制卸载吗？', {
              title: '强制卸载插件', okText: '强制卸载'
            }).then(function (ok) {
              if (ok) deletePlugin(true, button);
            });
            return;
          }
          ui.showError(err.message);
        });
      };
      ui.confirm('确定卸载插件「' + id + '」吗？将删除其目录并从注册表摘除。', {
        title: '卸载插件', okText: '卸载'
      }).then(function (ok) {
        if (ok) deletePlugin(false, btn);
      });
    }
  }

  function loadMarketplace(forceRefresh) {
    var list = $('marketplace-list');
    if (!list) return Promise.resolve();
    var params = new URLSearchParams();
    var kindEl = $('market-kind');
    var qEl = $('market-q');
    if (kindEl && kindEl.value) params.set('kind', kindEl.value);
    if (qEl && qEl.value.trim()) params.set('q', qEl.value.trim());
    if (forceRefresh) params.set('refresh', '1');
    var hint = $('market-hint');
    if (hint) hint.textContent = '正在加载市场索引…';
    return api.fetch(CH.API_BASE + '/plugins/marketplace?' + params.toString())
      .then(function (data) {
        state.marketplacePlugins = Array.isArray(data.plugins) ? data.plugins : [];
        renderMarketplace(data);
      }).catch(function (err) {
        if (hint) hint.textContent = '市场索引加载失败';
        list.innerHTML = '<p class="settings-form__hint">加载失败：' + esc(err.message) + '</p>';
        ui.showError(err.message);
      });
  }

  function renderMarketplace(data) {
    var list = $('marketplace-list');
    if (!list) return;
    var items = state.marketplacePlugins || [];
    var errors = (data && data.errors) || [];
    var errorBox = $('market-errors');
    if (errorBox) {
      if (errors.length) {
        errorBox.hidden = false;
        errorBox.innerHTML = errors.map(function (err) {
          return '<div class="check-results__row">' +
            '<span class="badge badge--danger">索引源不可达</span>' +
            '<span class="check-results__name">' + esc(err.url || '') + '</span>' +
            '<span class="check-results__msg">' + esc(err.message || '') + '</span>' +
            '</div>';
        }).join('');
      } else {
        errorBox.hidden = true;
        errorBox.innerHTML = '';
      }
    }
    var hint = $('market-hint');
    if (hint) {
      var sourceCount = ((data && data.sources) || []).length;
      var cached = data && data.cached ? '（命中缓存）' : '';
      var updated = (data && data.updated_at) ? (' · 索引更新：' + data.updated_at) : '';
      hint.textContent = '共 ' + items.length + ' 个社区插件 · ' + sourceCount + ' 个索引源' + cached + updated;
    }
    if (!items.length) {
      list.innerHTML = '<p class="settings-form__hint">没有匹配的社区插件；可在 config.json 的 plugins.registry_urls 配置市场索引源。</p>';
      return;
    }
    var html = '';
    items.forEach(function (it) {
      var id = it.id || '';
      var trust = it.trust_level || 'community';
      var trustCls = (trust === 'official' || trust === 'verified') ? 'badge--accent' : '';
      var perms = it.permissions && it.permissions.network;
      var networkText = (Array.isArray(perms) && perms.length) ? perms.join('、') : '无网络权限声明';
      var actionHtml;
      if (it.installed && it.update_available) {
        actionHtml = '<button type="button" class="btn btn--sm btn--primary" data-market-action="install" data-market-id="' +
          esc(id) + '">升级到 v' + esc(it.version || '') + '</button>';
      } else if (it.installed) {
        actionHtml = '<button type="button" class="btn btn--sm" disabled>已安装</button>';
      } else {
        actionHtml = '<button type="button" class="btn btn--sm btn--primary" data-market-action="install" data-market-id="' +
          esc(id) + '">安装</button>';
      }
      html += '<div class="card-item">' +
        '<div class="card-item__head">' +
        '<span class="card-item__name">' + esc(it.name || id) + '</span>' +
        '<span class="badge badge--accent">' + esc(pluginKindLabel(it.kind)) + '</span>' +
        '<span class="badge ' + trustCls + '">' + esc(pluginTrustLabel(trust)) + '</span>' +
        '<span class="badge">v' + esc(it.version || '?') + '</span>' +
        '</div>' +
        '<div class="card-item__meta">' +
        esc(it.description || '（无描述）') +
        '<br>ID：' + esc(id) +
        '　作者：' + esc(it.author || '—') +
        (it.installed_version ? '　已装：v' + esc(it.installed_version) : '') +
        '<br><span class="plugin-permissions">网络权限：' + esc(networkText) + '</span>' +
        '</div>' +
        '<div class="card-item__actions">' +
        actionHtml +
        (it.homepage && /^https?:\/\//i.test(it.homepage)
          ? '<a class="btn btn--sm" href="' + esc(it.homepage) +
          '" target="_blank" rel="noopener noreferrer">主页</a>' : '') +
        '</div></div>';
    });
    list.innerHTML = html;
  }

  function installMarketplacePlugin(pluginId, btn) {
    if (!pluginId) return;
    ui.busy(btn, true);
    ui.showToast('正在安装 ' + pluginId + '…');
    api.fetch(CH.API_BASE + '/plugins/install', {
      method: 'POST',
      body: { plugin_id: pluginId }
    }).then(function (data) {
      ui.showToast('插件已安装：' + ((data && data.plugin_id) || pluginId), 'ok');
      loadInstalledPlugins();
      loadMarketplace(false);
      CH.meta.load(true).catch(function () {});
    }).catch(function (err) {
      ui.showError(err.message);
    }).then(function () { ui.busy(btn, false); });
  }

  function setUploadPluginFile(file) {
    var input = $('plugin-file-input');
    var btn = $('btn-upload-plugin');
    var hint = $('plugin-upload-hint');
    if (!input || !btn) return;
    if (!file) {
      state.uploadPluginFile = null;
      btn.disabled = true;
      if (hint) hint.textContent = '请选择 .zip 插件包';
      return;
    }
    if (!/\.zip$/i.test(file.name || '')) {
      state.uploadPluginFile = null;
      btn.disabled = true;
      if (hint) hint.textContent = '只支持 .zip 插件包';
      ui.showError('只支持 .zip 插件包');
      return;
    }
    state.uploadPluginFile = file;
    btn.disabled = false;
    if (hint) hint.textContent = '已选择：' + file.name + '（' + (Number(file.size || 0) / 1024).toFixed(1) + ' KB）';
  }

  function appendUploadLog(message, kind) {
    var log = $('plugin-upload-log');
    if (!log) return;
    log.hidden = false;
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
    log.appendChild(row);
  }

  function uploadSelectedPlugin() {
    var file = state.uploadPluginFile;
    if (!file) {
      ui.showError('请先选择 .zip 插件包');
      return;
    }
    var log = $('plugin-upload-log');
    if (log) { log.innerHTML = ''; log.hidden = true; }
    appendUploadLog('开始上传：' + file.name, 'info');
    appendUploadLog('服务端校验：SHA256 / ZipSlip / AST 导入边界 / API 版本', 'info');
    var btn = $('btn-upload-plugin');
    ui.busy(btn, true);
    var form = new FormData();
    form.append('file', file, file.name);
    fetch(CH.API_BASE + '/plugins/upload', { method: 'POST', body: form })
      .then(function (res) {
        return res.text().then(function (text) {
          var data = null;
          if (text) { try { data = JSON.parse(text); } catch (e) { data = null; } }
          if (res.status === 401 && CH.app && CH.app.showGate) CH.app.showGate('login');
          if (!res.ok) {
            var msg = api.extractDetail(data) || ('HTTP ' + res.status);
            throw new Error(msg);
          }
          return data || {};
        });
      })
      .then(function (data) {
        appendUploadLog('安装成功：' + (data.plugin_id || '') + '（状态：' + (data.status || 'ok') + '）', 'ok');
        appendUploadLog('已热加载进注册表，可立即在账号 / 财务目标中配置。', 'ok');
        ui.showToast('私有插件已安装', 'ok');
        state.uploadPluginFile = null;
        var input = $('plugin-file-input');
        if (input) input.value = '';
        if (btn) btn.disabled = true;
        var hint = $('plugin-upload-hint');
        if (hint) hint.textContent = '上传前会校验 SHA256、ZipSlip、AST 导入边界与 API 版本。';
        loadInstalledPlugins();
        CH.meta.load(true).catch(function () {});
      })
      .catch(function (err) {
        appendUploadLog('安装失败：' + err.message, 'error');
        ui.showError(err.message);
      })
      .then(function () { ui.busy(btn, false); });
  }

  function init() {
    var tabs = $('plugins-tabs');
    if (tabs) {
      tabs.addEventListener('click', function (e) {
        var btn = e.target.closest('button[data-plugin-tab]');
        if (!btn) return;
        var tab = btn.getAttribute('data-plugin-tab');
        if (CH.router && CH.router.navigate) CH.router.navigate('plugins', { sub: tab });
        else enter(tab);
      });
    }
    var kindFilter = $('plugin-kind-filter');
    if (kindFilter) kindFilter.addEventListener('change', renderInstalledPlugins);
    var refreshPlugins = $('btn-refresh-plugins');
    if (refreshPlugins) refreshPlugins.addEventListener('click', loadInstalledPlugins);
    var installedList = $('installed-plugins-list');
    if (installedList) installedList.addEventListener('click', onInstalledPluginsClick);
    var marketRefresh = $('btn-market-refresh');
    if (marketRefresh) marketRefresh.addEventListener('click', function () { loadMarketplace(true); });
    var marketKind = $('market-kind');
    if (marketKind) marketKind.addEventListener('change', function () { loadMarketplace(false); });
    var marketQ = $('market-q');
    if (marketQ) {
      marketQ.addEventListener('input', function () {
        if (marketTimer) clearTimeout(marketTimer);
        marketTimer = setTimeout(function () { loadMarketplace(false); }, 280);
      });
    }
    var marketList = $('marketplace-list');
    if (marketList) {
      marketList.addEventListener('click', function (e) {
        var btn = e.target.closest('button[data-market-action="install"]');
        if (!btn) return;
        installMarketplacePlugin(btn.getAttribute('data-market-id') || '', btn);
      });
    }
    var dropzone = $('plugin-dropzone');
    var fileInput = $('plugin-file-input');
    if (dropzone) {
      ['dragenter', 'dragover'].forEach(function (evt) {
        dropzone.addEventListener(evt, function (e) {
          e.preventDefault();
          e.stopPropagation();
          dropzone.classList.add('is-dragover');
        });
      });
      ['dragleave', 'drop'].forEach(function (evt) {
        dropzone.addEventListener(evt, function (e) {
          e.preventDefault();
          e.stopPropagation();
          dropzone.classList.remove('is-dragover');
        });
      });
      dropzone.addEventListener('drop', function (e) {
        var files = e.dataTransfer && e.dataTransfer.files;
        if (files && files.length) setUploadPluginFile(files[0]);
      });
      dropzone.addEventListener('click', function (e) {
        if (e.target !== fileInput && fileInput) fileInput.click();
      });
      dropzone.addEventListener('keydown', function (e) {
        if ((e.key === 'Enter' || e.key === ' ') && fileInput) {
          e.preventDefault();
          fileInput.click();
        }
      });
    }
    if (fileInput) {
      fileInput.addEventListener('change', function () {
        var files = fileInput.files;
        setUploadPluginFile(files && files.length ? files[0] : null);
      });
    }
    var uploadBtn = $('btn-upload-plugin');
    if (uploadBtn) uploadBtn.addEventListener('click', uploadSelectedPlugin);
  }

  CH.plugins = {
    init: init,
    enter: enter,
    refresh: function () { return enter(state.pluginsTab || 'installed'); },
    loadInstalledPlugins: loadInstalledPlugins,
    switchTab: switchTab
  };

  CH.views.plugins = {
    title: '插件市场',
    crumb: '配置 / 插件市场',
    enter: function (route) {
      var tab = (route && route.sub && route.sub[0]) || (route && route.query && route.query.get('tab')) || 'installed';
      return enter(tab);
    }
  };
})();
