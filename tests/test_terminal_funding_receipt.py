"""Funding read receipts must match the producer before rendering market facts."""
import pathlib
import shutil
import subprocess
import unittest


class FundingReceiptTests(unittest.TestCase):
    def test_real_desk_read_with_synthetic_receipts(self):
        node = shutil.which('node')
        if not node:
            self.skipTest('Node unavailable')
        root = pathlib.Path(__file__).resolve().parents[1]
        script = r'''
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const source = fs.readFileSync('tradebot/static/desk.js', 'utf8');
const block = source.slice(source.indexOf('async function loadFunding('), source.indexOf('function askReview('));
const pair = 'BTCUSDT';
const good = {symbol:pair,time:2000,rates:[{ts:1000,rate:0},{ts:2000,rate:-0.0001}]};
function fixture(receipts){
  const button = {};
  const target = {innerHTML:'',isConnected:true,querySelector:()=>button};
  const requests=[];
  const ctx=vm.createContext({
    $:()=>target, tg:{initData:'proof-a'}, terminalLocked:false, deskVersion:1,symbol:pair,
    empty:s=>'<p>'+s+'</p>',esc:s=>String(s),date:t=>'date:'+t,
    num:(v,d)=>Number(v).toFixed(d),tone:()=>'',line:(k,v)=>k+': '+v,
    api:async(path,body,options)=>{
      assert.equal(path,'funding?symbol=BTCUSDT');assert.equal(body,undefined);
      assert.equal(options.current(),true);requests.push(path);
      const next=receipts.shift();return typeof next==='function'?next():next;
    }
  });
  vm.runInContext(block,ctx);
  return {ctx,target,button,requests,read:()=>ctx.loadFunding(pair,1)};
}
(async()=>{
  const bad=[{...good,symbol:'ETHUSDT'}, {...good,rates:[{ts:1000,rate:'missing'}]},
    {...good,rates:[]}, {...good,rates:[{ts:1000,rate:0},{ts:1000,rate:0}]},
    {...good,rates:[{ts:2001,rate:0}]}, {...good,rates:[{ts:1000,rate:1e308}]}];
  for(const receipt of bad){
    const f=fixture([receipt,good]);await f.read();
    assert.match(f.target.innerHTML,/Повторить/);
    assert.doesNotMatch(f.target.innerHTML,/Фандинг Bybit|Загружаю ставки|NaN|Infinity/);
    await f.button.onclick();
    assert.match(f.target.innerHTML,/Фандинг Bybit/);
    assert.match(f.target.innerHTML,/Шорты заплатили лонгам/);
    assert.equal(f.requests.length,2);
  }
  const oldRetry=fixture([{...good,symbol:'ETHUSDT'},good]);await oldRetry.read();
  oldRetry.ctx.tg.initData='proof-b';await oldRetry.button.onclick();assert.equal(oldRetry.requests.length,1);
  const zero=fixture([{...good,rates:[{ts:1000,rate:0}]}]);await zero.read();
  assert.match(zero.target.innerHTML,/Нулевое начисление/);assert.equal(zero.requests.length,1);
  let release;
  const pending=new Promise(resolve=>release=resolve);
  const stale=fixture([()=>pending]);const waiting=stale.read();
  stale.ctx.tg.initData='proof-b';stale.target.innerHTML='Новый экран';release(good);await waiting;
  assert.equal(stale.target.innerHTML,'Новый экран');assert.equal(stale.requests.length,1);
})().catch(e=>{console.error(e);process.exitCode=1;});
'''
        result = subprocess.run([node, '-e', script], cwd=root, capture_output=True, text=True, timeout=15)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_mounted_desk_funding_read_on_mobile_and_desktop(self):
        """Actual Desk DOM/CSS/JS, with only the transport and shell mocked."""
        import asyncio
        import os
        try:
            from playwright.async_api import async_playwright, expect
        except ImportError:
            if os.environ.get('CI'):
                raise
            self.skipTest('Playwright unavailable')
        chrome = os.environ.get('CHROME_BIN') or shutil.which('chromium')
        if not chrome:
            self.skipTest('Chromium unavailable')
        root = pathlib.Path(__file__).resolve().parents[1] / 'tradebot' / 'static'
        terminal = (root / 'terminal.js').read_text()
        helpers = terminal[:terminal.index('const modes =')]
        desk = (root / 'desk.js').read_text()
        html = (root / 'index.html').read_text().split('<section id="desk"', 1)[1].split('</section>', 1)[0]
        html = '<section id="desk"' + html.replace(' hidden>', '>', 1) + '</section>'
        fixture = r'''
let symbol='BTCUSDT', terminalLocked=false;
const pair=s=>esc(s), reads=[];
const good={symbol,time:2000,rates:[{ts:1000,rate:0},{ts:2000,rate:-.0001}]};
const bad=[{...good,symbol:'ETHUSDT'}, {...good,rates:[{ts:1000,rate:'missing'}]},
  {...good,rates:[]}, {...good,rates:[{ts:1000,rate:0},{ts:1000,rate:0}]},
  {...good,rates:[{ts:2001,rate:0}]}, {...good,rates:[{ts:1000,rate:1e308}]}];
let nextFunding, hold=false, release;
async function api(path,body,options){
  if(body!==undefined||!options.current())throw Error('unexpected fixture action');
  reads.push(path);
  if(path==='desk?symbol=BTCUSDT')return {symbol,interval:'15',time:1,verdict:'NO-GO',idea:null,
    reasons:['Synthetic read only'],bid_share:.5,ema50:1,ema200:2,change:0,levels:12,
    bid_value:1,ask_value:1,spread:1,rsi:50,atr:1,regime:'fixture',regime_reason:'fixture',closed:1,
    review_enabled:false};
  if(path!=='funding?symbol=BTCUSDT')throw Error('unexpected fixture path');
  if(hold)return new Promise(resolve=>{release=resolve;});
  return nextFunding;
}
'''
        async def run():
            async with async_playwright() as pw:
                browser = await pw.chromium.launch(executable_path=chrome)
                try:
                    for width in (320, 390, 430, 1280):
                        with self.subTest(width=width):
                            page = await browser.new_page(viewport={'width': width, 'height': 844},
                                                          is_mobile=width < 950, has_touch=width < 950)
                            errors = []
                            page.on('pageerror', lambda e: errors.append(str(e)))
                            await page.route('**/*', lambda route: route.abort())
                            await page.set_content('<meta name="viewport" content="width=device-width,initial-scale=1"><main>' + html + '</main>')
                            await page.add_style_tag(content=(root / 'terminal.css').read_text())
                            await page.add_script_tag(content="window.Telegram={WebApp:{initData:'synthetic-proof-a'}};"+helpers+fixture+desk)
                            funding = page.locator('#fundingHistory')
                            async def press(locator):
                                await (locator.tap() if width < 950 else locator.click())
                            try:
                                for i in range(6):
                                    await page.evaluate('async i=>{nextFunding=bad[i];await loadDesk();}', i)
                                    before = await page.evaluate('reads.length')
                                    await press(page.locator('#fundingButton'))
                                    await expect(funding.get_by_role('button', name='Повторить')).to_be_visible(timeout=1200)
                                    await expect(funding).not_to_contain_text('Загружаю ставки')
                                    await expect(funding).not_to_contain_text('Фандинг Bybit')
                                    self.assertEqual(before+1, await page.evaluate('reads.length'))
                                    await page.evaluate('nextFunding=good')
                                    await press(funding.get_by_role('button', name='Повторить'))
                                    await expect(funding).to_contain_text('Шорты заплатили лонгам')
                                    await expect(funding).to_contain_text('-0.0100%')
                                    await expect(funding.get_by_text('Начисления · 2')).to_be_visible()
                                    self.assertEqual(before+2, await page.evaluate('reads.length'))
                                await page.evaluate('async()=>{nextFunding={...good,rates:[{ts:1000,rate:0}]};await loadDesk();}')
                                await press(page.locator('#fundingButton'))
                                await expect(funding).to_contain_text('Нулевое начисление')
                                await page.evaluate('async()=>{nextFunding=bad[0];await loadDesk();}')
                                await press(page.locator('#fundingButton'))
                                retry = funding.get_by_role('button', name='Повторить')
                                await expect(retry).to_be_visible()
                                before = await page.evaluate('reads.length')
                                await page.evaluate("Telegram.WebApp.initData='synthetic-proof-b'")
                                await press(retry)
                                self.assertEqual(before, await page.evaluate('reads.length'))
                                await page.evaluate('async()=>{hold=true;await loadDesk();}')
                                await press(page.locator('#fundingButton'))
                                await expect(funding).to_contain_text('Загружаю ставки')
                                await page.evaluate("async()=>{Telegram.WebApp.initData='synthetic-proof-c';document.getElementById('fundingHistory').textContent='Новый экран';release(good);await new Promise(requestAnimationFrame);}")
                                await expect(funding).to_have_text('Новый экран')
                                self.assertFalse(errors)
                                self.assertTrue(await page.evaluate('document.documentElement.scrollWidth<=innerWidth'))
                                self.assertTrue(await page.evaluate("reads.every(x=>x==='desk?symbol=BTCUSDT'||x==='funding?symbol=BTCUSDT')"))
                            finally:
                                await page.close()
                finally:
                    await browser.close()
        asyncio.run(run())
