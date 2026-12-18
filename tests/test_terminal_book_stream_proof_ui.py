"""The signed terminal retires order-book sockets at the Telegram session boundary."""
import asyncio
import json
import os
import shutil
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.parse import urlsplit

import pytest
from aiohttp.test_utils import TestServer

from test_agent_webapp import make_init_data
from test_terminal import header, terminal_app


async def check(playwright):
    old = header()["X-Init-Data"]
    new = make_init_data("test-local", 42, age=5)
    with TemporaryDirectory() as root:
        app, engine, _agent = terminal_app(Path(root))
        async with TestServer(app) as server, playwright.async_playwright() as driver:
            url = str(server.make_url("/"))
            browser = await driver.chromium.launch(executable_path=os.getenv("CHROME_BIN") or shutil.which("chromium"))
            for width in (320, 390, 430, 1280):
                page = await browser.new_page(viewport={"width": width, "height": 720},
                                              is_mobile=width < 950, has_touch=width < 950)
                sockets = asyncio.Queue()
                errors, writes, opened = [], [], []
                page.on("pageerror", lambda error: errors.append(str(error)))

                def stream(socket):
                    def hello(raw):
                        proof = json.loads(raw)
                        sockets.put_nowait((socket, proof))
                    socket.on_message(hello)

                def frame(socket, qty):
                    socket.send(json.dumps({"type": "book", "symbol": "BTCUSDT", "ts": 10, "server_ts": 11,
                                            "bids": [["100", qty]], "asks": [["101", "1"]]}))

                async def route(req):
                    u = urlsplit(req.request.url)
                    if u.netloc == "telegram.org":
                        return await req.fulfill(content_type="application/javascript", body=
                            "window.Telegram={WebApp:{ready(){},expand(){},initData:" + json.dumps(old) + "}}")
                    if not req.request.url.startswith(url):
                        return await req.abort()
                    if req.request.method != "GET":
                        writes.append(u.path)
                        return await req.abort()
                    if u.path == "/static/ui-trade/bridge.js":
                        return await req.fulfill(content_type="application/javascript", body="")
                    return await req.continue_()

                try:
                    await page.route("**/*", route)
                    await page.route_web_socket("**/market-stream", stream)
                    await page.add_init_script("""(() => {
                        const Native = window.WebSocket;
                        window.WebSocket = class extends Native {
                            constructor(...args) {
                                super(...args);
                                if (String(args[0]).endsWith('/market-stream')) {
                                    this.addEventListener('message', (e) => {
                                        window.lastFixtureBookQty = JSON.parse(e.data).bids[0][1];
                                    });
                                }
                            }
                        };
                    })()""")
                    await page.goto(url)
                    await page.wait_for_selector("#home:not([hidden])")
                    await page.locator("nav [data-go=trade]").click()
                    await page.locator("[data-mobile-view=book]" if width < 950 else "[data-tool=book]").click()
                    socket, hello = await asyncio.wait_for(sockets.get(), 4)
                    opened.append(hello)
                    frame(socket, "917001")
                    await page.locator("#insight").get_by_text("917001", exact=True).wait_for(timeout=2500)
                    await page.evaluate("(proof) => { tg.initData = proof; }", new)
                    frame(socket, "917002")
                    # Wait until the old message actually reached this WebView.
                    await page.wait_for_function("lastFixtureBookQty === '917002'", timeout=1500)
                    assert await page.locator("#insight").get_by_text("917002", exact=True).count() == 0
                    replacement, hello = await asyncio.wait_for(sockets.get(), 5)
                    opened.append(hello)
                    frame(replacement, "917003")
                    await page.locator("#insight").get_by_text("917003", exact=True).wait_for(timeout=2500)
                    assert opened == [{"init": old, "symbol": "BTCUSDT"}, {"init": new, "symbol": "BTCUSDT"}]
                    assert not writes and not errors and not engine.ex.positions(), (writes, errors)
                finally:
                    await page.close()
            await browser.close()


def test_signed_terminal_book_stream_ignores_retired_proof():
    if os.environ.get("CHROME_BIN"):
        import playwright.async_api as playwright
    else:
        playwright = pytest.importorskip("playwright.async_api")
        if not shutil.which("chromium"):
            pytest.skip("Chromium is unavailable")
    asyncio.run(check(playwright))
