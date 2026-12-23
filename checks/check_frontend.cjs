// Run from TokenMonitor root. Node 18+. No installs, no network, no browser.
// Contract tests for the v1.5.0 DOM IDs and listeners. After a markup change,
// adapt the test adapter to the new controls, keeping the behavioral checks.
const fs = require('node:fs');
const vm = require('node:vm');
const assert = require('node:assert/strict');
const test = require('node:test');
const tick = () => new Promise(resolve => setImmediate(resolve));
function mount(file) {
  const calls = [], controls = new Map();
  const items = Array.from({length:700}, (_,i)=>({
    request_id: 'r'+i, start_ts: 1700000000-i*60, finish:'stop',
    output_tokens: i+1, profile_id: 1, duration_s: 2
  }));
  // §12-R2（§2）：元素树 + 勾选框选择器支持（settings GPU Device List 需要）
  const matches = (el, sel) => {
    if (sel === 'input[type=checkbox]') return el.type === 'checkbox';
    if (sel === 'input[type=checkbox]:checked') return el.type === 'checkbox' && el.checked;
    if (sel === '.settings-card') return String(el.className || '').split(/\s+/).includes('settings-card');
    return false;
  };
  const queryAll = (root, sel) => {
    const out = [];
    const walk = (n) => { for (const c of (n.children || [])) { if (matches(c, sel)) out.push(c); walk(c); } };
    walk(root);
    return out;
  };
  const makeEl = (id) => {
    const el = {
      id, dataset:{}, hidden:false, checked:false, type:undefined,
      handlers: {}, children: [], className:'', title:'', disabled:false, placeholder:'',
      querySelectorAll(sel){ return queryAll(el, sel); },
      querySelector(sel){ const r = queryAll(el, sel); return r.length ? r[0] : null; },
      closest(){ return null; },
      appendChild(c){ el.children.push(c); c.parentElement = el; return c; },
      insertBefore(c){ el.children.push(c); c.parentElement = el; return c; },
      remove(){ const p = el.parentElement; if (p) { const i = p.children.indexOf(el); if (i >= 0) p.children.splice(i, 1); } },
      setAttribute(){}, getAttribute(){ return null; }, scrollIntoView(){},
      style: { setProperty(k, v) { this[k] = v; } },
      addEventListener(type,fn){(el.handlers[type] ||= []).push(fn)},
    };
    // §12-R2（§2）：真 DOM 语义——value/textContent 恒为字符串（真 DOM 中
    // 赋数字会被强制转换；stub 原样存数字 → num() 的 .trim() 崩溃）
    let _value = '', _text = '';
    Object.defineProperty(el, 'value', {
      get(){ return _value; },
      set(v){ _value = (v === null || v === undefined) ? '' : String(v); },
    });
    Object.defineProperty(el, 'textContent', {
      get(){ return _text; },
      set(v){ _text = (v === null || v === undefined) ? '' : String(v); },
    });
    let _html = '';
    Object.defineProperty(el, 'innerHTML', {
      get(){ return _html; },
      set(v){ _html = v; if (v === '') el.children.length = 0; },
    });
    // §12-③ 验收：classList 有状态（可读 warn/crit）
    const cls = new Set();
    el._cls = cls;
    el.classList = {
      add(...xs){xs.forEach(x=>cls.add(x));},
      remove(...xs){xs.forEach(x=>cls.delete(x));},
      toggle(x, on){
        if (on === undefined) { if (cls.has(x)) cls.delete(x); else cls.add(x); }
        else if (on) cls.add(x); else cls.delete(x);
      },
      contains(x){return cls.has(x);},
    };
    return el;
  };
  const element = id => {
    if (id === 'serverConnStatus') return null;
    if (!controls.has(id)) controls.set(id, makeEl(id));
    return controls.get(id);
  };
  // §12-R2（§2）：settings 数据持久化测试桩——配置存储 + 交互记录
  const defaultConfig = () => ({
    llama_server: { url: 'http://127.0.0.1:8765', metrics_path: '/metrics', timeout_seconds: 3, provider: 'auto', api_key_set: false },
    collector: { poll_interval_seconds: 2, live_retention_hours: 48 },
    perf: { retention_days: 180 },
    gpu: { enabled: true, poll_interval_seconds: 2, history_interval_seconds: 2, history_retention_hours: 48, device_uuids: [] },
    system: { enabled: true, poll_interval_seconds: 2, history_interval_seconds: 2, history_retention_hours: 48, advanced_sensors: true, advanced_sensor_interval_seconds: 2 },
    web: { host: '127.0.0.1', port: 8765 },
    database: { path: 'C:\\Users\\t\\AppData\\Local\\LlamaMonitor\\monitor.db', wal: true },
    ui: { refresh_interval_seconds: 2, daily_default_days: 7, theme: 'system' },
    logging: { level: 'INFO', max_size_mb: 10, backup_count: 5 },
    backup: { automatic: true, interval_hours: 24, keep_count: 14 },
    updates: { check_enabled: true, check_interval_hours: 24, auto_download: false },
    paths: { config: 'C:\\x\\config.json', database: 'C:\\x\\monitor.db', log_directory: 'C:\\x\\logs', backups: 'C:\\x\\backups' },
  });
  const store = { config: defaultConfig(), defaults: defaultConfig(), gpu: { available: true, detected: [] } };
  const toasts = [], modals = [], pages = [], themes = [], puts = [], guards = {};
  let hotCalls = 0;
  const segCbs = {};
  // §12-R2（§3）：charts/fmt 桩——charts 带真 createReqGuard+渲染记录；fmt 任意格式化器朴素转换（NA='--'）
  const chartsCalls = [];
  const chartsStub = new Proxy({
    createReqGuard() { let cur = 0; return { next(){ return ++cur; }, isCurrent(s){ return s === cur; } }; },
  }, { get(t, p) { if (p in t) return t[p]; return function (...args) { chartsCalls.push({ fn: String(p), args }); }; } });
  const fmtStub = new Proxy({ NA: '--' }, { get(t, p) { if (p in t) return t[p]; return function (v) { return (v == null || v === '') ? '--' : String(v); }; } });
  const LM = {fmt:fmtStub,charts:chartsStub,ui:{
    segmented(el,values,init,fn){segCbs[(el&&el.id)||'?']=fn},
    toast(msg,kind){toasts.push({msg,kind});},
    modal(opts){modals.push(opts);},
  },api:{
    async get(path) {
      const u = new URL(path,'http://localhost');
      const q = u.searchParams;
      calls.push(u);
      if (u.pathname === '/api/config') return JSON.parse(JSON.stringify(store.config));
      if (u.pathname === '/api/config/defaults') return JSON.parse(JSON.stringify(store.defaults));
      if (u.pathname === '/api/gpu/status') return JSON.parse(JSON.stringify(store.gpu));
      if (u.pathname === '/api/perf/requests') {
        // 1.6.0 问题1：stub 镜像服务端语义——排序白名单（测试只需
        // output_tokens）+ order + limit 夹取 5000 + 回显夹后 limit
        //（前端分块窗口重载依赖回显值自适应）
        const cap = 5000;
        const from = Math.max(0, Number(q.get('offset')) || 0);
        const n = Math.max(1, Math.min(Number(q.get('limit')) || 500, cap));
        let list = items;
        if (q.get('sort') === 'output_tokens') {
          const asc = q.get('order') === 'asc';
          list = items.slice().sort((x, y) => asc ? x.output_tokens - y.output_tokens : y.output_tokens - x.output_tokens);
        }
        return {total:items.length,limit:n,offset:from,requests:list.slice(from,from+n)};
      }
      if (u.pathname === '/api/perf/configs') return {configs:[
        {id:1,name:'A',config:{spec:2}},{id:2,name:'B',config:{spec:4}}
      ]};
      return {};
    },
    async put(path, body) {
      const u = new URL(path,'http://localhost');
      calls.push(u);
      if (u.pathname === '/api/config') {
        puts.push(JSON.parse(JSON.stringify(body)));
        // 镜像服务端逐组合并语义
        for (const g of Object.keys(body)) {
          if (store.config[g] && body[g] && typeof body[g] === 'object') Object.assign(store.config[g], body[g]);
        }
        return { success: true, changed: [], hot_applied: [], frontend_applied: [], restart_fields: [], hot_failed: [] };
      }
      return { success: true };
    },
    async post(path) { calls.push(new URL(path,'http://localhost')); return {}; },
    isLocal() { return true; },
  },
  nav: { showPage(p){ pages.push(p); }, registerNavGuard(name, fn){ guards[name] = fn; } },
  app: { applyTheme(t){ themes.push(t); }, applyConfigHot(){ hotCalls++; } },
  };
  const docHandlers = {};
  const document = {
    // §12-R2（§3）：app/system 挂载——readyState="loading" 推迟 init；addEventListener 记录
    readyState: "loading",
    addEventListener(type, fn){ (docHandlers[type] ||= []).push(fn); },
    getElementById: element,
    querySelectorAll(){ return []; },
    // §12-R2（§2）：rail-item 守卫——goToSection 查 .rail-item[data-sec="x"]
    querySelector(sel){
      const m = String(sel).match(/\.rail-item\[data-sec="([^"]+)"\]/);
      return m ? element('railitem-' + m[1]) : null;
    },
    createElement(){ return makeEl(''); },
    createTextNode(t){ return { nodeType: 3, textContent: t }; },
  };
  vm.runInNewContext(fs.readFileSync('static/js/'+file+'.js','utf8'),{LM,window:{LM},document,console});
  async function change(id,value,type='change') {
    const target = element(id);
    target.value=value;
    for (const fn of target.handlers[type]||[]) await fn({target});
    await tick();
  }
  return {LM,calls,element,range:v=>segCbs['perfRange'](v),seg:(id,v)=>segCbs[id](v),change,items,
    store,toasts,modals,pages,themes,puts,guards,document,hotCalls:()=>hotCalls,chartsCalls,docHandlers};
}

for (const [id,value] of Object.entries({
  setPollInterval:'3', setProvider:'strata', setApiKey:'simulated-key',
  setGpuHistory:'8', setPerfRetention:'60'
})) test('editing '+id+' alone marks the draft dirty', async () => {
  const a=mount('settings');
  a.LM.settings.init();
  assert.equal(a.LM.settings.isDirty(),false);
  await a.change(id,value,'input');
  await a.change(id,value,'change');
  assert.equal(a.LM.settings.isDirty(),true,id+' must enable draft tracking');
});

/* §12-R2（§2）：设置页 GPU 选择 / dirty / 恢复默认——四修复 */
const GPU2 = [
  { uuid: "GPU-aaa", index: 0, name: "RTX A" },
  { uuid: "GPU-bbb", index: 1, name: "RTX B" },
];

test('sec2-1: saved device_uuids survive probe failure — save must not submit []', async () => {
  const a = mount('settings');
  a.store.gpu = { available: false, detected: [] };
  a.store.config.gpu.device_uuids = ["GPU-aaa"];
  a.LM.settings.init();
  await a.LM.settings.loadSettings();
  // 探测失败：框内无勾选框——readGpuUuids 回退选择 Draft（不当作"全不选"）
  assert.equal(a.element('gpuDetected').querySelectorAll('input[type=checkbox]').length, 0);
  await a.change('btnSaveSettings', '', 'click');
  const put = a.puts.at(-1);
  assert.ok(put, 'save must issue PUT /api/config');
  assert.deepEqual(put.gpu.device_uuids, ["GPU-aaa"], '探测失败+仅改主题不得丢已存选择（旧 bug：提交 []）');
});

