"""Signed browser proof of demo-setting recovery without any real writes."""
import asyncio
import json
import shutil
from pathlib import Path
from tempfile import TemporaryDirectory

from aiohttp.test_utils import TestServer
from playwright.async_api import async_playwright

from test_terminal import header, terminal_app


async def check(width, applied):
    with TemporaryDirectory() as root:
        app, engine, _ = terminal_app(Path(root))
        async with TestServer(app) as server, async_playwright() as pw:
            url = str(server.make_url("/"))
            browser = await pw.chromium.launch(executable_path=shutil.which("chromium"))
            page = await browser.new_page(viewport={"width": width, "height": 844}, is_mobile=True)
            page.set_default_timeout(3500)
            release = asyncio.Event()
            attempted = asyncio.Event()
            posted, reads, errors = [], [], []
            page.on("pageerror", lambda error: errors.append(str(error)))
            await page.add_init_script("""
                Object.defineProperty(AbortSignal, 'timeout', {value: undefined});
                const realTimeout = window.setTimeout;
                window.setTimeout = (fn, ms, ...args) =>
                    realTimeout(fn, ms === 20000 ? 900 : ms, ...args);
            """)
            proof = json.dumps(header()["X-Init-Data"])

            async def route(r):
                if not r.request.url.startswith(url):
                    if r.request.url.startswith("https://telegram.org/"):
                        return await r.fulfill(content_type="application/javascript", body=
                            "window.Telegram={WebApp:{ready(){},expand(){},initData:"+proof+"}}")
                    return await r.abort()
                if r.request.url.endswith("/api/autopilot"):
                    if r.request.method == "POST":
                        posted.append(r.request.post_data_json)
                        attempted.set()
                        await release.wait()
                        return await r.abort()
                    reads.append(True)
                    return await r.fulfill(json={
                        "enabled": applied and bool(posted), "paper_control": True,
                        "scan_top": 8, "orders_today": 0, "max_orders_per_day": 6,
                    })
                assert r.request.method == "GET"
                return await r.continue_()

            await page.route("**/*", route)
            try:
                await page.goto(url)
                await page.click("body > nav [data-go=lab]")
                await page.get_by_text("Выключен настройками").wait_for()
                await page.click("#autopilotToggle")
                await page.click("#autopilotConfirm")
                await asyncio.wait_for(attempted.wait(), 2)
                pending = await page.evaluate("""() => {
                    const state = document.querySelector("#autopilotData").textContent;
                    const close = document.querySelector("#autopilotCancel");
                    const closeLabel = close.textContent;
                    close.click();
                    document.querySelector('body > nav [data-go=markets]').click();
                    document.querySelector('body > nav [data-go=lab]').click();
                    return {state, closeLabel, returned: document.querySelector("#autopilotData").textContent,
                      refreshDisabled: document.querySelector("#autopilotRefresh").disabled,
                      toggleHidden: document.querySelector("#autopilotToggle").hidden};
                }""")
                assert pending == {
                    "state": "Сохраняем настройку демо-автотрейда…",
                    "closeLabel": "Закрыть",
                    "returned": "Сохраняем настройку демо-автотрейда…",
                    "refreshDisabled": True,
                    "toggleHidden": True,
                }
                await page.get_by_text("Проверьте статус перед повтором:").wait_for(timeout=1700)
                status = "Разрешён настройками" if applied else "Выключен настройками"
                await page.get_by_text(status).wait_for(timeout=1500)
                label = "Остановить демо-автотрейд" if applied else "Запустить демо-автотрейд"
                assert await page.get_by_role("button", name=label).is_enabled()
                assert not await page.locator("#sheet").is_visible()
                assert posted == [{"enabled": True}] and len(reads) >= 2
                assert not errors and not engine.ex.positions()
                print(f"OK — {width}px, applied={applied}, one intercepted POST and fresh GET")
            finally:
                release.set()
                await browser.close()


if __name__ == "__main__":
    for w, state in ((320, True), (390, False), (430, True), (1280, False)):
        asyncio.run(check(w, state))
