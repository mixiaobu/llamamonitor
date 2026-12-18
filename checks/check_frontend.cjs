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
  const element = id => {
    if (id === 'serverConnStatus') return null;
    if (!controls.has(id)) controls.set(id, {
      id, value:'', textContent:'', innerHTML:'', dataset:{}, hidden:false, checked:false,
      handlers: {}, querySelectorAll(){return []}, closest(){return null},
      classList:{add(){},remove(){},toggle(){}},style:{},
      addEventListener(type,fn){(this.handlers[type] ||= []).push(fn)}
    });
    return controls.get(id);
  };
  let choose;
  const LM = {fmt:{},ui:{segmented(el,values,init,fn){choose=fn}},api:{
    async get(path) {
      const u = new URL(path,'http://localhost');
      const q = u.searchParams;
      calls.push(u);
      if (u.pathname === '/api/perf/requests') {
        const from = Number(q.get('offset')), n = Number(q.get('limit'));
        return {total:items.length,requests:items.slice(from,from+n)};
      }
      if (u.pathname === '/api/perf/configs') return {configs:[
        {id:1,name:'A',config:{spec:2}},{id:2,name:'B',config:{spec:4}}
      ]};
      return {};
    }
  }};
  const document = {getElementById:element,querySelectorAll(){return []},querySelector(){return null}};
  vm.runInNewContext(fs.readFileSync('static/js/'+file+'.js','utf8'),{LM,window:{LM},document,console});
  async function change(id,value,type='change') {
    const target = element(id);
    target.value=value;
    for (const fn of target.handlers[type]||[]) await fn({target});
    await tick();
  }
  return {LM,calls,element,range:v=>choose(v),change};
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

test('four pages of 700 records request consecutive offsets',async()=>{
  const a=mount('perf');
  a.LM.perf.show();
  await tick();
  for(let i=0;i<3;i++) await a.change('perfMoreBtn','','click');
  const offsets=a.calls.filter(u=>u.pathname==='/api/perf/requests').map(u=>Number(u.searchParams.get('offset')));
  assert.deepEqual(offsets,[0,200,400,600]);
  assert.equal(a.element('perfMoreBtn').hidden,true);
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
