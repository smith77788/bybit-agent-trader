"""Прогон экранов «Услуги / Центр пользователя / Настройки» в Playwright на демо-счёте. Запуск: python tests/services_ui.py"""
import asyncio
import json
import os
import shutil
from pathlib import Path
from tempfile import TemporaryDirectory

from aiohttp.test_utils import TestServer
from playwright.async_api import async_playwright

from test_terminal import terminal_app, header
from tradebot import services_api


class Bot:
    def __init__(self): self.sent = []
    async def send_message(self, uid, text): self.sent.append(text)
    async def send_document(self, uid, document, filename, caption=""): self.sent.append(filename)


async def check():
    with TemporaryDirectory() as d, TemporaryDirectory() as images:
        target = Path(os.getenv("SCREENSHOTS", images))
        target.mkdir(parents=True, exist_ok=True)
        app, engine, agent = terminal_app(Path(d))
        bot = Bot()
        services_api.register_routes(app, engine.s, engine, agent, bot)
        async with TestServer(app) as server, async_playwright() as pw:
            browser = await pw.chromium.launch(executable_path=shutil.which("chromium") or "/opt/pw-browsers/chromium")
            page = await browser.new_page(viewport={"width": 390, "height": 844}, has_touch=True, is_mobile=True,
                                          device_scale_factor=int(os.getenv("DPR", "1")))
            page.set_default_timeout(6000)
            errors = []
            page.on("pageerror", lambda e: errors.append(str(e)))
            page.on("dialog", lambda dlg: asyncio.ensure_future(dlg.accept()))
            url = str(server.make_url("/"))
            auth = json.dumps(header()["X-Init-Data"])

            async def route(r):
                if r.request.url.startswith(url):
                    return await r.continue_()
                if r.request.url.startswith("https://telegram.org/"):
                    return await r.fulfill(content_type="application/javascript",
                                           body="window.Telegram={WebApp:{ready(){},expand(){},close(){},initData:" + auth + "}}")
                await r.abort()

            async def snap(name):
                await page.wait_for_timeout(250)
                assert await page.evaluate("document.body.scrollWidth <= innerWidth"), name
                assert not errors, errors
                await page.screenshot(path=target / (name + ".png"))

            await page.route("**/*", route)
            await page.goto(url)
            await page.wait_for_selector(".price")
            await page.wait_for_selector("#svcAvatar")
            await snap("header")

            # Услуги: каталог, поиск, избранное
            await page.click('[aria-label="Услуги"]')
            await page.wait_for_selector(".svc-tile")
            await snap("services")
            await page.click("#svcEdit")
            await page.click('.svc-tile[data-svc="pulse"]')
            await page.click("#svcEdit")
            await page.wait_for_selector('.svc-mini[data-svc="pulse"]')
            await page.fill("#svcQuery", "риск")
            assert await page.locator(".svc-tile").count() == 1
            await page.fill("#svcQuery", "")

            # Депозит демо-счёта
            await page.click('.svc-tile[data-svc="deposit"]')
            await page.click('[data-v="500"]')
            await page.click("#svcF .svc-accent")
            await page.wait_for_selector("#svcToast:not([hidden])")
            assert engine.ex.cash > 1400, engine.ex.cash
            await snap("deposit")
            await page.click("#svcBack")

            # Калькулятор позиции
            await page.click('.svc-tile[data-svc="calc"]')
            await page.fill("#cEntry", "100")
            await page.fill("#cStop", "98")
            await page.fill("#cTp", "106")
            assert "количество" in await page.inner_text("#cOut")
            await snap("calc")
            await page.click("#svcBack")

            # Оповещения о цене
            await page.click('.svc-tile[data-svc="alerts"]')
            await page.fill("#svcSym", "ETHUSDT")
            await page.fill("#svcPx", "99999")
            await page.click("#svcF .svc-accent")
            await page.wait_for_selector(".svc-alert")
            await snap("alerts")
            await page.click("#svcBack")

            # Пульс рынка
            await page.click('.svc-tile[data-svc="pulse"]')
            await page.wait_for_selector(".svc-mrow")
            await snap("pulse")
            await page.click("#svcBack")

            # Экспорт сделок в чат
            await page.click('.svc-tile[data-svc="export"]')
            await page.click("#svcGo")
            await page.wait_for_selector("#svcToast:not([hidden])")
            assert any(str(x).endswith(".csv") for x in bot.sent)
            await page.click("#svcBack")
            await page.click("#svcBack")
            assert await page.locator("#svc").is_hidden()

            # Центр пользователя: вкладки, PIN, цвета
            await page.click("#svcAvatar")
            await page.wait_for_selector(".svc-profile")
            await snap("profile")
            await page.click('[data-tab="security"]')
            await snap("security")
            await page.click('[data-open="pin"]')
            await page.fill("#pNew", "2468")
            await page.click("#svcF .svc-accent")
            await page.wait_for_selector(".svc-profile")
            assert engine.j.get("pin:42")
            await page.click('[data-tab="general"]')
            await page.click("#svcColors")
            await page.wait_for_function("document.documentElement.classList.contains('svc-red-up')")
            await snap("general")
            await page.click('[data-tab="params"]')
            await snap("params")
            await page.click("#svcBack")

            # Переход на реальный экран приложения
            await page.evaluate("Services.open('autopilot')")
            assert await page.locator("#svc").is_hidden()
            await page.evaluate("Services.open('withdraw')")
            await page.fill("#svcAmt", "10")
            await page.fill("#svcPin", "2468")
            await page.click("#svcF .svc-accent")
            await page.wait_for_selector("#svcToast:not([hidden])")
            await snap("withdraw")
            assert not errors, errors
            await browser.close()
        print("services UI ok:", target)


if __name__ == "__main__":
    asyncio.run(check())
