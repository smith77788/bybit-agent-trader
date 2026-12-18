"""Signed local UI: a stuck Paper setting response cannot freeze status reads."""
import asyncio
import json
import os
from pathlib import Path

import pytest
from aiohttp.test_utils import TestServer

from test_terminal import header, terminal_app


@pytest.mark.parametrize("width,enable,reply_status,held_read", [
    (320, True, 200, True), (390, False, 200, True),
    (430, True, 403, False), (1280, False, 403, False),
])
@pytest.mark.asyncio
async def test_status_recovers_while_paper_setting_response_is_pending(tmp_path: Path, width, enable, reply_status, held_read):
    chrome = os.getenv("CHROME_BIN")
    if not chrome:
        pytest.skip("set CHROME_BIN to run browser tests")
    pw_api = pytest.importorskip("playwright.async_api")
    app, engine, _ = terminal_app(tmp_path)
    async with TestServer(app) as server, pw_api.async_playwright() as pw:
        base = str(server.make_url("/"))
        browser = await pw.chromium.launch(executable_path=chrome)
        page = await browser.new_page(viewport={"width": width, "height": 844},
                                      is_mobile=width < 1000, has_touch=width < 1000)
        release = asyncio.Event()
        attempted = asyncio.Event()
        holding_read, stale_read, release_read = False, asyncio.Event(), asyncio.Event()
        posted, reads, errors = [], [], []
        page.on("pageerror", lambda error: errors.append(str(error)))
        await page.add_init_script("""
            const nativeInterval = window.setInterval;
            window.setInterval = (fn, ms, ...args) => {
                if (ms === 2000) { window.fireTestRefresh = fn; return 0; }
                return nativeInterval(fn, ms, ...args);
            };
            const nativeFetch = window.fetch;
            window.fetch = (url, options) => {
              if (url !== '/api/autopilot' || !(options?.method === 'POST' || window.ignoreReadAbort)) return nativeFetch(url, options);
              const {signal, ...rest} = options;
              return nativeFetch(url, rest);
            };
            // Shorten only the admitted control POST's UI timer, not account or status reads.
            const nativeTimeout = window.setTimeout;
            window.setTimeout = (fn, ms, ...args) =>
                nativeTimeout(fn, ms === 20000 &&
                  document.querySelector('#autopilotConfirm')?.textContent === 'Сохраняем…' ? 700 : ms, ...args);
        """)
        proof = json.dumps(header()["X-Init-Data"])

        def status(value):
            return {"enabled": value, "paper_control": True, "scan_top": 8,
                    "orders_today": 0, "max_orders_per_day": 6}

        async def route(request):
            req = request.request
            if not req.url.startswith(base):
                if req.url.startswith("https://telegram.org/"):
                    return await request.fulfill(
                        content_type="application/javascript",
                        body="window.Telegram={WebApp:{ready(){},expand(){},initData:" + proof + "}}",
                    )
                return await request.abort()
            if req.url.endswith("/api/autopilot"):
                assert req.headers["x-init-data"] == json.loads(proof)
                if req.method == "POST":
                    posted.append(req.post_data_json)
                    attempted.set()
                    await release.wait()
                    return await request.fulfill(status=reply_status, json=status(enable))
                reads.append(req.method)
                if holding_read and not stale_read.is_set():
                    stale_read.set()
                    await release_read.wait()
                    return await request.fulfill(json=status(not enable))
                return await request.fulfill(json=status(enable if release.is_set() else not enable))
            assert req.method == "GET"
            return await request.continue_()

        await page.route("**/*", route)
        try:
            await page.goto(base)
            await page.click("body > nav [data-go=lab]")
            observed = page.locator(".autopilot-state")
            first = "Выключен настройками" if enable else "Разрешён настройками"
            last = "Разрешён настройками" if enable else "Выключен настройками"
            await observed.get_by_text(first).wait_for(timeout=5000)
            await page.click("#autopilotToggle")
            await page.click("#autopilotConfirm")
            await asyncio.wait_for(attempted.wait(), 3)
            await page.get_by_text("Показанный статус не подтверждает итог запроса", exact=False).wait_for(timeout=2200)
            await observed.get_by_text(first).wait_for(timeout=2200)
            assert not await page.locator("#sheet").is_visible()
            await page.locator("#autopilotRefresh").click()
            await page.get_by_text("Показанный статус не подтверждает итог запроса", exact=False).wait_for(timeout=2200)
            assert await page.locator("#autopilotToggle").is_disabled()
            assert posted == [{"enabled": enable}]
            assert await page.evaluate("document.documentElement.scrollWidth <= innerWidth")
            await page.wait_for_function("!document.querySelector('#autopilotRefresh').disabled")
            if held_read:
                holding_read = True
                await page.evaluate("() => {window.ignoreReadAbort = true; window.fireTestRefresh();}")
                await asyncio.wait_for(stale_read.wait(), 2)
            reread_count = len(reads)
            release.set()
            await observed.get_by_text(last).wait_for(timeout=3200)
            assert len(reads) > reread_count
            if held_read:
                release_read.set()
                await page.wait_for_function("""() =>
                    !document.querySelector('.autopilot-state').textContent.includes('Читаем')""")
                await observed.get_by_text(last).wait_for(timeout=1500)
            assert await page.locator("#autopilotToggle").is_enabled()
            assert not await page.get_by_text("Показанный статус не подтверждает итог запроса", exact=False).count()
            assert not await page.get_by_text("Настройка демо-автотрейда включена.", exact=False).count()
            assert not await page.get_by_text("Настройка демо-автотрейда выключена.", exact=True).count()
            assert posted == [{"enabled": enable}]
            assert not errors and not engine.ex.positions()
        finally:
            release.set()
            release_read.set()
            await browser.close()
