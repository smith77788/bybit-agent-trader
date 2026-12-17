import assert from 'node:assert/strict';
import fs from 'node:fs';
import vm from 'node:vm';

const src = fs.readFileSync(new URL('../tradebot/static/terminal.js', import.meta.url), 'utf8');
const code = src.slice(src.indexOf('const AUTOPILOT_TICK_OUTCOMES'), src.indexOf('const autopilotNumber'));

// A worker can report "disabled" even while the saved toggle is on.
// Do not attribute that historical result to one particular setting.
{
  const ctx = vm.createContext({line:(label,value)=>label+': '+value,date:()=> '12:00'});
  vm.runInContext(code,ctx);
  const show = vm.runInContext('autopilotTickLine',ctx);
  const disabled = {outcome:'disabled',started_at:10,finished_at:11,candidates:0,checked:0};
  for (const enabled of [true,false]) {
    const receipt = show({enabled,last_tick:disabled});
    assert.match(receipt,/Проход пропущен: рынок не проверялся/);
    assert.doesNotMatch(receipt,/Настройка выключена/);
  }
  assert.match(show({enabled:true,last_tick:{...disabled,outcome:'risk_paused'}}),/Пауза по риску/);
  assert.match(show({enabled:true,last_tick:{...disabled,checked:3}}),/Нет подтверждённой записи/);
}
