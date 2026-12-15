import assert from 'node:assert/strict';
import fs from 'node:fs';
import vm from 'node:vm';

const src = fs.readFileSync(new URL('../tradebot/static/terminal.js', import.meta.url), 'utf8');
const code = src.slice(src.indexOf('const AUTOPILOT_READ_TIMEOUT_MS'), src.indexOf('$("autopilotRefresh").onclick'));
for (const scenario of ['proof-changed', 'same-proof']) {
  const requests = [];
  const dom = new Map();
  function node() {
    return { textContent: '', hidden: true, disabled: false, innerHTML: '',
      replaceChildren() { this.textContent = ''; this.innerHTML = ''; },
      querySelector() { return null; }, querySelectorAll() { return []; } };
  }
  const $ = id => { if (!dom.has(id)) dom.set(id,node()); return dom.get(id); };
  const tg = {initData: 'fixture-a'};
  const ctx = vm.createContext({$, tg, account:{mode:'paper'}, stateError:null,
    lastState:Date.now(), tab:'lab', sheet:{open:false}, Date, Intl, AbortController,
    setTimeout, clearTimeout, document:{hidden:false,createElement:node},
    line:(label,value)=>label+value, facts:()=>'', esc:String,
    api(_endpoint, _body, opt) {
      return new Promise(resolve=>requests.push({resolve, proof:tg.initData, ...opt}));
    },
  });
  vm.runInContext(code,ctx);
  const start = vm.runInContext('loadAutopilotStatus',ctx);
  const confirmed = {paper_control:true,enabled:true,scan_top:4,orders_today:0,max_orders_per_day:2};
  const first = start();
  requests[0].resolve(confirmed);
  await first;
  assert.equal($('autopilotRules').hidden,false);
  const old = start();
  assert.equal(requests.length,2);
  if (scenario==='proof-changed') tg.initData='fixture-b';
  const fresh = start();
  try {
    assert.equal(requests.length, scenario==='same-proof' ? 2 : 3);
    assert.equal(requests[1].signal.aborted, scenario==='proof-changed');
    assert.equal($('autopilotRules').hidden, scenario==='proof-changed');
    if (scenario==='proof-changed') {
      assert.equal(requests[2].proof,'fixture-b');
      assert.equal($('autopilotToggle').hidden,true);
      assert.equal($('autopilotData').innerHTML,'');
      requests[1].resolve(confirmed);
      await old;
      assert.equal($('autopilotRefresh').disabled,true);
    }
  } finally {
    for (const r of requests) r.resolve(confirmed);
    await Promise.all([old,fresh]);
  }
  assert.equal($('autopilotRules').hidden,false);
  console.log(scenario);
}
