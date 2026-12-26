/* CostHub 前端方案演示共用的 mock 数据与轻量 SVG 图表工具（无依赖，file:// 可直接打开） */
(function () {
  var PALETTE = ['#4f6ef7', '#35c4a0', '#f59e0b', '#8b5cf6', '#ef4444', '#0ea5e9', '#ec4899', '#84cc16'];

  var DATA = {
    kpi: { total: 12345.67, pretax: 11220.12, tax: 1125.55, count: 128, delta: 12.3 },
    trendLabels: ['12-01', '12-02', '12-03', '12-04', '12-05', '12-06', '12-07', '12-08', '12-09', '12-10', '12-11', '12-12', '12-13', '12-14', '12-15'],
    trend: [620, 780, 540, 890, 1020, 760, 1180, 940, 1320, 860, 1100, 1240, 980, 1410, 1495],
    trendCompare: [540, 660, 510, 730, 860, 690, 940, 800, 1050, 760, 920, 1010, 880, 1180, 1240],
    vendors: [
      { key: 'openai', name: 'OpenAI', value: 7100.0 },
      { key: 'aliyun_bailian', name: '阿里云百炼', value: 2345.5 },
      { key: 'aws', name: 'AWS', value: 2130.0 },
      { key: 'saas', name: 'SaaS 应用', value: 490.17 },
      { key: 'deepseek', name: 'DeepSeek', value: 280.0 }
    ],
    accounts: [
      { key: 'prod', name: 'prod', value: 7150.5 },
      { key: 'demo-a', name: 'demo-a', value: 3218.67 },
      { key: 'demo-b', name: 'demo-b', value: 1196.5 },
      { key: 'sandbox', name: 'sandbox', value: 780.0 }
    ],
    categories: [
      { key: 'ai_inference', name: 'AI 推理', value: 9876.5 },
      { key: 'cloud_infra', name: '云基础设施', value: 2130.0 },
      { key: 'saas_subscription', name: 'SaaS 订阅', value: 268.0 },
      { key: 'payment', name: '支付与手续费', value: 71.17 }
    ],
    records: [
      { date: '2026-12-10', vendor: 'openai', vendorName: 'OpenAI', account: 'prod', channel: 'openai', key: 'sk-prod-***', biz: 'AI 推理', name: 'gpt-4o', amount: 1000.0, currency: 'USD', base: 7100.0, tax: 71.0, granularity: 'DAY', recordType: 'detail', flags: [] },
      { date: '2026-12-09', vendor: 'aliyun_bailian', vendorName: '阿里云百炼', account: 'prod', channel: 'aliyun_bailian', key: 'bl-***-a1', biz: 'AI 推理', name: 'qwen-max', amount: 2345.5, currency: 'CNY', base: 2345.5, tax: 0, granularity: 'DAY', recordType: 'detail', flags: [] },
      { date: '2026-12-08', vendor: 'aws', vendorName: 'AWS', account: 'prod', channel: 'aws', key: 'AKIA***', biz: '云基础设施', name: 'EC2 t3.large', amount: 300.0, currency: 'USD', base: 2130.0, tax: 0, granularity: 'DAY', recordType: 'detail', flags: [] },
      { date: '2026-12-07', vendor: 'saas', vendorName: 'SaaS 应用', account: 'demo-a', channel: 'saas', key: '—', biz: 'SaaS 订阅', name: 'NoteApp 团队版', amount: 68.0, currency: 'CNY', base: 68.0, tax: 0, granularity: 'DAY', recordType: 'detail', flags: [] },
      { date: '2026-12-06', vendor: 'deepseek', vendorName: 'DeepSeek', account: 'demo-b', channel: 'deepseek', key: 'ds-***', biz: 'AI 推理', name: 'deepseek-chat', amount: 120.0, currency: 'CNY', base: 120.0, tax: 0, granularity: 'DAY', recordType: 'detail', flags: ['currency_missing'] },
      { date: '2026-12-05', vendor: 'openai', vendorName: 'OpenAI', account: 'demo-a', channel: 'openai', key: 'sk-team-***', biz: 'AI 推理', name: 'gpt-4o-mini', amount: 42.0, currency: 'USD', base: 298.2, tax: 2.98, granularity: 'DAY', recordType: 'detail', flags: [] },
      { date: '2026-12-04', vendor: 'aliyun_bailian', vendorName: '阿里云百炼', account: 'demo-a', channel: 'aliyun_bailian', key: 'bl-***-b2', biz: 'AI 平台订阅', name: '百炼平台资源包', amount: 199.0, currency: 'CNY', base: 199.0, tax: 0, granularity: 'DAY', recordType: 'detail', flags: [] },
      { date: '2026-12-03', vendor: 'aws', vendorName: 'AWS', account: 'prod', channel: 'aws', key: 'AKIA***', biz: '云基础设施', name: 'S3 存储', amount: 60.0, currency: 'USD', base: 426.0, tax: 0, granularity: 'DAY', recordType: 'detail', flags: [] },
      { date: '2026-12-02', vendor: 'saas', vendorName: 'SaaS 应用', account: 'demo-b', channel: 'saas', key: '—', biz: 'SaaS 订阅', name: 'Figma 席位', amount: 12.5, currency: 'USD', base: 88.75, tax: 0, granularity: 'DAY', recordType: 'detail', flags: ['transaction_id_synthesized'] },
      { date: '2026-12-01', vendor: 'aliyun_bailian', vendorName: '阿里云百炼', account: 'demo-b', channel: 'aliyun_bailian', key: 'bl-***-c3', biz: 'AI 推理', name: 'qwen-plus', amount: 68.0, currency: 'CNY', base: 68.0, tax: 0, granularity: 'DAY', recordType: 'detail', flags: [] },
      { date: '2026-12-01', vendor: 'aliyun_bailian', vendorName: '阿里云百炼', account: 'demo-b', channel: 'aliyun_bailian', key: '—', biz: '合计行', name: '2026-12-01 日合计', amount: 50.0, currency: 'CNY', base: 50.0, tax: 0, granularity: 'DAY', recordType: 'total', flags: [] },
      { date: '2026-12-01', vendor: 'openai', vendorName: 'OpenAI', account: 'sandbox', channel: 'openai', key: 'sk-sandbox-***', biz: 'AI 推理', name: 'text-embedding-3', amount: 11.0, currency: 'USD', base: 78.1, tax: 0, granularity: 'DAY', recordType: 'detail', flags: [] },
      { date: '2026-12-01', vendor: 'openai', vendorName: 'OpenAI', account: 'sandbox', channel: 'openai', key: 'sk-sandbox-***', biz: 'AI 推理', name: 'gpt-4o 月汇总', amount: 100.0, currency: 'USD', base: 710.0, tax: 0, granularity: 'MONTH', recordType: 'detail', flags: [] },
      { date: '2026-12-01', vendor: 'aliyun_bailian', vendorName: '阿里云百炼', account: 'prod', channel: 'aliyun_bailian', key: 'bl-***-a1', biz: 'AI 推理', name: 'qwen-max 月汇总', amount: 100.0, currency: 'CNY', base: 100.0, tax: 0, granularity: 'MONTH', recordType: 'detail', flags: [] }
    ],
    reconcile: [
      { account: 'prod', period: '2026-12-01', granularity: 'DAY', status: 'ok', total: 4590.0, detail: 4590.0, diff: 0 },
      { account: 'demo-a', period: '2026-12-01', granularity: 'DAY', status: 'mismatch', total: 50.0, detail: 30.0, diff: 20.0 },
      { account: 'demo-b', period: '2026-12-02', granularity: 'DAY', status: 'missing_total', total: 0, detail: 10.0, diff: -10.0 },
      { account: 'sandbox', period: '2026-12-01', granularity: 'DAY', status: 'ok', total: 78.1, detail: 78.1, diff: 0 },
      { account: 'prod', period: '2026-12-01', granularity: 'MONTH', status: 'ok', total: 810.0, detail: 810.0, diff: 0 },
      { account: 'demo-a', period: '2026-12-03', granularity: 'DAY', status: 'missing_total', total: 0, detail: 199.0, diff: -199.0 }
    ],
    anomalies: [
      { kind: 'spike', severity: 'warning', message: 'OpenAI 单笔基准币金额 500.00 超过历史中位数 10.00 的 5.0 倍', period: '2026-12-03', payload: '{"amount_base": 500.0, "median": 10.0, "multiplier": 5.0}' },
      { kind: 'period_mismatch', severity: 'info', message: 'openai / fx-acct 2026-12-09 出现多个币种: CNY, USD', period: '2026-12-09', payload: '{"currencies": ["CNY", "USD"]}' },
      { kind: 'missing_total', severity: 'info', message: 'saas / demo-a 2026-12-02 有明细但缺少合计行，无法对账', period: '2026-12-02', payload: '{"granularity": "DAY"}' },
      { kind: 'currency_missing', severity: 'warning', message: 'deepseek / demo-b 2026-12-06 缺失币种，已按默认 CNY 兜底', period: '2026-12-06', payload: '{"flags": ["currency_missing"]}' },
      { kind: 'missing_total', severity: 'info', message: 'saas / demo-b 2026-12-02 有明细但缺少合计行，无法对账', period: '2026-12-02', payload: '{"granularity": "DAY"}' }
    ],
    deliveries: [
      { target: '演示个人账本', targetId: 'demo-personal', integration: 'personal', status: 'ok', count: 128, skipped: 0, time: '2026-12-10 10:24:03' },
      { target: '企业总账', targetId: 'enterprise-cn', integration: 'enterprise', status: 'ok', count: 120, skipped: 8, time: '2026-12-10 10:23:41' },
      { target: '月度分析报告', targetId: 'monthly-report', integration: 'analytics', status: 'ok', count: 118, skipped: 0, time: '2026-12-10 10:22:10' },
      { target: '演示个人账本', targetId: 'demo-personal', integration: 'personal', status: 'failed', count: 0, skipped: 0, time: '2026-12-09 18:02:55' }
    ],
    targets: [
      { id: 'demo-personal', name: '演示个人账本', integration: 'personal', enabled: true, scope: ['全部账号', 'DAY 明细'], last: '2026-12-10 10:24', status: 'ok' },
      { id: 'enterprise-cn', name: '企业总账', integration: 'enterprise', enabled: true, scope: ['prod / demo-a', 'DAY 明细'], last: '2026-12-10 10:23', status: 'ok' },
      { id: 'monthly-report', name: '月度分析报告', integration: 'analytics', enabled: true, scope: ['全部账号', 'MONTH 明细'], last: '2026-12-10 10:22', status: 'ok' }
    ],
    collects: [
      { time: '2026-12-10 10:20:33', account: 'prod', connector: 'aliyun_bailian', status: 'ok', raw: 120, inserted: 100, updated: 18, warnings: 1 },
      { time: '2026-12-10 09:58:02', account: 'demo-a', connector: 'openai', status: 'ok', raw: 48, inserted: 40, updated: 8, warnings: 0 },
      { time: '2026-12-09 23:40:11', account: 'demo-b', connector: 'saas', status: 'partial', raw: 6, inserted: 5, updated: 0, warnings: 1 }
    ]
  };

  function num(n) {
    var v = Number(n == null ? 0 : n);
    return v.toLocaleString('zh-CN', { maximumFractionDigits: 2 });
  }
  function money(n, cur) {
    var sym = cur === 'USD' ? '$' : cur === 'EUR' ? '€' : '¥';
    return sym + Number(n == null ? 0 : n).toLocaleString('zh-CN', { minimumFractionDigits: 2, maximumFractionDigits: 2 });
  }
  function esc(s) {
    return String(s == null ? '' : s).replace(/[&<>"']/g, function (c) {
      return { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c];
    });
  }
  var uid = 0;
  function sparkline(el, values, opts) {
    if (!el) return;
    opts = opts || {};
    var w = 120, h = 34, min = Math.min.apply(null, values), max = Math.max.apply(null, values);
    var pts = values.map(function (v, i) {
      var x = (i / Math.max(1, values.length - 1)) * w;
      var y = h - ((v - min) / (max - min || 1)) * (h - 6) - 3;
      return x.toFixed(1) + ',' + y.toFixed(1);
    }).join(' ');
    var color = opts.color || '#4f6ef7';
    el.innerHTML = '<svg viewBox="0 0 ' + w + ' ' + h + '" style="width:100%;height:' + h + 'px;display:block" preserveAspectRatio="none">' +
      '<polyline points="' + pts + '" fill="none" stroke="' + color + '" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"/></svg>';
  }

  function lineChart(el, series, opts) {
    if (!el) return;
    opts = opts || {};
    var labels = opts.labels || DATA.trendLabels;
    var w = 640, h = opts.height || 210, padL = 10, padR = 10, padT = 14, padB = 24;
    var all = [];
    series.forEach(function (s) { all = all.concat(s.values || []); });
    var min = Math.min.apply(null, all.concat([0]));
    var max = Math.max.apply(null, all.concat([1]));
    var innerW = w - padL - padR, innerH = h - padT - padB;
    function x(i) { return labels.length <= 1 ? padL : padL + i * (innerW / (labels.length - 1)); }
    function y(v) { return padT + innerH - ((v - min) / (max - min || 1)) * innerH; }
    var defs = '', body = '', grid = '', lbl = '';
    if (opts.grid !== false) {
      for (var g = 0; g < 4; g++) {
        var gy = padT + (innerH / 3) * g;
        grid += '<line x1="' + padL + '" x2="' + (w - padR) + '" y1="' + gy.toFixed(1) + '" y2="' + gy.toFixed(1) + '" stroke="' + (opts.gridColor || 'rgba(120,130,150,.16)') + '" stroke-width="1"/>';
      }
    }
    series.forEach(function (s, si) {
      var vals = s.values || [];
      var color = s.color || PALETTE[si % PALETTE.length];
      var path = vals.map(function (v, i) { return (i ? 'L' : 'M') + x(i).toFixed(1) + ' ' + y(v).toFixed(1); }).join(' ');
      if (s.area !== false) {
        var id = 'g' + (++uid);
        defs += '<linearGradient id="' + id + '" x1="0" x2="0" y1="0" y2="1"><stop offset="0%" stop-color="' + color + '" stop-opacity="' + (s.areaOpacity == null ? 0.28 : s.areaOpacity) + '"/><stop offset="100%" stop-color="' + color + '" stop-opacity="0"/></linearGradient>';
        body += '<path d="' + path + ' L' + x(vals.length - 1).toFixed(1) + ' ' + y(Math.max(min, 0)).toFixed(1) + ' L' + x(0).toFixed(1) + ' ' + y(Math.max(min, 0)).toFixed(1) + ' Z" fill="url(#' + id + ')"/>';
      }
      body += '<path d="' + path + '" fill="none" stroke="' + color + '" stroke-width="' + (s.width || 2.2) + '"' + (s.dashed ? ' stroke-dasharray="5 5"' : '') + ' stroke-linecap="round" stroke-linejoin="round"/>';
      if (opts.dots !== false && s.area !== false) {
        vals.forEach(function (v, i) {
          body += '<circle cx="' + x(i).toFixed(1) + '" cy="' + y(v).toFixed(1) + '" r="' + (s.dotR || 2.6) + '" fill="' + (opts.dotFill || '#fff') + '" stroke="' + color + '" stroke-width="1.6"/>';
        });
      }
    });
    if (labels.length) {
      var step = Math.max(1, Math.ceil(labels.length / (opts.labelCount || 6)));
      labels.forEach(function (t, i) {
        if (i % step === 0 || i === labels.length - 1) {
          lbl += '<text x="' + x(i).toFixed(1) + '" y="' + (h - 6) + '" font-size="10" fill="' + (opts.labelColor || '#8a929e') + '" text-anchor="middle">' + esc(t) + '</text>';
        }
      });
    }
    el.innerHTML = '<svg viewBox="0 0 ' + w + ' ' + h + '" style="width:100%;height:auto;display:block">' + defs + grid + body + lbl + '</svg>';
  }

  function donut(el, items, opts) {
    if (!el) return;
    opts = opts || {};
    var total = items.reduce(function (a, b) { return a + Number(b.value || 0); }, 0) || 1;
    var r = 62, C = 2 * Math.PI * r, offset = 0, segs = '';
    items.forEach(function (it, i) {
      var frac = Number(it.value || 0) / total;
      var dash = frac * C, gap = C - dash;
      segs += '<circle cx="100" cy="100" r="' + r + '" fill="none" stroke="' + (it.color || PALETTE[i % PALETTE.length]) + '" stroke-width="' + (opts.width || 20) + '" stroke-dasharray="' + dash.toFixed(2) + ' ' + gap.toFixed(2) + '" stroke-dashoffset="' + (-offset).toFixed(2) + '" transform="rotate(-90 100 100)"/>';
      offset += dash;
    });
    var center = opts.center != null ? opts.center : money(total);
    var sub = opts.sub || '总消费';
    el.innerHTML = '<svg viewBox="0 0 200 200" style="width:100%;height:auto;max-width:' + (opts.size || 200) + 'px;display:block;margin:0 auto">' +
      segs +
      '<text x="100" y="96" text-anchor="middle" font-size="' + (opts.centerSize || 17) + '" font-weight="700" fill="' + (opts.textColor || '#1d2129') + '">' + esc(center) + '</text>' +
      '<text x="100" y="116" text-anchor="middle" font-size="11" fill="' + (opts.subColor || '#8a929e') + '">' + esc(sub) + '</text></svg>';
  }

  function hbars(el, items, opts) {
    if (!el) return;
    opts = opts || {};
    var max = Math.max.apply(null, items.map(function (i) { return Number(i.value || 0); }).concat([1]));
    el.innerHTML = items.map(function (it, i) {
      var pct = Math.round((Number(it.value || 0) / max) * 100);
      var color = it.color || PALETTE[i % PALETTE.length];
      return '<div class="ch-hbar" data-key="' + esc(it.key || it.name || '') + '" data-idx="' + i + '" style="display:flex;align-items:center;gap:10px;padding:' + (opts.rowPad || '7px 0') + ';cursor:' + (opts.clickable ? 'pointer' : 'default') + '">' +
        '<span style="width:' + (opts.labelWidth || 96) + 'px;font-size:12px;color:' + (opts.labelColor || '#5b6472') + ';overflow:hidden;text-overflow:ellipsis;white-space:nowrap">' + esc(it.name) + '</span>' +
        '<span style="flex:1;height:' + (opts.barHeight || 8) + 'px;background:' + (opts.track || 'rgba(120,130,150,.15)') + ';border-radius:99px;overflow:hidden"><span style="display:block;height:100%;width:' + pct + '%;background:' + color + ';border-radius:99px"></span></span>' +
        '<span style="width:' + (opts.valWidth || 88) + 'px;text-align:right;font-size:12px;font-variant-numeric:tabular-nums;color:' + (opts.valColor || '#1d2129') + '">' + (opts.format ? opts.format(it.value) : money(it.value)) + '</span>' +
        '</div>';
    }).join('');
  }

  var toastTimer = null;
  function toast(msg, opts) {
    opts = opts || {};
    var el = document.getElementById('ch-toast');
    if (!el) {
      el = document.createElement('div');
      el.id = 'ch-toast';
      el.style.cssText = 'position:fixed;left:50%;bottom:28px;transform:translateX(-50%) translateY(8px);background:' + (opts.dark ? 'rgba(240,244,248,.96)' : 'rgba(15,23,42,.92)') + ';color:' + (opts.dark ? '#0d1117' : '#fff') + ';padding:10px 18px;border-radius:999px;font-size:13px;z-index:9999;box-shadow:0 8px 24px rgba(0,0,0,.25);opacity:0;transition:all .2s;pointer-events:none;max-width:80vw';
      document.body.appendChild(el);
    }
    el.textContent = msg;
    el.style.opacity = '1';
    el.style.transform = 'translateX(-50%) translateY(0)';
    clearTimeout(toastTimer);
    toastTimer = setTimeout(function () {
      el.style.opacity = '0';
      el.style.transform = 'translateX(-50%) translateY(8px)';
    }, 2200);
  }

  window.CH = {
    money: money, num: num, esc: esc, toast: toast,
    lineChart: lineChart, donut: donut, hbars: hbars, sparkline: sparkline,
    palette: PALETTE, DATA: DATA
  };
})();
