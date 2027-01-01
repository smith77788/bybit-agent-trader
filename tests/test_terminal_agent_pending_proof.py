"""Synthetic intercepted chat receipt; never forwards a write to the server."""

import asyncio
import json
import os
import shutil

import pytest
from aiohttp.test_utils import TestServer

from test_terminal import header, terminal_app
from test_terminal_agent_read_proof import desk_result


@pytest.mark.asyncio
@pytest.mark.parametrize("width,transition", [(320, "empty"), (390, "new"), (390, "same")])
async def test_pending_chat_presentation_belongs_to_its_proof(tmp_path, width, transition):
    pw_api = pytest.importorskip("playwright.async_api")
    chromium = os.getenv("CHROME_BIN") or shutil.which("chromium")
    if not chromium:
        pytest.skip("Chromium is unavailable")
    app, engine, _ = terminal_app(tmp_path)
    p1, p2 = header(42)["X-Init-Data"], header(43)["X-Init-Data"]
    async with TestServer(app) as server, pw_api.async_playwright() as pw:
        base = str(server.make_url("/"))
        browser = await pw.chromium.launch(executable_path=chromium)
        page = await browser.new_page(viewport={"width": width, "height": 844},
                                      is_mobile=True, has_touch=True)
        held, release = asyncio.Event(), asyncio.Event()
        posts, errors = [], []
        page.on("pageerror", lambda e: errors.append(str(e)))
        await page.add_init_script("""
            const before = window.setInterval.bind(window);
            window.setInterval = (fn, ms, ...a) => ms === 2000 ? 0 : before(fn, ms, ...a);
        """)

        async def route(r):
            req = r.request
            if req.url.startswith("https://telegram.org/"):
                return await r.fulfill(content_type="application/javascript", body=
                    "window.Telegram={WebApp:{ready(){},expand(){},initData:" + json.dumps(p1) + "}}")
            if not req.url.startswith(base):
                return await r.abort()
            if req.method != "GET":
                posts.append((req.url, (await req.all_headers()).get("x-init-data")))
                if req.method == "POST" and req.url.endswith("/api/chat"):
                    held.set()
                    await release.wait()
                    return await r.fulfill(status=500, json={"error": "OLD_PENDING_ERROR_FIXTURE"})
                return await r.abort()
            if req.url.endswith("/api/state"):
                proof = (await req.all_headers()).get("x-init-data")
                local = await r.fetch()
                assert local.status == 200
                data = await local.json()
                data["agent_enabled"] = True
                data["chat"] = [{"role": "user", "text": "OLD_HISTORY_FIXTURE" if proof == p1 else "NEW_HISTORY_FIXTURE"}]
                return await r.fulfill(response=local, json=data)
            if "/api/desk?" in req.url:
                return await r.fulfill(json=desk_result("desk fixture"))
            if req.url.endswith("/api/autopilot"):
                return await r.fulfill(json={"enabled": False, "paper_control": True, "scan_top": 8,
                                             "orders_today": 0, "max_orders_per_day": 6})
            return await r.continue_()

        await page.route("**/*", route)
        try:
            await page.goto(base)
            await page.locator('body > nav [data-go="lab"]').tap()
            await page.locator('#lab [data-go="desk"]').tap()
            await page.locator('[data-desk="chat"]').tap()
            chat, question = page.locator("#messages"), page.locator("#question")
            submit = page.locator("#chatForm button")
            await pw_api.expect(chat).to_contain_text("OLD_HISTORY_FIXTURE")
            await question.fill("OLD_PENDING_TEXT_FIXTURE")
            await submit.tap()
            await asyncio.wait_for(held.wait(), 3)
            await pw_api.expect(chat).to_contain_text("OLD_PENDING_TEXT_FIXTURE")
            await pw_api.expect(submit).to_be_disabled()
            if transition != "same":
                await page.evaluate("async proof => { Telegram.WebApp.initData=proof; await loadState(); }", p2)
                await pw_api.expect(chat).to_contain_text("NEW_HISTORY_FIXTURE")
                await page.locator('[data-desk="chat"]').tap()
                await pw_api.expect(chat).not_to_contain_text("OLD_PENDING_TEXT_FIXTURE")
                await pw_api.expect(chat).not_to_contain_text("Готовлю ответ")
                await pw_api.expect(submit).to_be_disabled()
                await pw_api.expect(question).to_have_value("")
                if transition == "new":
                    await question.fill("NEW_DRAFT_FIXTURE")
            release.set()
            await pw_api.expect(submit).to_be_enabled()
            await page.wait_for_function("!sending && !accountRequest")
            await pw_api.expect(chat).not_to_contain_text("OLD_PENDING_TEXT_FIXTURE")
            if transition != "same":
                await pw_api.expect(chat).to_contain_text("NEW_HISTORY_FIXTURE")
                await pw_api.expect(question).to_have_value("NEW_DRAFT_FIXTURE" if transition == "new" else "")
                await pw_api.expect(page.locator("#toast")).not_to_contain_text("OLD_PENDING_ERROR_FIXTURE")
            else:
                await pw_api.expect(question).to_have_value("OLD_PENDING_TEXT_FIXTURE")
                await pw_api.expect(page.locator("#toast")).to_contain_text("OLD_PENDING_ERROR_FIXTURE")
            assert posts == [(base + "api/chat", p1)] and not errors and not engine.ex.positions()
        finally:
            release.set()
            await browser.close()
