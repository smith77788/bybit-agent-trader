"""Saved reports from the same instant remain separately selectable."""
import json
import os
import shutil

import pytest
from aiohttp.test_utils import TestServer

from terminal_research_pair_ui import reading
from test_terminal import header, terminal_app


@pytest.mark.asyncio
@pytest.mark.parametrize("width", [320, 390, 430, 1280])
async def test_history_buttons_distinguish_equal_timestamps_without_rerunning(tmp_path, width):
    playwright = pytest.importorskip("playwright.async_api")
    chrome = os.getenv("CHROME_BIN") or shutil.which("chromium")
    if not chrome:
        pytest.skip("Chromium is unavailable")

    app, engine, _ = terminal_app(tmp_path)
    proof = header()["X-Init-Data"]
    latest, older, oldest = (reading("BTCUSDT") for _ in range(3))
    for row, label in zip((latest, older, oldest), ("SAVED_A", "SAVED_B", "SAVED_C")):
        row["report"]["summary"] = f"fixture\n{label}\n"
    latest["previous"] = [older, reading("SOLUSDT"), oldest]
    writes, reads, errors = [], [], []

    async with TestServer(app) as server, playwright.async_playwright() as pw:
        base = str(server.make_url("/"))
        browser = await pw.chromium.launch(executable_path=chrome)
        page = await browser.new_page(
            viewport={"width": width, "height": 820}, is_mobile=width < 600, has_touch=True,
        )
        page.set_default_timeout(5500)
        page.on("pageerror", lambda e: errors.append(str(e)))

        async def route(r):
            req = r.request
            if req.url.startswith("https://telegram.org/"):
                return await r.fulfill(content_type="application/javascript", body=(
                    "window.Telegram={WebApp:{ready(){},expand(){},initData:" + json.dumps(proof) + "}}"
                ))
            if not req.url.startswith(base):
                return await r.abort()
            if req.method != "GET":
                writes.append(req.url)
                return await r.abort()
            if req.url.endswith("/api/autopilot"):
                return await r.fulfill(json={"paper_control": True, "enabled": False})
            if not req.url.endswith("/api/lab"):
                return await r.continue_()
            reads.append((await req.all_headers())["x-init-data"])
            return await r.fulfill(json=latest)

        try:
            await page.route("**/*", route)
            await page.goto(base)
            await page.locator("body > nav [data-go=lab]").tap()
            await page.locator("#labResearch > summary").tap()
            result = page.locator("#result")
            await playwright.expect(result).to_contain_text("SAVED_A")
            buttons = page.locator("#labHistory").get_by_role("button")
            await playwright.expect(buttons).to_have_count(3)
            names = await buttons.all_text_contents()
            assert len(set(names)) == 3, names
            assert names[0] == "Последний"
            for index, label in ((2, "SAVED_C"), (1, "SAVED_B"), (0, "SAVED_A")):
                button = page.locator("#labHistory").get_by_role("button", name=names[index], exact=True)
                await button.tap()
                await playwright.expect(button).to_have_attribute("aria-pressed", "true")
                await playwright.expect(result).to_contain_text(label)
            assert reads == [proof]
            assert not writes and not errors and not engine.ex.positions()
            assert await page.evaluate("document.documentElement.scrollWidth <= innerWidth")
        finally:
            await browser.close()
