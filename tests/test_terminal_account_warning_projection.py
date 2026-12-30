"""Account warning text must never present a previous proof's snapshot."""
import asyncio
import json
import os
from urllib.parse import urlsplit

import pytest
from aiohttp.test_utils import TestServer
from playwright.async_api import async_playwright, expect

from test_terminal import header, terminal_app


@pytest.mark.asyncio
@pytest.mark.parametrize("width", [320,390,430,1280])
async def test_warning_text_retires_previous_account_without_touching_controls(tmp_path,width):
    app, engine, _ = terminal_app(tmp_path)
    proof_a, proof_b=(header(uid)["X-Init-Data"] for uid in (42,43))
    waiting, release=asyncio.Event(),asyncio.Event()
    reads,writes,errors=[],[],[]
    next_b="failure"
    stopped=width in (390,1280)
    a_reason="FIXTURE_A_HALTED" if stopped else "FIXTURE_A_PAUSED"
    async with TestServer(app) as server,async_playwright() as driver:
        base=str(server.make_url("/"))
        browser=await driver.chromium.launch(executable_path=os.environ["CHROME_BIN"])
        try:
            page=await browser.new_page(viewport={"width":width,"height":844},
                                        is_mobile=width<950,has_touch=width<950)
            page.on("pageerror",lambda e:errors.append(str(e)))
            await page.add_init_script("""(() => {
                const every=setInterval.bind(window);
                window.setInterval=(fn,ms,...args)=>{
                    if(ms===2000&&fn.name==='refresh'){window.fixtureRefresh=fn;return 0;}
                    return every(fn,ms,...args);
                };
            })()""")
            async def route(r):
                req=r.request;path=urlsplit(req.url)
                if path.netloc=="telegram.org":
                    return await r.fulfill(content_type="application/javascript",body=
                        "window.Telegram={WebApp:{ready(){},expand(){},initData:"+json.dumps(proof_a)+"}}")
                if not req.url.startswith(base): return await r.abort()
                if req.method!="GET":
                    writes.append(path.path);return await r.abort()
                if path.path.endswith(("/ui-home/bridge.js","/ui-trade/bridge.js")):
                    return await r.fulfill(content_type="application/javascript",body="/* fallback fixture */")
                if path.path!="/api/state": return await r.continue_()
                proof=req.headers["x-init-data"];assert proof in (proof_a,proof_b)
                reads.append(proof)
                response=await r.fetch();assert response.ok
                body=await response.json();assert body["mode"]=="paper"
                if proof==proof_a:
                    body.update(account_error="FIXTURE_A_ERROR",paused="" if stopped else a_reason,
                                halted=a_reason if stopped else None)
                elif next_b=="failure":
                    waiting.set();await release.wait()
                    return await r.fulfill(status=503,json={"error":"FIXTURE_B_UNAVAILABLE"})
                elif next_b=="warn":
                    body.update(account_error="",paused="FIXTURE_B_PAUSED",halted=False)
                else:
                    body.update(account_error="",paused="",halted=False)
                return await r.fulfill(json=body)
            await page.route("**/*",route);await page.goto(base)
            await expect(page.locator("#gate")).to_be_hidden()
            banner=page.locator("#warning")
            await expect(banner).to_contain_text("FIXTURE_A_ERROR")
            await expect(banner).to_contain_text(a_reason)
            # A same-proof state refresh must retain legitimate text.
            await page.evaluate("loadState()")
            await expect(banner).to_contain_text(a_reason)
            await page.evaluate("fixtureRefresh()")  # tick 0 normal state poll
            await page.wait_for_function("accountRequest===null")
            before=len(reads)
            await page.evaluate("proof=>{Telegram.WebApp.initData=proof;fixtureRefresh();}",proof_b)
            # Tick 1 observes proof before scheduled state poll; purely text
            # retirement must not issue a new GET on this tick.
            await expect(banner).not_to_contain_text("FIXTURE_A_ERROR",timeout=900)
            await expect(banner).not_to_contain_text(a_reason,timeout=900)
            await expect(banner).to_contain_text("Данные счёта")
            assert len(reads)==before and not waiting.is_set()
            await page.evaluate("() => {window.pendingState=loadState();}")
            await asyncio.wait_for(waiting.wait(),5)
            await expect(banner).not_to_contain_text("FIXTURE_A")
            release.set();await page.evaluate("window.pendingState")
            await expect(banner).not_to_contain_text("FIXTURE_A")
            await expect(banner).to_contain_text("Данные счёта")
            # Existing account/market control admission code is not changed.
            await expect(page.locator('[data-order="Buy"]')).to_be_disabled()
            next_b="warn";await page.evaluate("loadState()")
            await expect(banner).to_contain_text("FIXTURE_B_PAUSED")
            await expect(banner).not_to_contain_text("FIXTURE_A")
            await expect(banner).not_to_contain_text("FIXTURE_B_UNAVAILABLE")
            next_b="ok";await page.evaluate("loadState()")
            await expect(banner).to_be_hidden()
            assert reads.count(proof_b)==3
            assert not writes and not errors and not engine.ex.positions()
        finally:
            release.set();await browser.close()
