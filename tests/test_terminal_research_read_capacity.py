"""Offline signed research retries stay bounded when the WebView ignores abort."""
import asyncio
import json
import os
import shutil

import pytest
from aiohttp.test_utils import TestServer

from test_terminal import header, terminal_app


@pytest.mark.parametrize("width", [320, 390, 430])
@pytest.mark.asyncio
async def test_research_read_capacity(width, tmp_path):
    pw_api = pytest.importorskip("playwright.async_api")
    chrome = os.getenv("CHROME_BIN") or shutil.which("chromium")
    if not chrome:
        pytest.skip("Chromium is unavailable")
    app, engine, _ = terminal_app(tmp_path)
    async with TestServer(app) as server, pw_api.async_playwright() as pw:
        base = str(server.make_url("/"))
        token = header()["X-Init-Data"]
        browser = await pw.chromium.launch(executable_path=chrome)
        page = await browser.new_page(viewport={"width": width, "height": 844}, is_mobile=True, has_touch=True)
        reads, writes, errors = [], [], []
        releases = [asyncio.Event(), asyncio.Event()]
        page.on("pageerror", lambda error: errors.append(str(error)))
        await page.add_init_script("""
            const fetchBefore = window.fetch.bind(window), timeoutBefore = window.setTimeout.bind(window);
            window.setTimeout = (fn, ms, ...args) => timeoutBefore(fn, ms === 12000 ? 250 : ms, ...args);
            window.fetch = (url, init) => {
              if (url !== "/api/lab" || init?.method !== "GET") return fetchBefore(url, init);
              const {signal, ...rest} = init;
              return fetchBefore(url, rest).then(response => {
                if (response.status === 403) window.lateResearch403Seen = true;
                return response;
              });
            };
        """)

        async def route(r):
            req = r.request
            if req.url.startswith("https://telegram.org/"):
                return await r.fulfill(content_type="application/javascript", body=
                    "window.Telegram={WebApp:{ready(){},expand(){},initData:" + json.dumps(token) + "}}")
            if not req.url.startswith(base):
                return await r.abort()
            if req.method != "GET":
                writes.append(req.method)
                return await r.abort()
            if not req.url.endswith("/api/lab"):
                return await r.continue_()
            assert (await req.all_headers())["x-init-data"] == token
            reads.append(req.method)
            if len(reads) <= 2:
                await releases[len(reads) - 1].wait()
                return await r.fulfill(status=403, json={"error": "retired fixture response"})
            return await r.fulfill(json={})

        await page.route("**/*", route)
        try:
            await page.goto(base)
            await page.locator('body > nav [data-go="lab"]').tap()
            summary = page.locator("#labResearch > summary")
            await summary.tap()
            retry = page.get_by_role("button", name="Повторить чтение")
            fail = page.get_by_text("Не удалось прочитать сохранённый отчёт.")
            await fail.wait_for(timeout=2500)
            assert len(reads) == 1
            await retry.tap()
            await fail.wait_for(timeout=2500)
            assert len(reads) == 2

            await retry.tap()
            busy = page.get_by_text("Чтения ещё не завершились", exact=False)
            await busy.wait_for(timeout=1500)
            for _ in range(3):
                await retry.tap()
                await busy.wait_for()
            assert len(reads) == 2

            # Closing and reopening the same mobile panel is not a new transport scope.
            await summary.tap()
            await pw_api.expect(page.locator("#result")).to_be_empty()
            await summary.tap()
            await busy.wait_for()
            assert len(reads) == 2
            releases[0].set()
            await page.wait_for_function("window.lateResearch403Seen === true")
            await page.wait_for_function("labReportReadsInFlight === 1")
            await retry.tap()
            await page.get_by_text("Здесь появится результат первого исследования").wait_for()
            assert len(reads) == 3 and await page.locator("#gate").is_hidden()
            assert not writes and not errors and not engine.ex.positions()
            assert await page.evaluate("document.documentElement.scrollWidth <= innerWidth")
        finally:
            for item in releases:
                item.set()
            await browser.close()