test('sec2-2: GPU count and empty hint agree across three states', async () => {
  const a = mount('settings');
  a.store.gpu = { available: true, detected: GPU2 };
  a.LM.settings.init();
  await a.LM.settings.loadSettings();
  const count = () => String(a.element('gpuDeviceCount').textContent);
  const hintHidden = () => a.element('gpuEmptyHint').hidden;
  // 态一：空选=监控全部——计数与提示同口径
  assert.equal(count(), '已检测 2 · 监控全部 2 张（未选择=全部）');
  assert.equal(hintHidden(), false, '空选必须显示"默认监控全部"提示');
  // 态二：勾选一张——计数"监控已选 1 张"，提示隐藏
  const cbs = a.element('gpuDetected').querySelectorAll('input[type=checkbox]');
  cbs[0].checked = true;
  for (const fn of cbs[0].handlers.change || []) fn({ target: cbs[0] });
  assert.equal(count(), '已检测 2 · 监控已选 1 张');
  assert.equal(hintHidden(), true, '有选择→隐藏全部监控提示');
  // 态三：关闭 GPU 监控——计数"未启用"，提示隐藏
  const en = a.element('setGpuEnabled');
  en.checked = false;
  for (const fn of en.handlers.change || []) fn({ target: en });
  assert.equal(count(), '未启用 GPU 监控');
  assert.equal(hintHidden(), true);
});

test('sec2-3: discard changes truly restores form/GPU/theme and clears dirty', async () => {
  const a = mount('settings');
  a.store.gpu = { available: true, detected: GPU2 };
  a.store.config.gpu.device_uuids = ["GPU-bbb"];
  a.store.config.collector.poll_interval_seconds = 5;
  a.LM.settings.init();
  await a.LM.settings.loadSettings();
  // 未保存草稿：poll 5→10、取消勾选 GPU-bbb、主题 light
  await a.change('setPollInterval', '10', 'input');
  const bbb = a.element('gpuDetected').querySelectorAll('input[type=checkbox]').find(c => c.value === 'GPU-bbb');
  bbb.checked = false;
  for (const fn of bbb.handlers.change || []) fn({ target: bbb });
  await a.change('setTheme', 'light', 'change');
  assert.equal(a.LM.settings.isDirty(), true);
  // 离开守卫 → 放弃更改：表单/GPU 选择/主题预览全部回到 Saved State
  a.guards.settings('overview');
  assert.equal(a.modals.length, 1);
  a.modals[0].onDone(true);
  assert.equal(a.LM.settings.isDirty(), false, '放弃必须清 dirty（旧 bug：不清除）');
  assert.equal(String(a.element('setPollInterval').value), '5', '放弃必须恢复采集间隔');
  const cbs2 = a.element('gpuDetected').querySelectorAll('input[type=checkbox]');
  assert.equal(cbs2.find(c => c.value === 'GPU-bbb').checked, true, '放弃必须恢复 GPU 选择');
  assert.equal(a.themes.at(-1), 'system', '放弃必须恢复主题预览');
});

test('sec2-4: reset page defaults must not clobber other sections\' unsaved drafts', async () => {
  const a = mount('settings');
  a.store.gpu = { available: true, detected: GPU2 };
  a.LM.settings.init();
  await a.LM.settings.loadSettings();
  // 采集分类草稿：poll 2→10（默认 2）
  await a.change('setPollInterval', '10', 'input');
  // 服务分类恢复默认——采集分类草稿必须保留
  await a.LM.settings.goToSection('server');
  await a.LM.settings.resetToDefaults();
  assert.equal(String(a.element('setPollInterval').value), '10', '他分类草稿不得被覆盖（旧 bug：从 Saved State 还原 → 回 2）');
  // 采集分类自身恢复默认——本分类字段回默认
  await a.LM.settings.goToSection('collector');
  await a.LM.settings.resetToDefaults();
  assert.equal(String(a.element('setPollInterval').value), '2', '当前分类恢复 → 默认');
  assert.equal(a.LM.settings.isDirty(), true, '恢复默认也是未保存更改');
});

/* §1.6.1 ③：显卡部分离线——完整 UUID 草稿权威 + 离线保留 + 计数 + 移除/恢复 */
test('issue3-gpu-1: partial-offline saved GPU survives theme-only save (draft authoritative)', async () => {
  const a = mount('settings');
  a.store.gpu = { available: true, detected: GPU2 };                 // GPU-aaa/GPU-bbb 在线
  a.store.config.gpu.device_uuids = ["GPU-aaa", "GPU-bbb", "GPU-ccc"]; // GPU-ccc 离线
  a.LM.settings.init();
  await a.LM.settings.loadSettings();
  const cbs = a.element('gpuDetected').querySelectorAll('input[type=checkbox]');
  const ccc = cbs.find(c => c.value === 'GPU-ccc');
  assert.ok(ccc, '离线已保存 GPU 必须渲染（离线保留）');
  assert.equal(ccc.checked, true, '离线已保存 GPU 默认勾选（草稿权威）');
  assert.equal(String(a.element('gpuDeviceCount').textContent),
    '已检测 2 · 监控已选 3 张 · 其中 1 离线', '计数须报告离线张数');
  // 仅改主题保存——GPU-ccc 不得丢失（旧 bug：readGpuUuids 只读已渲染框 → 丢离线 UUID）
  await a.change('setTheme', 'light', 'change');
  await a.change('btnSaveSettings', '', 'click');
  const put = a.puts.at(-1);
  assert.deepEqual(put.gpu.device_uuids, ["GPU-aaa", "GPU-bbb", "GPU-ccc"],
    '仅改主题保存不得丢离线 GPU-ccc');
});

test('issue3-gpu-2: unchecking an offline GPU removes it from the saved selection', async () => {
  const a = mount('settings');
  a.store.gpu = { available: true, detected: GPU2 };
  a.store.config.gpu.device_uuids = ["GPU-aaa", "GPU-bbb", "GPU-ccc"];
  a.LM.settings.init();
  await a.LM.settings.loadSettings();
  const cbs = a.element('gpuDetected').querySelectorAll('input[type=checkbox]');
  const ccc = cbs.find(c => c.value === 'GPU-ccc');
  ccc.checked = false;
  for (const fn of ccc.handlers.change || []) fn({ target: ccc });
  await a.change('btnSaveSettings', '', 'click');
  const put = a.puts.at(-1);
  assert.deepEqual(put.gpu.device_uuids, ["GPU-aaa", "GPU-bbb"],
    '取消勾选离线 GPU 必须将其从选择移除（可移除）');
});

test('issue3-gpu-3: offline GPU auto-restores (checked) when it comes back online', async () => {
  const a = mount('settings');
  a.store.gpu = { available: true, detected: GPU2 };
  a.store.config.gpu.device_uuids = ["GPU-aaa", "GPU-bbb", "GPU-ccc"];
  a.LM.settings.init();
  await a.LM.settings.loadSettings();
  assert.equal(String(a.element('gpuDeviceCount').textContent),
    '已检测 2 · 监控已选 3 张 · 其中 1 离线');
  // GPU-ccc 重新上线——重新检测（btnGpuRescan→loadGpuDetected，无 settingsLoaded
  // 守卫；loadSettings 有 `if (settingsLoaded) return;` 二次调用不再重取）
  a.store.gpu = { available: true, detected: GPU2.concat([{ uuid: "GPU-ccc", index: 2, name: "RTX C" }]) };
  await a.change('btnGpuRescan', '', 'click');
  const cbs = a.element('gpuDetected').querySelectorAll('input[type=checkbox]');
  const ccc = cbs.find(c => c.value === 'GPU-ccc');
  assert.ok(ccc, 'GPU-ccc 上线后必须渲染');
  assert.equal(ccc.checked, true, 'GPU-ccc 上线自动恢复勾选（仍在选择草稿）');
  assert.equal(String(a.element('gpuDeviceCount').textContent),
    '已检测 3 · 监控已选 3 张', '全部在线后无离线后缀');
});

/* §12-R2（§3）：异步竞态——人为控制返回顺序（不依赖网络自然顺序） */
test('sec3-1: usage page range switch — late old response must not clobber (daily guard)', async () => {
  const a = mount('app');
  const deferred = [];
  a.LM.api.get = async (path) => {
    const u = new URL(path, 'http://localhost');
    a.calls.push(u);
    if (u.pathname === '/api/daily') return new Promise((res) => deferred.push({ u, res }));
    return {};
  };
  // 两次请求：seq=1（先发起）、seq=2（后发起）。先回 seq=2，再迟到回 seq=1
  // ——复现「30 天已切换，7 天响应后到」
  a.LM.app.refreshDailyNow();
  a.LM.app.refreshDailyNow();
  await tick();
  deferred[1].res({ days: [{ date: '2026-01-30' }], range: { start_date: '2026-01-01', end_date: '2026-01-30' } });
  await tick();
  deferred[0].res({ days: [{ date: '2026-01-24' }], range: { start_date: '2026-01-18', end_date: '2026-01-24' } });
  await tick();
  // 终态=第二次（30 天）——过期 7 天响应被守卫丢弃（无守卫会被覆盖回 01-24）
  assert.equal(a.LM.app._state.dailyRangeMeta.end_date, '2026-01-30',
    '迟到的旧响应不得覆盖新范围（dailyRangeMeta）');
});

test('sec3-2: system page range switch — late old response must not clobber (live guard)', async () => {
  const a = mount('system');
  const deferred = [];
  a.LM.api.get = async (path) => {
    const u = new URL(path, 'http://localhost');
    a.calls.push(u);
    if (u.pathname === '/api/system/live') return new Promise((res) => deferred.push({ u, res }));
    return {};
  };
  a.LM.system.refreshLive();
  a.LM.system.refreshLive();
  await tick();
  deferred[1].res({ points: [{ ts: 2, cpu: 2 }], summary: { tag: 'second' } });
  await tick();
  deferred[0].res({ points: [{ ts: 1, cpu: 1 }], summary: { tag: 'first' } });
  await tick();
  // getLive()=第二次 points——过期响应被守卫丢弃（无守卫会被覆盖回 ts:1）
  assert.deepEqual(a.LM.system.getLive(), [{ ts: 2, cpu: 2 }],
    '迟到的旧响应不得覆盖新范围数据（systemLive）');
  assert.equal(a.LM.system.getLiveSummary().tag, 'second');
});

test('sec3-3: usage summary — late old response must not clobber (summary guard)', async () => {
  const a = mount('app');
  const deferred = [];
  a.LM.api.get = async (path) => {
    const u = new URL(path, 'http://localhost');
    a.calls.push(u);
    if (u.pathname === '/api/usage-summary') return new Promise((res) => deferred.push({ u, res }));
    return {};
  };
  a.LM.app._refreshUsageSummaryNow();
  a.LM.app._refreshUsageSummaryNow();
  await tick();
  deferred[1].res({ total: 30, tag: 'second' });   // 新范围先回
  await tick();
  deferred[0].res({ total: 7, tag: 'first' });     // 旧范围迟到
  await tick();
  assert.equal(a.LM.app._state.usageSummary.tag, 'second', '迟到的旧响应不得覆盖新范围（usageSummary）');
});

test('sec3-4: GPU live — late old response must not clobber (gpu guard)', async () => {
  const a = mount('app');
  const deferred = [];
  a.LM.api.get = async (path) => {
    const u = new URL(path, 'http://localhost');
    a.calls.push(u);
    if (u.pathname === '/api/gpu/live') return new Promise((res) => deferred.push({ u, res }));
    return {};
  };
  a.LM.app._refreshGpuLiveNow();
  a.LM.app._refreshGpuLiveNow();
  await tick();
  deferred[1].res({ gpus: [{ uuid: 'G2' }], tag: 'second' });
  await tick();
  deferred[0].res({ gpus: [{ uuid: 'G1' }], tag: 'first' });
  await tick();
  assert.equal(a.LM.app._state.gpuLive.tag, 'second', '迟到的旧响应不得覆盖新范围（gpuLive）');
});

