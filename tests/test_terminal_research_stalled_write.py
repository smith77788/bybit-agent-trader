"""An offline history simulation cannot replay while its old transport is pending."""
import asyncio
import json
import os
import shutil
from pathlib import Path
from tempfile import TemporaryDirectory

import pytest


async def check(width, chromium):
    from aiohttp.test_utils import TestServer
    from playwright.async_api import async_playwright, expect

    from terminal_research_pair_ui import reading
    from test_terminal import header, terminal_app

    with TemporaryDirectory() as root:
        app, engine, _ = terminal_app(Path(root))
        async with TestServer(app) as server, async_playwright() as pw:
            url = str(server.make_url("/"))
            browser = await pw.chromium.launch(executable_path=chromium)
            page = await browser.new_page(viewport={"width": width, "height": 844}, is_mobile=width < 600)
            page.set_default_timeout(3000)
            token = header()["X-Init-Data"]
            admitted, settle = asyncio.Event(), asyncio.Event()
            calls, errors = [], []
            page.on("pageerror", lambda error: errors.append(str(error)))
            await page.add_init_script("""
                (() => {
                  const fetchOriginal = window.fetch.bind(window);
                  window.fetch = (url, options) => url === "/api/lab" && options?.method === "POST"
                    ? fetchOriginal(url, {...options, signal: undefined}) : fetchOriginal(url, options);
                  const set = window.setTimeout.bind(window);
                  window.setTimeout = (fn, ms, ...args) => set(fn, ms === 180000 ? 200 : ms, ...args);
                })()
            """)

            async def route(r):
                req = r.request
                if req.url.startswith("https://telegram.org/"):
                    return await r.fulfill(content_type="application/javascript", body=
                        "window.Telegram={WebApp:{ready(){},expand(){},initData:" + json.dumps(token) + "}}")
                if not req.url.startswith(url):
                    return await r.abort()
                if req.url.endswith("/api/lab"):
                    assert (await req.all_headers())["x-init-data"] == token
                    calls.append(req.method)
                    if req.method == "POST":
                        assert req.post_data_json == {"symbol": "BTCUSDT"}
                        admitted.set()
                        await settle.wait()
                        return await r.fulfill(status=403, json={"error": "old fixture"})
                    assert req.method == "GET"
                    return await r.fulfill(json=reading("BTCUSDT") if settle.is_set() else {})
                assert req.method == "GET"
                return await r.continue_()

            try:
                await page.route("**/*", route)
                await page.goto(url)
                await page.locator('body > nav [data-go="lab"]').click()
                section = page.locator("#labResearch > summary")
                await section.click()
                result, run = page.locator("#result"), page.locator("#experiment")
                await expect(result).to_contain_text("Здесь появится результат")
                await run.click()
                await asyncio.wait_for(admitted.wait(), 2)
                await expect(result).to_contain_text("Результат запуска неизвестен", timeout=1000)
                await expect(run).to_be_disabled()
                await expect(run).to_have_text("Запуск не подтверждён")
                reopened = width in (390, 1280)
                if reopened:
                    await section.click()
                    await section.click()
                    await expect(result).to_contain_text("Результат запуска неизвестен")
                assert calls == ["GET", "POST"]
                assert not settle.is_set()
                settle.set()
                if not reopened:
                    await expect(run).to_be_disabled()
                    retry = result.get_by_role("button", name="Прочитать сохранённый отчёт")
                    await retry.click()
                await expect(result.get_by_role("heading")).to_contain_text("BTCUSDT")
                await expect(result).to_contain_text("не подтверждает завершение")
                await expect(run).to_be_enabled()
                await expect(run).to_have_text("Запустить проверку")
                assert calls == ["GET", "POST", "GET"] and not errors and not engine.ex.positions()
                assert await page.evaluate("document.documentElement.scrollWidth <= innerWidth")
            finally:
                settle.set()
                await browser.close()


@pytest.mark.parametrize("width", [320, 390, 430, 1280])
def test_stalled_research_write_shows_unknown_without_replay(width):
    pytest.importorskip("playwright.async_api")
    chromium = os.environ.get("CHROME_BIN") or shutil.which("chromium")
    if not chromium:
        pytest.skip("Chromium is unavailable")
    asyncio.run(check(width, chromium))
