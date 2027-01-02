"""Shared terminal retires a completed signed desk read on proof change only."""
import asyncio
import json
import os
from urllib.parse import parse_qs, urlsplit

import pytest
from aiohttp.test_utils import TestServer
from playwright.async_api import async_playwright, expect

from test_terminal import header, terminal_app


@pytest.mark.asyncio
@pytest.mark.parametrize("width", [320, 390, 430, 1280])
async def test_desk_read_retired_without_replay(tmp_path, monkeypatch, width):
    from tradebot.desk import committee
    monkeypatch.setattr(committee, "configured", lambda: False)
    app, engine, _ = terminal_app(tmp_path)
    old, new = (header(uid)["X-Init-Data"] for uid in (42, 43))
    waiting, release = asyncio.Event(), asyncio.Event()
    late_waiting, late_release = asyncio.Event(), asyncio.Event()
    funding_waiting, funding_release = asyncio.Event(), asyncio.Event()
    funding_reads = []
    hold_old_desk = False
    reads, writes, errors = [], [], []
    async with TestServer(app) as server, async_playwright() as driver:
        base = str(server.make_url("/"))
        browser = await driver.chromium.launch(executable_path=os.environ["CHROME_BIN"])
        try:
            page = await browser.new_page(viewport={"width":width, "height":844},
                                          is_mobile=width<950, has_touch=width<950)
            page.on("pageerror", lambda err: errors.append(str(err)))
            await page.add_init_script("""(() => {
                const every = setInterval.bind(window);
                window.setInterval = (fn, ms, ...args) => {
                    if (ms === 2000 && fn.name === 'refresh') { window.fixtureRefresh = fn; return 0; }
                    return every(fn, ms, ...args);
                };
            })()""")
            async def route(r):
                req = r.request
                path = urlsplit(req.url)
                if path.netloc == "telegram.org":
                    return await r.fulfill(content_type="application/javascript", body=
                        "window.Telegram={WebApp:{ready(){},expand(){},initData:"+json.dumps(old)+"}}")
                if not req.url.startswith(base):
                    return await r.abort()
                if req.method != "GET":
                    writes.append(path.path)
                    return await r.abort()
                if path.path == "/api/funding":
                    # Funding's real upstream would be Bybit: strictly intercept
                    # this signed read with a synthetic local receipt instead.
                    proof = req.headers["x-init-data"]
                    assert proof in (old,new)
                    funding_reads.append(proof)
                    if proof == old:
                        funding_waiting.set()
                        await funding_release.wait()
                    pair = parse_qs(path.query)["symbol"][0]
                    return await r.fulfill(json={"symbol":pair,"time":1767000000000,"rates":[
                        {"rate":0.00123 if proof==old else 0.00456,"ts":1767000000000}]})
                if path.path not in ("/api/state", "/api/desk"):
                    return await r.continue_()
                proof = req.headers["x-init-data"]
                assert proof in (old, new)
                response = await r.fetch()
                assert response.ok
                body = await response.json()
                if path.path == "/api/state":
                    assert body["mode"] == "paper"
                    if proof == new:
                        waiting.set()
                        await release.wait()
                else:
                    reads.append(proof)
                    if proof == old and hold_old_desk:
                        late_waiting.set()
                        await late_release.wait()
                    # Synthetic distinct account presentation: interval and operator-only affordance.
                    # The actual API already signed/authorized the read; no review request is made.
                    body.update(interval="60" if proof == old else "240",
                                regime_reason="FIXTURE_A_READ" if proof==old else "FIXTURE_B_READ",
                                review_enabled=proof==old)
                    if proof==old:
                        body["ref"]="synthetic-not-a-real-review-reference"
                return await r.fulfill(json=body)
            await page.route("**/*", route)
            await page.goto(base)
            await page.wait_for_selector("#home:not([hidden])")
            await page.locator('body > nav [data-go="lab"]').click()
            await page.locator('#lab [data-go="desk"]').click()
            panel = page.locator("#deskResult")
            refresh = page.locator("#deskRefresh")
            await expect(panel).to_contain_text("FIXTURE_A_READ")
            await expect(panel.locator("#review")).to_be_visible()
            assert reads == [old]
            # Hold a signed nested funding read from the already mounted A view.
            await page.evaluate("""() => {
                const button = document.getElementById('fundingButton'), click = button.onclick;
                button.onclick = function(event) { window.priorFunding = click.call(this,event); return window.priorFunding; };
            }""")
            await panel.locator("#fundingButton").click()
            await asyncio.wait_for(funding_waiting.wait(),5)
            assert funding_reads == [old]
            # A same-proof account refresh must not blank a confirmed desk read.
            await page.evaluate("loadState()")
            await expect(panel).to_contain_text("FIXTURE_A_READ")
            # Tick 0 performs a normal state read; tick 1 observes the new
            # proof before the scheduled account poll, without adding a read.
            await page.evaluate("fixtureRefresh()")
            await page.wait_for_function("accountRequest === null")
            await page.evaluate("proof => {Telegram.WebApp.initData=proof;fixtureRefresh();}",new)
            await expect(panel).not_to_contain_text("FIXTURE_A_READ",timeout=900)
            await expect(panel.locator("#review")).to_have_count(0)
            await expect(refresh).to_be_enabled()
            assert not waiting.is_set(), "desk retirement must not add a state GET"
            assert reads == [old], "retirement must not replay desk GET"
            await page.evaluate("() => {window.pendingState=loadState();}")
            await asyncio.wait_for(waiting.wait(),5)
            await refresh.click()
            await expect(panel).to_contain_text("FIXTURE_B_READ")
            assert reads == [old,new]
            await expect(panel.locator("#review")).to_have_count(0)
            funding_release.set()
            await page.evaluate("window.priorFunding")
            await expect(panel).not_to_contain_text("0.1230%")
            assert funding_reads == [old], "desk retirement must not replay nested funding GET"
            await panel.locator("#fundingButton").click()
            await expect(panel.locator("#fundingHistory")).to_contain_text("0.4560%")
            assert funding_reads == [old,new]
            # While replacement account receipt is still pending, a same-proof
            # refresh must retain the new read. Returning A before B settles
            # also retires the B view even though accountProof is still A.
            await page.evaluate("fixtureRefresh()")
            await expect(panel).to_contain_text("FIXTURE_B_READ")
            await page.evaluate("proof => {Telegram.WebApp.initData=proof;window.pendingReturn=loadState();}",old)
            await expect(panel).not_to_contain_text("FIXTURE_B_READ",timeout=900)
            assert reads == [old,new]
            release.set()
            await page.evaluate("window.pendingReturn")
            await refresh.click()
            await expect(panel).to_contain_text("FIXTURE_A_READ")
            # A late desk GET must not paint over the replacement proof; no
            # extra GET/admission is added, only the existing explicit refresh.
            hold_old_desk = True
            # Capture the original button's returned read promise so the late
            # completion assertion runs after the actual handler settles.
            await page.evaluate("""() => {
                const button = document.getElementById('deskRefresh'), click = button.onclick;
                button.onclick = function(event) { window.lateDesk = click.call(this,event); return window.lateDesk; };
            }""")
            await refresh.click()
            await asyncio.wait_for(late_waiting.wait(),5)
            await page.evaluate("() => {window.priorDesk=window.lateDesk;}")

            await page.evaluate("proof => {Telegram.WebApp.initData=proof;window.pendingFinal=loadState();}",new)
            await expect(refresh).to_be_enabled(timeout=900)
            await refresh.click()
            await expect(panel).to_contain_text("FIXTURE_B_READ")
            late_release.set()
            await page.evaluate("Promise.all([window.priorDesk,window.pendingFinal])")
            await expect(panel).to_contain_text("FIXTURE_B_READ")
            await expect(panel).not_to_contain_text("FIXTURE_A_READ")
            assert reads==[old,new,old,old,new]
            assert not writes and not errors and not engine.ex.positions()
            assert await page.evaluate("document.documentElement.scrollWidth <= innerWidth")
        finally:
            release.set()
            late_release.set()
            funding_release.set()
            await browser.close()