/* §12-R2（§4）：分析页筛选——统计条立即同步 + 全局生效筛选条 */
// buildReport 在 st.n>0 时访问 tokens/decode_tok_s 等子对象——测试 stats 需完整
const mkStats = (n) => ({
  n: n, profiles: [], tokens: { output: n, prompt: n }, cache_reuse_rate: 0.5,
  drafts: { rate: 0.3, coverage: 0.6, offered: n, accepted: 0 },
  decode_tok_s: { mean: 10, median: 10, p95: 20 },
  first_token_s: { mean: 1, median: 1, p95: 2 },
  queue_s: { mean: 0.1, median: 0.1, p95: 0.2 },
  hit_rate: { mean: 0.4 }, context_buckets: [], correlations: {},
  anomalies: { finish_counts: {}, zero_output: 0, zero_decode: 0, ttft_outliers_gt_10s: 0, non_stop_finish: 0 },
});
test('sec4-1: filter change syncs stats strip immediately (repro: table/report 140 but strip stuck 700)', async () => {
  const a = mount('perf');
  a.LM.api.get = async (path) => {
    const u = new URL(path, 'http://localhost');
    a.calls.push(u);
    if (u.pathname === '/api/perf/stats') {
      const n = u.searchParams.get('finish') === 'length' ? 140 : 700;
      return { server_id: 1, truncated: false, stats: mkStats(n) };
    }
    if (u.pathname === '/api/perf/requests') {
      const n = u.searchParams.get('finish') === 'length' ? 140 : 700;
      return { total: n, limit: 200, offset: 0, requests: [] };
    }
    if (u.pathname === '/api/perf/configs') return { configs: [] };
    return {};
  };
  a.LM.perf.show();
  await tick();
  const strip = () => a.element('perfStatsStrip').innerHTML;
  assert.ok(strip().includes('700'), '无筛选：样本数 700');
  await a.change('perfFinishFilter', 'length', 'change');
  await tick();
  // 旧 bug：统计条停留在 700，直到下次自动刷新；修复后立即 140
  assert.ok(strip().includes('140'), '筛选后统计条必须立即同步到 140（旧 bug：仍 700）');
});

test('sec4-2: active filter bar visible + one-click clear resets', async () => {
  const a = mount('perf');
  a.LM.api.get = async (path) => {
    const u = new URL(path, 'http://localhost');
    a.calls.push(u);
    if (u.pathname === '/api/perf/configs') return { configs: [] };
    if (u.pathname === '/api/perf/requests') return { total: 0, limit: 200, offset: 0, requests: [] };
    return { server_id: 1, truncated: false, stats: mkStats(10) };
  };
  a.LM.perf.show();
  await tick();
  assert.equal(a.element('perfFilterActive').hidden, true, '无筛选：筛选条隐藏');
  await a.change('perfFinishFilter', 'length', 'change');
  await tick();
  assert.equal(a.element('perfFilterActive').hidden, false, '有筛选：筛选条可见');
  assert.ok(a.element('perfFilterActiveText').textContent.includes('结束原因=length'),
    a.element('perfFilterActiveText').textContent);
  await a.change('perfFilterClear', '', 'click');
  await tick();
  assert.equal(a.element('perfFilterActive').hidden, true, '清除后筛选条隐藏');
  assert.equal(a.element('perfFinishFilter').value, '', '清除后控件值同步');
});

test('four pages of 700 records request consecutive offsets',async()=>{
  const a=mount('perf');
  a.LM.perf.show();
  await tick();
  for(let i=0;i<3;i++) await a.change('perfMoreBtn','','click');
  const offsets=a.calls.filter(u=>u.pathname==='/api/perf/requests').map(u=>Number(u.searchParams.get('offset')));
  assert.deepEqual(offsets,[0,200,400,600]);
  assert.equal(a.element('perfMoreBtn').hidden,true);
});

test('issue1: auto refresh must preserve the user-selected server-side sort',async()=>{
  const a=mount('perf');
  a.LM.perf.show();
  await tick();
  // 模拟列头点击（事件委托）：ev.target.closest('.perf-sort-th') → data-sort
  const th={getAttribute:k=>k==='data-sort'?'output_tokens':null};
  const ev={target:{closest:sel=>sel==='.perf-sort-th'?th:null}};
  for(const fn of a.element('perfRequestsWrap').handlers.click||[]) await fn(ev);
  await tick();
  const reqUrls=()=>a.calls.filter(u=>u.pathname==='/api/perf/requests');
  let q=reqUrls().at(-1).searchParams;
  assert.equal(q.get('sort'),'output_tokens');
  assert.equal(q.get('order'),'desc');
  assert.equal(a.LM.perf._state.requests[0].output_tokens,700,'排序点击后首行应为最大输出');
  // 自动刷新（loadRequestsLoaded 原位窗口重载）必须携带排序——旧实现丢
  // sort/order → 窗口重载把用户排序冲掉（回到 start_ts desc）
  await a.LM.perf.refreshAuto();
  await tick();
  q=reqUrls().at(-1).searchParams;
  assert.equal(q.get('sort'),'output_tokens','窗口重载必须携带用户排序');
  assert.equal(q.get('order'),'desc');
  assert.equal(a.LM.perf._state.requests[0].output_tokens,700,'自动刷新不得冲掉用户排序');
  assert.equal(a.LM.perf._state.requests.length,200,'首屏窗口仍为一页 limit');
});

test('issue1: window reload beyond the server cap must chunk, not silently drop rows',async()=>{
  const a=mount('perf');
  // 5400 条数据集（覆写 stub：cap 5000 + 回显 limit）
  const big=Array.from({length:5400},(_,i)=>({request_id:'b'+i,start_ts:1700000000-i*60,finish:'stop',output_tokens:i+1,profile_id:1,duration_s:2}));
  const realGet=a.LM.api.get.bind(a.LM.api);
  a.LM.api.get=async(path)=>{
    const u=new URL(path,'http://localhost');
    if(u.pathname==='/api/perf/requests'){
      a.calls.push(u);
      const from=Math.max(0,Number(u.searchParams.get('offset'))||0);
      const n=Math.max(1,Math.min(Number(u.searchParams.get('limit'))||500,5000));
      return {total:big.length,limit:n,offset:from,requests:big.slice(from,from+n)};
    }
    return realGet(path);
  };
  a.LM.perf.show();
  await tick();
  const st=a.LM.perf._state;
  // 模拟已加载 5200 条（26 页 × 200），聚焦窗口重载行为
  st.requests=big.slice(0,5200); st.offset=5200; st.total=5400;
  await a.LM.perf.refreshAuto();
  await tick();
  assert.equal(st.requests.length,5200,'窗口重载必须拿回全部已加载 5200 行（超 cap 5000 分块）');
  assert.equal(st.offset,5200,'offset==requests.length 不变量在重载后必须成立');
  assert.equal(new Set(st.requests.map(r=>r.request_id)).size,5200,'分块之间不得重复');
  assert.equal(st.requests[0].request_id,'b0');
  assert.equal(st.requests[5199].request_id,'b5199','旧 bug：b5000..b5199 被夹掉（单请求 limit=5200→5000）而 offset 仍 5200 → 下一页跳过 200 条');
  // 加载更多必须从 b5200 继续而不是跳过
  await a.change('perfMoreBtn','','click');
  await tick();
  assert.equal(st.requests.length,5400,'加载更多从 offset 5200 继续');
  assert.equal(new Set(st.requests.map(r=>r.request_id)).size,5400,'全量平铺：不重不漏');
});

test('issue1: continuous insertion must not duplicate or skip rows across pages',async()=>{
  const a=mount('perf');
  a.LM.perf.show();
  await tick();
  const st=a.LM.perf._state;
  assert.equal(st.requests.length,200,'首屏 = 一页');
  // 50 条新请求头部插入（start_ts 更新 → 默认排序下全体后移 50 位）
  for(let i=0;i<50;i++) a.items.unshift({request_id:'n'+i,start_ts:1700000100+i*60,finish:'stop',output_tokens:900+i,profile_id:1,duration_s:2});
  await a.change('perfMoreBtn','','click');
  await tick();
  const ids=st.requests.map(r=>r.request_id);
  assert.equal(new Set(ids).size,ids.length,'插入漂移不得产生重复行（追加时按 request_id 去重）');
  assert.equal(st.offset,ids.length,'offset==requests.length 不变量在漂移后保持');
  assert.equal(ids[0],'r0','第 1 页头部不变');
  assert.equal(ids[ids.length-1],'r349','第 2 页 = 服务端 slice(200,400) = r150..r349；重叠 r150..r199 去重后净增 150');
  // 下一轮自动刷新窗口重载必须把 50 条新行纳入窗口
  await a.LM.perf.refreshAuto();
  await tick();
  const ids2=st.requests.map(r=>r.request_id);
  assert.equal(ids2[0],'n49','窗口重载必须露出最新插入行');
  for(let i=0;i<50;i++) assert.ok(ids2.includes('n'+i),'新行 n'+i+' 必须进入窗口');
  assert.equal(new Set(ids2).size,ids2.length,'窗口重载同样去重');
  assert.equal(st.offset,ids2.length,'窗口重载后 offset 重建为已加载行数');
});

test('reversed date range starts at midnight on the earlier day',async()=>{
  const a=mount('perf');
  a.LM.perf.show();
  await tick();
  a.range('custom');
  await tick();
  await a.change('perfStart','2026-12-17');
  await a.change('perfEnd','2026-12-15');
  const q=a.calls.filter(u=>u.pathname==='/api/perf/stats').at(-1).searchParams;
  assert.equal(Number(q.get('start')),new Date(2026,11,15).getTime()/1000);
});

test('baseline profile selection changes the requested comparison',async()=>{
  const a=mount('perf');
  a.LM.perf.show();
  await tick();
  await a.change('perfProfileFilter','1');
  const ix=a.calls.length;
  await a.change('perfBaselineFilter','2');
  const args=a.calls.slice(ix).filter(u=>u.pathname==='/api/perf/stats').map(u=>u.searchParams);
  assert.ok(args.some(q=>['profile_id','baseline_id','baseline_profile_id'].some(k=>q.get(k)==='2')),
    'Selecting B must load B or request its statistics alongside A. If switching to local group comparison, test the actual B values instead.');
});

test('risk1: energy estimate integrates samples and gates on coverage/attribution',async()=>{
  const a=mount('perf');
  const ee=a.LM.perf._energyEstimate;
  assert.equal(typeof ee,'function','LM.perf._energyEstimate must be exported for testing');
  // 100W 恒定、60s 间隔、24h 窗口 → 步进积分 2.4 kWh（不是均值×窗口外推）
  const rows=[];
  for(let t=0;t<=86400;t+=60) rows.push({timestamp:1000+t,gpu_power:100});
  let r=ee(rows,86400,24000,'',[]);
  assert.ok(r.ok,'full-coverage telemetry must yield an estimate: '+JSON.stringify(r));
  assert.ok(Math.abs(r.kwh-2.4)<1e-9,'step integration over 24h at 100W = 2.4 kWh, got '+r.kwh);
  assert.ok(r.coverage>0.99,'coverage must be ~100%, got '+r.coverage);
  // 长间隙不跨隙外推：仅一对 300s 间隔样本 → 间隔不足
  const gapped=[{timestamp:0,gpu_power:100},{timestamp:300,gpu_power:100}];
  r=ee(gapped,86400,24000,'',[]);
  assert.equal(r.ok,false);
  assert.ok(r.reason.includes('间隔'),'gap-only samples must report insufficient intervals: '+r.reason);
  // 6h 覆盖 vs 7d 窗口 → 覆盖不足，不给比值
  const six=[];
  for(let t=0;t<=21600;t+=60) six.push({timestamp:1000+t,gpu_power:100});
  r=ee(six,7*86400,24000,'',[]);
  assert.equal(r.ok,false);
  assert.ok(r.reason.includes('覆盖'),'partial coverage must state coverage: '+r.reason);
  // 单档案未覆盖全部流量 → 整卡功耗无法归因，隐藏比值
  r=ee(rows,86400,24000,'1',[{profile_id:1,n:5},{profile_id:2,n:5}]);
  assert.equal(r.ok,false);
  assert.ok(r.reason.includes('归因'),'split-profile window must explain attribution: '+r.reason);
  // 窗口无输出 Token → 不估算
  r=ee(rows,86400,0,'',[]);
  assert.equal(r.ok,false);
});

