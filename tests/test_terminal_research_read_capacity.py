"""Signed Lab keeps a bounded number of transports even if the WebView ignores abort."""
import asyncio
import json
import os
import shutil

import pytest
from aiohttp.test_utils import TestServer


@pytest.mark.parametrize("width", [320, 390, 430, 1280])
async def test_opening_lab_repeatedly_cannot_queue_unbounded_reads(tmp_path, width):
    browser_path = os.environ.get("CHROME_BIN") or shutil.which("chromium")
    if not browser_path:
        pytest.skip("Chromium is unavailable")
    from playwright.async_api import async_playwright, expect
    from terminal_research_pair_ui import reading
    from test_agent_webapp import make_init_data
    from test_terminal import header, terminal_app

    app, engine, _ = terminal_app(tmp_path)
    proof = header(42)["X-Init-Data"]
    renewed = make_init_data("test-local", 42, age=5)
    holds = [asyncio.Event(), asyncio.Event()]
    started = asyncio.Queue()
    errors, writes = [], []
    report = reading("BTCUSDT")
    report["report"]["summary"] = "fixture\nCURRENT_READ\n"
    async with TestServer(app) as server, async_playwright() as pw:
        root = str(server.make_url("/"))
        browser = await pw.chromium.launch(executable_path=browser_path)
        page = await browser.new_page(viewport={"width": width, "height": 820},
                                      is_mobile=width < 600, has_touch=width < 600)
        page.set_default_timeout(5000)
        page.on("pageerror", lambda error: errors.append(str(error)))
        await page.add_init_script("""
            const original = window.fetch.bind(window);
            window.labFixtureRequests = 0;
            window.fetch = (input, init) => {
              if (input !== '/api/lab' || init?.method !== 'GET') return original(input, init);
              window.labFixtureRequests++;
              const {signal, ...ignoresAbort} = init;
              return original(input, ignoresAbort).then(response => {
                const json = response.json.bind(response);
                response.json = async () => {
                  const body = await json();
                  if (response.status === 403) window.labOldDeniedParsed = true;
                  return body;
                };
                return response;
              });
            };
        """)
        reads = []

        async def route(r):
            req = r.request
            if req.url.startswith("https://telegram.org/"):
                return await r.fulfill(content_type="application/javascript", body=(
                    "window.Telegram={WebApp:{ready(){},expand(){},initData:" + json.dumps(proof) + "}}"
                ))
            if not req.url.startswith(root):
                return await r.abort()
            if req.method != "GET":
                writes.append(req.url)
                return await r.abort()
            if not req.url.endswith("/api/lab"):
                return await r.continue_()
            reads.append((await req.all_headers())["x-init-data"])
            n = len(reads)
            if n <= len(holds):
                started.put_nowait(n)
                await holds[n - 1].wait()
                return await r.fulfill(status=403, json={"error": "retired fixture"})
            return await r.fulfill(json=report)

        try:
            await page.route("**/*", route)
            await page.goto(root)
            await page.locator("body > nav [data-go=lab]").click()
            summary = page.locator("#labResearch > summary")
            result = page.locator("#result")
            for n in (1, 2):
                await summary.click()
                assert await asyncio.wait_for(started.get(), 4) == n
                await summary.click()
                await expect(result).to_be_empty()
            await page.evaluate("(proof) => { tg.initData = proof; }", renewed)
            await summary.click()
            await page.wait_for_function(
                "labFixtureRequests>2 || document.querySelector('#result button')?.textContent==='Повторить чтение'")
            assert await page.evaluate("labFixtureRequests") == 2, "old WebView admitted another actual GET"
            retry = result.get_by_role("button", name="Повторить чтение")
            await expect(retry).to_be_visible()
            await retry.click()
            await expect(retry).to_be_visible()
            assert await page.evaluate("labFixtureRequests") == 2

            holds[0].set()
            await page.wait_for_function("window.labOldDeniedParsed === true")
            await page.evaluate("() => new Promise(resolve => setTimeout(resolve,0))")
            await expect(page.locator("#gate")).to_be_hidden()
            await retry.click()
            await expect(result).to_contain_text("CURRENT_READ")
            assert await page.evaluate("labFixtureRequests") == 3
            assert reads == [proof, proof, renewed]
            assert not writes and not errors and not engine.ex.positions()
        finally:
            for gate in holds:
                gate.set()
            await browser.close()
