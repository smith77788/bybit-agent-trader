"""Real signed Mini App toggle, synthetic paper execution only."""
import asyncio
import json
from pathlib import Path
import shutil
from tempfile import TemporaryDirectory

from aiohttp.test_utils import TestServer
from playwright.async_api import async_playwright
import pytest

from test_autopilot_paper_boundary import configured_engine
from test_terminal import header


async def check():
    with TemporaryDirectory() as tmp, pytest.MonkeyPatch.context() as monkeypatch:
        app, engine, autopilot = configured_engine(Path(tmp),monkeypatch)
        async with TestServer(app) as server, async_playwright() as pw:
            browser = await pw.chromium.launch(executable_path=shutil.which("chromium"))
            page = await browser.new_page(viewport={"width":320,"height":667}, is_mobile=True, has_touch=True)
            page.set_default_timeout(4500)
            url = str(server.make_url("/"))
            auth = json.dumps(header()["X-Init-Data"])
            writes,errors=[],[]
            hold_status = fail_state = pause_state = fail_status = False
            status_override = None
            pending, release = asyncio.Event(), asyncio.Event()
            page.on("pageerror",lambda e:errors.append(str(e)))
            async def route(r):
                if r.request.url.startswith(url):
                    if fail_state and r.request.method == "GET" and r.request.url.endswith("/api/state"):
                        return await r.fulfill(status=503, json={"error":"test state failure"})
                    if pause_state and r.request.method == "GET" and r.request.url.endswith("/api/state"):
                        response = await r.fetch()
                        return await r.fulfill(response=response, json={**await response.json(), "paused":True})
                    if fail_status and r.request.method == "GET" and r.request.url.endswith("/api/autopilot"):
                        return await r.fulfill(status=503, json={"error":"test status failure"})
                    if status_override is not None and r.request.method == "GET" and r.request.url.endswith("/api/autopilot"):
                        response = await r.fetch()
                        return await r.fulfill(response=response, json={**await response.json(), **status_override})
                    if hold_status and r.request.method == "GET" and r.request.url.endswith("/api/autopilot"):
                        pending.set()
                        await release.wait()
                    if r.request.method!="GET":
                        writes.append((r.request.url,r.request.post_data_json))
                    return await r.continue_()
                if r.request.url.startswith("https://telegram.org/"):
                    return await r.fulfill(content_type="application/javascript",body=
                        "window.Telegram={WebApp:{ready(){},expand(){},initData:"+auth+"}}")
                await r.abort()
            await page.route("**/*",route)
            await page.goto(url)
            await page.wait_for_selector("#home:not([hidden])")
            await page.click("body > nav [data-go=lab]")
            button=page.locator("#autopilotToggle")
            await button.wait_for(state="visible")
            await button.click()
            await page.click("#autopilotCancel")
            assert not writes and not autopilot.config()["enabled"]
            # A refresh must retire an already-open confirmation. In flight or after
            # the refresh, its old snapshot must never be used to toggle the account.
            await button.click()
            hold_status = True
            await page.evaluate("void loadAutopilotStatus(true)")
            await asyncio.wait_for(pending.wait(), 4)
            assert await button.is_disabled()
            assert not await page.locator("#autopilotConfirm").is_visible()
            release.set()
            hold_status = False
            await page.get_by_text("Выключен настройками").wait_for()
            assert not writes and not autopilot.config()["enabled"]
            # A background poll can fail even when account state is healthy.
            await button.click()
            fail_status = True
            await page.evaluate("loadAutopilotStatus()")
            await page.get_by_text("Статус недоступен").wait_for()
            assert not await page.locator("#autopilotConfirm").is_visible()
            assert await page.locator("#autopilotRefresh").is_enabled()
            fail_status = False
            await page.evaluate("loadAutopilotStatus()")
            await page.get_by_text("Выключен настройками").wait_for()
            assert not await page.locator("#autopilotConfirm").is_visible()
            assert not writes
            await button.click()
            await page.evaluate("loadAutopilotStatus()")
            assert await page.locator("#autopilotConfirm").is_visible(), "Unchanged status dismissed valid confirmation"
            await page.click("#autopilotCancel")
            # A second session or a changed permission can supersede local consent.
            for changed_status in ({"enabled": True}, {"paper_control": False}):
                await button.click()
                status_override = changed_status
                await page.evaluate("loadAutopilotStatus()")
                assert not await page.locator("#autopilotConfirm").is_visible(), "Changed status retained obsolete confirmation"
                status_override = None
                await page.evaluate("loadAutopilotStatus()")
                await page.get_by_text("Выключен настройками").wait_for()
                assert not await page.locator("#autopilotConfirm").is_visible()
                assert not writes
            await button.click()
            fail_state = True
            await page.evaluate("loadState()")
            # A valid signed setting still renders, but cannot authorize Start.
            await page.get_by_text("Состояние счёта недоступно.").wait_for()
            assert await button.is_disabled()
            assert not await page.locator("#autopilotConfirm").is_visible()
            assert not writes and not autopilot.config()["enabled"]
            fail_state = False
            await page.evaluate("loadState()")
            await page.get_by_text("Статус настройки не подтверждает").wait_for(timeout=1000)
            await button.click()
            pause_state = True
            await page.evaluate("loadState()")
            await page.get_by_text("Счёт на паузе.").wait_for()
            assert await button.is_disabled()
            assert not await page.locator("#autopilotConfirm").is_visible(), "Paused account retained the obsolete Start confirmation"
            pause_state = False
            await page.evaluate("loadState()")
            await page.get_by_text("Статус настройки не подтверждает").wait_for()
            assert not await button.is_disabled() and not writes
            await button.click()
            await page.click("#autopilotConfirm")
            await page.get_by_text("Разрешён настройками").wait_for()
            assert autopilot.config()["enabled"] and not engine.ex.positions()
            assert await asyncio.to_thread(autopilot.tick)
            assert len(engine.ex.positions())==1
            pause_state = True
            await page.evaluate("loadState()")
            assert not await button.is_disabled()
            await button.click()
            await page.click("#autopilotConfirm")
            await page.get_by_text("Выключен настройками").wait_for()
            assert not autopilot.config()["enabled"] and not (await asyncio.to_thread(autopilot.tick))
            assert len(engine.ex.positions())==1
            assert [p for _,p in writes]==[{"enabled":True},{"enabled":False}]
            assert all(u.endswith("/api/autopilot") for u,_ in writes) and not errors
            for width,height in [(320,667),(390,844),(430,932),(1280,840)]:
                await page.set_viewport_size({"width":width,"height":height})
                assert await page.evaluate("document.documentElement.scrollWidth <= innerWidth")
            await browser.close()
            print("OK — confirm/cancel/start, signed API and actual paper order, stop retains existing position")


if __name__ == "__main__":
    asyncio.run(check())