test('risk2: failed stats keeps last-good values and surfaces the stale note',async()=>{
  const a=mount('perf');
  const realGet=a.LM.api.get.bind(a.LM.api);
  // buildReport 在 n>0 时会读全部无守卫字段——mock 必须给足形状
  const mkStats=n=>({n,tokens:{output:100,prompt:200,cached:0},cache_reuse_rate:0.1,
    drafts:{rate:0.2,coverage:0.3},decode_tok_s:{mean:9,median:9,p95:9},
    first_token_s:{mean:0.5,median:0.5,p95:0.5},queue_s:{mean:0,median:0},hit_rate:{mean:0.1},
    profiles:[],context_buckets:[],correlations:{},anomalies:{}});
  let statsMode='first';
  a.LM.api.get=async(path)=>{
    const u=new URL(path,'http://localhost');
    if(u.pathname==='/api/perf/stats'){
      if(statsMode==='fail'){const e=new Error('boom');e.name='ApiError';e.status=500;throw e;}
      return {stats:mkStats(statsMode==='first'?5:7)};
    }
    return realGet(path);
  };
  a.LM.perf.show();
  await tick();
  assert.equal(a.LM.perf._state.stats.n,5,'first load must populate stats');
  statsMode='fail';
  await a.LM.perf.refresh();
  await tick();
  const st=a.LM.perf._state;
  assert.equal(st.stats.n,5,'same-filter failure must retain last-good stats');
  assert.ok(st.failedDomains.stats,'stats domain must be marked failed');
  const note=a.element('perfStaleNote');
  assert.equal(note.hidden,false,'stale note must be visible');
  assert.ok(note.innerHTML.includes('统计'),'stale note must name the failed domain');
  statsMode='ok';
  await a.LM.perf.refresh();
  await tick();
  assert.equal(a.LM.perf._state.stats.n,7,'recovery must reload fresh stats');
  assert.equal(a.element('perfStaleNote').hidden,true,'stale note must clear after recovery');
});

test('risk2: total-failure cycle preserves rendered DOM and only updates the stale note',async()=>{
  const a=mount('perf');
  a.LM.perf.show();
  await tick();
  a.element('perfReport').innerHTML='PRESERVED-MARKER';
  a.LM.api.get=async()=>{const e=new Error('down');e.name='ApiError';e.status=500;throw e;};
  await a.LM.perf.refresh();
  await tick();
  const st=a.LM.perf._state;
  assert.equal(st.cycleOk,0,'fully failed cycle must report zero ok domains');
  assert.ok(Object.keys(st.failedDomains).length>=4,'all loader domains must be marked failed');
  assert.equal(a.element('perfReport').innerHTML,'PRESERVED-MARKER','total failure must not re-render report DOM');
  assert.equal(a.element('perfStaleNote').hidden,false,'stale note must be visible after total failure');
});

test('risk3: segmented disabled option ignores clicks and setDisabled re-enables',()=>{
  // 1.6 风险3：「按小时」仅「今天」范围可用——禁用档不参与选择
  const document={createElement(tag){return {tag,type:'',textContent:'',title:'',disabled:false,
    attrs:{},handlers:{},children:[],className:'',
    setAttribute(k,v){this.attrs[k]=v},
    addEventListener(t,fn){(this.handlers[t]||=[]).push(fn)},
    appendChild(c){this.children.push(c)},
    classList:{add(){},remove(){},toggle(){}}};},
    getElementById(){return null},querySelectorAll(){return[]},querySelector(){return null}};
  const LM={};
  vm.runInNewContext(fs.readFileSync('static/js/components.js','utf8'),{LM,window:{LM},document,console});
  const host=document.createElement('div');
  let picked=null;
  const seg=LM.ui.segmented(host,[
    {value:'day',label:'按天'},
    {value:'hour',label:'按小时',disabled:true,title:'仅「今天」范围可用'},
  ],'day',v=>{picked=v});
  const hourBtn=host.children[1];
  assert.equal(hourBtn.disabled,true,'hour option must start disabled');
  assert.equal(hourBtn.title,'仅「今天」范围可用','disabled option must explain the condition via title');
  hourBtn.handlers.click[0]();
  assert.equal(picked,null,'clicking a disabled option must not change selection');
  assert.equal(seg.get(),'day');
  seg.setDisabled('hour',false);
  assert.equal(hourBtn.disabled,false,'setDisabled must re-enable the option');
  hourBtn.handlers.click[0]();
  assert.equal(picked,'hour','re-enabled option must select normally');
  seg.setDisabled('hour',true);
  hourBtn.handlers.click[0]();
  assert.equal(picked,'hour','disabled option must keep the current selection');
});

test('perf analytics: view switching shows exactly one view',async()=>{
  const a=mount('perf');
  a.LM.perf.show();
  await tick(); await tick();
  assert.equal(a.element('perfViewCompare').hidden,false,'compare view must be the default');
  assert.equal(a.element('perfViewTimeline').hidden,true,'timeline view must start hidden');
  a.seg('perfViewSeg','timeline');
  assert.equal(a.element('perfViewTimeline').hidden,false,'timeline view must show after switching');
  assert.equal(a.element('perfViewCompare').hidden,true,'compare view must hide after switching');
  assert.equal(a.element('perfViewRequests').hidden,true);
  assert.equal(a.element('perfViewReport').hidden,true);
  a.seg('perfViewSeg','compare');
  assert.equal(a.element('perfViewCompare').hidden,false,'switching back must restore compare view');
});

test('perf analytics: stats strip mirrors the stats payload',async()=>{
  const a=mount('perf');
  const prof=(id,name)=>({profile_id:id,name:name,n:7,first_ts:1700000000,last_ts:1700000600,
    decode_tok_s:{mean:12.3,median:12.3,p95:13},first_token_s:{mean:1.2,median:1.2,p95:1.25},
    drafts:{rate:0.42,coverage:0.5},hit_rate:{mean:0.5},tokens:{output:35},cache_reuse_rate:0.6});
  a.LM.api.get=async(p)=>{
    const u=new URL(p,'http://localhost');
    if(u.pathname==='/api/perf/stats')return{stats:{n:7,profiles:[prof(1,'A'),prof(2,'B')],
      tokens:{output:70},cache_reuse_rate:0.6,drafts:{rate:0.42},
      decode_tok_s:{mean:12.3,median:12.3,p95:13},first_token_s:{mean:1.2,median:1.2,p95:1.25},
      queue_s:{mean:0.1,median:0.1},context_buckets:[],correlations:{},
      anomalies:{finish_counts:{stop:7},zero_output:0,zero_decode:0,ttft_outliers_gt_10s:0,non_stop_finish:0}}};
    if(u.pathname==='/api/perf/requests')return{total:7,requests:[{request_id:'x1',start_ts:1700000000,
      finish:'stop',output_tokens:5,profile_id:1,duration_s:2,prompt_tokens:10,prompt_new:4,
      cached_tokens:6,decode_tok_s:12,first_token_s:1.2,queue_s:0.1,drafts_offered:8,drafts_accepted:4,hit_rate:0.5}]};
    if(u.pathname==='/api/perf/configs')return{configs:[{id:1,name:'A',config:{spec:2}},{id:2,name:'B',config:{spec:4}}]};
    return{};
  };
  a.LM.perf.show();
  await tick(); await tick();
  const strip=a.element('perfStatsStrip').innerHTML;
  assert.ok(strip.includes('样本数'),'strip must label the sample count');
  assert.ok(strip.includes('>7<'),'strip must show the sample count from stats');
  assert.ok(strip.includes('12.3'),'strip must show the decode median');
  assert.ok(strip.includes('42.0%'),'strip must show the draft acceptance rate');
});

test('perf analytics: request row expands to detail and collapses back',async()=>{
  const a=mount('perf');
  a.LM.perf.show();
  await tick(); await tick();
  const wrap=a.element('perfRequestsWrap');
  assert.ok(wrap.innerHTML.includes('data-req-toggle'),'rows must carry an expansion toggle');
  assert.ok(!wrap.innerHTML.includes('perf-req-detail'),'detail row must start collapsed');
  a.LM.perf._toggleReq('r0');
  assert.ok(wrap.innerHTML.includes('perf-req-detail'),'detail row must appear after toggling');
  assert.ok(wrap.innerHTML.includes('新输入'),'detail must show new input tokens');
  assert.ok(wrap.innerHTML.includes('推理恢复'),'detail must show reasoning recovery');
  a.LM.perf._toggleReq('r0');
  assert.ok(!wrap.innerHTML.includes('perf-req-detail'),'toggling again must collapse the detail row');
});

test('perf analytics: report renders real tables and collapsible sections',()=>{
  const a=mount('perf');
  const md='# T\n\n## 摘要\n\n- x\n\n| 指标 | A |\n| --- | --- |\n| n | 1 |\n\n## 配置档案明细\n\n### A\n\n- 模型：m\n';
  const html=a.LM.perf._reportHtml(md);
  assert.ok(html.includes('<table'),'markdown tables must render as real <table>');
  assert.ok(html.includes('<thead>'),'tables must have a thead');
  assert.ok(html.includes('<details'),'long report sections must collapse');
  assert.ok(html.includes('配置档案明细'),'the collapsible summary must keep the section title');
  assert.ok(!html.includes('| --- |'),'separator rows must not leak into the HTML');
});

// 1.6 审查修复：formatAgo 统一阶梯——输出已自带"前"，调用方不得再拼接
{
  const LM={};
  vm.runInNewContext(fs.readFileSync('static/js/formatters.js','utf8'),
    {LM, window:{LM}, document:{getElementById:()=>null,querySelectorAll:()=>[]}, console});
  const F=LM.fmt;
  test('formatAgo ladder: 刚刚/秒/分/时/昨天/天/无可用数据',()=>{
    assert.equal(F.formatAgo(3),'刚刚');
    assert.equal(F.formatAgo(35),'35 秒前');
    assert.equal(F.formatAgo(24*60),'24 分钟前');
    assert.equal(F.formatAgo(2*3600),'2 小时前');
    assert.equal(F.formatAgo(86400),'昨天');
    assert.equal(F.formatAgo(172799),'昨天');
    assert.equal(F.formatAgo(172800),'2 天前');
    assert.equal(F.formatAgo(null),'无可用数据');
    assert.equal(F.formatAgo(undefined),'无可用数据');
  });
  test('formatAgo never doubles 前 and hours are integers',()=>{
    for(const v of [5,35,1500,7200,5400,9000,47*3600,86400,259200]){
      const s=F.formatAgo(v);
      assert.ok(!s.includes('前前'),'double 前: '+s);
    }
    assert.equal(F.formatAgo(5400),'2 小时前');   // 1.5h → 整数
    assert.equal(F.formatAgo(9000),'3 小时前');   // 2.5h → 整数
    assert.equal(F.formatAgo(60),'1 分钟前');     // 边界：60s 进分钟档
  });
}

// 1.6 阶段四：引擎 phase 中文化（_phaseLabel 纯函数导出；app.js 在
// document.readyState="loading" 下跳过 init，可安全挂载）
{
  const document = { readyState: 'loading', addEventListener() {},
    getElementById: () => null, querySelectorAll: () => [], querySelector: () => null };
  const LM = {};
  vm.runInNewContext(fs.readFileSync('static/js/app.js','utf8'),
    {LM, window:{LM}, document, console});
  const p = LM.app._phaseLabel;
  test('stage4 _phaseLabel maps engine phases to Chinese', () => {
    assert.equal(p({ phase: 'thinking', active: true }), '思考中');
    assert.equal(p({ phase: 'Generating', active: true }), '生成中');
    assert.equal(p({ phase: 'writing a tool call', active: true }), '工具调用');
    assert.equal(p({ phase: 'reading prompt', active: true }), '处理 Prompt');
    assert.equal(p({ phase: '', active: true, state: 'queued' }), '排队中');
  });
  test('stage4 _phaseLabel unknown phase falls back to state label', () => {
    assert.equal(p({ phase: 'weird-unknown-phase', active: true, state: 'generating' }), '生成中');
    assert.equal(p({ phase: 'weird', active: true, state: 'draining' }), '收尾中');
    assert.equal(p({ active: false, state: 'idle' }), '空闲');
  });
}

