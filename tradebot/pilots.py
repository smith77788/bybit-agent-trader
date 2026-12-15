"""Отдельный симулятор и журнал на приглашённого участника Mini App."""
from __future__ import annotations

import asyncio
import logging
from dataclasses import replace
from functools import partial

from aiohttp import web

from . import autopilot, services_api, webapp
from .engine import Engine
from .exchange import BybitExchange, PaperExchange
from .trader_agent import TraderAgent
from .vault import Vault

log = logging.getLogger(__name__)

# Новый маршрут оператора никогда не достаётся гостю автоматически.
READ = {"state", "markets", "book", "chart", "desk", "funding", "symbols", "lab",
        "favorites", "settings", "me", "prefs", "wallet"}
WRITE = {"favorites", "lab", "demo/preview", "demo/confirm", "close", "kill", "resume",
         "prefs", "pin", "funds/paper"}


async def _no_notifications(_text):
    """Команды в личном симуляторе не публикуются операторам."""


class Pilots:
    def __init__(self, settings, operator, bot_name):
        self.settings = settings
        self.history_lock = operator.history_lock
        self.bot_name = bot_name
        self.sessions = {}
        self._opening = asyncio.Lock()
        self._workers = asyncio.Semaphore(4)
        self._stop = asyncio.Event()
        # Только публичные котировки, в том числе при live у оператора.
        self.market = BybitExchange(testnet=False)

    def _engine(self, uid):
        s = replace(self.settings, mode="paper", live_confirm=False, autotrade=False, personal_demo=True,
                    allowed_user_ids={uid}, demo_user_ids=set(), anthropic_enabled=False,
                    bybit_key="", bybit_secret="", data_dir=self.settings.data_dir / "pilots" / str(uid),
                    symbols=list(self.settings.symbols), risk=replace(self.settings.risk))
        ex = PaperExchange(self.market, s.data_dir / "paper.json", s.paper_start_equity, s.fee_bps)
        engine = Engine(s, ex)
        engine.history_lock = self.history_lock
        engine.vault = Vault(engine.j, key="")
        s.bybit_key = s.bybit_secret = ""
        # Весь журнал принадлежит этой симуляции. При рестарте нужно учесть
        # и те закрытия, которые произошли до первого минутного опроса.
        engine.j.set("closed_init", True)
        return engine

    async def _session(self, uid):
        if uid in self.sessions:
            return self.sessions[uid]
        async with self._opening:
            if uid not in self.sessions:
                engine = await asyncio.to_thread(self._engine, uid)
                agent = TraderAgent(engine)
                app = webapp.build_app(engine.s, engine, agent, _no_notifications, self.bot_name, personal=True)
                # Здесь используется только таблица маршрутов. Планировщики
                # оператора и его Telegram-бот к ней не подключаются.
                services_api.register_routes(app, engine.s, engine, agent)
                app.freeze()
                self.sessions[uid] = (app, engine)
            return self.sessions[uid]

    async def dispatch(self, request):
        uid = request[webapp.UID]
        if uid not in self.settings.demo_user_ids or uid in self.settings.allowed_user_ids:
            return web.json_response({"error": "нет доступа"}, status=403)
        path = request.path.removeprefix("/api/")
        method = request.method
        if method == "GET" and path == "autopilot":
            return web.json_response(dict(autopilot.DEFAULT, enabled=False, paper_control=False,
                                          positions=[], orders_today=0))
        if method == "GET" and path == "mission/presets":
            return web.json_response({"presets": [], "max_budget": 0})
        if not ((method == "GET" and path in READ) or (method == "POST" and path in WRITE)):
            return web.json_response({"error": "Недоступно в личном демо-режиме"}, status=409)
        app, engine = await self._session(uid)
        if engine.s.mode != "paper" or not isinstance(engine.ex, PaperExchange):
            return web.json_response({"error": "Симулятор недоступен"}, status=503)
        match = await app.router.resolve(request)
        if match.http_exception:
            return web.json_response({"error": "Маршрут недоступен"}, status=404)
        # Только локальные обработчики, включая собственный аудит и повторную
        # проверку Telegram ID. Переход к операторскому handler невозможен.
        handler = match.handler
        for middleware in reversed(app.middlewares):
            handler = partial(middleware, handler=handler)
        return await handler(request)

    async def _tick(self, uid):
        async with self._workers:
            try:
                _, engine = await self._session(uid)
                if engine.s.mode == "paper" and isinstance(engine.ex, PaperExchange):
                    await asyncio.to_thread(engine.manage)
                    engine.closed_events.clear()
            except Exception as exc:
                log.warning("Personal demo maintenance failed: %s", type(exc).__name__)

    async def _manage(self):
        # Возобновляем сопровождение открытых позиций после рестарта, даже
        # если участник пока не заходил в приложение. Новые счета создаются
        # только при первом авторизованном обращении.
        root = self.settings.data_dir / "pilots"
        while not self._stop.is_set():
            active = [u for u in self.settings.demo_user_ids
                      if u in self.sessions or (root / str(u) / "paper.json").is_file()]
            await asyncio.gather(*(self._tick(u) for u in active))
            try:
                await asyncio.wait_for(self._stop.wait(), timeout=60)
            except TimeoutError:
                pass

    async def lifecycle(self, _app):
        task = asyncio.create_task(self._manage())
        try:
            yield
        finally:
            self._stop.set()
            await task
            for _, engine in self.sessions.values():
                engine.j.db.close()
