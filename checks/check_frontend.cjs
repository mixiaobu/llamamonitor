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