// 1.6 阶段四：双图 grid 间距 + 局部空态（源码静态断言）
test('stage4 dual chart spacing + local empty state', () => {
  const src = fs.readFileSync('static/js/charts.js','utf8');
  assert.ok(src.includes('height: "40%"'), 'grid0 height must be 40%');
  assert.ok(src.includes('top: "58%"'), 'grid1 top must be 58%');
  assert.ok(src.includes('graphic: _emptyTxt'), 'graphic must be wired');
  assert.ok(src.includes('该窗口无 Prompt 采样'), 'prompt empty placeholder');
  assert.ok(src.includes('该窗口无 Decode 采样'), 'decode empty placeholder');
});

// 问题2（1.6.0）：_gapBreaks 精确边界模式——vm 加载 charts.js（IIFE 末尾
// 挂 window.LM.charts；echarts 仅在 chart() 内按需引用，纯函数加载安全）
{
  const document = { readyState: 'loading', addEventListener() {},
    getElementById: () => null, querySelectorAll: () => [], querySelector: () => null };
  const LM = {};
  vm.runInNewContext(fs.readFileSync('static/js/charts.js','utf8'),
    {LM, window:{LM}, document, console});
  const gb = LM.charts._gapBreaks;
  const T0 = 1700000000;
  // bucket=6 × poll 2s → 段内间隔 12s；旧阈值 poll×3=6s 会全判为断点
  const pts = Array.from({length: 100}, (_, i) => ({timestamp: T0 + i * 12}));
  test('issue2: gapBreaks exported, heuristic mode preserved', () => {
    assert.equal(typeof gb, 'function', '_gapBreaks must be exported for tests');
    const b = gb(pts, 2);   // 旧签名/旧行为：12s > 6s → 99 个断点
    assert.equal(Object.keys(b).length, 99);
  });
  test('issue2: exact mode breaks only at true gap junctions', () => {
    const b = gb(pts, 2, [[T0 + 49 * 12, T0 + 50 * 12]], true);
    assert.deepEqual(Object.keys(b), ['50'], '仅 49/50 交界断线（降采样桶距不再假断）');
  });
  test('issue2: exact mode with empty gaps yields zero breaks', () => {
    const b = gb(pts, 2, [], true);
    assert.deepEqual(Object.keys(b), [], '降采样且无真实缺口 → 零断线');
  });
}

// 问题3（1.6.0）：时间范围切换异步竞态——createReqGuard 代次守卫（charts.js
// 纯函数语义）+ app.js refreshThroughput/refreshOvThroughput 接线断言（源码静态）
{
  const document = { readyState: 'loading', addEventListener() {},
    getElementById: () => null, querySelectorAll: () => [], querySelector: () => null };
  const LM = {};
  vm.runInNewContext(fs.readFileSync('static/js/charts.js','utf8'),
    {LM, window:{LM}, document, console});
  const makeGuard = LM.charts.createReqGuard;
  test('issue3: createReqGuard exported, out-of-order responses resolve to latest', () => {
    assert.equal(typeof makeGuard, 'function', 'createReqGuard must be exported for tests');
    const g = makeGuard();
    // 模拟快速切换 5→15→60：A/B/C 依次发出，响应到达顺序相反 C→B→A
    const a = g.next(), b = g.next(), c = g.next();
    const applied = [];
    [c, b, a].forEach(function (seq) { if (g.isCurrent(seq)) applied.push(seq); });
    assert.deepEqual(applied, [c], '仅最后请求可应用——先发出的乱序响应全部丢弃');
    // 新请求 D 发出后，A/B/C 全部过期
    const d = g.next();
    assert.equal(g.isCurrent(a), false);
    assert.equal(g.isCurrent(b), false);
    assert.equal(g.isCurrent(c), false);
    assert.equal(g.isCurrent(d), true);
  });
  test('issue3: guards are independent instances', () => {
    const g1 = makeGuard(), g2 = makeGuard();
    const s1 = g1.next();            // g1 有在途请求
    const t2 = g2.next(); g2.next(); // g2 又发出两次
    assert.equal(g1.isCurrent(s1), true, 'g2 的活动不会过期 g1 的在途请求');
    assert.equal(g2.isCurrent(t2), false, 'g2 自身新请求过期旧代次');
  });
}

test('issue3: throughput refresh wiring carries generation guard', () => {
  const src = fs.readFileSync('static/js/app.js','utf8');
  assert.ok(src.includes('createReqGuard'), 'app.js must create throughput req guards');
  const fnT = src.slice(src.indexOf('function refreshThroughput()'),
                        src.indexOf('function refreshOvThroughput()'));
  assert.ok(fnT.includes('isCurrent'), 'refreshThroughput must discard stale responses');
  assert.ok(fnT.includes('.next()'), 'refreshThroughput must capture a generation');
  const fnO = src.slice(src.indexOf('function refreshOvThroughput()'),
                        src.indexOf('function renderThroughputMeta'));
  assert.ok(fnO.includes('isCurrent'), 'refreshOvThroughput must discard stale responses');
  assert.ok(fnO.includes('.next()'), 'refreshOvThroughput must capture a generation');
});

// 问题4（1.6.0）：历史页交互轮询——soft 刷新保留已加载范围（gaps 40→20 /
// events 60→30 回缩）+ historyGen 仅在聚合发射时递增（2s 心跳不再过期
// 10s 聚合响应）+ custom 范围清除预设高亮残留
{
  const document = { readyState: 'loading', addEventListener() {},
    getElementById: () => null, querySelectorAll: () => [], querySelector: () => null };
  const LM = {};
  vm.runInNewContext(fs.readFileSync('static/js/app.js','utf8'),
    {LM, window:{LM}, document, console});
  const softLimit = LM.app._histSoftLimit;
  test('issue4+acceptance2: _histSoftLimit preserves loaded extent (no cap clamp)', () => {
    assert.equal(typeof softLimit, 'function', '_histSoftLimit must be exported for tests');
    assert.equal(softLimit(40, 20, 200), 40, 'gaps 已加载 40 → 保留 40（不回缩 20）');
    assert.equal(softLimit(60, 30, 100), 60, 'events 已加载 60 → 保留 60');
    assert.equal(softLimit(0, 20, 200), 20, '未加载 → 页大小');
    assert.equal(softLimit(250, 20, 200), 250, '已加载 250 → 保留 250（验收②：不再截到单页上限——分块拉取承担）');
    assert.equal(softLimit(5, 20, 200), 20, '低于页大小 → 页大小');
  });
}

test('issue4: history polling wiring — preserve extent, gen guard, highlight clear', () => {
  const src = fs.readFileSync('static/js/app.js','utf8');
  assert.ok(!src.includes('historyRangeParams() + "&limit=20"'),
    'gaps 拉取不得硬编码 limit=20（soft 刷新须保留范围）');
  assert.ok(!src.includes('historyRangeParams() + "&limit=30"'),
    'events 拉取不得硬编码 limit=30');
  assert.ok(src.includes('_histSoftLimit(state.histGaps.length, 20, 200)'), 'gaps soft limit 接线');
  assert.ok(src.includes('_histSoftLimit(state.histEvents.length, 30, 100)'), 'events soft limit 接线');
  // historyGen 仅在聚合发射分支内递增（问题4：2s 心跳不再过期 10s 聚合响应）
  const fn = src.slice(src.indexOf('function applyHistoryRange'),
                       src.indexOf('function refreshHistoryNow'));
  const ifIdx = fn.indexOf('if (hard || state.histAggAt <= nowMs)');
  const genIdx = fn.indexOf('++state.historyGen');
  assert.ok(ifIdx > 0 && genIdx > ifIdx, 'historyGen 递增必须在聚合发射分支内');
  // soft 刷新不再收起「显示全部」展开态
  assert.ok(!fn.includes('if (!hard) state.histGapsShowAll = false;'),
    'soft 轮询不得收起 showAll（刷新不打断）');
  // custom 范围清除预设高亮残留（segmented .set 无匹配 → 全 aria-pressed=false）
  assert.ok(src.includes('rangeSeg.set("custom")'), 'custom apply 必须清除 seg 高亮');
});

// 验收②（1.6.0）：历史页深分页——soft 刷新分块重拉已加载范围
// （修复：采集缺口展开 220→自动刷新回缩 200、事件展开 120→回缩 100）
{
  const document = { readyState: 'loading', addEventListener() {},
    getElementById: () => null, querySelectorAll: () => [], querySelector: () => null };
  const LM = {};
  vm.runInNewContext(fs.readFileSync('static/js/app.js','utf8'),
    {LM, window:{LM}, document, console});
  const fetchChunks = LM.app._histFetchChunks;

  // 1200 条合成 gaps：cursor="start_id" 分页链（模拟服务端 le=200）
  const ALL = Array.from({ length: 1200 },
    (_, i) => ({ id: i + 1, start: 1700000000 + (1200 - i) * 60 }));
  function makeGet(failAt) {
    const calls = [];
    const get = (url) => {
      calls.push(url);
      const u = new URL("http://x" + url);
      const lim = parseInt(u.searchParams.get("limit"), 10);
      const cur = u.searchParams.get("cursor");
      const from = cur ? ALL.findIndex((g) => g.start + "_" + g.id === cur) + 1 : 0;
      const slice = ALL.slice(from, from + lim);
      const hasMore = from + lim < ALL.length;
      const next = slice.length
        ? slice[slice.length - 1].start + "_" + slice[slice.length - 1].id : null;
      const p = Promise.resolve(
        { gaps: slice, next_cursor: hasMore ? next : null, has_more: hasMore });
      return failAt && calls.length === failAt
        ? Promise.reject(new Error("injected")) : p;
    };
    return { get, calls };
  }
  const urlFor = (lim, cursor) =>
    "/api/history/gaps?limit=" + lim + (cursor ? "&cursor=" + encodeURIComponent(cursor) : "");
  const extract = (d) => d.gaps;
  const tick = () => new Promise((r) => setTimeout(r, 30));

  test('acceptance2: _histFetchChunks chains pages to full loaded depth (250=200+50)', async () => {
    assert.equal(typeof fetchChunks, 'function', '_histFetchChunks must be exported for tests');
    const { get, calls } = makeGet();
    let result = null;
    fetchChunks(() => true, 250, 200, null, urlFor, extract, (r) => { result = r; }, get);
    await tick();
    assert.ok(result && result.ok, 'done 必须以 ok 回调');
    assert.equal(result.items.length, 250, '已加载 250 → 分块重拉 250（200+50），不回缩 200');
    assert.equal(calls.length, 2, '恰两页（200+50）');
    assert.equal(result.items[249].id, 250, '顺序保持');
    assert.equal(result.hasMore, true, '服务端仍有更多 → hasMore 如实（显示更多续链）');
  });

  test('acceptance2: _histFetchChunks failure → ok=false（调用方保留旧列表）', async () => {
    const { get } = makeGet(2);   // 第 2 页失败
    let result = null;
    fetchChunks(() => true, 250, 200, null, urlFor, extract, (r) => { result = r; }, get);
    await tick();
    assert.ok(result, 'done 必须被调用');
    assert.equal(result.ok, false, '页失败 → ok=false');
    assert.equal(result.items.length, 200, '首页结果保留');
  });

  test('acceptance2: _histFetchChunks stale generation → done never called', async () => {
    const { get } = makeGet();
    let called = 0;
    fetchChunks(() => false, 250, 200, null, urlFor, extract, () => { called++; }, get);
    await tick();
    assert.equal(called, 0, '过期代次：不调 done（新代次接管 loading）');
  });

  test('acceptance2: wiring — soft refresh uses chunked refetch (gaps 200 / events 100)', () => {
    const src = fs.readFileSync('static/js/app.js','utf8');
    assert.ok(src.includes('_histFetchChunks(isCurrent, want, 200'), 'gaps soft 分块重拉接线');
    assert.ok(src.includes('_histFetchChunks(isCurrent, want, 100'), 'events soft 分块重拉接线');
    assert.ok(src.includes('_histFetchChunks(isCurrent, 20, 20, state.histGapsCursor'),
      'gaps append cursor 接线');
    assert.ok(src.includes('_histFetchChunks(isCurrent, 30, 30, state.histEventsCursor'),
      'events append cursor 接线');
    assert.ok(!src.includes('return Math.min(cap, n);'),
      '_histSoftLimit 不再截断到 cap');
  });
}

