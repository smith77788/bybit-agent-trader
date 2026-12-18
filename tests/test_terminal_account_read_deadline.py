"""A hung initial account read must not trap the signed terminal at startup."""
import asyncio
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory

import pytest
from aiohttp.test_utils import TestServer
from playwright.async_api import async_playwright, expect

from test_terminal import header, terminal_app


async def scenario(width):
    with TemporaryDirectory() as root:
        app, engine, _ = terminal_app(Path(root))
        async with TestServer(app) as server, async_playwright() as pw:
            base = str(server.make_url("/"))
            proof = header()["X-Init-Data"]
            browser = await pw.chromium.launch(executable_path=os.environ["CHROME_BIN"])
            page = await browser.new_page(viewport={"width": width, "height": 820}, is_mobile=width < 600)
            started = [asyncio.Event(), asyncio.Event()]
            release = [asyncio.Event(), asyncio.Event()]
            requests, posts = [], []

            async def route(r):
                req = r.request
                if req.url.startswith("https://telegram.org/"):
                    return await r.fulfill(content_type="application/javascript", body=
                        "window.Telegram={WebApp:{ready(){},expand(){},initData:" + json.dumps(proof) + "}}")
                if not req.url.startswith(base):
                    return await r.abort()
                if req.method != "GET":
                    posts.append(req.url)
                    return await r.abort()
                if req.url.endswith("/api/state"):
                    assert (await req.all_headers())["x-init-data"] == proof
                    seq = len(requests)
                    requests.append(seq)
                    if seq < 2:
                        started[seq].set()
                        await release[seq].wait()
                        if seq == 0:
                            return await r.fulfill(status=403, json={"error": "late access denial"})
                        return await r.fulfill(json={"mode": "paper", "symbols": ["OLDUSDT"]})
                return await r.continue_()

            try:
                await page.route("**/*", route)
                await page.add_init_script("""(() => {
                    const realFetch = window.fetch.bind(window);
                    window.fetch = (url, opts) => {
                      if (url !== '/api/state') return realFetch(url, opts);
                      const {signal, ...rest} = opts;
                      return realFetch(url, rest);
                    };
                    const realTimeout = window.setTimeout;
                    window.setTimeout = (cb, ms, ...args) => {
                      if (ms === 20000) {
                        window.expireAccountRead = () => cb(...args);
                        return realTimeout(() => {}, ms);
                      }
                      return realTimeout(cb, ms, ...args);
                    };
                })()""")
                await page.goto(base, wait_until="domcontentloaded")
                retry = page.locator("#retry")
                gate = page.locator("#gate")
                for i in range(2):
                    await asyncio.wait_for(started[i].wait(), 2)
                    await page.evaluate("expireAccountRead()")
                    await expect(retry).to_be_visible(timeout=3000)
                    await expect(gate).to_be_visible()
                    await retry.click()
                await expect(retry).to_be_visible()
                assert len(requests) == 2
                release[0].set()
                await page.wait_for_function("accountReadInFlight === 1")
                await expect(gate).not_to_contain_text("Вход недоступен")
                await retry.click()
                await expect(gate).to_be_hidden()
                await expect(page.locator('body > nav')).to_be_visible()
                release[1].set()
                await page.wait_for_function("accountReadInFlight === 0")
                await expect(gate).to_be_hidden()
                assert await page.evaluate("!account.symbols.includes('OLDUSDT')")
                assert len(requests) >= 3 and not posts and not engine.ex.positions()
            finally:
                for event in release:
                    event.set()
                await browser.close()


@pytest.mark.parametrize("width", [320, 390, 430, 1280])
def test_signed_account_retry_ignores_expired_responses(width):
    if not os.environ.get("CHROME_BIN"):
        pytest.skip("provide the configured Chromium executable")
    asyncio.run(scenario(width))
