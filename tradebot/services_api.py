"""Эндпоинты экранов «Услуги», «Центр пользователя» и «Настройки» Mini App (зона ui-services).

Регистрируются из bot.py после webapp.build_app, не трогая список маршрутов webapp.py. Подпись Telegram и
список разрешённых id проверяет общий middleware build_app, id пользователя лежит в request[webapp.UID].

Деньги:
- paper: «депозит/вывод» двигают виртуальный кэш демо-счёта, «сброс» возвращает стартовый капитал;
- testnet/live: адрес депозита, перевод Funding ↔ Unified и конвертация идут в Bybit V5 asset API с ключами бота.
  Вывод на внешний адрес через бота не делается: ключи бота принимаются только без права Withdraw.
Ввод/вывод средств — не прибыль и не убыток, поэтому база риск-менеджера (пик, начало дня) сдвигается на ту же сумму.

Финансовый PIN (по желанию пользователя) нужен для вывода, перевода, конвертации и сброса демо-счёта.
"""
from __future__ import annotations

import asyncio
import csv
import hashlib
import hmac
import io
import json
import logging
import re
import secrets
import time
import uuid
from dataclasses import asdict

from aiohttp import web

from . import terminal
from .webapp import UID, verify_init_data

log = logging.getLogger(__name__)

SERVICES = ("desk", "deposit", "withdraw", "transfer", "convert", "alerts", "calc", "pulse", "autopilot", "missions",
            "markets", "trade", "assets", "export", "demo", "profile", "security", "notifications", "help",
            "about", "keys", "kill", "fees")
DEFAULT_PREFS = {"nickname": "", "colors": "green-up", "wake_lock": False,
                 "quick": ["deposit", "alerts", "autopilot", "calc"],
                 "alerts_on": True, "report": False, "report_hour": 9, "tz_offset_min": 0}
ACCOUNTS = {"UNIFIED": "Единый торговый", "FUND": "Финансирование"}
COIN = re.compile(r"[A-Z0-9]{2,12}")
MAX_ALERTS = 30
PIN_TRIES, PIN_LOCK_S = 5, 600


class Refused(Exception):
    """Отказ с понятным пользователю текстом и HTTP-статусом."""

    def __init__(self, text: str, status: int = 400):
        super().__init__(text)
        self.status = status


def _num(raw, name: str, *, lo: float = 0.0, hi: float = 1e9) -> float:
    try:
        value = float(str(raw).replace(",", ".").strip())
    except (TypeError, ValueError):
        raise Refused(f"{name}: нужно число") from None
    if not (value == value) or value <= lo or value > hi:
        raise Refused(f"{name}: вне допустимого диапазона")
    return value


def _coin(raw) -> str:
    coin = str(raw or "").strip().upper()
    if not COIN.fullmatch(coin):
        raise Refused("Неверный тикер монеты")
    return coin


def _f(raw, default=0.0) -> float:
    try:
        return float(raw)
    except (TypeError, ValueError):
        return default


def clean_prefs(saved: dict | None, patch: dict | None = None) -> dict:
    """Настройки пользователя: только известные ключи, правильные типы и границы."""
    prefs = dict(DEFAULT_PREFS)
    for src in (saved or {}), (patch or {}):
        for key, value in src.items():
            if key not in DEFAULT_PREFS:
                continue
            if key == "nickname":
                prefs[key] = re.sub(r"[\x00-\x1f<>]", "", str(value)).strip()[:32]
            elif key == "colors":
                if value in ("green-up", "red-up"):
                    prefs[key] = value
            elif key == "quick":
                if isinstance(value, list):
                    prefs[key] = list(dict.fromkeys(v for v in value if v in SERVICES))[:8]
            elif key in ("wake_lock", "alerts_on", "report"):
                prefs[key] = bool(value)
            elif key == "report_hour":
                prefs[key] = min(23, max(0, int(_f(value, prefs[key]))))
            elif key == "tz_offset_min":
                prefs[key] = min(14 * 60, max(-12 * 60, int(_f(value, 0))))
    return prefs


