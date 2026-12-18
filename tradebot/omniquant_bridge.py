"""Мост между Telegram-ботом и движком Omni-Quant (пакет ``omniquant``).

Движок работает в том же event loop, что и бот, и стартует из ``post_init``. Режим выводится из TRADING_MODE:

* ``paper``   → observe: движок смотрит ОСНОВНОЙ рынок (настоящий funding) и пишет, что сделал бы, но не
  отправляет ни одного ордера;
* ``testnet`` → торговля на testnet, если заданы ключи суб-аккаунта Omni-Quant, иначе observe;
* ``live``    → реальная торговля только при LIVE_TRADING_CONFIRM *и* OQ_LIVE_CONFIRM, иначе observe.

Omni-Quant торгует ТОЛЬКО ключами отдельного суб-аккаунта (OQ_BYBIT_API_KEY / OQ_BYBIT_API_SECRET или
ключи ``oq_bybit_key``/``oq_bybit_secret`` в Vault). Основные ключи бота он не берёт никогда: его watchdog,
сверка позиций и kill-switch считают весь аккаунт своим и закрыли бы позиции бота.
"""
from __future__ import annotations

import asyncio
import html
import json
import logging
import os
from pathlib import Path
from typing import Any

log = logging.getLogger(__name__)

LIVE_PHRASE = "I_ACCEPT_REAL_MONEY_RISK"


def plan_mode(trading_mode: str, bot_live_confirm: bool, oq_live_confirm: str, has_keys: bool,
              forced: str = "") -> tuple[str, bool, str]:
    """(mode "observe"|"trade", testnet, пояснение). Чистая функция — покрыта тестами.

    Наблюдение всегда идёт по основному рынку: ордеров нет, а funding и стаканы testnet не настоящие,
    и модели учились бы на них неверно.
    """
    testnet = trading_mode != "live"
    if forced == "observe":
        return "observe", False, "только наблюдение (так задано в настройках), сделки не открываются"
    if trading_mode == "paper":
        return "observe", False, "бумажный, только наблюдение за рынком, сделки не открываются"
    if not has_keys:
        return "observe", False, ("только наблюдение: для торговли нужны ключи отдельного суб-аккаунта Bybit, "
                                  "а их нет")
    if trading_mode == "live" and not (bot_live_confirm and oq_live_confirm == LIVE_PHRASE):
        return "observe", False, ("пока только наблюдение: реальная торговля не подтверждена в настройках "
                                  "(нужны LIVE_TRADING_CONFIRM и OQ_LIVE_CONFIRM)")
    return "trade", testnet, "торговля на тестовой сети (не настоящие деньги)" if testnet else "РЕАЛЬНАЯ торговля"


def status_text(st: dict[str, Any]) -> str:
    e = html.escape
    lines = [f"<b>Omni-Quant</b>: {e(st['mode'])} · {e(st['network'])} · режим рынка <b>{e(st['regime'])}</b>"]
    if st.get("locked"):
        lines.append(f"🔒 SYSTEM_LOCKED: {e(str(st.get('lock_reason') or ''))} — /oq unlock после проверки")
    lines.append(f"Капитал: {e(st['equity'])} USDT, к размещению {e(st['deployable'])}")
    if st.get("risk_level"):
        lines.append(f"Риск: {e(st['risk_level'])}, просадка от максимума {st.get('drawdown_pct', 0)}% "
                     f"(максимум {e(str(st.get('high_water_mark')))})")
    if st.get("probation"):
        lines.append("На испытательном сроке (минимальный капитал): " + ", ".join(e(x) for x in st["probation"]))
    if st.get("weights"):
        lines.append("Распределение: " + ", ".join(f"{e(k)} {v:.0%}" for k, v in st["weights"].items()))
    cycles = st.get("open_cycles") or []
    lines.append(f"Открытых циклов: {len(cycles)}")
    for c in cycles[:8]:
        lines.append(f"  • {e(c['strategy'])} {e(c['state'])} {e(c['notional'])} USDT")
    models = st.get("models") or {}
    lines.append("Модели: " + (", ".join(e(v) for v in models.values()) if models else "эвристики (моделей ещё нет)"))
    if st.get("breakers"):
        lines.append("⚠️ Предохранители: " + "; ".join(e(b) for b in st["breakers"][:5]))
    for o in (st.get("opportunities") or [])[:3]:
        lines.append(f"  ◦ {e(o['strategy'])} {e(o['key'])}: EV {o['net_ev_bps']} bps")
    if st.get("last_error"):
        lines.append(f"Последняя ошибка: {e(st['last_error'][:200])}")
    return "\n".join(lines)


