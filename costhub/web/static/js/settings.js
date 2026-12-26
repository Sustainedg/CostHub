/* CostHub · 系统设置（采集/存储、账号、业务出口、安全）与动态 Schema 表单 */
(function () {
  'use strict';

  var CH = window.CH;
  if (!CH) return;

  var state = CH.state;
  var api = CH.api;
  var ui = CH.ui;
  var esc = CH.utils.escapeHtml;
  var val = function (v) { return v == null ? '' : String(v); };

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

  /* ---- 通用 config_schema 动态表单 ---- */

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
    var key = wrap.getAttribute('data-schema-key');
    var direct = wrap.querySelector('[data-schema-input="' + key + '"]');
    var env = wrap.querySelector('[data-schema-input="' + key + '_env"]');
    var isEnv = modeEl && modeEl.value === 'env';
    if (direct) direct.hidden = !!isEnv;
    if (env) env.hidden = !isEnv;
  }

  /**
   * 按 config_schema 渲染通用表单（支持 FieldSchema 的 8 种类型）。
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
          var optVal = (opt && typeof opt === 'object') ? opt.value : opt;
          var text = (opt && typeof opt === 'object') ? (opt.label || opt.value) : String(opt);
          if ((optVal === '' || optVal == null) && !text) text = '不限制 / 默认';
          var o = document.createElement('option');
          o.value = optVal == null ? '' : String(optVal);
          o.textContent = text;
          input.appendChild(o);
        });
        var chosen = value == null ? '' : String(value);
        var hasChosen = Array.prototype.some.call(input.options, function (o) { return o.value === chosen; });
        if (hasChosen) input.value = chosen;
        else if (input.options.length) input.value = input.options[0].value;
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
   * secret 按「直接输入 / 环境变量名」模式分别提交 key 或 key_env；
   * kv_map / json 自动解析 JSON，非法时抛错由上层处理。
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

  /* ---- 设置主流程 ---- */

  var settings = CH.settings = {};

  settings.renderSchemaForm = renderSchemaForm;
  settings.collectSchemaForm = collectSchemaForm;

  settings.switchTab = function (tab) {
    var allowed = ['config', 'accounts', 'integrations', 'security'];
    if (tab === 'targets') tab = 'targets';
    if (allowed.indexOf(tab) < 0) tab = 'config';
    CH.$$('#settings-tabs button[data-tab]').forEach(function (b) {
      b.classList.toggle('active', b.getAttribute('data-tab') === tab);
    });
    CH.$$('#view-settings .settings__panel').forEach(function (p) {
      p.hidden = p.getAttribute('data-panel') !== tab;
    });
    state.settingsTab = tab;
    var crumb = CH.$('crumb');
    if (crumb) crumb.textContent = '系统设置 / ' + ({
      config: '采集与存储',
      accounts: '账号',
      integrations: '业务出口',
      security: '安全'
    }[tab] || '采集与存储');
  };

  settings.enter = function (tab) {
    settings.switchTab(tab);
    if (!state.settingsLoaded) return settings.load(false).catch(function () {});
    return Promise.resolve();
  };

  settings.refresh = function () {
    return settings.load(true).catch(function () {});
  };

  settings.load = function (force) {
    if (!force && state.settingsLoaded && state.settings) return Promise.resolve(state.settings);
    return api.fetch(CH.API_BASE + '/settings').then(function (data) {
      state.settings = data;
      state.settingsLoaded = true;
      settings.render(data);
      return data;
    }).catch(function (err) {
      ui.showError(err.message);
      throw err;
    });
  };

  settings.render = function (data) {
    var cfg = (data && data.config) || {};
    var meta = (data && data.meta) || {};

    fillInput(CH.$('cfg-region'), cfg.region);
    fillInput(CH.$('cfg-endpoint'), cfg.endpoint || '');
    fillInput(CH.$('cfg-locale'), cfg.locale);
    fillInput(CH.$('cfg-top-num'), cfg.top_num);
    fillInput(CH.$('cfg-granularity'), cfg.granularity || 'DAY');
    fillInput(CH.$('cfg-data-start'), cfg.data_start_date);
    fillInput(CH.$('cfg-max-span-days'), cfg.max_span_days);
    fillInput(CH.$('cfg-max-span-months'), cfg.max_span_months);
    fillInput(CH.$('cfg-max-drill-calls'), cfg.max_drill_calls);
    fillInput(CH.$('cfg-db-path'), cfg.db_path);
    fillInput(CH.$('cfg-accounts-file'), cfg.accounts_file);
    var srv = cfg.server || {};
    fillInput(CH.$('cfg-server-host'), srv.host);
    fillInput(CH.$('cfg-server-port'), srv.port);
    var pathHint = CH.$('cfg-path-hint');
    if (pathHint) pathHint.textContent = '配置文件：' + (meta.config_file || '') + '　数据库：' + (meta.db_path || '');

    var dimBox = CH.$('cfg-dimensions');
    if (dimBox) {
      dimBox.innerHTML = '';
      var dims = meta.dimensions || state.dimensions || [];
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
        dimBox.appendChild(label);
      });
    }

    var connectors = Array.isArray(meta.connectors) ? meta.connectors : state.connectorMeta;
    if (!Array.isArray(connectors)) connectors = [];
    var accConnector = CH.$('acc-connector');
    if (accConnector) {
      accConnector.innerHTML = '';
      connectors.forEach(function (c) {
        var name = (c && c.name) ? c.name : c;
        var opt = document.createElement('option');
        opt.value = name;
        opt.textContent = (c && c.label) ? (c.label + ' (' + name + ')') : name;
        accConnector.appendChild(opt);
      });
      if (!accConnector.children.length) {
        var fallback = document.createElement('option');
        fallback.value = 'aliyun_bailian';
        fallback.textContent = '阿里云百炼 (aliyun_bailian)';
        accConnector.appendChild(fallback);
      }
    }
    state.connectors = connectors;
    state.connectorMeta = connectors;
    if (Array.isArray(meta.dimensions)) state.dimensions = meta.dimensions;
    if (meta.connector_credential_modes) state.credentialModeMap = meta.connector_credential_modes;
    if (Array.isArray(meta.integrations)) state.integrationsMeta = meta.integrations;

    renderAccounts(data);
    renderIntegrations(data);

    var user = state.user || {};
    var userInfo = CH.$('security-user-info');
    if (userInfo) {
      userInfo.textContent = '用户名：' + (user.username || '-') +
        '　角色：' + (user.role || 'admin') +
        '　创建时间：' + CH.utils.formatDateTime(user.created_at) +
        '　上次登录：' + CH.utils.formatDateTime(user.last_login_at);
    }
  };

  /* ---- 采集配置 ---- */

  function saveConfig(e) {
    e.preventDefault();
    var box = CH.$('cfg-dimensions');
    var dims = [];
    if (box) {
      CH.$$('input[type=checkbox]', box).forEach(function (cb) { if (cb.checked) dims.push(cb.value); });
    }
    if (!dims.length) {
      ui.showError('至少选择一个采集维度');
      return;
    }
    var payload = {
      region: valOf(CH.$('cfg-region')),
      endpoint: valOf(CH.$('cfg-endpoint')),
      locale: valOf(CH.$('cfg-locale')),
      top_num: Number(valOf(CH.$('cfg-top-num'))),
      granularity: CH.$('cfg-granularity').value,
      data_start_date: valOf(CH.$('cfg-data-start')),
      max_span_days: Number(valOf(CH.$('cfg-max-span-days'))),
      max_span_months: Number(valOf(CH.$('cfg-max-span-months'))),
      max_drill_calls: Number(valOf(CH.$('cfg-max-drill-calls'))),
      db_path: valOf(CH.$('cfg-db-path')),
      accounts_file: valOf(CH.$('cfg-accounts-file')),
      dimensions: dims,
      server: {
        host: valOf(CH.$('cfg-server-host')),
        port: Number(valOf(CH.$('cfg-server-port')))
      }
    };
    var btn = CH.$('btn-save-config');
    ui.busy(btn, true);
    api.fetch(CH.API_BASE + '/settings', { method: 'PUT', body: { config: payload } })
      .then(function (data) {
        state.settings = data;
        state.settingsLoaded = true;
        settings.render(data);
        ui.showToast('采集配置已保存', 'ok');
        CH.meta.load(true).catch(function () {});
        CH.health.load();
      })
      .catch(function (err) { ui.showError(err.message); })
      .then(function () { ui.busy(btn, false); });
  }

  /* ---- 账号管理 ---- */

  function accountDetailText(a) {
    switch (a.credential_mode) {
      case 'env':
        return '环境变量：' + (a.ak_env || '-') + ' / ' + (a.sk_env || '-') + (a.token_env ? ' / ' + a.token_env : '');
      case 'ak_env':
        return '环境变量：' + (a.access_key_id_env || '-') + ' / ' + (a.access_key_secret_env || '-') +
          (a.session_token_env ? ' / ' + a.session_token_env : '');
      case 'ak':
        return 'AccessKey ID：' + (a.access_key_id_set ? '已配置（脱敏）' : '未配置') +
          '　Secret：' + (a.access_key_secret_set ? '已配置（脱敏）' : '未配置');
      case 'profile':
        return 'aliyun CLI profile：' + (a.profile || '-') + (a.aliyun_config_file ? '（' + a.aliyun_config_file + '）' : '');
      case 'ini':
        return 'credentials.ini：' + (a.credentials_file || '-') + (a.profile_name ? ' / ' + a.profile_name : '');
      case 'api_key_env':
      case 'api_key':
        return 'API Key 环境变量：' + (a.api_key_env || '-') + (a.api_key ? '（已配置脱敏）' : '');
      case 'token_env':
      case 'token':
        return 'Token 环境变量：' + (a.token_env || '-') + (a.token ? '（已配置脱敏）' : '');
      default:
        return '未配置凭证（采集时会提示凭证不可用）';
    }
  }

  function renderAccounts(data) {
    var list = CH.$('accounts-list');
    if (!list) return;
    var items = Array.isArray(data.accounts) ? data.accounts : [];
    var hint = CH.$('accounts-hint');
    if (hint) hint.textContent = '账号文件：' + ((data.meta && data.meta.accounts_file) || '');
    if (!items.length) {
      list.innerHTML = '<p class="settings-form__hint">还没有账号，点上方「新增账号」添加。</p>';
      return;
    }
    var html = '';
    items.forEach(function (a) {
      html += '<div class="card-item">' +
        '<div class="card-item__head">' +
        '<span class="card-item__name">' + esc(a.name) + '</span>' +
        (a.default ? '<span class="badge badge--accent">默认</span>' : '') +
        '<span class="badge">' + esc(a.connector || 'aliyun_bailian') + '</span>' +
        '<span class="badge">' + esc(MODE_NAMES[a.credential_mode] || a.credential_mode) + '</span>' +
        '</div>' +
        '<div class="card-item__meta">' +
        (a.description ? esc(a.description) + '<br>' : '') +
        '地域：' + esc(a.region || '-') + '<br>' +
        esc(accountDetailText(a)) +
        '</div>' +
        '<div class="card-item__actions">' +
        '<button type="button" class="btn btn--sm" data-action="edit" data-name="' + esc(a.name) + '">编辑</button>' +
        (a.default ? '' : '<button type="button" class="btn btn--sm" data-action="default" data-name="' + esc(a.name) + '">设为默认</button>') +
        '<button type="button" class="btn btn--sm btn--danger" data-action="delete" data-name="' + esc(a.name) + '">删除</button>' +
        '</div></div>';
    });
    list.innerHTML = html;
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
      api.fetch(CH.API_BASE + '/settings/accounts/default', { method: 'POST', body: { name: name } })
        .then(function (data) {
          state.settings = data;
          state.settingsLoaded = true;
          settings.render(data);
          ui.showToast('默认账号已切换为 ' + name, 'ok');
          CH.meta.load(true).catch(function () {});
        })
        .catch(function (err) { ui.showError(err.message); });
    } else if (action === 'delete') {
      ui.confirm('确定删除账号「' + name + '」吗？', { title: '删除账号', okText: '删除' }).then(function (ok) {
        if (!ok) return;
        api.fetch(CH.API_BASE + '/settings/accounts/' + encodeURIComponent(name), { method: 'DELETE' })
          .then(function (data) {
            state.settings = data;
            state.settingsLoaded = true;
            settings.render(data);
            ui.showToast('账号已删除', 'ok');
            CH.meta.load(true).catch(function () {});
          })
          .catch(function (err) { ui.showError(err.message); });
      });
    }
  }

  function connectorMeta(name) {
    return CH.meta.connectorMeta(name);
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
    var connectorEl = CH.$('acc-connector');
    var modeEl = CH.$('acc-mode');
    if (!connectorEl || !modeEl) return;
    var connector = connectorEl.value || 'aliyun_bailian';
    var allowed = credentialModesFor(connector);
    var current = (typeof preferred === 'string') ? preferred : modeEl.value;
    modeEl.innerHTML = '';
    allowed.forEach(function (m) {
      var opt = document.createElement('option');
      opt.value = m.mode;
      opt.textContent = m.label;
      modeEl.appendChild(opt);
    });
    var valid = false;
    allowed.forEach(function (m) { if (m.mode === current) valid = true; });
    modeEl.value = valid ? current : (allowed[0] ? allowed[0].mode : 'none');
    var mode = modeEl.value;
    var setHidden = function (id, hidden) { var el = CH.$(id); if (el) el.hidden = hidden; };
    setHidden('acc-mode-env', mode !== 'env');
    setHidden('acc-mode-ak-env', mode !== 'ak_env');
    setHidden('acc-mode-profile', mode !== 'profile');
    setHidden('acc-mode-ini', mode !== 'ini');
    setHidden('acc-mode-ak', mode !== 'ak');
    setHidden('acc-mode-apikey', !(mode === 'api_key' || mode === 'api_key_env'));
    setHidden('acc-mode-token', !(mode === 'token' || mode === 'token_env'));
  }

  function accountSchemaFor(connector) {
    return CH.meta.connectorSchemaFor(connector);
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
    var el = CH.$('acc-collect-granularity');
    if (!el) return;
    var meta = connectorMeta(connector) || {};
    var caps = meta.capabilities || {};
    var grans = (Array.isArray(caps.granularities) && caps.granularities.length) ? caps.granularities : ['DAY', 'MONTH'];
    var current = selected !== undefined ? String(selected || '') : (el.value || '');
    el.innerHTML = '';
    var auto = document.createElement('option');
    auto.value = '';
    auto.textContent = '跟随全局默认';
    el.appendChild(auto);
    grans.forEach(function (g) {
      var opt = document.createElement('option');
      opt.value = g;
      opt.textContent = '按' + (g === 'MONTH' ? '月' : '天') + ' (' + g + ')';
      el.appendChild(opt);
    });
    el.value = grans.indexOf(current) >= 0 ? current : '';
  }

  function renderAccountCollectDimensions(connector, selected) {
    var el = CH.$('acc-collect-dimensions');
    if (!el) return;
    var chosen = {};
    (selected || []).forEach(function (c) { chosen[c] = true; });
    el.innerHTML = '';
    var dims = connectorDimensionsFor(connector);
    if (!dims.length) {
      el.innerHTML = '<span class="settings-form__hint">该连接器不支持维度分组</span>';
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
      el.appendChild(label);
    });
  }

  function renderAccountSchema(connector, values) {
    var schema = accountSchemaFor(connector);
    renderSchemaForm(CH.$('acc-schema'), schema, values || {}, ['region']);
    renderAccountCollectGranularity(connector, values && values.collect_granularity);
    renderAccountCollectDimensions(connector, (values && values.collect_dimensions) || []);
  }

  function openAccountForm(acc) {
    state.editingAccount = acc ? acc.name : null;
    var form = CH.$('account-form');
    if (!form) return;
    form.hidden = false;
    var title = CH.$('account-form-title');
    if (title) title.textContent = acc ? ('编辑账号：' + acc.name) : '新增账号';
    var hint = CH.$('account-form-hint');
    if (hint) hint.textContent = acc
      ? '账号名不可修改；敏感字段保持掩码表示不修改'
      : '选择连接器与凭证方式；密钥仅保存在 accounts.json / 环境变量中';
    var nameEl = CH.$('acc-name');
    if (nameEl) {
      nameEl.value = acc ? acc.name : '';
      nameEl.readOnly = !!acc;
    }
    var connector = acc ? (acc.connector || 'aliyun_bailian') : 'aliyun_bailian';
    var connEl = CH.$('acc-connector');
    if (connEl) {
      var hasOpt = Array.prototype.some.call(connEl.options, function (o) { return o.value === connector; });
      if (hasOpt) connEl.value = connector;
    }
    fillInput(CH.$('acc-description'), acc ? acc.description : '');
    fillInput(CH.$('acc-region'), acc ? acc.region : '');
    var desiredMode = acc ? (acc.credential_mode || '') : '';
    fillInput(CH.$('acc-ak-env'), acc ? acc.ak_env : '');
    fillInput(CH.$('acc-sk-env'), acc ? acc.sk_env : '');
    fillInput(CH.$('acc-token-env'), acc ? acc.token_env : '');
    fillInput(CH.$('acc-ak-id-env'), acc ? acc.access_key_id_env : '');
    fillInput(CH.$('acc-ak-secret-env'), acc ? acc.access_key_secret_env : '');
    fillInput(CH.$('acc-session-token-env'), acc ? acc.session_token_env : '');
    fillInput(CH.$('acc-ak-id'), acc ? acc.access_key_id : '');
    fillInput(CH.$('acc-ak-secret'), acc ? acc.access_key_secret : '');
    fillInput(CH.$('acc-security-token'), acc ? acc.security_token : '');
    fillInput(CH.$('acc-profile'), acc ? acc.profile : '');
    fillInput(CH.$('acc-aliyun-config'), acc ? acc.aliyun_config_file : '');
    fillInput(CH.$('acc-credentials-file'), acc ? acc.credentials_file : '');
    fillInput(CH.$('acc-profile-name'), acc ? acc.profile_name : '');
    fillInput(CH.$('acc-api-key-env'), acc ? acc.api_key_env : '');
    fillInput(CH.$('acc-api-key'), acc ? acc.api_key : '');
    fillInput(CH.$('acc-token-env-name'), acc ? acc.token_env : '');
    fillInput(CH.$('acc-token-value'), acc ? acc.token : '');
    renderAccountSchema(connector, accountSchemaValues(acc));
    applyAccountModeVisibility(desiredMode);
    try { form.scrollIntoView({ behavior: 'smooth', block: 'start' }); } catch (e) { /* ignore */ }
  }

  function closeAccountForm() {
    state.editingAccount = null;
    var form = CH.$('account-form');
    if (!form) return;
    form.hidden = true;
    if (typeof form.reset === 'function') form.reset();
    var nameEl = CH.$('acc-name');
    if (nameEl) nameEl.readOnly = false;
  }

  function saveAccount(e) {
    e.preventDefault();
    var connector = (CH.$('acc-connector') && CH.$('acc-connector').value) || 'aliyun_bailian';
    var schemaValues = {};
    try {
      schemaValues = collectSchemaForm(CH.$('acc-schema'), accountSchemaFor(connector));
    } catch (err) {
      ui.showError(err.message);
      return;
    }
    var collectDims = [];
    var dimBox = CH.$('acc-collect-dimensions');
    if (dimBox) {
      CH.$$('input[data-collect-dimension]', dimBox).forEach(function (cb) {
        if (cb.checked) collectDims.push(cb.value);
      });
    }
    var payload = {
      name: valOf(CH.$('acc-name')),
      connector: connector,
      description: valOf(CH.$('acc-description')),
      region: valOf(CH.$('acc-region')),
      credential_mode: CH.$('acc-mode').value,
      ak_env: valOf(CH.$('acc-ak-env')),
      sk_env: valOf(CH.$('acc-sk-env')),
      token_env: valOf(CH.$('acc-token-env-name')) || valOf(CH.$('acc-token-env')),
      access_key_id_env: valOf(CH.$('acc-ak-id-env')),
      access_key_secret_env: valOf(CH.$('acc-ak-secret-env')),
      session_token_env: valOf(CH.$('acc-session-token-env')),
      access_key_id: valOf(CH.$('acc-ak-id')),
      access_key_secret: valOf(CH.$('acc-ak-secret')),
      security_token: valOf(CH.$('acc-security-token')),
      profile: valOf(CH.$('acc-profile')),
      aliyun_config_file: valOf(CH.$('acc-aliyun-config')),
      credentials_file: valOf(CH.$('acc-credentials-file')),
      profile_name: valOf(CH.$('acc-profile-name')),
      api_key_env: valOf(CH.$('acc-api-key-env')),
      api_key: valOf(CH.$('acc-api-key')),
      token: valOf(CH.$('acc-token-value')),
      collect_granularity: valOf(CH.$('acc-collect-granularity')),
      collect_dimensions: collectDims,
      options: schemaValues
    };
    Object.keys(schemaValues).forEach(function (k) { payload[k] = schemaValues[k]; });
    if (!payload.name) {
      ui.showError('请填写账号名');
      return;
    }
    var btn = CH.$('btn-save-account');
    ui.busy(btn, true);
    api.fetch(CH.API_BASE + '/settings/accounts', { method: 'POST', body: payload })
      .then(function (data) {
        state.settings = data;
        state.settingsLoaded = true;
        closeAccountForm();
        settings.render(data);
        ui.showToast('账号已保存', 'ok');
        CH.meta.load(true).catch(function () {});
      })
      .catch(function (err) { ui.showError(err.message); })
      .then(function () { ui.busy(btn, false); });
  }

  function doCheckAccounts() {
    var box = CH.$('accounts-check');
    if (!box) return;
    box.hidden = false;
    box.textContent = '检查中…';
    api.fetch(CH.API_BASE + '/settings/accounts/check').then(function (data) {
      var items = Array.isArray(data.items) ? data.items : [];
      if (!items.length) {
        box.textContent = '没有可检查的账号';
        return;
      }
      var html = '';
      items.forEach(function (it) {
        html += '<div class="check-results__row">' +
          '<span class="badge ' + (it.ok ? 'badge--ok' : 'badge--danger') + '">' + (it.ok ? '可用' : '不可用') + '</span>' +
          '<span class="check-results__name">' + esc(it.name) + '</span>' +
          '<span class="check-results__msg">' + esc(it.source || '') + '</span>' +
          '</div>';
      });
      box.innerHTML = html;
    }).catch(function (err) {
      box.textContent = '检查失败：' + err.message;
    });
  }

  settings.openNewAccountFor = function (connector) {
    return CH.router.navigate('settings', { sub: 'accounts' }).then(function () {
      return settings.load(false);
    }).then(function () {
      openAccountForm(null);
      var connEl = CH.$('acc-connector');
      if (connEl && connector) {
        var exists = Array.prototype.some.call(connEl.options, function (o) { return o.value === connector; });
        if (exists) connEl.value = connector;
      }
      applyAccountModeVisibility();
      renderAccountSchema(connEl ? connEl.value : connector, {});
    }).catch(function () {});
  };

  /* ---- 业务出口管理 ---- */

  function integrationLabel(name) {
    return CH.meta.integrationLabel(name);
  }

  function integrationSchemaFor(name) {
    return CH.meta.integrationSchemaFor(name);
  }

  function integrationDetailText(name, s) {
    s = s || {};
    var bits = [];
    var schema = integrationSchemaFor(name);
    if (schema.length) {
      schema.forEach(function (item) {
        var v = s[item.key];
        var envVal = s[item.key + '_env'];
        if (item.type === 'secret') {
          if (envVal) bits.push((item.label || item.key) + '：环境变量 ' + envVal);
          else if (v) bits.push((item.label || item.key) + '：已配置（脱敏）');
        } else if (v !== undefined && v !== null && v !== '' &&
          !(Array.isArray(v) && !v.length) &&
          !(typeof v === 'object' && !Array.isArray(v) && !Object.keys(v).length)) {
          var shown = (typeof v === 'object') ? JSON.stringify(v) : String(v);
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
    var list = CH.$('integrations-list');
    if (!list) return;
    var conf = (data && data.config && data.config.integrations) || {};
    var metaItems = Array.isArray(data && data.meta && data.meta.integrations) ? data.meta.integrations : state.integrationsMeta;
    state.integrationsMeta = metaItems || [];
    var names = state.integrationsMeta.map(function (it) { return it.name; });
    var html = '';
    names.forEach(function (name) {
      var s = conf[name] || {};
      var configured = Object.prototype.hasOwnProperty.call(conf, name);
      var enabled = s.enabled !== false && configured;
      html += '<div class="card-item">' +
        '<div class="card-item__head">' +
        '<span class="card-item__name">' + esc(integrationLabel(name)) + '</span>' +
        '<span class="badge">' + esc(name) + '</span>' +
        '<span class="badge ' + (enabled ? 'badge--ok' : '') + '">' + (enabled ? '启用' : '未启用') + '</span>' +
        '</div>' +
        '<div class="card-item__meta">' + esc(integrationDetailText(name, s)) + '</div>' +
        '<div class="card-item__actions">' +
        '<button type="button" class="btn btn--sm" data-action="edit" data-name="' + esc(name) + '">编辑</button>' +
        '<button type="button" class="btn btn--sm btn--danger" data-action="disable" data-name="' + esc(name) + '">停用</button>' +
        '</div></div>';
    });
    if (!names.length) list.innerHTML = '<p class="settings-form__hint">尚无可用业务出口。</p>';
    else list.innerHTML = html;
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
      ui.confirm('确定停用业务出口「' + name + '」吗？配置会被保留，但不再启用。', { title: '停用业务出口', okText: '停用' }).then(function (ok) {
        if (!ok) return;
        api.fetch(CH.API_BASE + '/settings/integrations/' + encodeURIComponent(name), { method: 'DELETE' })
          .then(function (data) {
            state.settings = data;
            state.settingsLoaded = true;
            settings.render(data);
            ui.showToast('业务出口已停用', 'ok');
            CH.meta.load(true).catch(function () {});
          })
          .catch(function (err) { ui.showError(err.message); });
      });
    }
  }

  function fillIntegrationForm(item) {
    item = item || {};
    var enabledEl = CH.$('integration-enabled');
    if (enabledEl) enabledEl.checked = item.enabled !== false;
    var nameEl = CH.$('integration-name');
    var name = item.name || (nameEl ? nameEl.value : '');
    renderSchemaForm(CH.$('integration-schema'), integrationSchemaFor(name), item, []);
  }

  function openIntegrationForm(item) {
    state.editingIntegration = item ? item.name : null;
    var form = CH.$('integration-form');
    if (!form) return;
    form.hidden = false;
    var title = CH.$('integration-form-title');
    if (title) title.textContent = item ? ('编辑业务出口：' + integrationLabel(item.name)) : '编辑业务出口';
    var hint = CH.$('integration-form-hint');
    if (hint) hint.textContent = '敏感字段保持掩码表示不修改；清空表示移除';
    var nameEl = CH.$('integration-name');
    if (nameEl) {
      nameEl.innerHTML = '';
      (state.integrationsMeta || []).forEach(function (it) {
        var opt = document.createElement('option');
        opt.value = it.name;
        opt.textContent = (it.label || it.name) + ' (' + it.name + ')';
        nameEl.appendChild(opt);
      });
      if (item && item.name) nameEl.value = item.name;
      fillIntegrationForm(item || findIntegration(nameEl.value));
    }
    try { form.scrollIntoView({ behavior: 'smooth', block: 'start' }); } catch (e) { /* ignore */ }
  }

  function closeIntegrationForm() {
    state.editingIntegration = null;
    var form = CH.$('integration-form');
    if (!form) return;
    form.hidden = true;
    if (typeof form.reset === 'function') form.reset();
  }

  function saveIntegration(e) {
    e.preventDefault();
    var nameEl = CH.$('integration-name');
    var name = nameEl ? nameEl.value : '';
    if (!name) {
      ui.showError('请选择业务出口');
      return;
    }
    var enabledEl = CH.$('integration-enabled');
    var payload = { name: name, enabled: !!(enabledEl && enabledEl.checked) };
    var schemaValues;
    try {
      schemaValues = collectSchemaForm(CH.$('integration-schema'), integrationSchemaFor(name));
    } catch (err) {
      ui.showError(err.message);
      return;
    }
    Object.keys(schemaValues).forEach(function (k) { payload[k] = schemaValues[k]; });
    var btn = CH.$('btn-save-integration');
    ui.busy(btn, true);
    api.fetch(CH.API_BASE + '/settings/integrations', { method: 'POST', body: payload })
      .then(function (data) {
        state.settings = data;
        state.settingsLoaded = true;
        closeIntegrationForm();
        settings.render(data);
        ui.showToast('业务出口已保存', 'ok');
        CH.meta.load(true).catch(function () {});
      })
      .catch(function (err) { ui.showError(err.message); })
      .then(function () { ui.busy(btn, false); });
  }

  /* ---- 安全 ---- */

  function savePwd(e) {
    e.preventDefault();
    var oldPw = (CH.$('pwd-old') && CH.$('pwd-old').value) || '';
    var nw = (CH.$('pwd-new') && CH.$('pwd-new').value) || '';
    var nw2 = (CH.$('pwd-new2') && CH.$('pwd-new2').value) || '';
    if (!oldPw || !nw) {
      ui.showError('请填写原密码和新密码');
      return;
    }
    if (nw.length < 8) {
      ui.showError('新密码至少 8 位');
      return;
    }
    if (nw !== nw2) {
      ui.showError('两次输入的新密码不一致');
      return;
    }
    var btn = CH.$('btn-save-pwd');
    ui.busy(btn, true);
    var hint = CH.$('pwd-hint');
    if (hint) hint.textContent = '';
    api.fetch(CH.API_BASE + '/auth/password', {
      method: 'POST',
      body: {
        old_password: oldPw,
        new_password: nw,
        new_password_confirm: nw2
      }
    }).then(function (data) {
      var form = CH.$('pwd-form');
      if (form) form.reset();
      if (hint) hint.textContent = (data && data.message) || '密码已更新';
      ui.showToast('密码已更新', 'ok');
    }).catch(function (err) {
      ui.showError(err.message);
    }).then(function () { ui.busy(btn, false); });
  }

  /* ---- 事件绑定 ---- */

  settings.init = function () {
    var tabs = CH.$('settings-tabs');
    if (tabs) {
      tabs.addEventListener('click', function (e) {
        var btn = e.target.closest('button[data-tab]');
        if (!btn) return;
        if (btn.getAttribute('data-href')) {
          if (CH.router && CH.router.navigate) CH.router.navigate('targets');
          return;
        }
        var tab = btn.getAttribute('data-tab');
        if (CH.router && CH.router.navigate) CH.router.navigate('settings', { sub: tab });
        else settings.switchTab(tab);
      });
    }

    var cfgForm = CH.$('config-form');
    if (cfgForm) cfgForm.addEventListener('submit', saveConfig);

    var btnAddAcc = CH.$('btn-add-account');
    if (btnAddAcc) btnAddAcc.addEventListener('click', function () { openAccountForm(null); });
    var btnCheck = CH.$('btn-check-accounts');
    if (btnCheck) btnCheck.addEventListener('click', doCheckAccounts);
    var accList = CH.$('accounts-list');
    if (accList) accList.addEventListener('click', onAccountListClick);
    var accForm = CH.$('account-form');
    if (accForm) accForm.addEventListener('submit', saveAccount);
    var btnCancelAcc = CH.$('btn-cancel-account');
    if (btnCancelAcc) btnCancelAcc.addEventListener('click', closeAccountForm);
    var accMode = CH.$('acc-mode');
    if (accMode) accMode.addEventListener('change', function () { applyAccountModeVisibility(); });
    var accConn = CH.$('acc-connector');
    if (accConn) {
      accConn.addEventListener('change', function () {
        applyAccountModeVisibility();
        renderAccountSchema(accConn.value, {});
      });
    }

    var btnAddInt = CH.$('btn-add-integration');
    if (btnAddInt) btnAddInt.addEventListener('click', function () { openIntegrationForm(null); });
    var intList = CH.$('integrations-list');
    if (intList) intList.addEventListener('click', onIntegrationListClick);
    var intForm = CH.$('integration-form');
    if (intForm) intForm.addEventListener('submit', saveIntegration);
    var btnCancelInt = CH.$('btn-cancel-integration');
    if (btnCancelInt) btnCancelInt.addEventListener('click', closeIntegrationForm);
    var intName = CH.$('integration-name');
    if (intName) {
      intName.addEventListener('change', function () {
        fillIntegrationForm(findIntegration(intName.value));
      });
    }

    var pwdForm = CH.$('pwd-form');
    if (pwdForm) pwdForm.addEventListener('submit', savePwd);
  };
})();