def shift_risk_base(j, delta: float) -> None:
    """Ввод/вывод средств не должен выглядеть как прибыль или просадка для риск-менеджера."""
    for key in ("peak_equity", "day_start_equity", "last_equity"):
        value = j.get(key)
        if value is not None:
            j.set(key, max(0.0, float(value) + delta))


def _hash_pin(pin: str, salt: str) -> str:
    return hashlib.pbkdf2_hmac("sha256", pin.encode(), bytes.fromhex(salt), 120_000).hex()


class Services:
    """Логика без aiohttp — удобно тестировать на фейковом движке."""

    def __init__(self, S, ENG, AGENT=None, bot=None):
        self.S, self.ENG, self.AGENT, self.bot = S, ENG, AGENT, bot
        self.j = ENG.j
        self.lock = asyncio.Lock()

    # ---------- режимы ----------
    @property
    def paper(self) -> bool:
        return self.S.mode == "paper"

    def require_exchange(self):
        if self.paper:
            raise Refused("Доступно с подключённым счётом биржи (testnet/live). Сейчас демо-режим.", 409)
        if not (self.S.bybit_key and self.S.bybit_secret):
            raise Refused("Ключи биржи не подключены", 409)

    def q(self, method: str, **params) -> dict:
        return self.ENG.ex.query(method, params)

    # ---------- настройки и PIN ----------
    def prefs(self, uid: int) -> dict:
        return clean_prefs(self.j.get(f"prefs:{uid}"))

    def save_prefs(self, uid: int, patch: dict) -> dict:
        if not isinstance(patch, dict):
            raise Refused("Ожидается объект настроек")
        prefs = clean_prefs(self.j.get(f"prefs:{uid}"), patch)
        self.j.set(f"prefs:{uid}", prefs)
        return prefs

    def pin_set(self, uid: int) -> bool:
        return bool(self.j.get(f"pin:{uid}"))

    def check_pin(self, uid: int, pin) -> None:
        saved = self.j.get(f"pin:{uid}")
        if not saved:
            return
        now = time.time()
        if saved.get("locked_until", 0) > now:
            raise Refused(f"PIN заблокирован после ошибок. Повторите через {int(saved['locked_until'] - now) // 60 + 1} мин.", 403)
        if not hmac.compare_digest(_hash_pin(str(pin or ""), saved["salt"]), saved["hash"]):
            saved["fails"] = saved.get("fails", 0) + 1
            if saved["fails"] >= PIN_TRIES:
                saved.update(fails=0, locked_until=now + PIN_LOCK_S)
            self.j.set(f"pin:{uid}", saved)
            raise Refused("Неверный финансовый PIN", 403)
        if saved.get("fails"):
            saved["fails"] = 0
            self.j.set(f"pin:{uid}", saved)

    def change_pin(self, uid: int, new, old=None) -> bool:
        self.check_pin(uid, old)
        new = str(new or "")
        if not new:
            self.j.set(f"pin:{uid}", None)
            return False
        if not re.fullmatch(r"\d{4,8}", new):
            raise Refused("PIN — от 4 до 8 цифр")
        salt = secrets.token_hex(16)
        self.j.set(f"pin:{uid}", {"salt": salt, "hash": _hash_pin(new, salt), "fails": 0})
        return True

    # ---------- профиль ----------
    def me(self, uid: int, user: dict | None) -> dict:
        S = self.S
        out = {
            "user": {k: (user or {}).get(k) for k in ("id", "first_name", "last_name", "username", "photo_url",
                                                       "language_code", "is_premium")} | {"id": uid},
            "personal_demo": getattr(S, "personal_demo", False),
            "mode": S.mode, "live_confirmed": bool(getattr(S, "live_confirm", False)),
            "keys_set": bool(S.bybit_key and S.bybit_secret),
            "key_hint": (S.bybit_key[:4] + "…" + S.bybit_key[-3:]) if S.bybit_key else "",
            "operators": len(S.allowed_user_ids), "fee_bps": S.fee_bps, "limits": asdict(S.risk),
            "pin_set": self.pin_set(uid), "prefs": self.prefs(uid), "exchange": None,
            "paper_start_equity": getattr(S, "paper_start_equity", 0.0),
        }
        if not self.paper and out["keys_set"]:
            info: dict = {}
            try:
                key = self.q("get_api_key_information")
                perms = key.get("permissions") or {}
                info.update(uid=str(key.get("userID") or ""), vip=key.get("vipLevel") or "",
                            read_only=bool(int(key.get("readOnly") or 0)),
                            permissions={k: v for k, v in perms.items() if v},
                            ips=[ip for ip in key.get("ips") or [] if ip and ip != "*"],
                            expires=key.get("expiredAt") or "", note=key.get("note") or "")
                info["withdraw"] = bool(perms.get("Wallet") and "Withdraw" in perms.get("Wallet", []))
            except Exception as e:
                info["error"] = f"Сведения о ключе недоступны: {str(e)[:120]}"
            try:
                fee = self.q("get_fee_rates", category="linear", symbol="BTCUSDT").get("list") or []
                if fee:
                    info["fees"] = {"taker": _f(fee[0].get("takerFeeRate")), "maker": _f(fee[0].get("makerFeeRate"))}
            except Exception:
                pass
            out["exchange"] = info
        return out

    # ---------- кошелёк ----------
    def wallet(self) -> dict:
        if self.paper:
            ex = self.ENG.ex
            equity = ex.equity()
            return {"mode": "paper", "accounts": [{
                "type": "PAPER", "name": "Демо-счёт", "equity": equity,
                "coins": [{"coin": "USDT", "equity": equity, "available": ex.available_balance(),
                           "usd": equity}]}]}
        self.require_exchange()
        accounts = []
        uni = (self.q("get_wallet_balance", accountType="UNIFIED").get("list") or [{}])[0]
        accounts.append({"type": "UNIFIED", "name": ACCOUNTS["UNIFIED"], "equity": _f(uni.get("totalEquity")),
                         "coins": [{"coin": c.get("coin"), "equity": _f(c.get("equity") or c.get("walletBalance")),
                                    "available": _f(c.get("availableToWithdraw") or c.get("walletBalance")),
                                    "usd": _f(c.get("usdValue"))}
                                   for c in uni.get("coin") or [] if _f(c.get("equity") or c.get("walletBalance"))]})
        try:
            fund = self.q("get_coins_balance", accountType="FUND").get("balance") or []
            coins = [{"coin": c.get("coin"), "equity": _f(c.get("walletBalance")),
                      "available": _f(c.get("transferBalance")), "usd": None}
                     for c in fund if _f(c.get("walletBalance"))]
            accounts.append({"type": "FUND", "name": ACCOUNTS["FUND"], "equity": None, "coins": coins})
        except Exception as e:
            accounts.append({"type": "FUND", "name": ACCOUNTS["FUND"], "error": str(e)[:160], "coins": []})
        return {"mode": self.S.mode, "accounts": accounts}

    # ---------- демо-счёт ----------
    def paper_funds(self, uid: int, body: dict) -> dict:
        if not self.paper:
            raise Refused("Виртуальные средства есть только в демо-режиме", 409)
        ex = self.ENG.ex
        action = body.get("action")
        if action not in ("deposit", "withdraw", "reset"):
            raise Refused("Неизвестное действие")
        if action != "deposit":
            self.check_pin(uid, body.get("pin"))
        before = ex.equity()
        with ex.lock:
            if action == "reset":
                if ex.pos:
                    raise Refused("Сначала закройте открытые позиции", 409)
                with ex._persist_change():
                    ex.cash = float(self.S.paper_start_equity)
            else:
                amount = _num(body.get("amount"), "Сумма", hi=1_000_000)
                if action == "withdraw":
                    used = sum(p.qty * p.entry / max(1.0, ex.lev.get(p.symbol, 1.0)) for p in ex.pos.values())
                    if amount > ex.cash - used + 1e-9:
                        raise Refused("Недостаточно свободных средств на демо-счёте", 409)
                    amount = -amount
                with ex._persist_change():
                    ex.cash += amount
        after = ex.equity()
        if action == "reset":
            for key in ("peak_equity", "day_start_equity", "last_equity"):
                self.j.set(key, after)
        else:
            shift_risk_base(self.j, after - before)
        self.j.log("funds", "", action=action, delta=round(after - before, 8), actor=uid, mode="paper")
        return {"ok": True, "equity": after, "delta": after - before}

    # ---------- testnet/live: депозит, перевод, конвертация ----------
    def deposit_info(self, coin) -> dict:
        self.require_exchange()
        coin = _coin(coin)
        res = self.q("get_master_deposit_address", coin=coin)
        chains = [{"chain": c.get("chainType") or c.get("chain"), "address": c.get("addressDeposit"),
                   "tag": c.get("tagDeposit") or "", "network": c.get("chain")}
                  for c in res.get("chains") or [] if c.get("addressDeposit")]
        return {"coin": coin, "chains": chains, "account": "FUND"}

    def transfer(self, uid: int, body: dict) -> dict:
        self.require_exchange()
        self.check_pin(uid, body.get("pin"))
        coin = _coin(body.get("coin"))
        src, dst = body.get("from"), body.get("to")
        if src not in ACCOUNTS or dst not in ACCOUNTS or src == dst:
            raise Refused("Выберите два разных счёта")
        amount = _num(body.get("amount"), "Сумма")
        res = self.q("create_internal_transfer", transferId=str(uuid.uuid4()), coin=coin,
                     amount=f"{amount:.8f}".rstrip("0").rstrip("."), fromAccountType=src, toAccountType=dst)
        if coin in ("USDT", "USDC"):
            shift_risk_base(self.j, amount if dst == "UNIFIED" else -amount)
        self.j.log("funds", "", action="transfer", coin=coin, amount=amount, src=src, dst=dst, actor=uid,
                   mode=self.S.mode, status=res.get("status"))
        return {"ok": True, "transfer_id": res.get("transferId"), "status": res.get("status") or "SUCCESS"}

    def convert_quote(self, body: dict) -> dict:
        self.require_exchange()
        src, dst = _coin(body.get("from")), _coin(body.get("to"))
        if src == dst:
            raise Refused("Выберите разные монеты")
        amount = _num(body.get("amount"), "Сумма")
        res = self.q("request_a_quote", fromCoin=src, toCoin=dst, requestCoin=src,
                     requestAmount=f"{amount:.8f}".rstrip("0").rstrip("."), accountType="eb_convert_uta")
        return {"quote_id": res.get("quoteTxId"), "rate": _f(res.get("exchangeRate")),
                "from": src, "to": dst, "from_amount": _f(res.get("fromAmount")), "to_amount": _f(res.get("toAmount")),
                "expires": int(_f(res.get("expiredTime")))}

    def convert_confirm(self, uid: int, body: dict) -> dict:
        self.require_exchange()
        self.check_pin(uid, body.get("pin"))
        quote = str(body.get("quote_id") or "")
        if not re.fullmatch(r"[A-Za-z0-9_-]{6,80}", quote):
            raise Refused("Котировка недействительна, запросите новую")
        res = self.q("confirm_a_quote", quoteTxId=quote)
        self.j.log("funds", "", action="convert", quote=quote, actor=uid, mode=self.S.mode,
                   status=res.get("exchangeStatus"))
        return {"ok": True, "status": res.get("exchangeStatus") or "processing"}

    # ---------- ценовые оповещения ----------
    def alerts(self, uid: int) -> list:
        return self.j.get(f"alerts:{uid}", [])

    def add_alert(self, uid: int, body: dict) -> dict:
        symbol = terminal.symbol_of(body.get("symbol"))
        price = _num(body.get("price"), "Цена", hi=1e12)
        now = self.ENG.ex.last_price(symbol)
        if not now:
            raise Refused("Нет цены по паре")
        saved = self.alerts(uid)
        active = [a for a in saved if not a.get("hit")]
        if len(active) >= MAX_ALERTS:
            raise Refused(f"Не больше {MAX_ALERTS} активных оповещений")
        items = [a for a in saved if a.get("hit")][-10:] + active   # история сработавших — последние 10
        alert = {"id": secrets.token_hex(4), "symbol": symbol, "price": price,
                 "dir": "above" if price >= now else "below", "from": now,
                 "note": re.sub(r"[\x00-\x1f<>]", "", str(body.get("note") or ""))[:60], "ts": time.time()}
        items.append(alert)
        self.j.set(f"alerts:{uid}", items)
        return alert

    def delete_alert(self, uid: int, alert_id) -> list:
        items = [a for a in self.alerts(uid) if a["id"] != alert_id]
        self.j.set(f"alerts:{uid}", items)
        return items

    def due_alerts(self, prices: dict) -> list[tuple[int, dict]]:
        """Сработавшие оповещения всех операторов; помечаются, чтобы не прислать дважды."""
        out = []
        for uid in self.S.allowed_user_ids:
            items = self.alerts(uid)
            changed = False
            for a in items:
                px = prices.get(a["symbol"])
                if a.get("hit") or not px:
                    continue
                if (a["dir"] == "above" and px >= a["price"]) or (a["dir"] == "below" and px <= a["price"]):
                    a["hit"], a["hit_price"], changed = time.time(), px, True
                    if self.prefs(uid)["alerts_on"]:
                        out.append((uid, a))
            if changed:
                self.j.set(f"alerts:{uid}", items)
        return out

    def has_active_alerts(self) -> bool:
        return any(not a.get("hit") for uid in self.S.allowed_user_ids for a in self.alerts(uid))

    # ---------- отчёт и экспорт ----------
    def report_text(self) -> str:
        eq = self.ENG.ex.equity()
        st = self.ENG.risk.stats() if self.j.get("last_equity") is not None else {}
        pos = self.ENG.ex.positions()
        day = st.get("day_pnl_pct")
        lines = [f"📊 Личный отчёт · {'демо' if self.paper else self.S.mode}",
                 f"Капитал: {eq:,.2f} USDT".replace(",", " ")]
        if day is not None:
            lines.append(f"Изменение за день: {day:+.2f}%")
        lines.append(f"Открытых позиций: {len(pos)}" + (": " + ", ".join(p.symbol for p in pos) if pos else ""))
        lines.append(f"Заявок сегодня: {self.j.count_today('order')}")
        return "\n".join(lines)

    def due_reports(self, now: float | None = None) -> list[int]:
        now = time.time() if now is None else now
        out = []
        for uid in self.S.allowed_user_ids:
            p = self.prefs(uid)
            if not p["report"]:
                continue
            local = now + p["tz_offset_min"] * 60
            day, hour = int(local // 86400), int(local % 86400 // 3600)
            if hour == p["report_hour"] and self.j.get(f"report_sent:{uid}") != day:
                self.j.set(f"report_sent:{uid}", day)
                out.append(uid)
        return out

    def trades_csv(self) -> bytes:
        buf = io.StringIO()
        w = csv.writer(buf)
        w.writerow(["closed_utc", "symbol", "side", "qty", "entry", "exit", "pnl_usdt", "reason"])
        for ts, _, sym, data in self.j.recent(("closed",), 5000):
            row = json.loads(data)
            when = float(row.get("updatedTime") or ts * 1000) / 1000
            w.writerow([time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime(when)), sym, row.get("side", ""),
                        row.get("qty", ""), row.get("avgEntryPrice") or row.get("entry", ""),
                        row.get("avgExitPrice") or row.get("exit", ""), row.get("closedPnl", ""), row.get("reason", "")])
        return buf.getvalue().encode("utf-8-sig")


