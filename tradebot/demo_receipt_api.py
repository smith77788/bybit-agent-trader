"""Read-only lookup adapter for the manual Paper receipt draft.

Register only under the Mini App's signed auth middleware, after the receipt
writer and model reconciliation are integrated. The token is sent in the
body so it is not written to request URLs. No order commands live here.
"""
from __future__ import annotations

import asyncio
import sqlite3
from collections.abc import Callable
from dataclasses import asdict

from aiohttp import web

from .demo_receipts import DemoReceipts


def register_lookup(
    app: web.Application, store: DemoReceipts, owner_key: web.RequestKey[int],
    *, mode: Callable[[], str],
) -> None:
    def reply(body: dict, status: int = 200) -> web.Response:
        return web.json_response(body, status=status, headers={"Cache-Control": "private, no-store"})

    async def lookup(request: web.Request) -> web.Response:
        owner = request.get(owner_key)
        if type(owner) is not int or not 0 < owner <= 2**63 - 1:
            return reply({"error": "нет доступа"}, 403)
        if mode() != "paper":
            return reply({"error": "Журнал доступен только на демосчёте"}, 409)
        try:
            body = await request.json()
            if not isinstance(body, dict) or set(body) != {"token"}:
                raise ValueError
            entry = await asyncio.to_thread(store.read, owner, body["token"])
        except ValueError:
            return reply({"error": "Укажите токен демо-заявки"}, 400)
        except (OSError, sqlite3.Error):
            return reply({"error": "Журнал демо-заявок временно недоступен"}, 503)
        if mode() != "paper":
            return reply({"error": "Журнал доступен только на демосчёте"}, 409)
        # Absence is not proof of rejection, especially across releases.
        return reply(asdict(entry) if entry is not None else {"state": "not_recorded"})

    app.router.add_post("/api/demo/receipt", lookup)