class OmniQuantBridge:
    def __init__(self, s: Any, eng: Any, notify: Any) -> None:
        self.s, self.eng, self.notify = s, eng, notify
        self.enabled = os.environ.get("OQ_ENABLED", "1").strip() not in ("0", "false", "no", "")
        self.engine: Any = None
        self.task: asyncio.Task[None] | None = None
        self.note = ""

    def _keys(self) -> tuple[str, str]:
        key = os.environ.get("OQ_BYBIT_API_KEY", "")
        secret = os.environ.get("OQ_BYBIT_API_SECRET", "")
        vault = getattr(self.eng, "vault", None)
        if not (key and secret) and vault is not None and vault.enabled:
            key, secret = vault.get("oq_bybit_key") or "", vault.get("oq_bybit_secret") or ""
        if key and key == getattr(self.s, "bybit_key", None):
            log.error("OQ keys equal the bot's main keys: refusing to trade a shared account")
            return "", ""
        return key, secret

    def build(self) -> Any:
        from omniquant.app import Engine, Mode
        from omniquant.config import Settings
        from omniquant.ops.alerts import AlertDispatcher

        key, secret = self._keys()
        mode, testnet, self.note = plan_mode(self.s.mode, bool(self.s.live_confirm),
                                             os.environ.get("OQ_LIVE_CONFIRM", ""), bool(key and secret),
                                             os.environ.get("OQ_MODE", "").strip().lower())
        root = Path(self.s.data_dir) / "omniquant"
        settings = Settings(**{"BYBIT_API_KEY": key if mode == "trade" else "",
                               "BYBIT_API_SECRET": secret if mode == "trade" else ""},
                            testnet=testnet, live_confirm=os.environ.get("OQ_LIVE_CONFIRM", ""),
                            db_path=root / "omniquant.sqlite", data_dir=root / "market",
                            model_dir=root / "models", kill_file=root / "OQ_KILL",
                            telegram_token="", telegram_chat_id="", webhook_url=os.environ.get("OQ_WEBHOOK_URL", ""))
        alerts = AlertDispatcher(webhook_url=settings.webhook_url)

        async def to_telegram(level: str, title: str, payload: dict[str, Any]) -> None:
            if level == "info" and not title.startswith(("Engine started", "Regime", "Daily retrain",
                                                         "Latency back")):
                return
            from omniquant.ops.alerts_ru import humanize_alert
            await self.notify(humanize_alert(level, title, payload, note=self.note))

        alerts.add_sink(to_telegram)
        return Engine(settings, Mode(mode), alerts)

    async def start(self) -> None:
        if not self.enabled:
            log.info("Omni-Quant disabled (OQ_ENABLED=0)")
            return
        try:
            self.engine = self.build()
        except Exception as e:
            log.exception("Omni-Quant config rejected")
            await self.notify(f"⚠️ Движок Omni-Quant не запущен: ошибка в его настройках ({str(e)[:300]}). "
                              "Основной бот работает.")
            return
        self.task = asyncio.create_task(self._run(), name="omniquant")

    async def _run(self) -> None:
        try:
            await self.engine.start()      # its "Engine started" alert already tells the owner the mode
        except asyncio.CancelledError:
            raise
        except Exception as e:
            log.exception("Omni-Quant start failed")
            await self.notify(f"🚨 Движок Omni-Quant не запустился, его сделки не ведутся. Основной бот работает.\n"
                              f"Ошибка: {str(e)[:300] or type(e).__name__}")
            await self.engine.stop()
            self.engine = None

    async def stop(self) -> None:
        if self.engine is not None:
            await self.engine.stop()
        if self.task is not None and not self.task.done():
            self.task.cancel()

    @property
    def running(self) -> bool:
        return self.engine is not None and self.engine.ready.is_set()

    async def status(self) -> dict[str, Any] | None:
        return await self.engine.status() if self.running else None

    async def kill(self, reason: str) -> str:
        if not self.running:
            return "Omni-Quant не запущен"
        rep = await self.engine.kill_now(reason)
        return ("Omni-Quant: всё закрыто" if rep.clean else f"Omni-Quant: закрыто с ошибками: {'; '.join(rep.errors)}")

    async def rebase(self, operator: str) -> str:
        if not self.running:
            return "Omni-Quant не запущен"
        await self.engine.rebase(operator)
        return "Omni-Quant: точка отсчёта просадки сброшена на текущий капитал"

    async def unlock(self, operator: str) -> str:
        if not self.running:
            return "Omni-Quant не запущен"
        await self.engine.unlock(operator)
        return "Omni-Quant: блокировка снята, новые сделки разрешены"


def register_routes(web_app: Any, bridge: OmniQuantBridge) -> None:
    """GET /api/oq/status — состояние движка для Mini App (подпись проверяет общее middleware /api/*)."""
    from aiohttp import web

    async def handler(request: Any) -> Any:
        st = await bridge.status()
        if st is None:
            return web.json_response({"running": False, "enabled": bridge.enabled, "note": bridge.note})
        return web.json_response({"running": True, **st}, dumps=lambda o: json.dumps(o, default=str))

    web_app.router.add_get("/api/oq/status", handler)


def register_bot(app: Any, get_bridge: Any, guard: Any) -> None:
    """/oq — статус; /oq unlock — снять SYSTEM_LOCKED; /oq kill — закрыть всё, что открыл движок;
    /oq rebase — сбросить максимум капитала (после вывода средств с суб-аккаунта)."""
    from telegram.constants import ParseMode
    from telegram.ext import CommandHandler

    @guard
    async def cmd_oq(u: Any, ctx: Any) -> None:
        bridge: OmniQuantBridge = get_bridge()
        arg = (ctx.args[0].lower() if ctx.args else "")
        who = str(u.effective_user.id if u.effective_user else "telegram")
        if arg == "unlock":
            text = await bridge.unlock(f"telegram:{who}")
        elif arg == "rebase":
            text = await bridge.rebase(f"telegram:{who}")
        elif arg == "kill":
            text = await bridge.kill(f"telegram /oq kill by {who}")
        else:
            st = await bridge.status()
            text = status_text(st) if st else f"Omni-Quant не запущен. {html.escape(bridge.note)}"
        await u.message.reply_text(text[:4000], parse_mode=ParseMode.HTML)

    app.add_handler(CommandHandler("oq", cmd_oq))