def register_routes(app, S, ENG, AGENT=None, bot=None) -> Services:
    svc = Services(S, ENG, AGENT, bot)

    async def body_of(request) -> dict:
        try:
            body = await request.json()
        except Exception:
            body = {}
        if not isinstance(body, dict):
            raise Refused("Ожидается объект")
        return body

    def endpoint(fn):
        async def handler(request):
            try:
                return web.json_response(await fn(request))
            except Refused as e:
                return web.json_response({"error": str(e)}, status=e.status)
        return handler

    @endpoint
    async def me(request):
        user = verify_init_data(request.headers.get("X-Init-Data", ""), S.telegram_token)
        return await asyncio.to_thread(svc.me, request[UID], user)

    @endpoint
    async def prefs(request):
        if request.method == "POST":
            return svc.save_prefs(request[UID], await body_of(request))
        return svc.prefs(request[UID])

    @endpoint
    async def pin(request):
        body = await body_of(request)
        return {"ok": True, "pin_set": svc.change_pin(request[UID], body.get("pin"), body.get("old"))}

    @endpoint
    async def wallet(request):
        return await asyncio.to_thread(svc.wallet)

    @endpoint
    async def paper(request):
        body = await body_of(request)
        async with svc.lock:
            return await asyncio.to_thread(svc.paper_funds, request[UID], body)

    @endpoint
    async def deposit(request):
        return await asyncio.to_thread(svc.deposit_info, request.query.get("coin", "USDT"))

    @endpoint
    async def transfer(request):
        body = await body_of(request)
        async with svc.lock:
            return await asyncio.to_thread(svc.transfer, request[UID], body)

    @endpoint
    async def quote(request):
        return await asyncio.to_thread(svc.convert_quote, await body_of(request))

    @endpoint
    async def convert(request):
        body = await body_of(request)
        async with svc.lock:
            return await asyncio.to_thread(svc.convert_confirm, request[UID], body)

    @endpoint
    async def alerts(request):
        if request.method == "POST":
            body = await body_of(request)
            if body.get("delete"):
                return {"alerts": svc.delete_alert(request[UID], body["delete"])}
            alert = await asyncio.to_thread(svc.add_alert, request[UID], body)
            return {"alert": alert, "alerts": svc.alerts(request[UID])}
        return {"alerts": svc.alerts(request[UID])}

    @endpoint
    async def export(request):
        if bot is None:
            raise Refused("Бот недоступен для отправки файла", 503)
        data = await asyncio.to_thread(svc.trades_csv)
        name = f"trades-{time.strftime('%Y%m%d')}.csv"
        await bot.send_document(request[UID], document=data, filename=name,
                                caption="История закрытых сделок (CSV, UTC)")
        return {"ok": True, "file": name, "rows": max(0, data.count(b"\n") - 1)}

    @endpoint
    async def report_now(request):
        if bot is None:
            raise Refused("Бот недоступен", 503)
        await bot.send_message(request[UID], await asyncio.to_thread(svc.report_text))
        return {"ok": True}

    async def watcher():
        """Ценовые оповещения (каждые 20 c) и личные ежедневные отчёты (раз в минуту)."""
        tick = 0
        while True:
            await asyncio.sleep(20)
            tick += 1
            try:
                if bot is not None and svc.has_active_alerts():
                    rows = await asyncio.to_thread(ENG.ex.tickers)
                    prices = {t.get("symbol"): _f(t.get("lastPrice")) for t in rows}
                    for uid, a in svc.due_alerts(prices):
                        arrow = "⬆️ выше" if a["dir"] == "above" else "⬇️ ниже"
                        note = f"\n{a['note']}" if a.get("note") else ""
                        await bot.send_message(uid, f"🔔 {a['symbol']} {arrow} {a['price']:g}: сейчас {a['hit_price']:g}{note}")
                if bot is not None and tick % 3 == 0:
                    for uid in svc.due_reports():
                        await bot.send_message(uid, await asyncio.to_thread(svc.report_text))
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("services watcher")

    async def start_watcher(app_):
        app_["services_watcher"] = asyncio.create_task(watcher())

    async def stop_watcher(app_):
        task = app_.get("services_watcher")
        if task:
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass

    app.on_startup.append(start_watcher)
    app.on_cleanup.append(stop_watcher)
    r = app.router
    r.add_get("/api/me", me)
    r.add_get("/api/prefs", prefs)
    r.add_post("/api/prefs", prefs)
    r.add_post("/api/pin", pin)
    r.add_get("/api/wallet", wallet)
    r.add_post("/api/funds/paper", paper)
    r.add_get("/api/funds/deposit", deposit)
    r.add_post("/api/funds/transfer", transfer)
    r.add_post("/api/convert/quote", quote)
    r.add_post("/api/convert/confirm", convert)
    r.add_get("/api/alerts", alerts)
    r.add_post("/api/alerts", alerts)
    r.add_post("/api/export", export)
    r.add_post("/api/report", report_now)
    return svc
