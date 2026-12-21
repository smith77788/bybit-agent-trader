"""A saved Paper holdout with no closed trades has no per-trade statistics."""
import json
import os
import shutil

import pytest
from aiohttp.test_utils import TestServer

from terminal_research_pair_ui import reading
from test_terminal import header, terminal_app


@pytest.mark.parametrize("width", [320, 390, 430, 1280])
async def test_saved_holdout_distinguishes_no_trades_from_losses(tmp_path, width):
    playwright = pytest.importorskip("playwright.async_api")
    chromium = os.getenv("CHROME_BIN") or shutil.which("chromium")
    if not chromium:
        pytest.skip("Chromium is unavailable")
    app, _, _ = terminal_app(tmp_path)
    proof = header()["X-Init-Data"]
    current = reading("BTCUSDT")
    current["report"].update(
        selected=["calm"], check=dict(ret_pct=0, trades=0, winrate=0, max_dd_pct=0, avg_r=0),
        stress=dict(ret_pct=0, trades=0), summary="fixture\nДля вывода мало сделок.\n",
    )
    previous = reading("BTCUSDT")
    previous["ts"] -= 60
    previous["report"].update(
        selected=["calm"], check=dict(ret_pct=-1, trades=2, winrate=0, max_dd_pct=1, avg_r=-0.5),
        stress=dict(ret_pct=-1.2, trades=2),
    )
    current["previous"] = [previous]
    writes, errors = [], []
    async with TestServer(app) as server, playwright.async_playwright() as pw:
        origin = str(server.make_url("/"))
        browser = await pw.chromium.launch(executable_path=chromium)
        page = await browser.new_page(viewport={"width": width, "height": 844},
                                      is_mobile=width < 600, has_touch=width < 600)
        page.on("pageerror", lambda e: errors.append(str(e)))

        async def route(req):
            url = req.request.url
            if url.startswith("https://telegram.org/"):
                return await req.fulfill(content_type="application/javascript", body=
                    "window.Telegram={WebApp:{ready(){},expand(){},initData:" + json.dumps(proof) + "}}")
            if not url.startswith(origin):
                return await req.abort()
            if req.request.method != "GET":
                writes.append(url)
                return await req.abort()
            if url.endswith("/api/lab"):
                assert (await req.request.all_headers())["x-init-data"] == proof
                return await req.fulfill(json=current)
            return await req.continue_()

        try:
            await page.route("**/*", route)
            await page.goto(origin)
            await page.locator('body > nav [data-go="lab"]').click()
            await page.locator("#labResearch > summary").click()
            result = page.locator("#result")
            expect = playwright.expect
            await expect(result.get_by_text("Базовая стратегия", exact=True)).to_be_visible()
            await expect(result.get_by_text("Нет сделок", exact=True)).to_have_count(2)
            await expect(result.get_by_text("Винрейт", exact=True)).to_have_count(0)
            await expect(result.get_by_text("Средний R", exact=True)).to_have_count(0)
            await expect(result).to_contain_text("Для вывода мало сделок.")
            await page.locator('#labHistory [data-report="1"]').click()
            await expect(result.get_by_text("Винрейт", exact=True)).to_be_visible()
            await expect(result.get_by_text("Средний R", exact=True)).to_be_visible()
            await expect(result.get_by_text("Нет сделок", exact=True)).to_have_count(0)
            assert not writes and not errors
        finally:
            await browser.close()
