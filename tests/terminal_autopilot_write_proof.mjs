// Execute the real Lab handler and API wrapper with a held synthetic reply.
import assert from "node:assert/strict";
import fs from "node:fs";
import vm from "node:vm";

const source = fs.readFileSync(new URL("../tradebot/static/terminal.js", import.meta.url), "utf8");
const apiSource = source.slice(source.indexOf("async function api("), source.indexOf("function toast("));
// Include the actual setting snapshot declaration when PR #67 is present.
const configSource = source.match(/const AUTOPILOT_START_CONFIG_FIELDS = Object\.freeze\(\[[\s\S]*?\]\);/)?.[0] ?? "";
const writeSource = source.slice(source.indexOf('$("autopilotToggle").onclick = '),
  source.indexOf("const LAB_REPORT_TIMEOUT_MS"));

for (const scenario of ["old-403", "old-success", "old-timeout", "same-403", "same-success", "same-timeout"]) {
  if (process.argv[2] && scenario !== process.argv[2]) continue;
  const toasts = [], gates = [], reads = [], requests = [];
  let resolve, reject;
  const held = new Promise((a,b) => { resolve = a; reject = b; });
  const ids = Object.fromEntries(["autopilotToggle","autopilotConfirm","autopilotCancel"].map(id => [id, {}]));
  const tg = {initData: "fixture-original-proof"};
  const sheet = {open:false, contains: button => button === ids.autopilotConfirm,
    close() { this.open = false; }};
  ids.sheet = sheet;
  const ctx = vm.createContext({
    Date, performance, AbortController, AbortSignal, JSON, setTimeout, clearTimeout,
    $: id => ids[id], sheet, tg, autopilotView: 0, terminalLocked: false,
    autopilotStatus: {paper_control:true, enabled:false, scan_top:8,
      max_positions:2, max_orders_per_day:6, min_turnover_musd:50, max_spread_bps:8},
    autopilotStatusProof: tg.initData, autopilotStopProof: null,
    autopilotSaving: false, AUTOPILOT_START_CONSENT_MAX_AGE_MS: 30_000,
    AUTOPILOT_WRITE_TIMEOUT_MS: 20_000,
    autopilotControlIntent: () => "start", autopilotStartBlocked: () => false,
    modal() { sheet.open = true; },
    toast: text => toasts.push(text),
    gate(text) { gates.push(text); ctx.terminalLocked = true; },
    submit: (_button, fn) => fn(() => sheet.open),
    showAutopilotSaving() {}, abortAutopilotRead() {}, renderAutopilotDetails() {},
    updateAutopilotToggle() {}, updateAutopilotAvailability() {},
    loadAutopilotStatus(manual) { reads.push([tg.initData, manual]); },
    fetch(path, options) { requests.push([path, options]); return held; },
  });
  vm.runInContext(configSource + "\n" + apiSource + writeSource, ctx);
  ids.autopilotToggle.onclick();
  const completion = ids.autopilotConfirm.onclick({currentTarget: ids.autopilotConfirm});
  assert.equal(requests.length, 1);
  assert.equal(requests[0][0], "/api/autopilot");
  assert.equal(requests[0][1].method, "POST");
  assert.equal(requests[0][1].headers["X-Init-Data"], "fixture-original-proof");
  if (scenario.startsWith("old")) {
    sheet.close();  // the renewed visit has already dismissed the previous sheet
    tg.initData = "fixture-renewed-proof";
  }
  if (scenario.endsWith("timeout")) reject(Error("synthetic disconnect"));
  else {
    const denied = scenario.endsWith("403");
    resolve({ok: !denied, status: denied ? 403 : 200,
      json: async () => denied ? {error:"fixture denial"} : {paper_control:true, enabled:true}});
  }
  await completion;
  if (scenario.startsWith("old")) {
    assert.equal(gates.length, 0, scenario + ": old reply closed current terminal");
    assert.equal(toasts.length, 0, scenario + ": old reply shown as current");
  } else {
    assert.equal(gates.length, scenario.endsWith("403") ? 1 : 0, scenario);
    assert.equal(toasts.length, 1, scenario);
    assert.match(toasts[0], scenario.endsWith("success") ? /Фоновый запуск не подтверждён/ : /Проверьте статус/);
  }
  assert.equal(ctx.autopilotSaving, false, scenario);
  assert.equal(requests.length, 1, scenario + ": a write was repeated");
  assert.deepEqual(reads, [[tg.initData, true]], scenario + ": missing current read-only reconciliation");
}
console.log("6 held replies checked; no network requested");