// 问题6（1.6.0）：Strata 活跃 Slot——perfActiveSlots 钉住 Slot 语义（/slots
// is_processing 计数 / 总 Slot 数，与 llama.cpp activeSlotStats 同口径）；
// slots 空显式 --（不再保留旧值）。四口径区分：活跃请求=perfProcessing
// （Telemetry work.active，含 Slot 外请求）、排队=perfQueued、
// Slot=perfActiveSlots、并发配置=stConcurrency（concurrency_serving/requested）。
{
  const document = { readyState: 'loading', addEventListener() {},
    getElementById: () => null, querySelectorAll: () => [], querySelector: () => null };
  const LM = {};
  vm.runInNewContext(fs.readFileSync('static/js/app.js','utf8'),
    {LM, window:{LM}, document, console});
  const slotStats = LM.app._strataActiveSlots;
  test('issue6: _strataActiveSlots counts is_processing slots, not live.running', () => {
    assert.equal(typeof slotStats, 'function', '_strataActiveSlots must be exported for tests');
    const d = { live: { running: 3, waiting: 1 },
                slots: [{id:0,is_processing:true},{id:1,is_processing:false},
                        {id:2,is_processing:true},{id:3,is_processing:false}] };
    assert.equal(slotStats(d), '2 / 4',
      'Slot 语义 = is_processing 计数 / 总数（live.running=3 不得混入）');
    assert.equal(slotStats({live:{running:2}, slots:[]}), null,
      'slots 空 = 无数据（调用方显 --，不保留旧值）');
    assert.equal(slotStats({}), null);
    assert.equal(slotStats(null), null);
    assert.equal(slotStats({slots:[{is_processing:true},{is_processing:true}]}), '2 / 2');
  });
}

test('issue6: renderStrataLive wiring — slot semantics KPI, empty shows --', () => {
  const src = fs.readFileSync('static/js/app.js','utf8');
  assert.ok(!src.includes('live.running + " / " + slotsCount'),
    '旧 bug 模式必须消失：Slot KPI 不得用 live.running（请求语义混入）');
  const fn = src.slice(src.indexOf('function renderStrataLive(d)'),
                       src.indexOf('function renderStrataSlots(d)'));
  assert.ok(fn.includes('_strataActiveSlots(d) || F.NA'),
    'renderStrataLive 必须接线 _strataActiveSlots + F.NA 空兜底');
  assert.ok(!fn.includes('var slotsCount'),
    'slotsCount 中间变量必须随旧模式移除');
});

// 二节/三节（1.6.0 发布前修复轮）：六项 UI 修复接线断言——CSS 守卫×3、
// GPU meta 固定槽位、吞吐图双 Y 轴、分析页详情默认选中。
test('sec2-3: CSS guards — host-dual unscoped rule, schema-banner [hidden], strip 140', () => {
  const css = fs.readFileSync('static/css/pages.css','utf8');
  assert.ok(css.includes('\n.host-dual {'),
    '系统概览条 .host-dual 必须有无作用域列规则（仅 .host-grid 作用域会漏 inline 断行）');
  assert.ok(css.includes('.schema-banner[hidden] { display: none; }'),
    'schema-banner display:flex 盖过 UA [hidden]——空 banner 守卫缺失（历史页空条）');
  assert.ok(css.includes('minmax(140px, 1fr)'),
    '统计条 minmax 必须 140px（1366 下 7 格一行，杜绝第 7 格孤行）');
});

test('sec2-3: GPU meta fixed slots — 5 rows always rendered, missing shows --', () => {
  const src = fs.readFileSync('static/js/app.js','utf8');
  assert.ok(!src.includes('if (metaRows.length) {'),
    '旧模式必须消失：meta 行条件整块隐藏（多卡同排错位根因）');
  assert.ok(src.includes('["风扇占空比", g.fan_percent != null'),
    'metaRows 必须为固定槽位数组（风扇占空比恒在位，缺失显 --）');
  assert.ok(src.includes('r[1] == null ? F.NA : r[1]'),
    '缺失值显 F.NA（dim --，不显 0）');
});

test('sec2-3: throughput chart dual Y axis — Decode left / Prompt right', () => {
  const src = fs.readFileSync('static/js/charts.js','utf8');
  const fn = src.slice(src.indexOf('function renderTpsChart'),
                       src.indexOf('function renderDualTpsChart'));
  assert.ok(fn.includes('yAxisIndex: yIdx || 0'),
    'series/scatter 工厂必须接受 yAxisIndex（双 Y 轴接线）');
  assert.ok(fn.includes('series("Decode TPS", "decode_tps", col.tpsDecode, 0)'),
    'Decode = 左轴（主通道）');
  assert.ok(fn.includes('series("Prompt TPS", "prompt_tps", col.tpsPrompt, 1)'),
    'Prompt = 右轴（数百~数千不再压扁 Decode）');
  assert.ok(fn.includes('splitLine: { show: false }'),
    '右轴不重复绘制网格线（仅左轴）');
});

test('sec2-3: analytics detail panel default selection — loadConfigs falls back', () => {
  const src = fs.readFileSync('static/js/perf.js','utf8');
  assert.ok(src.includes('state.detailId = state.configs[0].id'),
    '首载后详情面板必须默认选中首条档案（占位文案不得是最终态）');
  assert.ok(src.includes('x.id === state.detailId'),
    '用户选择优先（detailId 有效时不覆盖）');
});

// ---------- 1.6.0 RC 二节：请求身份统一 + 加载状态所有权 ----------

test('RC2: reqIdentity prefers stable DB id and separates cross-instance same request_id', () => {
  const a = mount('perf');
  const ri = a.LM.perf._reqIdentity;
  assert.equal(typeof ri, 'function', 'LM.perf._reqIdentity must be exported for RC2 tests');
  const r1 = { id: 11, server_id: 's1', instance_id: 'i1', request_id: 'shared-req' };
  const r2 = { id: 22, server_id: 's2', instance_id: 'i2', request_id: 'shared-req' };
  assert.notEqual(ri(r1), ri(r2), '两实例同 request_id 必须身份不同');
  assert.equal(ri(r1), ri({ id: 11, server_id: 'other', instance_id: 'x', request_id: 'zzz' }),
    '稳定主键 id 优先于任何字段组合');
  const f1 = { server_id: 's1', instance_id: 'i1', request_id: 'x' };
  const f2 = { server_id: 's2', instance_id: 'i2', request_id: 'x' };
  assert.notEqual(ri(f1), ri(f2), '无主键回退身份必须含 server+instance');
  assert.equal(ri(f1), ri({ server_id: 's1', instance_id: 'i1', request_id: 'x', id: null }));
  assert.equal(typeof ri({ start_ts: 5, profile_id: 6, output_tokens: 7 }), 'string',
    '缺 request_id 回退旧组合');
});

test('RC2: dedupeById keeps 10k cross-instance rows and still merges true duplicates', () => {
  const a = mount('perf');
  const dd = a.LM.perf._dedupeById;
  assert.equal(typeof dd, 'function', 'LM.perf._dedupeById must be exported for RC2 tests');
  const rows = [];
  for (const sid of ['s1', 's2']) {
    for (let i = 0; i < 200; i++) {
      rows.push({ id: rows.length + 1, server_id: sid, instance_id: 'i', request_id: 'dup' });
    }
  }
  assert.equal(dd(rows).length, 400,
    '跨实例同 request_id 不得被去重（旧实现按 request_id 丢一半）');
  const big = [];
  for (let i = 0; i < 10000; i++) {
    big.push({ id: i + 1, server_id: 's' + (i % 2), instance_id: 'i', request_id: 'x' + (i % 5000) });
  }
  assert.equal(dd(big).length, 10000, '10000 条唯一主键行必须全部存活');
  assert.equal(dd([rows[0], rows[0], rows[1]]).length, 2, '真重复（同 id）仍合并');
});

test('RC2: refreshAuto during load-more must not wedge moreLoading forever', async () => {
  const a = mount('perf');
  a.LM.perf.show();
  await tick();
  let releaseMore = null;
  const realGet = a.LM.api.get.bind(a.LM.api);
  a.LM.api.get = (path) => {
    const u = new URL(path, 'http://localhost');
    if (u.pathname === '/api/perf/requests' && Number(u.searchParams.get('offset') || 0) > 0 && !releaseMore) {
      return new Promise((res) => { releaseMore = () => res(realGet(path)); });
    }
    return realGet(path);
  };
  const moreP = (async () => { await a.change('perfMoreBtn', '', 'click'); })();
  await tick();
  assert.equal(a.LM.perf._state.moreLoading, true, '加载更多应在途');
  await a.LM.perf.refreshAuto();   // bump reqSeq；窗口重载完成
  await tick();
  releaseMore();                    // 迟到的 load-more 以过期 reqSeq 落地
  await moreP;
  await tick();
  assert.equal(a.LM.perf._state.moreLoading, false,
    'moreLoading 必须由自身代次复位——reqSeq 被 refreshAuto 抢跑不得卡死');
  await a.change('perfMoreBtn', '', 'click');
  await tick();
  assert.ok(a.LM.perf._state.requests.length > 200,
    'refreshAuto 交错后加载更多必须恢复工作');
});

test('RC2: user range switch during initial load is not swallowed', async () => {
  const a = mount('perf');
  const held = [];
  const realGet = a.LM.api.get.bind(a.LM.api);
  a.LM.api.get = (path) => {
    const u = new URL(path, 'http://localhost');
    if (u.pathname === '/api/perf/requests') {
      return new Promise((res) => held.push(() => res(realGet(path))));
    }
    return realGet(path);
  };
  a.LM.perf.show();
  await tick();
  assert.equal(held.length, 1, '首次请求加载应在途');
  a.range('30d');                    // 加载期间用户切范围
  await tick();
  assert.equal(held.length, 2,
    '范围切换必须发出自己的请求，而不是被 state.loading 吞掉');
  for (const release of held) release();   // 乱序落地：旧响应先到
  await tick(); await tick();
  assert.equal(a.LM.perf._state.range, '30d');
  assert.equal(a.LM.perf._state.loading, 0, 'loading 计数必须归零');
});

