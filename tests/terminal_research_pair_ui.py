"""Signed mobile shell with a synthetic research API; no exchange requests or orders."""
import asyncio
import json
import shutil
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import AsyncMock

from aiohttp.test_utils import TestServer
from playwright.async_api import async_playwright, expect

from test_terminal import header, terminal_app
from tradebot import autopilot, mission_api, services_api


def reading(symbol):
    # Match the default timeframe of terminal_app; interval-specific tests override it.
    return {"symbol": symbol, "ts": 1760000000, "report": {
        "interval": "60", "holdout_ts": 1760000000000, "last_ts": 1760003600000,
        "baseline": {"ret_pct": 0.5, "trades": 2}, "summary": "fixture\nfinished\n",
        "trials": [], "min_trades": 1, "max_dd": 10, "bars": 1000,
        "assumptions": {"fee_bps": 1, "slip_bps": 1},
    }}


async def main():
    with TemporaryDirectory() as root:
        app, engine, agent = terminal_app(Path(root))
        autopilot.register_routes(app, autopilot.Autopilot(engine, agent), AsyncMock())
        mission_api.register_routes(app, agent, AsyncMock())
        services_api.register_routes(app, engine.s, engine, agent, AsyncMock())
        token = header()["X-Init-Data"]
        async with TestServer(app) as server, async_playwright() as pw:
            url = str(server.make_url("/"))
            browser = await pw.chromium.launch(executable_path=shutil.which("chromium"))
            for width in (320, 390, 430, 1280):
                page = await browser.new_page(viewport={"width": width, "height": 844},
                                              is_mobile=width < 600, has_touch=width < 600)
                page.set_default_timeout(6500)
                current = reading("BTCUSDT")
                started, release, finished = asyncio.Event(), asyncio.Event(), asyncio.Event()
                hold_read, read_started, read_finished = asyncio.Event(), asyncio.Event(), asyncio.Event()
                delay_next = False
                writes, errors = [], []
                page.on("pageerror", lambda e: errors.append(str(e)))

                async def route(r):
                    nonlocal current, delay_next
                    if r.request.url.startswith(url):
                        method = r.request.method
                        if not r.request.url.endswith("/api/lab"):
                            if method == "GET":
                                return await r.continue_()
                            writes.append(r.request.url)
                            return await r.fulfill(status=400, json={"error": "unexpected write"})
                        assert (await r.request.all_headers())["x-init-data"] == token
                        if method == "GET":
                            if delay_next:
                                delay_next = False
                                read_started.set()
                                await hold_read.wait()
                                await r.fulfill(status=403, json={"error": "stale reply"})
                                read_finished.set()
                                return
                            return await r.fulfill(json=current)
                        assert method == "POST"
                        pair = r.request.post_data_json["symbol"]
                        writes.append(pair)
                        started.set()
                        await release.wait()
                        current = reading(pair)
                        await r.fulfill(json=current)
                        finished.set()
                        return
                    if r.request.url.startswith("https://telegram.org/"):
                        return await r.fulfill(content_type="application/javascript", body=
                            "window.Telegram={WebApp:{ready(){},expand(){},initData:" + json.dumps(token) + "}}")
                    await r.abort()

                async def choose(pair):
                    await page.locator("#labSymbol").click()
                    await page.locator(f'#uiMarkets [data-uh-sym="{pair}"]').click()
                    await expect(page.locator("#lab")).to_be_visible()

                try:
                    await page.route("**/*", route)
                    await page.goto(url)
                    await page.wait_for_selector("#home:not([hidden])")
                    await page.locator('body > nav [data-go="lab"]').click()
                    await page.locator("#labResearch > summary").click()
                    result = page.locator("#result")
                    await expect(result.get_by_role("heading")).to_contain_text("BTCUSDT")

                    await choose("ETHUSDT")
                    await expect(result).to_contain_text("Последняя сохранённая проверка")
                    await expect(result.get_by_role("heading")).to_have_count(0)
                    saved = result.get_by_role("button", name="Открыть отчёт BTCUSDT")
                    await expect(saved).to_be_visible()
                    retired_link = await saved.element_handle()
                    await saved.click()
                    await expect(result.get_by_role("heading")).to_contain_text("BTCUSDT")
                    await expect(page.locator("#labSymbol")).to_be_focused()
                    assert writes == [], "reading an existing report must not run a calculation"
                    await choose("ETHUSDT")
                    await expect(saved).to_be_visible()
                    # A button retired by a new read must not switch the selected pair.
                    await retired_link.evaluate("(button) => button.click()")
                    await expect(page.locator("#labSymbol")).to_contain_text("ETH/USDT")
                    assert writes == []

                    await page.locator("#experiment").click()
                    await asyncio.wait_for(started.wait(), timeout=5)
                    await choose("BTCUSDT")
                    await expect(page.locator("#experiment")).to_be_disabled()
                    await expect(result.get_by_role("heading")).to_have_count(0)
                    release.set()
                    await asyncio.wait_for(finished.wait(), timeout=5)
                    await expect(result).to_contain_text("Последняя сохранённая проверка")
                    await expect(result.get_by_role("heading")).to_have_count(0)
                    await expect(page.locator("#experiment")).to_be_enabled()
                    await choose("ETHUSDT")
                    await expect(result.get_by_role("heading")).to_contain_text("ETHUSDT")

                    # A late refusal from a closed previous visit must not lock the new one.
                    delay_next = True
                    await page.locator("#labResearch > summary").click()
                    await page.locator("#labResearch > summary").click()
                    await asyncio.wait_for(read_started.wait(), timeout=5)
                    await choose("BTCUSDT")
                    await expect(result).to_contain_text("Последняя сохранённая проверка")
                    hold_read.set()
                    await asyncio.wait_for(read_finished.wait(), timeout=5)
                    await page.wait_for_timeout(150)
                    await expect(page.locator("#lab")).to_be_visible()
                    await expect(page.locator("#gate")).to_be_hidden()
                    assert writes == ["ETHUSDT"] and not errors, (writes, errors)
                    assert await page.evaluate("document.documentElement.scrollWidth <= innerWidth")
                finally:
                    release.set()
                    hold_read.set()
                    await page.close()
            assert not engine.ex.positions()
            await browser.close()
    print("OK — research scoped to the selected pair at 320/390/430/1280; no trading actions")


if __name__ == "__main__":
    asyncio.run(main())
