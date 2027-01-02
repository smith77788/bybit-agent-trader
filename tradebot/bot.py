"""Telegram-интерфейс. Запуск: python -m tradebot"""
from __future__ import annotations

import asyncio
import datetime as dt
import html
import json
import logging
import os
import tempfile
import time
from dataclasses import asdict
from functools import wraps

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, MenuButtonWebApp, Update, WebAppInfo
from telegram.constants import ParseMode
from telegram.ext import Application, CallbackQueryHandler, CommandHandler, ContextTypes, MessageHandler, filters

from . import autopilot, backtest, bt_report, services_api, charts, config, mission_api, research, swap, voice
from . import trade_log
from . import market_api
from . import omniquant_bridge
from . import tg_errors
from .agents import REGIMES_RU
from .engine import Engine
from .exchange import BYBIT_DENIED, EXCHANGE_BUSY, CandlesUnavailable, denied, exchange_unreachable
from .trader_agent import TraderAgent
from . import webapp

log = logging.getLogger("tradebot")
E = html.escape
MODE_RU = {"paper": "📝 БУМАЖНЫЙ (виртуальные деньги)", "testnet": "🧪 TESTNET", "live": "🔴 РЕАЛЬНЫЕ ДЕНЬГИ (Bybit mainnet)"}

S: config.Settings
ENG: Engine
AGENT: TraderAgent
AUTO: autopilot.Autopilot
APP: Application
OQ: omniquant_bridge.OmniQuantBridge
PENDING: dict[str, tuple[str, float]] = {}   # id -> (symbol, время создания)


