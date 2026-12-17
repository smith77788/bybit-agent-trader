"""Экраны ui-trade (График / Торговать / Активы) на настоящем бэкенде в paper-режиме.

Запуск: python tests/ui_trade_screens.py [папка_для_скриншотов]
Поднимает подписанный Mini App с бумажной биржей, открывает /static/ui-trade/preview.html в Chromium
(мобильный вьюпорт), проходит сценарий: график → сделка по сигналу → подтверждение → позиция в «Активах»,
миссия по шаблону и её остановка. Падает при любой ошибке JS на странице.
"""
import asyncio
import json
import shutil
import sys
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import AsyncMock

from aiohttp.test_utils import TestServer
from playwright.async_api import async_playwright

sys.path[:0] = [str(Path(__file__).parent), str(Path(__file__).parent.parent)]
from test_terminal import header, terminal_app  # noqa: E402
from tradebot import autopilot, mission_api  # noqa: E402


async def check(shots: Path | None):
    with TemporaryDirectory() as root:
        app, engine, agent = terminal_app(Path(root))
        autopilot.register_routes(app, autopilot.Autopilot(engine, agent), AsyncMock())
        mission_api.register_routes(app, agent, AsyncMock())
        async with TestServer(app) as server, async_playwright() as pw:
            url = str(server.make_url("/static/ui-trade/preview.html"))
            exe = shutil.which("chromium") or "/opt/pw-browsers/chromium"
            browser = await pw.chromium.launch(**({"executable_path": exe} if Path(exe).exists() else {}))
            page = await browser.new_page(viewport={"width": 390, "height": 844}, is_mobile=True, has_touch=True,
                                          device_scale_factor=2)
            page.set_default_timeout(8000)
            errors = []
            page.on("pageerror", lambda e: errors.append(str(e)))
            # Telegram SDK недоступен в песочнице: подставляем подписанный initData.
            init = json.dumps(header()["X-Init-Data"])
            await page.route("https://telegram.org/**", lambda r: r.fulfill(
                body=f"window.Telegram={{WebApp:{{initData:{init},ready(){{}},expand(){{}}}}}};",
                content_type="application/javascript"))

            async def shot(name):
                if shots:
                    await page.wait_for_timeout(400)
                    await page.screenshot(path=str(shots / f"{name}.png"))

            # 1. График
            await page.goto(url + "#chart")
            await page.wait_for_selector(".uit .plot canvas")
            await page.wait_for_function("!document.querySelector('[data-part=status]') || document.querySelector('[data-part=status]').hidden")
            await page.wait_for_selector("[data-part=quote] .last:not(:empty)")
            assert "BTC" in await page.inner_text(".pairbtn")
            await page.wait_for_selector("[data-part=signal] h3")
            await shot("1-chart")
            await page.click("[data-iv='60']")
            await page.click("[data-ind='boll']")
            await page.wait_for_timeout(300)

            # Выбор пары через лист поиска
            await page.click("[data-act=pair]")
            await page.fill(".uit-sheet .search", "ETH")
            await page.click(".uit-sheet [data-sym=ETHUSDT]")
            await page.wait_for_function("document.querySelector('.pairbtn').textContent.includes('ETH')")

            # 2. Торговать
            await page.click(".uit-nav [data-go=trade]")
            await page.wait_for_selector("[data-part=book] .lvl")
            await page.wait_for_function("document.querySelector('[data-part=avail]').textContent.includes('USDT')")
            assert "ETH" in await page.inner_text(".pairbtn")
            await page.click("[data-pct='25']")
            assert float(await page.input_value("[data-in=amount]")) > 0
            await page.click("[data-side=Buy]")
            px = 3241.55
            await page.fill("[data-in=amount]", "100")
            await page.fill("[data-in=stop]", str(round(px * 0.985, 2)))
            await page.fill("[data-in=target]", str(round(px * 1.04, 2)))
            assert "USDT" in await page.inner_text("[data-part=risk]")
            await shot("2-trade")
            await page.click("[data-act=submit]")
            sheet_or_toast = await page.wait_for_selector(".uit-sheet [data-ok], [role=status]")
            if await sheet_or_toast.get_attribute("data-ok") is None:
                raise AssertionError("Предпросмотр отклонён: " + await sheet_or_toast.inner_text())
            await page.evaluate("window.originalClock = Date.now; Date.now = () => originalClock() + 31000")
            await page.wait_for_function("document.querySelector('.uit-sheet [data-ok]').disabled")
            assert "истёк" in await page.inner_text(".uit-sheet [data-expiry]")
            assert not engine.ex.positions()
            await page.click(".uit-sheet [data-close]")
            await page.evaluate("Date.now = originalClock")
            await page.click("[data-act=submit]")
            await page.wait_for_selector(".uit-sheet [data-ok]:enabled")
            await shot("3-confirm")
            await page.click(".uit-sheet [data-ok]")
            await page.wait_for_function("document.querySelector('[data-tab=positions]').textContent.includes('(1)')")
            await page.wait_for_selector("[data-close-pos=ETHUSDT]")
            await shot("4-position")

            # 3. Миссия: шаблон → активна → остановка
            await page.click("[data-close-pos=ETHUSDT]")
            await page.click(".uit-sheet [data-ok]")
            await page.wait_for_function("document.querySelector('[data-tab=positions]').textContent.includes('(0)')")
            await page.locator(".uit-sheet [data-close]").click()
            await page.click("[data-tab=mission]")
            await page.wait_for_selector(".preset")
            await shot("5-mission")
            await page.click(".preset")
            await page.click(".uit-sheet [data-ok]")
            await page.wait_for_selector("[data-act=stop-mission]")
            await shot("6-mission-active")
            await page.click("[data-act=stop-mission]")
            await page.click(".uit-sheet [data-ok]")
            await page.wait_for_selector(".preset")

            # 4. Активы
            await page.click(".uit-nav [data-go=assets]")
            await page.wait_for_selector(".total .big")
            assert "USDT" in await page.inner_text(".total")
            await shot("7-assets")
            await page.click("[data-tab=history]")
            await page.wait_for_selector(".item, .empty")
            await shot("8-history")
            await page.click("[data-act=hide]")
            assert "••••" in await page.inner_text(".total .big")
            await page.click("[data-tab=limits]")
            await page.wait_for_selector(".kv")
            await page.click("[data-act=hide]")

            assert not errors, errors
            await browser.close()
    print("ui-trade: OK")


if __name__ == "__main__":
    out = Path(sys.argv[1]) if len(sys.argv) > 1 else None
    if out:
        out.mkdir(parents=True, exist_ok=True)
    asyncio.run(check(out))
