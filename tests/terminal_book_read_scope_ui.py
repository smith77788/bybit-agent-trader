"""Signed fallback terminal: an obsolete order-book error must not lock the new view."""
import asyncio
import json
import os
import shutil
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.parse import parse_qs, urlsplit

from aiohttp.test_utils import TestServer
from playwright.async_api import async_playwright, expect

from test_agent_webapp import make_init_data
from test_terminal import header, terminal_app


async def check():
    with TemporaryDirectory() as root:
        async def no_book_stream(_book):
            # Same-origin socket only. No network feed or public Bybit calls.
            await asyncio.Event().wait()

        app, engine, _agent = terminal_app(Path(root), book_connect=no_book_stream)
        initial_proof = header()["X-Init-Data"]
        rotated_proof = make_init_data("test-local", 42, age=5)
        auth = json.dumps(initial_proof)
        async with TestServer(app) as server, async_playwright() as playwright:
            url = str(server.make_url("/"))
            browser = await playwright.chromium.launch(executable_path=os.getenv("CHROME_BIN") or shutil.which("chromium"))
            for width in (320, 390, 430, 1280):
                for retirement in ("pair", "visit", "proof", "current", "deadline", "cap"):
                    page = await browser.new_page(
                        viewport={"width": width, "height": 720}, is_mobile=width < 950, has_touch=width < 950,
                    )
                    page.set_default_timeout(5000)
                    errors, writes, book_requests, book_proofs = [], [], [], []
                    started, release = asyncio.Event(), asyncio.Event()
                    page.on("pageerror", lambda error: errors.append(str(error)))
                    # Emulate an HTTP reply already racing with cancellation. The
                    # generation check, not the transport's abort, must isolate it.
                    await page.add_init_script("""(() => {
                        let ignored = 0;
                        window.terminalBookRefusalRead = false;
                        const fetch = window.fetch.bind(window);
                        window.fetch = (path, opts) => {
                            if (!String(path).startsWith('/api/book?') || ignored >= (window.bookReadsToIgnore || 1))
                                return fetch(path, opts);
                            ignored++;
                            return fetch(path, {...opts, signal: undefined}).then(response => {
                                const json = response.json.bind(response);
                                response.json = async () => {
                                    const data = await json();
                                    window.terminalBookRefusalRead = true;
                                    return data;
                                };
                                return response;
                            });
                        };
                    })()""")

                    if retirement in ("deadline", "cap"):
                        # Shorten only the book read's 20s deadline. Startup reads use
                        # the same delay; shortening them made #home miss on slow CI.
                        await page.add_init_script("""(() => {
                            window.shortenReadDeadline = false;
                            const schedule = window.setTimeout.bind(window);
                            window.setTimeout = (fn, delay, ...args) =>
                                schedule(fn, window.shortenReadDeadline && delay === 20000 ? 250 : delay, ...args);
                        })()""")

                    if retirement == "cap":
                        await page.add_init_script("window.bookReadsToIgnore = 2;")

                    async def route(request):
                        path = urlsplit(request.request.url)
                        if path.scheme == "https" and path.netloc == "telegram.org":
                            return await request.fulfill(
                                content_type="application/javascript",
                                body="window.Telegram={WebApp:{ready(){},expand(){},initData:" + auth + "}}",
                            )
                        if not request.request.url.startswith(url):
                            return await request.abort()
                        if request.request.method != "GET":
                            writes.append(request.request.url)
                            return await request.fulfill(status=400, json={"error": "Чтение без заявок"})
                        if path.path == "/static/ui-trade/bridge.js":
                            return await request.fulfill(content_type="application/javascript", body="")
                        if path.path == "/api/book":
                            pair = parse_qs(path.query)["symbol"][0]
                            book_requests.append(pair)
                            book_proofs.append(await request.request.header_value("x-init-data"))
                            if len(book_requests) <= (2 if retirement == "cap" else 1):
                                started.set()
                                await release.wait()
                                return await request.fulfill(status=403, json={"error": "Синтетический отказ"})
                        return await request.continue_()

                    try:
                        await page.route("**/*", route)
                        await page.goto(url)
                        await page.wait_for_selector("#home:not([hidden])")
                        if retirement in ("deadline", "cap"):
                            await page.evaluate("window.shortenReadDeadline = true")
                        await page.locator("nav [data-go=trade]").click()
                        await page.locator("[data-mobile-view=book]" if width < 950 else "[data-tool=book]").click()
                        await asyncio.wait_for(started.wait(), 4)

                        if retirement == "pair":
                            await page.locator("#pair").click()
                            await page.locator("#uiMarkets .uh-search input").fill("eth")
                            await page.locator("#uiMarkets [data-uh-sym=ETHUSDT]").click()
                            await expect(page.locator("#insight .book-status")).to_have_text("Снимок Bybit · резерв · ETHUSDT")
                        elif retirement == "visit":
                            await page.locator("[data-mobile-view=chart]" if width < 950 else "[data-tool=signal]").click()
                            await page.locator("[data-mobile-view=book]" if width < 950 else "[data-tool=book]").click()

                        elif retirement == "proof":
                            await page.evaluate("(proof) => { tg.initData = proof; }", rotated_proof)
                            # Do not call loadBook manually: the visible book's
                            # ordinary refresh must pick up the new proof
                            # while the original GET is still unresolved.
                            await expect(page.locator("#insight .book-status")).to_have_text(
                                "Снимок Bybit · резерв · BTCUSDT", timeout=4500,
                            )
                            assert book_proofs[:2] == [initial_proof, rotated_proof], "book read did not change to renewed proof"

                        elif retirement == "deadline":
                            await expect(page.locator("#insight")).to_contain_text(
                                "Стакан не ответил вовремя", timeout=1500,
                            )
                            await expect(page.locator("#insight .book-status")).to_have_text(
                                "Снимок Bybit · резерв · BTCUSDT", timeout=4500,
                            )
                            assert book_proofs[:2] == [initial_proof, initial_proof]
                        elif retirement == "cap":
                            await expect(page.locator("#insight")).to_contain_text("Стакан не ответил вовремя")
                            await page.evaluate("loadBook()")
                            assert book_requests == ["BTCUSDT", "BTCUSDT"]
                            for _ in range(4):
                                await page.evaluate("loadBook()")
                            assert book_requests == ["BTCUSDT", "BTCUSDT"], "unbounded pending REST reads"
                            release.set()
                            await page.wait_for_function("bookRestInFlight === 0")
                            await page.evaluate("loadBook()")

                        release.set()
                        await page.wait_for_function("terminalBookRefusalRead")
                        await page.evaluate("new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)))")
                        if retirement == "current":
                            await expect(page.locator("#gate")).to_be_visible()
                        else:
                            current_pair = "ETHUSDT" if retirement == "pair" else "BTCUSDT"
                            await expect(page.locator("#gate")).to_be_hidden(timeout=500)
                            await expect(page.locator("#insight .book-status")).to_have_text(
                                "Снимок Bybit · резерв · " + current_pair,
                            )
                            assert book_requests[:2] == ["BTCUSDT", current_pair], book_requests
                        assert not errors and not writes and not engine.ex.positions(), (errors, writes)
                        print(f"OK {width}px {retirement}: signed book, no writes", flush=True)
                    finally:
                        release.set()
                        await page.close()
            await browser.close()


if __name__ == "__main__":
    asyncio.run(check())