test('RC2: wiring — moreSeq generation, counter loading, unified identity', () => {
  const src = fs.readFileSync('static/js/perf.js','utf8');
  assert.ok(/moreSeq:\s*0/.test(src), 'state 必须拥有 moreSeq 代次计数');
  assert.ok(!/function refresh\(\) \{\s*\n\s*if \(state\.loading\) return/.test(src),
    'refresh 不得在 state.loading 时直接 return（用户操作被吞）');
  assert.ok(/function reqKey\(r\) \{[\s\S]{0,300}?reqIdentity/.test(src),
    'reqKey 必须委托统一 reqIdentity');
  assert.ok(/function dedupeById\(rows\) \{[\s\S]{0,400}?reqIdentity/.test(src),
    'dedupeById 必须按 reqIdentity 去重');
});

// ---------- 1.6.0 RC 三节：混合节奏缺口语义统一（降采样/非降采样） ----------
{
  const document = { readyState: 'loading', addEventListener() {},
    getElementById: () => null, querySelectorAll: () => [], querySelector: () => null };
  const LM = {};
  vm.runInNewContext(fs.readFileSync('static/js/charts.js','utf8'),
    {LM, window:{LM}, document, console});
  const gb = LM.charts._gapBreaks;
  const T0 = 1700000000;
  // 混合节奏：130 点×10s（旧启发式 poll×3=6s → 129 处全判断连——任务书
  // 「120×10s+600×2s 误判 120 处断连」的前端侧根因）
  const pts = Array.from({length: 130}, (_, i) => ({timestamp: T0 + i * 10}));
  test('RC3: exact mode whenever backend gaps provided (passthrough unified)', () => {
    const b = gb(pts, 2, [], false);
    assert.deepEqual(Object.keys(b), [],
      'gaps=[]（直通路径真实识别结果）必须走精确模式——启发式不得误判混合节奏');
  });
  test('RC3: exact mode with junction pair, downsampled flag irrelevant', () => {
    const b = gb(pts, 2, [[T0 + 100, T0 + 110]], false);
    assert.deepEqual(Object.keys(b), ['11'], '仅后端返回的边界对断线（与 downsampled 标志无关）');
  });
  test('RC3: legacy path without gaps key keeps interval heuristic', () => {
    const b = gb(pts, 2);
    assert.equal(Object.keys(b).length, 129, '/api/live 等无 gaps 键路径：启发式保留（向后兼容）');
  });
}

// 验收③（1.6.0）：分析页剩余竞态——loadEvents 代次守卫
// （复现：7 天请求发出后切 30 天，30d 先回、7d 后回 → 时间线被 7d 覆盖）
test('acceptance3: loadEvents generation guard — out-of-order responses keep newest timeline', async () => {
  const a = mount('perf');
  const s = a.LM.perf._state;
  a.LM.perf.show();                       // bind() 注册 perfRange seg + 首刷（原 stub 即回）
  await tick(); await tick();
  const held = [];
  a.LM.api.get = (path) => new Promise((res, rej) => held.push({ path: String(path), res, rej }));
  a.range('7d');                          // 刷新 #1：loadEvents(7d) 在途
  await tick();
  a.range('30d');                         // 刷新 #2：loadEvents(30d) 在途
  await tick();
  const evs = held.filter((h) => h.path.includes('/api/perf/config-events'));
  assert.equal(evs.length, 2, '两代 loadEvents 在途');
  const pay = (tag) => ({ events: [{ id: tag === '7d' ? 1 : 2, tag }], baseline: { tag } });
  evs[1].res(pay('30d'));                 // 30d 先回
  await tick();
  assert.equal(s.events[0].tag, '30d');
  assert.equal(s.eventsBaseline.tag, '30d');
  evs[0].res(pay('7d'));                  // 7d 后回——过期，应丢弃
  await tick();
  assert.equal(s.events[0].tag, '30d', '过期 7d 响应不得覆盖 30d 时间线');
  assert.equal(s.eventsBaseline.tag, '30d', '基线同响应一致（不会出现 30d 时间线+7d 基线）');
});

test('acceptance3: stale loadEvents failure does not poison failedDomains', async () => {
  const a = mount('perf');
  const s = a.LM.perf._state;
  a.LM.perf.show();
  await tick(); await tick();
  const held = [];
  a.LM.api.get = (path) => new Promise((res, rej) => held.push({ path: String(path), res, rej }));
  a.range('7d');
  await tick();
  a.range('30d');
  await tick();
  const evs = held.filter((h) => h.path.includes('/api/perf/config-events'));
  evs[1].res({ events: [{ id: 2, tag: '30d' }], baseline: null });
  await tick();
  evs[0].rej(new Error('stale 7d failed'));   // 过期失败
  await tick();
  assert.ok(!s.failedDomains.events, '过期失败不得 markFailed（新代次已成功）');
  assert.equal(s.events[0].tag, '30d');
});

test('acceptance3: wiring — eventsSeq guard + range-independent loaders unchanged', () => {
  const src = fs.readFileSync('static/js/perf.js', 'utf8');
  assert.ok(src.includes('eventsSeq: 0'), 'state 必须有 eventsSeq');
  assert.ok(src.includes('var token = ++state.eventsSeq;'), 'loadEvents 必须捕获代次');
  assert.ok((src.match(/token !== state\.eventsSeq/g) || []).length >= 2,
    'then/catch 双路都要代次检查');
  // 范围无关加载器（无范围参数）——无需守卫（核查结论，防回归误加）
  assert.ok(src.includes('"/api/perf/configs"'), 'loadConfigs 无范围参数');
  assert.ok(src.includes('/api/strata/hardware-trend?minutes=1440'), 'loadHardware 固定 24h 无范围参数');
});

test('acceptance12-5: Slot 字段规范化接线——前端统一读顶层字段', () => {
  const app = fs.readFileSync('static/js/app.js', 'utf8');
  const sys = fs.readFileSync('static/js/system.js', 'utf8');
  assert.ok(!app.includes('s.next_token.n_decoded'),
    'app.js 不得再读嵌套 next_token.n_decoded（§12-⑤ 统一顶层）');
  assert.ok(!sys.includes('s.next_token.n_decoded'),
    'system.js 不得再读嵌套 next_token.n_decoded');
  assert.ok(app.includes('if (s.n_decoded != null) seq += s.n_decoded;'),
    'app.js renderCurrentSequence 必须读规范化顶层 n_decoded');
  assert.ok(sys.includes('if (s.n_decoded != null) seq += s.n_decoded;'),
    'system.js _slotContextCell 必须读规范化顶层 n_decoded');
  assert.ok(sys.includes('active && s.n_decoded != null ? F.formatTokenCount(s.n_decoded)'),
    'system.js 已生成 Token 单元格必须读规范化顶层字段');
  assert.ok(sys.includes('active && s.n_remain != null && s.n_remain >= 0'),
    'system.js 剩余生成预算单元格必须读规范化顶层 n_remain');
  const srv = fs.readFileSync('server.py', 'utf8');
  assert.ok(srv.includes('def _slot_field('), 'server.py 必须导出 _slot_field 纯函数');
  assert.ok(srv.includes('entry["n_decoded"] = _slot_field(s, "n_decoded")'),
    '/api/llama/slots 载荷必须保证顶层规范化字段');
});

test('acceptance12-1: Token 单位统一 1024 进位——formatTokenCount 对照表', () => {
  const vm = require('node:vm');
  const win = {};
  win.window = win; // formatters.js IIFE 引用裸 LM——window 必须就是 vm 全局对象
  vm.runInNewContext(fs.readFileSync('static/js/formatters.js', 'utf8'), win);
  const fmt = win.LM.fmt;
  const table = [
    [999, '999'], [1023, '1023'], [1024, '1K'], [1536, '1.5K'], [4096, '4K'],
    [8192, '8K'], [32768, '32K'], [65536, '64K'], [98304, '96K'],
    [128000, '125K'], [131072, '128K'], [262144, '256K'], [524288, '512K'],
    [1048575, '1023.99K'], [1048576, '1M'], [2097152, '2M'],
    [1073741824, '1G'], [1099511627776, '1T'],
  ];
  for (const [input, expected] of table) {
    assert.equal(fmt.formatTokenCount(input), expected,
      `${input} → ${expected}`);
  }
  assert.equal(fmt.formatTokenCount(null), '--');
  assert.equal(fmt.formatTokenCount(0), '0');
  assert.equal(fmt.formatTokenCount(-1536), '-1.5K');
  assert.equal(fmt.formatTokenCountFull(8324129), '8,324,129');
});

test('acceptance12-6: 上下文百分比与预警级别统一纯函数', () => {
  const vm = require('node:vm');
  const win = {};
  win.window = win;
  vm.runInNewContext(fs.readFileSync('static/js/formatters.js', 'utf8'), win);
  const fmt = win.LM.fmt;
  // 百分比：全整数除法、上限 100、非法 → NA
  assert.equal(fmt.ctxPercent(32768, 1048576), 3.125);
  assert.equal(fmt.ctxPercent(0, 1048576), 0, '真实 0 → 0（不是 --）');
  assert.equal(fmt.ctxPercent(1048576, 1048576), 100);
  assert.equal(fmt.ctxPercent(2000000, 1048576), 100, '超上限钳 100');
  assert.equal(fmt.ctxPercent(100, 0), '--');
  assert.equal(fmt.ctxPercent(100, null), '--');
  assert.equal(fmt.ctxPercent(null, 100), '--');
  // 级别：≥95 crit / ≥85 warn / 其余 ok——阈值边界钉扎
  assert.equal(fmt.ctxLevel(84.99), 'ok');
  assert.equal(fmt.ctxLevel(85), 'warn');
  assert.equal(fmt.ctxLevel(94.99), 'warn');
  assert.equal(fmt.ctxLevel(95), 'crit');
  assert.equal(fmt.ctxLevel('--'), 'ok', 'NA 不标色');
  // 接线：概览与 Slot 表都用统一纯函数，无内联残留
  const app = fs.readFileSync('static/js/app.js', 'utf8');
  const sys = fs.readFileSync('static/js/system.js', 'utf8');
  assert.ok(app.includes('F.ctxPercent(maxSeq, ctxMax)'),
    'app.js 概览必须用 ctxPercent');
  assert.ok(sys.includes('F.ctxPercent(seq, ctx)'),
    'system.js Slot 表必须用 ctxPercent');
  assert.ok(!app.includes('Math.min(100, maxSeq / ctxMax'),
    'app.js 不得保留内联 pct 计算');
  assert.ok(!sys.includes('Math.min(100, seq / ctx'),
    'system.js 不得保留内联 pct 计算');
});

// ================= §12 复核轮 ③④：上下文显示/同 Slot/实际渲染 =================

function mountApp() {
  const controls = new Map();
  const element = id => {
    if (id === 'serverConnStatus') return null;
    if (!controls.has(id)) {
      const el = {
        id, value:'', textContent:'', innerHTML:'', dataset:{}, hidden:false, checked:false,
        handlers: {}, querySelectorAll(){return []}, closest(){return null},
        style: { setProperty(k, v) { this[k] = v; } },
        addEventListener(type,fn){(this.handlers[type] ||= []).push(fn)},
      };
      const cls = new Set();
      el._cls = cls;
      el.classList = {
        add(...xs){xs.forEach(x=>cls.add(x));},
        remove(...xs){xs.forEach(x=>cls.delete(x));},
        toggle(x, on){
          if (on === undefined) { if (cls.has(x)) cls.delete(x); else cls.add(x); }
          else if (on) cls.add(x); else cls.delete(x);
        },
        contains(x){return cls.has(x);},
      };
      controls.set(id, el);
    }
    return controls.get(id);
  };
  // app.js 加载期引用多命名空间（icons.brand/nav.initCompact/…）——
  // Proxy 兜底：任意属性返回 noop 函数；fmt 由 formatters.js 先行注入。
  const proxyNS = () => new Proxy({}, {get: function () { return function () { return undefined; }; }});
  const apiStub = new Proxy({async get(){return {}}, async post(){return {}}}, {
    get(target, prop) {
      if (prop in target) return target[prop];
      return function () { return undefined; };   // isLocal 等加载期引用兜底
    },
  });
  // app.js 加载期引用难以穷举（icons.brand/nav.initCompact/api.isLocal/
  // X.register/…）——LM 本身也是 Proxy：未知命名空间给 noop 函数 Proxy。
  // §12-R2（§3）：charts 必须带真 createReqGuard——proxyNS 对任意方法返回
  // undefined，代次守卫 _guard.next() 会崩；渲染函数仍 noop Proxy 兜底。
  const chartsNS = new Proxy({
    createReqGuard() { let cur = 0; return { next(){ return ++cur; }, isCurrent(s){ return s === cur; } }; },
  }, { get: function (t, p) { if (p in t) return t[p]; return function () { return undefined; }; } });
  const LMBase = {fmt:{}, ui: proxyNS(), nav: proxyNS(), charts: chartsNS,
                  icons: proxyNS(), api: apiStub};
  const LM = new Proxy(LMBase, {
    get(target, prop) {
      if (prop in target) return target[prop];
      return proxyNS();
    },
  });
  const docEl = () => ({style:{setProperty(){}}, classList:{add(){},remove(){},toggle(){},contains(){return false}},
                        appendChild(){}, setAttribute(){}, addEventListener(){}, dataset:{}, remove(){}});
  const document = {getElementById:element, querySelectorAll(){return []}, querySelector(){return null},
                    addEventListener(){}, createElement(){return docEl();},
                    documentElement:docEl(),
                    body:{appendChild(){}, classList:{add(){},remove(){},toggle(){}}}};
  const window = {LM, addEventListener(){}, matchMedia(){return {matches:false, addEventListener(){}, removeEventListener(){}}},
                  devicePixelRatio:1, location:{hash:'', search:''}};
  const ctx = {LM, window, document, console, setTimeout, clearTimeout, setInterval, clearInterval};
  vm.createContext(ctx);
  vm.runInNewContext(fs.readFileSync('static/js/formatters.js','utf8'), ctx);
  vm.runInNewContext(fs.readFileSync('static/js/app.js','utf8'), ctx);
  return {LM, element};
}

test('sec12-③: formatCtxPct floor display', () => {
  const a = mount('formatters');
  const f = a.LM.fmt;
  assert.equal(f.formatCtxPct(1048575, 1048576), '99.99%');
  assert.equal(f.formatCtxPct(1048576, 1048576), '100%');
  assert.equal(f.formatCtxPct(2097152, 1048576), '100%');
  assert.equal(f.formatCtxPct(524288, 1048576), '50%');
  assert.equal(f.formatCtxPct(131072, 1048576), '12.5%');
  assert.equal(f.formatCtxPct(0, 1048576), '0%');
  assert.equal(f.formatCtxPct(null, 1048576), '--');
  assert.equal(f.formatCtxPct(100, 0), '--');
  assert.equal(f.formatCtxPct(100, -5), '--');
});

test('sec12-④: _slotMaxSeq same-slot numerator/denominator', () => {
  const a = mountApp();
  const m = a.LM.app._slotMaxSeq;
  const idleFirst = [
    {id:0, is_processing:false, n_ctx:4096},
    {id:1, is_processing:true, n_ctx:1048576, n_prompt_tokens:4096, n_decoded:126976},
  ];
  const r = m(idleFirst);
  assert.equal(r.seq, 131072);
  assert.equal(r.ctx, 1048576, '分母取最大序列的同 Slot（空闲 Slot 首位不污染）');
  const r2 = m([idleFirst[1], idleFirst[0]]);
  assert.equal(r2.ctx, 1048576, '顺序变化不影响');
  assert.equal(m([{id:0, is_processing:false, n_ctx:4096}]), null);
  const r3 = m([{id:0, is_processing:true, n_prompt_tokens:10}]);
  assert.equal(r3.seq, 10);
  assert.equal(r3.ctx, null, '缺 n_ctx → null（不伪造）');
  const r4 = m([
    {id:0, is_processing:true, n_ctx:4096, n_prompt_tokens:4096},
    {id:1, is_processing:true, n_ctx:1048576, n_prompt_tokens:131072},
  ]);
  assert.equal(r4.seq, 131072);
  assert.equal(r4.ctx, 1048576);
});

test('sec12-③: renderCurrentSequence actual rendering', () => {
  const a = mountApp();
  const app = a.LM.app;
  app._setCtxTestState('llamacpp', {slots: [
    {id:0, is_processing:false, n_ctx:4096},
    {id:1, is_processing:true, n_ctx:1048576, n_prompt_tokens:4096, n_decoded:126976},
  ]});
  app._renderCurrentSequence();
  assert.equal(a.element('rtCurrentSeq').textContent, '128K');
  const hint = a.element('rtCurrentCtxHint').textContent;
  assert.ok(hint.includes('128K / 1M'), hint);
  assert.ok(hint.includes('12.5%'), hint);
  const bar = a.element('rtCurrentCtxBar');
  assert.equal(bar.style['--ctx-pct'], '12.50%');
  assert.ok(!bar._cls.has('warn') && !bar._cls.has('crit'));
  // 接近满载：1048575 → 99.99%（非 100.0%）+ crit 颜色
  app._setCtxTestState('llamacpp', {slots: [
    {id:0, is_processing:true, n_ctx:1048576, n_prompt_tokens:1048575},
  ]});
  app._renderCurrentSequence();
  const hint2 = a.element('rtCurrentCtxHint').textContent;
  assert.ok(hint2.includes('99.99%'), hint2);
  assert.ok(!hint2.includes('100.0%'), hint2);
  assert.ok(bar._cls.has('crit'), '≥95 → crit');
  // 全空闲 → 空闲
  app._setCtxTestState('llamacpp', {slots: [{id:0, is_processing:false, n_ctx:4096}]});
  app._renderCurrentSequence();
  assert.equal(a.element('rtCurrentSeq').textContent, '空闲');
});

test('sec12-③: _ovContextView overview view', () => {
  const a = mountApp();
  const v = a.LM.app._ovContextView;
  const near = v({display:'usage', used:1048575, limit:1048576});
  assert.ok(near.pctText.includes('99.99%'), JSON.stringify(near));
  assert.ok(near.title.includes('1048575'), near.title);
  assert.equal(near.dataLevel, 'high');
  const full = v({display:'usage', used:1048576, limit:1048576});
  assert.ok(full.pctText.includes('100%'));
  const busy = v({display:'busy', busy_slots:2, total_slots:4});
  assert.ok(busy.text.includes('2 / 4'), busy.text);
  assert.equal(v(null).text, '--');
});

test('sec12-③: _slotContextCell floor display', () => {
  const a = mount('system');
  // system.js :21 `var F = LM.fmt` 为引用——补装真实 formatters 即可见
  Object.assign(a.LM.fmt, mount('formatters').LM.fmt);
  const cell = a.LM.system._slotContextCell;
  const html = cell({is_processing:true, n_prompt_tokens:1048575, n_decoded:0, n_ctx:1048576});
  assert.ok(html.includes('99.99%'), html);
  assert.ok(!html.includes('100.0%'), html);
  assert.ok(cell({is_processing:false, n_ctx:4096}).includes('--'));
});

test('sec12: wiring — no independent pct / 70-90 thresholds', () => {
  const app = fs.readFileSync('static/js/app.js','utf8');
  assert.ok(!/Math\.min\(100, \(cc\.used \/ cc\.limit\)/.test(app),
    'ovCurrentContext 独立 pct 必须移除');
  assert.ok(!/pct >= 90 \? "high" : pct >= 70/.test(app),
    '70/90 阈值必须统一为 ctxLevel 85/95');
  assert.ok(app.includes('_slotMaxSeq(slots)'),
    'renderCurrentSequence 必须用 _slotMaxSeq');
  const sys = fs.readFileSync('static/js/system.js','utf8');
  assert.ok(sys.includes('formatCtxPct(seq, ctx)'),
    '_slotContextCell 必须用 formatCtxPct');
});

test('sec12-⑤: ctxPctFloor floor numeric (bar/text unified, no 100% illusion)', () => {
  const f = mount('formatters').LM.fmt;
  assert.equal(f.ctxPctFloor(1048575, 1048576), 99.99, '未达上限 floor 到 99.99（非 100）');
  assert.equal(f.ctxPctFloor(1048576, 1048576), 100, '仅 used>=limit 才 100');
  assert.equal(f.ctxPctFloor(2097152, 1048576), 100);
  assert.equal(f.ctxPctFloor(524288, 1048576), 50);
  assert.equal(f.ctxPctFloor(0, 1048576), 0);
  assert.equal(f.ctxPctFloor(null, 1048576), '--');
  assert.equal(f.ctxPctFloor(100, 0), '--');
  assert.equal(f.ctxPctFloor(100, -5), '--');
  // formatCtxPct 与 ctxPctFloor 同源（文本/进度条不再分裂）
  assert.equal(f.formatCtxPct(1048575, 1048576), f.ctxPctFloor(1048575, 1048576) + '%');
});

test('sec12-⑤: _slotMaxSeq both-missing→unknown / idle→null / partial', () => {
  const m = mountApp().LM.app._slotMaxSeq;
  const unk = m([{id:0, is_processing:true, n_ctx:1048576}]);
  assert.equal(unk.seq, null);
  assert.equal(unk.unknown, true, '活跃但 Prompt/Decoded 同缺 → unknown（区别于空闲）');
  assert.equal(m([{id:0, is_processing:false, n_ctx:4096}]), null, '全空闲 → null（空闲）');
  const part = m([{id:0, is_processing:true, n_ctx:1048576, n_prompt_tokens:524288}]);
  assert.equal(part.seq, 524288);
  assert.equal(part.partial, true, '仅 n_prompt 在场 → partial');
  assert.equal(part.unknown, false);
  const mix = m([
    {id:0, is_processing:true, n_ctx:1048576},
    {id:1, is_processing:true, n_ctx:4096, n_prompt_tokens:2048, n_decoded:0},
  ]);
  assert.equal(mix.seq, 2048, '同缺 Slot 被跳过，不拖入 0 拉低 max');
  assert.equal(mix.ctx, 4096);
});

test('sec12-⑤: renderCurrentSequence six states + floor bar', () => {
  const a = mountApp();
  const app = a.LM.app;
  const bar = () => a.element('rtCurrentCtxBar');
  // 真实 0：活跃 n_prompt=0 n_decoded=0 n_ctx>0 → 条可见 + 0.00%（非空闲/未知）
  app._setCtxTestState('llamacpp', {slots: [
    {id:0, is_processing:true, n_ctx:1048576, n_prompt_tokens:0, n_decoded:0}]});
  app._renderCurrentSequence();
  const zeroTxt = a.element('rtCurrentSeq').textContent;
  assert.ok(zeroTxt !== '空闲' && zeroTxt !== '--', '真实 0 区别于空闲/未知: ' + zeroTxt);
  assert.equal(bar().hidden, false);
  assert.equal(bar().style['--ctx-pct'], '0.00%');
  // 未知：活跃但 Prompt/Decoded 同缺 → -- + dim + 条隐藏
  app._setCtxTestState('llamacpp', {slots: [{id:0, is_processing:true, n_ctx:1048576}]});
  app._renderCurrentSequence();
  assert.equal(a.element('rtCurrentSeq').textContent, '--');
  assert.ok(a.element('rtCurrentSeq')._cls.has('dim'));
  assert.equal(bar().hidden, true);
  // 部分：仅 n_prompt → 已知部分 + title 标注
  app._setCtxTestState('llamacpp', {slots: [
    {id:0, is_processing:true, n_ctx:1048576, n_prompt_tokens:524288}]});
  app._renderCurrentSequence();
  assert.ok(a.element('rtCurrentCtxHint').textContent.includes('50%'));
  assert.ok(a.element('rtCurrentSeq').title.includes('部分字段缺失'));
  // 满载：used>=limit → 100% + --ctx-pct 100.00% + crit
  app._setCtxTestState('llamacpp', {slots: [
    {id:0, is_processing:true, n_ctx:1048576, n_prompt_tokens:1048576, n_decoded:0}]});
  app._renderCurrentSequence();
  assert.ok(a.element('rtCurrentCtxHint').textContent.includes('100%'));
  assert.equal(bar().style['--ctx-pct'], '100.00%');
  assert.ok(bar()._cls.has('crit'));
  // n_ctx<=0 → 不显示 0/0，条隐藏
  app._setCtxTestState('llamacpp', {slots: [
    {id:0, is_processing:true, n_ctx:0, n_prompt_tokens:100, n_decoded:0}]});
  app._renderCurrentSequence();
  assert.equal(bar().hidden, true);
  assert.ok(!a.element('rtCurrentCtxHint').textContent.includes('/'));
  // 有效→上限缺失：清除上轮进度条/Tooltip/颜色
  app._setCtxTestState('llamacpp', {slots: [
    {id:0, is_processing:true, n_ctx:1048576, n_prompt_tokens:524288, n_decoded:0}]});
  app._renderCurrentSequence();
  assert.equal(bar().hidden, false);
  app._setCtxTestState('llamacpp', {slots: [
    {id:0, is_processing:true, n_prompt_tokens:524288, n_decoded:0}]});
  app._renderCurrentSequence();
  assert.equal(bar().hidden, true, '上限缺失 → 清除进度条');
  assert.equal(a.element('rtCurrentSeq').title, '', '上限缺失 → 清除 Tooltip');
  assert.ok(!bar()._cls.has('warn') && !bar()._cls.has('crit'), '清除颜色');
});

test('sec12-⑤: _ovContextView barWidth floor (not 100.0%)', () => {
  const v = mountApp().LM.app._ovContextView;
  assert.equal(v({display:'usage', used:1048575, limit:1048576}).barWidth, '99.99%');
  assert.equal(v({display:'usage', used:1048576, limit:1048576}).barWidth, '100%');
  assert.equal(v({display:'usage', used:524288, limit:1048576}).barWidth, '50%');
  assert.equal(v({display:'usage', used:0, limit:1048576}).barWidth, '0%');
});
