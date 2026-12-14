"""Интеграция новых экранов в основную навигацию index.html (paper, Playwright).

Запуск: python tests/nav_integration_ui.py [папка_для_скриншотов]
Поднимает реальный Mini App (index.html + все модули) с бумажной биржей, подставляет подписанный
initData и проверяет, что нижние вкладки открывают НОВЫЕ экраны:
  Главная → ui-home, Рынки → ui-home, График → UITrade.chart, Торговать → UITrade.trade, Активы → UITrade.assets.
Падает при любой ошибке JS на странице.
"""
import asyncio
import json
import os
import shutil
import sys
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import AsyncMock

from aiohttp.test_utils import TestServer
from playwright.async_api import async_playwright

sys.path[:0] = [str(Path(__file__).parent), str(Path(__file__).parent.parent)]
from test_terminal import header, terminal_app  # noqa: E402
from tradebot import autopilot, mission_api, services_api  # noqa: E402


async def check(shots: Path | None):
    with TemporaryDirectory() as root:
        app, engine, agent = terminal_app(Path(root))
        autopilot.register_routes(app, autopilot.Autopilot(engine, agent), AsyncMock())
        mission_api.register_routes(app, agent, AsyncMock())
        services_api.register_routes(app, engine.s, engine, agent, AsyncMock())
        async with TestServer(app) as server, async_playwright() as pw:
            url = str(server.make_url("/"))
            exe = shutil.which("chromium") or "/opt/pw-browsers/chromium"
            browser = await pw.chromium.launch(**({"executable_path": exe} if Path(exe).exists() else {}))
            page = await browser.new_page(viewport={"width": 390, "height": 844}, is_mobile=True,
                                          has_touch=True, device_scale_factor=2)
            page.set_default_timeout(8000)
            errors = []
            page.on("pageerror", lambda e: errors.append(str(e)))
            page.on("console", lambda m: print("console.error:", m.text) if m.type == "error" else None)
            auth = json.dumps(header()["X-Init-Data"])
            await page.route("https://telegram.org/**", lambda r: r.fulfill(
                content_type="application/javascript",
                body="window.Telegram={WebApp:{ready(){},expand(){},initData:" + auth + "}}"))

            async def snap(name):
                if shots:
                    await page.wait_for_timeout(350)
                    await page.screenshot(path=str(shots / f"{name}.png"))

            await page.goto(url)
            # Старт на «Главной» (ui-home ставит её по готовности).
            await page.wait_for_selector("#home:not([hidden])")
            await snap("home")

            # Нижняя панель вкладок — это <nav> непосредственно в <body> (внутренний <nav> «Главной» не он).
            BAR = "body > nav"
            await page.wait_for_selector(f"{BAR}:not([hidden])")
            labels = await page.eval_on_selector(
                BAR, "n => [...n.querySelectorAll('button')].map(b => b.textContent.trim())")
            for label in ("Главная", "Рынки", "График", "Торговать", "Активы"):
                assert label in labels, f"нет вкладки «{label}» в навигации: {labels!r}"
            assert "Терминал" not in labels and "Агент" not in labels, f"остались старые подписи: {labels!r}"

            # График → UITrade.chart монтируется в #trade, старый терминал скрыт.
            await page.click(f'{BAR} [data-go="trade"]')
            await page.wait_for_selector("#trade:not([hidden]) .ut-host.uit")
            assert not await page.locator("#trade #marketRail").is_visible(), "старый терминал виден"
            await snap("chart")

            # Торговать → UITrade.trade монтируется в #agent (вкладки Позиции/Ордера/Миссия).
            await page.click(f'{BAR} [data-go="agent"]')
            await page.wait_for_selector("#agent:not([hidden]) .ut-host.uit")
            trade_txt = await page.inner_text("#agent .ut-host")
            assert "Миссия" in trade_txt or "Позиции" in trade_txt, f"экран «Торговать» пуст: {trade_txt[:200]!r}"
            await snap("trade")

            # Основной экран, не standalone preview: одинаковые условия до согласия
            # для пресета и своей миссии; отмена не отправляет POST.
            mission_starts = []
            page.on("request", lambda r: mission_starts.append(r.url)
                    if r.method == "POST" and r.url.endswith("/api/mission/start") else None)
            trade = page.locator("#agent .ut-host")
            await trade.get_by_role("tab", name="Миссия").click()
            await trade.locator(".preset").first.wait_for()
            mission_copy = await trade.inner_text()
            assert "фактический убыток может быть больше" in mission_copy
            assert "Достижение цели не гарантировано" in mission_copy
            assert "максимальный убыток" not in mission_copy
            for custom in (False, True):
                if custom:
                    await trade.locator('[data-m="budget"]').fill("5")
                    await trade.locator('[data-m="target"]').fill("50")
                    await trade.get_by_role("button", name="Запустить миссию").click()
                else:
                    await trade.locator(".preset").first.click()
                dialog = page.get_by_role("dialog")
                await dialog.wait_for()
                consent_copy = await dialog.inner_text()
                assert "Фактический убыток может превысить бюджет" in consent_copy
                assert "достижение цели не гарантировано" in consent_copy
                assert "максимальный убыток" not in consent_copy
                await dialog.get_by_role("button", name="Отмена").click()
                await dialog.wait_for(state="hidden")
            assert not mission_starts, mission_starts

            # Активы → UITrade.assets монтируется в #account.
            await page.click(f'{BAR} [data-go="account"]')
            await page.wait_for_selector("#account:not([hidden]) .ut-host.uit")
            await snap("assets")

            # Рынки (ui-home) по-прежнему работают.
            await page.click(f'{BAR} [data-go="markets"]')
            await page.wait_for_selector("#markets:not([hidden]) #uiMarkets")
            await snap("markets")

            # Возврат на График — экран перемонтируется без ошибок.
            await page.click(f'{BAR} [data-go="trade"]')
            await page.wait_for_selector("#trade:not([hidden]) .ut-host.uit")

            assert not errors, errors
            await browser.close()
    print("nav_integration_ui: OK")


if __name__ == "__main__":
    dst = Path(sys.argv[1]) if len(sys.argv) > 1 else (Path(os.getenv("SCREENSHOTS")) if os.getenv("SCREENSHOTS") else None)
    if dst:
        dst.mkdir(parents=True, exist_ok=True)
    asyncio.run(check(dst))
