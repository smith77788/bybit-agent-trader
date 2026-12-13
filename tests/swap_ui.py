"""Прогон экрана встроенного обмена (своп, non-custodial) в Playwright на демо-провайдерах.
Запуск: python tests/swap_ui.py   (скриншоты — в $SCREENSHOTS, иначе во временную папку)."""
import asyncio
import json
import os
import shutil
from pathlib import Path
from tempfile import TemporaryDirectory

from aiohttp.test_utils import TestServer
from playwright.async_api import async_playwright

from test_terminal import terminal_app, header
from tradebot import services_api, swap

ETH_ADDR = "0x" + "ab" * 20


async def check():
    with TemporaryDirectory() as d, TemporaryDirectory() as images:
        target = Path(os.getenv("SCREENSHOTS", images))
        target.mkdir(parents=True, exist_ok=True)
        app, engine, agent = terminal_app(Path(d))
        services_api.register_routes(app, engine.s, engine, agent, None)
        swap.register_routes(app, engine)
        async with TestServer(app) as server, async_playwright() as pw:
            browser = await pw.chromium.launch(executable_path=shutil.which("chromium") or "/opt/pw-browsers/chromium")
            page = await browser.new_page(viewport={"width": 390, "height": 844}, has_touch=True, is_mobile=True,
                                          device_scale_factor=int(os.getenv("DPR", "1")))
            page.set_default_timeout(6000)
            errors = []
            page.on("pageerror", lambda e: errors.append(str(e)))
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
            await page.wait_for_selector("#swEntry")
            await snap("swap-header")

            # Экран обмена: демо-плашка, котировки нескольких провайдеров, лучшая помечена
            await page.click("#swEntry")
            await page.wait_for_selector(".sw-demo")
            await page.select_option("#swTo", "ETH")
            await page.fill("#swAmt", "1000")
            await page.wait_for_selector("#swQuotes:not(.sw-loading) .sw-q[data-pick]")
            assert await page.locator("#swQuotes .sw-q[data-pick]").count() == 3
            assert await page.locator(".sw-best").count() == 1
            first = await page.locator("#swQuotes .sw-q[data-pick]").first.get_attribute("class")
            assert "sw-best" in first
            assert "Лучшая цена" in await page.inner_text(".sw-best")
            assert (await page.inner_text("#swOut")) != "—"
            await snap("swap-quotes")

            # Сумма ниже минимума у части провайдеров — показаны как недоступные
            await page.fill("#swAmt", "7")
            await page.wait_for_selector("#swQuotes:not(.sw-loading) .sw-off")
            assert await page.locator("#swQuotes .sw-q[data-pick]").count() == 1
            await snap("swap-minimum")

            # Переворот пары
            await page.fill("#swAmt", "0.5")
            await page.click("#swFlip")
            assert await page.input_value("#swFrom") == "ETH" and await page.input_value("#swTo") == "USDT"
            await page.wait_for_selector(".sw-best")

            # Передача провайдеру: адрес пользователя проверяется, наших адресов нет
            await page.click("#swFlip")
            await page.fill("#swAmt", "1000")
            await page.wait_for_selector("#swQuotes:not(.sw-loading) .sw-q[data-pick]")
            out = await page.inner_text("#swOut")
            await page.click(".sw-best")
            assert out.replace("\xa0", " ").split()[0] in (await page.inner_text(".sw-sum")).replace("\xa0", " ")
            await page.fill("#swPayout", "не-адрес")
            await page.click("#swGo")
            await page.wait_for_selector("#swErr:not(:empty)")
            assert "Адрес получения" in await page.inner_text("#swErr")
            await page.fill("#swPayout", ETH_ADDR)
            await page.click("#swGo")
            await page.wait_for_selector(".sw-steps")
            assert "ничего не отправляйте" in await page.inner_text(".sw-steps")
            assert await page.locator("#swSteps a").count() == 0
            await snap("swap-handoff")

            await page.click("#swBack")
            await page.wait_for_selector("#swQuotes")
            await page.click("#swBack")
            assert await page.locator("#swap").is_hidden()
            assert not errors, errors
            await browser.close()
        print("swap UI ok:", target)


if __name__ == "__main__":
    asyncio.run(check())