def guard(fn):
    @wraps(fn)
    async def inner(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
        uid = update.effective_user.id if update.effective_user else None
        if uid in getattr(S, "demo_user_ids", set()):
            # Никогда не передавать приглашённого обработчику общего счёта.
            if getattr(update, "callback_query", None):
                return await update.callback_query.answer("Откройте личный демо-счёт через /app")
            if update.message:
                if fn.__name__ in ("cmd_start", "cmd_app"):
                    return await _send_terminal(update.message, personal=True)
                return await update.message.reply_text("Для личного демо-счёта доступны /start и /app.")
            return
        if uid not in S.allowed_user_ids:
            if update.message:
                await update.message.reply_text(f"Доступ закрыт. Ваш Telegram ID — {uid}. "
                                                 "Передайте его организатору пилота для приглашения.")
            elif update.callback_query:
                await update.callback_query.answer("Доступ закрыт")
            return
        try:
            await fn(update, ctx)
        except Exception as e:
            target = update.effective_message
            if denied(e):
                if target:
                    await target.reply_text(str(e) if isinstance(e, CandlesUnavailable) else BYBIT_DENIED)
                return
            if "message is not modified" in str(e).lower():   # повторное нажатие той же кнопки — не ошибка
                return
            if exchange_unreachable(e):
                log.warning("handler: биржа не ответила: %s", e)
                if target:
                    await target.reply_text("⚠️ " + EXCHANGE_BUSY + " Повторите команду чуть позже.")
                return
            log.exception("handler error")
            if target:
                await target.reply_text(f"⚠️ Ошибка: {type(e).__name__}: {e}"[:3500])
    return inner


async def run(f, *a, **k):
    return await asyncio.to_thread(f, *a, **k)


async def notify(ctx, text: str, markup=None):
    for uid in S.allowed_user_ids:
        try:
            await ctx.bot.send_message(uid, text, parse_mode=ParseMode.HTML, reply_markup=markup,
                                       disable_web_page_preview=True)
        except Exception:
            log.exception("notify failed")


def fmt_analysis(a) -> str:
    r = a.regime
    lines = [f"<b>{E(a.symbol)}</b> · свеча {E(S.interval)}",
             f"🧭 <b>REGIME</b>: {REGIMES_RU[r.regime]} — {E(r.why)}",
             f"📊 Цена {a.snapshot.close:.6g}, EMA50 {a.snapshot.ema50:.6g}, EMA200 {a.snapshot.ema200:.6g}, "
             f"ATR {a.snapshot.atr:.4g}, RSI {a.snapshot.rsi:.0f}",
             f"🔎 <b>STRATEGIST</b>: {E(a.note)}"]
    s = a.signal
    if s:
        lines.append(f"   {'🟢 LONG' if s.side == 'Buy' else '🔴 SHORT'} · вход ~{s.entry:.6g} · стоп {s.stop:.6g} · "
                     f"цели {s.t1:.6g} / {s.t2:.6g} · R:R {s.reward_risk:.1f}")
        for x in s.reasons:
            lines.append(f"   • {E(x)}")
    c = a.committee
    if c:
        lines.append(f"⚖️ <b>COMMITTEE</b>: {c.verdict} — {E(c.summary)}")
        if c.bull:
            lines.append(f"   🐂 {E(c.bull)}")
            lines.append(f"   🐻 {E(c.bear)}")
    if a.plan:
        p = a.plan
        lines.append(f"🛡 <b>RISK</b>: ОДОБРЕНО · объём {p.qty:g} ({p.notional:.2f} USDT) · "
                     f"риск {p.risk_usdt:.2f} USDT · стоп {p.stop:g} · тейк {p.t2:g}")
    elif a.rejects:
        lines.append("🛡 <b>RISK</b>: ОТКАЗ")
        lines += [f"   ✖ {E(x)}" for x in a.rejects]
    return "\n".join(lines)


# ------------------------------------------------------------------ команды
HELP = """<b>Команды</b>
/menu — меню-экран (обновляется на месте)
/status — режим, капитал, PnL дня, просадка, тормоза
/positions — открытые позиции
/regime BTCUSDT — режим рынка
/analyze BTCUSDT — полный прогон агентов (сигнал + кнопка «Исполнить»)
/scan — прогон по всем символам из SYMBOLS
/auto on|off — автоисполнение сигналов
/exam BTCUSDT — бэктест стратегий бота на истории (с комиссиями)
/backtest BTCUSDT 1h 180d — бэктест на истории Bybit: бот и библиотека стратегий, отчёт CSV/JSON
/lab BTCUSDT — сравнение режимов на истории · /lab last — последний отчёт
/journal — последние ордера и закрытия
/stats [дней] — статистика сделок · /trades [N] — последние сделки
/limits — лимиты риска
/pause — запретить новые сделки · /resume — снять остановку
/app — открыть Mini App (чат с агентами, миссии, счёт)
/diag — версия, адрес терминала и доступ к свечам Bybit
Любой текст боту — задача агенту, например «Возьми 10$ и попробуй сделать 100»
/kill — АВАРИЙНО закрыть все позиции и остановить бота"""


@guard
async def cmd_start(u: Update, ctx):
    await u.message.reply_text(f"Режим: {MODE_RU[S.mode]}\nСимволы: {', '.join(S.symbols)}\n"
                               f"Комитет Claude: {'вкл' if S.anthropic_enabled else 'выкл'}\n\n{HELP}",
                               parse_mode=ParseMode.HTML, reply_markup=menu_kb())


def status_text() -> str:
    eq = ENG.ex.equity()
    ENG.risk.update_equity(eq)
    st = ENG.risk.stats()
    pos = ENG.ex.positions()
    auto = ENG.j.get("autotrade", S.autotrade)
    brake = ENG.risk.halted or ENG.risk.paused_reason() or "нет"
    mis = AGENT.m.active()
    rows = [["Капитал", f"{eq:.2f} USDT"],
            ["PnL за день", f"{st['day_pnl_pct']:+.2f}%  (лимит −{S.risk.daily_loss_pct}%)"],
            ["Просадка", f"{st['dd_pct']:.2f}%  (лимит {S.risk.max_drawdown_pct}%)"],
            ["Позиций", f"{len(pos)}/{S.risk.max_open_positions}"],
            ["Ордеров сегодня", f"{ENG.j.count_today('order')}/{S.risk.max_orders_per_day}"],
            ["Автоторговля", "ВКЛ" if auto else "по кнопке"],
            ["Claude сегодня", f"${ENG.j.get('llm_cost:' + time.strftime('%Y-%m-%d'), 0.0):.2f}"]]
    if mis:
        rows.append(["Миссия", f"{AGENT.m.equity(mis, pos):.2f}/{mis.target:g} USDT"])
    out = f"{MODE_RU[S.mode]}\n<pre>{E(charts.table(rows))}</pre>\nТормоза: {E(str(brake))}"
    if pos:
        prow = [[p.symbol, "L" if p.side == "Buy" else "S", f"{p.qty:g}", f"{p.entry:.5g}", f"{p.stop:.5g}",
                 f"{p.unrealized:+.2f}"] for p in pos]
        out += f"\n<pre>{E(charts.table(prow, ['Пара', '', 'Объём', 'Вход', 'Стоп', 'PnL']))}</pre>"
    return out


@guard
async def cmd_status(u: Update, ctx):
    await u.message.reply_text(await run(status_text), parse_mode=ParseMode.HTML)


@guard
async def cmd_positions(u: Update, ctx):
    pos = await run(ENG.ex.positions)
    if not pos:
        return await u.message.reply_text("Открытых позиций нет.")
    await u.message.reply_text("\n".join(
        f"{p.symbol} {'LONG' if p.side == 'Buy' else 'SHORT'} {p.qty:g} @ {p.entry:.6g} · стоп {p.stop:g} · "
        f"тейк {p.take_profit:g} · PnL {p.unrealized:+.2f}" for p in pos))


def _sym(ctx) -> str:
    return (ctx.args[0] if ctx.args else S.symbols[0]).upper()


@guard
async def cmd_regime(u: Update, ctx):
    from .agents import detect_regime
    c, _ = await run(ENG.closed_candles, _sym(ctx))
    r = detect_regime(c)
    await u.message.reply_text(f"{_sym(ctx)}: <b>{REGIMES_RU[r.regime]}</b>\n{E(r.why)}\n"
                               f"Последние оценки: {', '.join(r.raw_last)}", parse_mode=ParseMode.HTML)


def _exec_markup(symbol: str):
    pid = f"{symbol}:{int(time.time())}"
    PENDING[pid] = (symbol, time.time())
    return InlineKeyboardMarkup([[InlineKeyboardButton("✅ Исполнить", callback_data=f"x|{pid}"),
                                  InlineKeyboardButton("✖ Пропустить", callback_data=f"n|{pid}")]])


async def _analyze_and_report(ctx, symbol: str, reply=None, auto=False):
    a = await run(ENG.analyze, symbol)
    text = fmt_analysis(a)
    if a.plan and auto:
        p, rej = await run(ENG.execute, symbol)
        text += ("\n\n✅ <b>Ордер отправлен автоматически</b>" if p else
                 "\n\n✖ Автоисполнение отменено: " + E("; ".join(rej)))
        await (reply(text, parse_mode=ParseMode.HTML) if reply else notify(ctx, text))
        return a
    markup = _exec_markup(symbol) if a.plan else None
    if markup:
        text += "\n\nСигнал действителен 15 минут. При нажатии все проверки риска повторятся на свежей цене."
    if reply:
        await reply(text, parse_mode=ParseMode.HTML, reply_markup=markup)
    else:
        await notify(ctx, text, markup)
    return a


@guard
async def cmd_analyze(u: Update, ctx):
    await u.message.reply_text(f"⏳ Агенты анализируют {_sym(ctx)}…")
    await _analyze_and_report(ctx, _sym(ctx), reply=u.message.reply_text)


@guard
async def cmd_scan(u: Update, ctx):
    await u.message.reply_text(f"⏳ Сканирую {', '.join(S.symbols)}…")
    for sym in S.symbols:
        await _analyze_and_report(ctx, sym, reply=u.message.reply_text)


@guard
async def cmd_auto(u: Update, ctx):
    arg = (ctx.args[0].lower() if ctx.args else "")
    if arg == "off":
        ENG.j.set("autotrade", False)
        return await u.message.reply_text("Автоторговля выключена: сигналы приходят с кнопкой «Исполнить».")
    if arg == "on":
        if S.is_live:
            kb = InlineKeyboardMarkup([[InlineKeyboardButton("🔴 Да, торговать реальными деньгами без подтверждения",
                                                             callback_data="auto|on")]])
            return await u.message.reply_text("Включить автоторговлю на РЕАЛЬНОМ счёте? Бот будет сам открывать "
                                              "сделки в рамках лимитов риска.", reply_markup=kb)
        ENG.j.set("autotrade", True)
        return await u.message.reply_text("Автоторговля включена.")
    await u.message.reply_text("Использование: /auto on или /auto off")


def history_job(fn):
    """Один тяжёлый расчёт за раз, без очереди перед аварийными командами."""
    @wraps(fn)
    async def inner(u, ctx):
        if ENG.history_lock.locked():
            await u.message.reply_text("Уже идёт расчёт на истории. Повторите после завершения.")
            return
        async with ENG.history_lock:
            await fn(u, ctx)
    return inner


@guard
@history_job
async def cmd_lab(u: Update, ctx):
    if ctx.args and ctx.args[0].lower() == "last":
        rows = ENG.j.recent(("research",), 1)
        text = json.loads(rows[0][3])["summary"] if rows else "Нет расчётов. Запустите /lab BTCUSDT."
        await u.message.reply_text(text)
        return
    sym = _sym(ctx)
    await u.message.reply_text(f"🔬 Сравниваю фильтры стратегии для {sym} по закрытым свечам…")
    report = await run(research.experiment, ENG, sym)
    await u.message.reply_text(report["summary"])


@guard
@history_job
async def cmd_exam(u: Update, ctx):
    sym = _sym(ctx)
    await u.message.reply_text(f"⏳ Бэктест {sym}: загружаю до 5000 закрытых свечей {S.interval}…")
    c, model = await run(research.history, ENG, sym)
    full, a, b = await run(backtest.run, c, sym, **asdict(model))

    def row(n, r):
        return (f"{n}: {r.days:.0f} дн · сделок {r.trades} · винрейт {r.winrate:.0%} · средн. {r.avg_r:+.2f}R · "
                f"доходность {r.ret_pct:+.3f}% · макс. просадка {r.max_dd_pct:.2f}% · Sharpe {r.sharpe:.2f} · "
                f"купи-и-держи {r.bh_ret_pct:+.1f}% (просадка {r.bh_dd_pct:.1f}%)")
    if not a.trades or not b.trades:
        verdict = "Недостаточно данных: есть период без закрытых сделок."
    elif a.ret_pct > 0 and b.ret_pct > 0:
        verdict = "На обеих половинах истории доходность положительная."
    else:
        verdict = "На одной или обеих половинах нет прибыли."
    await u.message.reply_text(f"<b>Экзамен {E(sym)}</b> (риск {S.risk.risk_per_trade_pct}% на сделку, комиссии и "
                               f"проскальзывание учтены, фандинг исключён)\n{E(row('Всё', full))}\n{E(row('1-я половина', a))}\n"
                               f"{E(row('2-я половина', b))}\n{verdict}\n"
                               "Прошлые результаты не гарантируют будущих.", parse_mode=ParseMode.HTML)


@guard
@history_job
async def cmd_backtest(u: Update, ctx):
    """/backtest СИМВОЛ [15m|1h|4h|D] [дней] — история Bybit, варианты стратегии, файлы отчёта."""
    try:
        sym, interval, days = bt_report.parse_args(ctx.args or [], S.interval)
        bt_report.bars_for_days(interval, days)
    except ValueError as e:
        return await u.message.reply_text(f"{e}\nПример: /backtest BTCUSDT 1h 180d")
    await u.message.reply_text(f"⏳ Бэктест {sym}: загружаю историю Bybit за {days:g} дн., интервал {interval}…")
    candles = await run(bt_report.fetch_history, sym, interval, days, client=ENG.ex)
    params = bt_report.Params(S.risk.risk_per_trade_pct, S.risk.max_position_pct, S.fee_bps, 3.0)
    rep = await run(bt_report.run, candles, sym, interval, params)
    await u.message.reply_text(bt_report.summary(rep)[:4000])
    stem = bt_report.file_stem(rep)
    await u.message.reply_document(bt_report.trades_csv(rep).encode(), filename=f"{stem}.csv",
                                   caption="Сделки всех вариантов")
    await u.message.reply_document(json.dumps(rep.to_json(), ensure_ascii=False, indent=1).encode(),
                                   filename=f"{stem}.json", caption="Полный отчёт")


@guard
async def cmd_journal(u: Update, ctx):
    rows = ENG.j.recent(("order", "closed", "brake", "kill", "resume"), 12)
    if not rows:
        return await u.message.reply_text("Журнал пуст.")
    out = []
    for ts, kind, sym, data in rows:
        out.append(f"{time.strftime('%m-%d %H:%M', time.gmtime(ts))} {kind} {sym} {data[:160]}")
    await u.message.reply_text("\n".join(out))


@guard
async def cmd_limits(u: Update, ctx):
    L = S.risk
    await u.message.reply_text(
        f"Риск на сделку: {L.risk_per_trade_pct}% капитала\nМакс. позиция: {L.max_position_pct}% капитала"
        f"{f' и не больше {L.max_notional_usdt:g} USDT' if L.max_notional_usdt else ''}\n"
        f"Макс. плечо по счёту: {L.max_leverage}x\nДневной лимит убытка: {L.daily_loss_pct}%\n"
        f"Макс. просадка (полная остановка): {L.max_drawdown_pct}%\nМакс. позиций: {L.max_open_positions}\n"
        f"Макс. ордеров в день: {L.max_orders_per_day}\nМин. прибыль/риск: {L.min_reward_risk}\n"
        f"Перерыв {L.cooloff_hours:g} ч после {L.cooloff_losses} убытков подряд\n"
        "Каждый ордер уходит на биржу сразу со стоп-лоссом и тейк-профитом.")


@guard
async def cmd_pause(u: Update, ctx):
    ENG.risk.halt("пауза по команде /pause")
    await u.message.reply_text("⏸ Новые сделки запрещены. Открытые позиции остаются со своими стопами. /resume — снять.")


@guard
async def cmd_resume(u: Update, ctx):
    kb = InlineKeyboardMarkup([[InlineKeyboardButton("▶️ Да, снять остановку", callback_data="resume|1")]])
    await u.message.reply_text(f"Сейчас: {E(str(ENG.risk.halted or ENG.risk.paused_reason() or 'остановки нет'))}\n"
                               "Снять остановку и разрешить новые сделки?", reply_markup=kb, parse_mode=ParseMode.HTML)


@guard
async def cmd_kill(u: Update, ctx):
    kb = InlineKeyboardMarkup([[InlineKeyboardButton("🛑 ДА, закрыть всё по рынку", callback_data="kill|1")]])
    await u.message.reply_text("Закрыть ВСЕ позиции по рынку, отменить заявки и остановить бота?", reply_markup=kb)


# ------------------------------------------------------------------ экран-меню (одно сообщение, редактируется на месте)
def menu_kb() -> InlineKeyboardMarkup:
    rows = [[InlineKeyboardButton("📊 Статус", callback_data="scr|home"),
             InlineKeyboardButton("💼 Позиции", callback_data="scr|pos")],
            [InlineKeyboardButton("🎯 Миссия", callback_data="scr|mission"),
             InlineKeyboardButton("🔎 Сканировать", callback_data="scr|scan")],
            [InlineKeyboardButton("🛑 Аварийная остановка", callback_data="scr|kill")]]
    if S.webapp_url:
        rows.insert(0, [InlineKeyboardButton("📱 Открыть терминал", web_app=WebAppInfo(S.webapp_url))])
    return InlineKeyboardMarkup(rows)


# Шаблоны миссий: (бюджет USDT, цель USDT). Бюджет = максимальный убыток.
MISSION_PRESETS = [(5, 50), (10, 100), (20, 200), (50, 500)]


def mission_kb() -> InlineKeyboardMarkup:
    active = AGENT.m.active()
    rows = []
    if active:
        rows.append([InlineKeyboardButton("🛑 Остановить миссию", callback_data="misstop|1")])
    else:
        row = []
        for b, t in MISSION_PRESETS:
            if b > S.mission_max_budget:
                continue
            row.append(InlineKeyboardButton(f"{b}→{t}$", callback_data=f"mis|{b}:{t}"))
            if len(row) == 2:
                rows.append(row); row = []
        if row:
            rows.append(row)
    rows.append([InlineKeyboardButton("⬅️ Меню", callback_data="scr|home")])
    return InlineKeyboardMarkup(rows)


def mission_text() -> str:
    m = AGENT.m.last()
    if not m:
        return ("Миссии ещё не было. Выберите шаблон кнопкой ниже — например «10→100$»: "
                "бот возьмёт бюджет как максимальный убыток и будет вести миссию к цели.")
    pos = ENG.ex.positions()
    eq = AGENT.m.equity(m, pos) if m.status == "active" else m.budget + m.realized
    rows = [["Статус", m.status], ["Капитал миссии", f"{eq:.2f} USDT"], ["Цель", f"{m.target:g} USDT"],
            ["Бюджет (макс. убыток)", f"{m.budget:g} USDT"], ["Реализовано", f"{m.realized:+.2f}"],
            ["Claude на миссию", f"${m.llm_cost:.2f}"]]
    last = "\n".join(f"• {E(x['text'][:200])}" for x in m.log[-5:])
    return f"<b>Миссия #{m.id}</b>: {E(m.goal)}\n<pre>{E(charts.table(rows))}</pre>\n{last}"


async def show_screen(q, name: str):
    if name == "home":
        text = await run(status_text)
    elif name == "pos":
        pos = await run(ENG.ex.positions)
        text = "Открытых позиций нет." if not pos else "<pre>" + E(charts.table(
            [[p.symbol, "L" if p.side == "Buy" else "S", f"{p.qty:g}", f"{p.entry:.5g}", f"{p.stop:.5g}",
              f"{p.take_profit:.5g}", f"{p.unrealized:+.2f}"] for p in pos],
            ["Пара", "", "Объём", "Вход", "Стоп", "Тейк", "PnL"])) + "</pre>"
    elif name == "mission":
        text = await run(mission_text)
    else:
        text = "Меню"
    text += f"\n<i>обновлено {charts.now_str()}</i>"
    kb = await run(mission_kb) if name == "mission" else menu_kb()
    try:
        await q.edit_message_text(text, parse_mode=ParseMode.HTML, reply_markup=kb)
    except Exception as e:  # "message is not modified"
        if "not modified" not in str(e):
            raise


@guard
async def cmd_menu(u: Update, ctx):
    await u.message.reply_text(await run(status_text) + f"\n<i>обновлено {charts.now_str()}</i>",
                               parse_mode=ParseMode.HTML, reply_markup=menu_kb())


IN_FLIGHT: set[tuple[int, int]] = set()


@guard
async def on_button(u: Update, ctx):
    q = u.callback_query
    key = (q.message.chat_id if q.message else 0, q.message.message_id if q.message else 0)
    if key in IN_FLIGHT:                     # защита от двойного нажатия: второй тап игнорируется
        return await q.answer("Уже выполняю…")
    IN_FLIGHT.add(key)
    try:
        await q.answer()
        await _on_button(u, ctx, q)
    finally:
        IN_FLIGHT.discard(key)


async def _on_button(u: Update, ctx, q):
    kind, _, arg = q.data.partition("|")
    if kind == "scr":
        if arg == "scan":
            await q.message.reply_text(f"⏳ Сканирую {', '.join(S.symbols)}…")
            for sym in S.symbols:
                await _analyze_and_report(ctx, sym, reply=q.message.reply_text)
            return
        if arg == "kill":
            kb = InlineKeyboardMarkup([[InlineKeyboardButton("🛑 ДА, закрыть всё по рынку", callback_data="kill|1")]])
            return await q.message.reply_text("Закрыть ВСЕ позиции по рынку, отменить заявки и остановить бота?",
                                              reply_markup=kb)
        return await show_screen(q, arg)
    if kind == "x":
        item = PENDING.pop(arg, None)
        if not item or time.time() - item[1] > 900:
            return await q.edit_message_reply_markup(None) or await q.message.reply_text("Сигнал устарел, запустите /analyze заново.")
        await q.edit_message_reply_markup(None)
        p, rej = await run(ENG.execute, item[0])
        if p:
            await q.message.reply_text(f"✅ Ордер отправлен: {p.symbol} {'LONG' if p.side == 'Buy' else 'SHORT'} "
                                       f"{p.qty:g} · стоп {p.stop:g} · тейк {p.t2:g} · риск {p.risk_usdt:.2f} USDT")
        else:
            await q.message.reply_text("✖ Не исполнено (повторная проверка):\n" + "\n".join(rej))
    elif kind == "n":
        PENDING.pop(arg, None)
        await q.edit_message_reply_markup(None)
    elif kind == "auto":
        ENG.j.set("autotrade", True)
        await q.edit_message_text("🔴 Автоторговля на реальном счёте ВКЛЮЧЕНА. /auto off — выключить, /kill — аварийно.")
    elif kind == "resume":
        ENG.risk.resume()
        await q.edit_message_text("▶️ Остановка снята.")
    elif kind == "kill":
        closed = await run(ENG.kill)
        oq_note = ""
        if OQ.running:   # аварийная остановка касается и движка Omni-Quant (его суб-аккаунт)
            oq_note = "\n" + await OQ.kill("telegram /kill")
        await q.edit_message_text(f"🛑 Бот остановлен. Закрыто: {', '.join(closed) or 'позиций не было'}. /resume — включить."
                                  + oq_note)
    elif kind == "mis":
        b, _, t = arg.partition(":")
        res = await run(AGENT.start_template_mission, float(b), float(t))
        if res.get("ok"):
            drive = "" if S.anthropic_enabled else " Веду миссию по правилам (без Claude)."
            await q.edit_message_text(
                f"🎯 Миссия #{res['mission_id']} запущена: взять {res['budget']:g}$ → цель {res['target']:g}$.\n"
                f"Агенты сами найдут пару и будут вести миссию к цели в рамках бюджета-риска (paper).{drive}\n"
                f"Прогресс: /menu → Миссия.", reply_markup=await run(mission_kb))
        else:
            await q.message.reply_text("✖ " + E(res.get("error", "не удалось создать миссию")))
    elif kind == "misstop":
        closed = await run(AGENT.finish_mission, "stopped", "остановлено кнопкой")
        await q.edit_message_text(f"🛑 Миссия остановлена. Закрыто позиций: {', '.join(closed) or 'нет'}.",
                                  reply_markup=await run(mission_kb))


@guard
async def cmd_diag(u: Update, ctx):
    """Проверяет тот же публичный API свечей, что использует сканер, без ордеров."""
    symbol = S.symbols[0] if S.symbols else "BTCUSDT"
    url = S.webapp_url
    public = await webapp.public_status(url)
    try:
        bars = await run(ENG.ex.candles, symbol, S.interval, 2)
        market = "OK" if bars else "нет свечей"
    except CandlesUnavailable as exc:
        market = str(exc)
    except Exception as exc:
        market = BYBIT_DENIED if denied(exc) else f"ошибка {type(exc).__name__}"
    region = os.getenv("RAILWAY_REPLICA_REGION") or "не указан"
    observed = ["После запуска бота"]
    for key, title in (("analysis", "Анализ стратегии"), ("chat", "Claude · агент"), ("committee", "Claude · комитет")):
        event = ENG.agent_events.get(key)
        state = "вызовов нет" if key == "analysis" or S.anthropic_enabled else "отключён"
        if event:
            when = time.strftime("%d.%m %H:%M UTC", time.gmtime(event["time"]))
            state = f"{event['status']} · {when}"
        observed.append(f"{title} — {state}")
    diagnostics = "\n".join(observed)
    await u.message.reply_text(
        f"Версия {webapp.release()} · {S.mode} · регион {region}\n"
        f"Mini App {url or '—'} · порт {S.port}\n{public}\n"
        f"Свечи Bybit {symbol} · {market}\n{diagnostics}", disable_web_page_preview=True)


async def _send_terminal(message, *, personal=False):
    if not S.webapp_url:
        return await message.reply_text("Mini App пока недоступна. Публичный домен не настроен.")
    kb = InlineKeyboardMarkup([[InlineKeyboardButton("📱 Открыть терминал", web_app=WebAppInfo(S.webapp_url))]])
    text = ("Личный демо-счёт · Только виртуальные средства. Команды оператора отключены."
            if personal else "Терминал с агентами · /diag для проверки подключения")
    await message.reply_text(text, reply_markup=kb)


@guard
async def cmd_app(u: Update, ctx):
    await _send_terminal(u.message)


@guard
async def on_text(u: Update, ctx):
    await u.message.reply_text("⏳ Агенты взялись за задачу…")
    await _agent_reply(u, u.message.text)


async def _agent_reply(u: Update, text: str):
    key = f"chat:{u.effective_user.id}"
    hist = ENG.j.get(key, [])
    reply, actions = await run(AGENT.chat, text, hist)
    hist += [{"role": "user", "text": text, "ts": time.time()},
             {"role": "agent", "text": reply, "actions": actions, "ts": time.time()}]
    ENG.j.set(key, hist[-100:])
    out = reply + ("\n\n⚙️ " + "\n⚙️ ".join(actions) if actions else "")
    for i in range(0, len(out), 3900):
        await u.message.reply_text(out[i:i + 3900])


@guard
async def on_voice(u: Update, ctx):
    if not voice.enabled():
        return await u.message.reply_text("Голосовые выключены (VOICE_MODEL=off).")
    await u.message.reply_text("🎙 Распознаю голосовое…")
    f = await (u.message.voice or u.message.audio).get_file()
    with tempfile.TemporaryDirectory() as d:
        path = os.path.join(d, "voice.ogg")
        await f.download_to_drive(path)
        text = await run(voice.transcribe, path)
    if not text:
        return await u.message.reply_text("Не удалось разобрать речь, попробуйте ещё раз или напишите текстом.")
    await u.message.reply_text(f"🎙 «{text}»\n⏳ Агенты взялись за задачу…")
    await _agent_reply(u, text)


async def send_trade_cards(ctx):
    while ENG.closed_events:
        e = ENG.closed_events.pop(0)
        try:
            sym = e["symbol"]
            t_in = int(e.get("createdTime") or 0)
            t_out = int(e.get("updatedTime") or time.time() * 1000)
            span = max(t_out - t_in, 3_600_000) if t_in else 6 * 3_600_000
            iv = "5" if span <= 12 * 3_600_000 else ("15" if span <= 48 * 3_600_000 else "60")
            bars = min(1000, int(span * 1.6 / (int(iv) * 60_000)) + 20)
            c = await run(ENG.ex.candles, sym, iv, bars, t_out + int(span * 0.3))
            entry = float(e.get("avgEntryPrice") or e.get("entry") or 0)
            exit_ = float(e.get("avgExitPrice") or e.get("exit") or 0)
            pnl = float(e.get("closedPnl") or 0)
            # направление позиции выводим из цен и PnL (у Bybit поле side в closed-pnl — сторона закрывающего ордера)
            direction = "Buy" if exit_ == entry and e.get("side") != "Sell" else ("Buy" if (exit_ - entry) * pnl > 0 else "Sell")
            if e.get("reason"):            # бумажный счёт хранит сторону позиции
                direction = e.get("side", direction)
            png = await run(charts.trade_card, sym, direction, c, entry, exit_, t_in, t_out, pnl,
                            float(e.get("qty") or e.get("closedSize") or 0), None, S.mode)
            for uid in S.allowed_user_ids:
                await ctx.bot.send_photo(uid, png, caption=f"{sym}: {float(e.get('closedPnl') or 0):+.2f} USDT")
        except Exception:
            log.exception("trade card failed")


async def job_report(ctx: ContextTypes.DEFAULT_TYPE):
    try:
        text = await run(status_text)
        day_ago = time.time() - 86400
        closed = [r for r in ENG.j.recent(("closed",), 50) if r[0] >= day_ago]
        pnls = [float(json.loads(r[3]).get("closedPnl", 0)) for r in closed]
        rows = [["Сделок за сутки", str(len(pnls))], ["Прибыльных", str(sum(1 for x in pnls if x > 0))],
                ["Итог за сутки", f"{sum(pnls):+.2f} USDT"]]
        text = f"☀️ <b>Утренний отчёт</b>\n<pre>{E(charts.table(rows))}</pre>\n" + text
        if (m := AGENT.m.active()):
            text += "\n\n" + await run(mission_text)
        hist = [(a, b) for a, b in (ENG.j.get("equity_hist", []) or []) if a >= time.time() - 7 * 86400]
        png = await run(charts.equity_card, hist, "Капитал за 7 дней")
        for uid in S.allowed_user_ids:
            await ctx.bot.send_photo(uid, png)
        await notify(ctx, text)
    except Exception:
        log.exception("report failed")


async def job_mission(ctx: ContextTypes.DEFAULT_TYPE):
    if not S.legacy_directional:   # открытые позиции миссии ведёт job_manage → mission_tick
        return
    try:
        if S.anthropic_enabled:
            r = await run(AGENT.mission_think)
            if r:
                reply, actions = r
                if actions:
                    await notify(ctx, E("🎯 Миссия: " + reply + "\n⚙️ " + "\n⚙️ ".join(actions))[:3900])
        else:
            # Без Claude миссию ведёт правило-движок (SCOUT + стратег + риск-менеджер).
            for m in await run(AGENT.mission_drive):
                await notify(ctx, E(m))
    except Exception as e:
        log.exception("mission think failed")
        await notify(ctx, f"⚠️ Ошибка миссии: {E(str(e))[:500]}")


# ------------------------------------------------------------------ фоновые задачи
async def _report_denial(ctx, source: str, exc: Exception):
    # Сопровождение требует отдельного предупреждения даже после сбоя сканера.
    now = time.time()
    key = f"bybit_alert:{source}"
    if now < ENG.j.get(key, 0):
        return
    ENG.j.set(key, now + 600)
    message = str(exc) if isinstance(exc, CandlesUnavailable) else BYBIT_DENIED
    detail = ("Сопровождение прервано. Проверьте позиции на бирже." if source == "manage"
              else "Текущий скан остановлен.")
    await notify(ctx, f"⚠️ {detail} {E(message)} /diag")


MANAGE_FAILS = {"n": 0, "next_alert": 0.0}


async def job_manage(ctx: ContextTypes.DEFAULT_TYPE):
    try:
        for m in await run(ENG.manage):
            await notify(ctx, E(m))
        for m in await run(AGENT.mission_tick):
            await notify(ctx, E(m))
        await send_trade_cards(ctx)
        MANAGE_FAILS["n"] = 0
    except Exception as e:
        if denied(e):
            return await _report_denial(ctx, "manage", e)
        if exchange_unreachable(e):
            # Разовый таймаут или лимит частоты Bybit — повторим через минуту, не пугая владельца.
            # Предупреждаем, только если биржа молчит 3 минуты подряд, и не чаще раза в 10 минут.
            MANAGE_FAILS["n"] += 1
            log.warning("manage: биржа не ответила (%s подряд): %s", MANAGE_FAILS["n"], e)
            if MANAGE_FAILS["n"] >= 3 and time.time() >= MANAGE_FAILS["next_alert"]:
                MANAGE_FAILS["next_alert"] = time.time() + 600
                await notify(ctx, f"⚠️ Bybit не отвечает уже {MANAGE_FAILS['n']} мин. Сопровождение позиций "
                                  "повторяется каждую минуту. Проверьте позиции на бирже. /diag")
            return
        log.exception("manage failed")
        await notify(ctx, f"⚠️ Ошибка сопровождения позиций: {E(str(e))[:500]}")


async def job_scan(ctx: ContextTypes.DEFAULT_TYPE):
    if not S.legacy_directional:   # направленные сигналы выключены, торгует только Omni-Quant
        return
    if ENG.risk.halted or ENG.risk.paused_reason():
        return
    auto = ENG.j.get("autotrade", S.autotrade)
    for sym in S.symbols:
        try:
            a = await run(ENG.analyze, sym, False)   # дешёвый проход без Claude
            if a.plan:                               # сигнал есть и риск-менеджер его пропускает
                await _analyze_and_report(ctx, sym, auto=auto)   # полный проход с комитетом
        except Exception as e:
            if denied(e):
                return await _report_denial(ctx, "scan", e)
            log.exception("scan failed")
            await notify(ctx, f"⚠️ {sym}: ошибка сканирования: {E(str(e))[:300]}")


async def job_autopilot(ctx: ContextTypes.DEFAULT_TYPE):
    try:
        for m in await run(AUTO.tick):
            await notify(ctx, E(m))
        await run(AUTO.cleanup, await run(ENG.ex.positions))
    except Exception as e:
        if denied(e):
            return
        if exchange_unreachable(e):
            log.warning("autopilot: биржа не ответила: %s", e)
            return
        log.exception("autopilot failed")


def main():
    global S, ENG, AGENT, AUTO, APP, OQ
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("apscheduler").setLevel(logging.WARNING)   # без двух строк «Running job» каждую минуту
    S = config.load()
    ENG = Engine(S)
    AGENT = TraderAgent(ENG)
    AUTO = autopilot.Autopilot(ENG, AGENT)
    for w in ENG.preflight():
        log.warning(w)
    log.info("Режим: %s", S.mode)
    app = APP = Application.builder().token(S.telegram_token).build()
    for name, fn in [("start", cmd_start), ("help", cmd_start), ("status", cmd_status), ("positions", cmd_positions),
                     ("regime", cmd_regime), ("analyze", cmd_analyze), ("scan", cmd_scan), ("auto", cmd_auto),
                     ("journal", cmd_journal), ("limits", cmd_limits), ("pause", cmd_pause),
                     ("resume", cmd_resume), ("kill", cmd_kill), ("app", cmd_app), ("menu", cmd_menu)]:
        app.add_handler(CommandHandler(name, fn))
    app.add_handler(CommandHandler("exam", cmd_exam, block=False))
    app.add_handler(CommandHandler("backtest", cmd_backtest, block=False))
    app.add_handler(CommandHandler("lab", cmd_lab, block=False))
    app.add_handler(CommandHandler("diag", cmd_diag, block=False))
    trade_log.register_bot(app, lambda: ENG, guard)   # /stats, /trades (журнал сделок)

    async def oq_notify(text: str) -> None:
        for uid in S.allowed_user_ids:
            try:
                await APP.bot.send_message(uid, text[:3900], disable_web_page_preview=True)
            except Exception as exc:
                if tg_errors.is_transient(exc):
                    log.warning("omniquant notify: Telegram недоступен: %s", exc)
                else:
                    log.exception("omniquant notify failed")

    OQ = omniquant_bridge.OmniQuantBridge(S, ENG, oq_notify)
    omniquant_bridge.register_bot(app, lambda: OQ, guard)   # /oq, /oq unlock, /oq kill
    app.add_handler(CallbackQueryHandler(on_button))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, on_text))
    app.add_handler(MessageHandler(filters.VOICE | filters.AUDIO, on_voice))
    app.job_queue.run_daily(job_report, time=dt.time(int(os.environ.get("REPORT_HOUR_UTC", "6")), 0,
                                                     tzinfo=dt.timezone.utc))
    # Опоздавший запуск выполняется, а не выбрасывается (tg_errors.JOB_KWARGS).
    jk = tg_errors.JOB_KWARGS
    app.job_queue.run_repeating(job_mission, interval=S.mission_tick_min * 60, first=120, job_kwargs=jk)
    app.job_queue.run_repeating(job_manage, interval=60, first=15, job_kwargs=jk)
    app.job_queue.run_repeating(job_scan, interval=S.scan_every_min * 60, first=60, job_kwargs=jk)
    app.job_queue.run_repeating(job_autopilot, interval=S.scan_every_min * 60, first=90, job_kwargs=jk)
    app.add_error_handler(tg_errors.on_error)

    async def hello(app_):
        async def web_notify(text):
            for uid in S.allowed_user_ids:
                try:
                    await app_.bot.send_message(uid, text[:3900])
                except Exception:
                    log.exception("notify failed")
        web_app = webapp.build_app(S, ENG, AGENT, web_notify, app_.bot.username)
        autopilot.register_routes(web_app, AUTO, web_notify)   # бэкенд-эндпоинты, не трогая webapp.py
        mission_api.register_routes(web_app, AGENT, web_notify)  # шаблонные миссии для Mini App
        services_api.register_routes(web_app, S, ENG, AGENT, app_.bot)  # Услуги/профиль/настройки (зона ui-services)
        trade_log.register_routes(web_app, ENG)  # GET /api/stats — журнал сделок и статистика
        swap.register_routes(web_app, ENG)  # встроенный non-custodial своп (зона swap)
        market_api.register_routes(web_app, S, ENG)  # WebSocket Bybit V5 + /api/market/info (зона bybit-api)
        omniquant_bridge.register_routes(web_app, OQ)  # GET /api/oq/status — движок Omni-Quant
        app_.bot_data["web"] = await webapp.start_server(web_app, S.port)
        if S.webapp_url:
            try:
                await app_.bot.set_chat_menu_button(menu_button=MenuButtonWebApp("Терминал", WebAppInfo(S.webapp_url)))
            except Exception:
                log.exception("Не удалось обновить кнопку Mini App")
        await app_.bot.set_my_commands([("menu", "меню"), ("status", "состояние"), ("scan", "сканировать рынок"),
                                        ("analyze", "анализ символа"), ("positions", "позиции"),
                                        ("exam", "бэктест"), ("backtest", "бэктест с отчётом"), ("lab", "сравнить стратегии"),
                                        ("app", "открыть терминал"), ("diag", "проверить подключение"),
                                        ("stats", "статистика сделок"), ("trades", "журнал сделок"),
                                        ("auto", "автоторговля on/off"), ("app", "открыть терминал"),
                                        ("oq", "движок Omni-Quant"), ("kill", "аварийная остановка")])
        for uid in S.allowed_user_ids:
            try:
                await app_.bot.send_message(uid, f"🤖 Бот запущен. Режим: {MODE_RU[S.mode]}.\nВерсия {webapp.release()}. Команды: /app · /diag · /help")
            except Exception:
                log.exception("hello failed")
        await OQ.start()   # движок Omni-Quant в том же event loop; режим выводится из TRADING_MODE

    async def bye(app_):
        await OQ.stop()
        # Корректно останавливаем Mini App сервер: фоновые задачи (оповещения и т.п.) завершаются,
        # а не «Task was destroyed but it is pending» при каждом перезапуске.
        runner = app_.bot_data.get("web")
        if runner is not None:
            await runner.cleanup()

    app.post_init = hello
    app.post_shutdown = bye
    app.run_polling(allowed_updates=Update.ALL_TYPES)
