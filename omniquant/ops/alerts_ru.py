"""Telegram text for engine alerts: short plain Russian for the account owner, not an engineer.

The engine keeps emitting alerts as ``(level, title, payload)`` in English: logs, the JSON webhook and the
de-duplication key all use that form unchanged. Only what goes to Telegram is rewritten here: what happened,
what the bot did about it and whether the owner needs to do anything. Internals (model versions, cycle ids,
raw dicts) stay out of the message; ``/oq`` shows the engine's full state.

An alert title this module does not know still gets a readable message (never a payload dump).
"""
from __future__ import annotations

import re
from collections.abc import Callable
from decimal import Decimal, InvalidOperation
from typing import Any

LEVEL_ICON = {"info": "ℹ️", "warning": "⚠️", "critical": "🚨"}

ENGINE = "Движок Omni-Quant"
NOTHING_TO_DO = "Делать ничего не нужно."
CHECK_EXCHANGE = "Проверьте позиции на Bybit и состояние движка: /oq"
UNLOCK_HINT = "Новые сделки движка заблокированы. После проверки снимите блокировку: /oq unlock"

STRATEGY_RU = {
    "funding": "фандинг",
    "pairs": "парная торговля",
    "mm": "маркет-мейкинг",
    "triangular": "треугольный арбитраж",
}

REGIME_RU = {
    "low_vol_range": "спокойный рынок без тренда",
    "high_vol_trend": "сильное движение цены",
    "funding_spike": "всплеск ставок финансирования",
    "liquidation_cascade": "каскад ликвидаций (резкий обвал или взлёт)",
}

MODEL_RU = {
    "funding_persistence": "прогноз фандинга",
    "fill_probability": "прогноз исполнения заявок",
    "adverse_selection": "защита от невыгодных сделок",
}

RISK_LEVEL_RU = {"NORMAL": "обычный", "CAUTION": "осторожный", "DEFENSIVE": "защитный", "HARD": "аварийный"}

RISK_LEVEL_MEANS = {
    "NORMAL": "Торговля идёт в обычном режиме.",
    "CAUTION": "Новые сделки временно не открываются, открытые продолжают работать.",
    "DEFENSIVE": "Все стратегии, кроме фандинга, остановлены, их позиции закрываются. Фандинг продолжает работать.",
    "HARD": "Аварийная остановка: движок закрывает все позиции.",
}

TASK_RU = {
    "watchdog": "контроль риска",
    "reconciliation": "сверка позиций с биржей",
    "strategies": "поиск и открытие сделок",
    "trainer": "обучение моделей",
    "collector": "сбор рыночных данных",
}
SAFETY_TASKS = frozenset({"watchdog", "reconciliation", "strategies"})


# ------------------------------------------------------------------ small helpers
def strategy_ru(name: str) -> str:
    return STRATEGY_RU.get(str(name), str(name))


def model_ru(name: str) -> str:
    return MODEL_RU.get(str(name), str(name))


def regime_ru(name: str) -> str:
    return REGIME_RU.get(str(name), str(name))


def _list_ru(names: Any, fn: Callable[[str], str]) -> str:
    return ", ".join(fn(str(n)) for n in (names or []))


def money(value: Any) -> str:
    """'1000' → '1000 USDT', '1234.567891' → '1234.57 USDT'."""
    try:
        d = Decimal(str(value))
    except (InvalidOperation, ValueError):
        return f"{value} USDT"
    q = d.quantize(Decimal("0.01"))
    s = f"{q:f}"
    if "." in s:
        s = s.rstrip("0").rstrip(".")
    return f"{s} USDT"


def _count(value: Any) -> int:
    if isinstance(value, int | float):
        return int(value)
    try:
        return len(value)
    except TypeError:
        return 0


def _why_ru(why: str) -> str:
    """Translate the watchdog's short reasons; unknown ones are dropped rather than shown in English."""
    w = str(why or "").strip()
    if m := re.match(r"drawdown ([\d.]+%)", w):
        return f"просадка от максимума {m.group(1)}"
    if m := re.match(r"recovered to ([\d.]+%)", w):
        return f"просадка уменьшилась до {m.group(1)}"
    if w.startswith("restored after restart"):
        return "уровень восстановлен после перезапуска"
    if w.startswith("rebase"):
        return "отсчёт просадки начат заново"
    if w.startswith("unhedged delta"):
        return "часть позиции осталась без страховки (хеджа)"
    return ""


def _kill_reason_ru(reason: str) -> str:
    r = str(reason or "").strip()
    if r.startswith("hard stop"):
        return "просадка достигла аварийного предела"
    if r.startswith("unhedged net delta"):
        return "часть позиции осталась без страховки (хеджа)"
    if r == "kill file":
        return "сработал аварийный файл остановки"
    return r or "не указана"


def _short_error(err: Any, limit: int = 160) -> str:
    s = str(err or "").strip()
    return s if len(s) <= limit else s[: limit - 1] + "…"


# ------------------------------------------------------------------ one function per alert
def _engine_started(m: re.Match[str], p: dict[str, Any], note: str) -> list[str]:
    mode, network = m.group(1), m.group(2)
    if note:
        how = f"{ENGINE} запущен. Режим: {note}."
    elif mode == "observe":
        how = f"{ENGINE} запущен в режиме наблюдения: следит за рынком и записывает, что сделал бы, но сделок не открывает."
    elif network == "testnet":
        how = f"{ENGINE} запущен и торгует на тестовой сети (не настоящие деньги)."
    else:
        how = f"{ENGINE} запущен и ведёт РЕАЛЬНУЮ торговлю."
    lines = [how]
    if p.get("strategies"):
        lines.append("Стратегии: " + _list_ru(p["strategies"], strategy_ru) + ".")
    if p.get("equity") is not None:
        lines.append("Баланс: " + money(p["equity"]) + ".")
    models = [str(x) for x in (p.get("models") or []) if str(x) != "heuristic"]
    if models:
        lines.append("Обученные модели: " + _list_ru([x.split("@", 1)[0] for x in models], model_ru) + ".")
    else:
        lines.append("Обученных моделей пока нет, работают простые правила.")
    lines.append(UNLOCK_HINT if p.get("locked") else NOTHING_TO_DO)
    return lines


def _latency_paused(_m: re.Match[str], p: dict[str, Any], _n: str) -> list[str]:
    return [f"Связь с биржей замедлилась: задержка {float(p.get('p95_ms', 0)):.0f} мс при норме до "
            f"{p.get('limit_ms')} мс.",
            "Маркет-мейкинг и треугольный арбитраж на паузе, остальные стратегии работают.",
            "Они включатся сами, когда связь наладится. " + NOTHING_TO_DO]


def _latency_ok(_m: re.Match[str], p: dict[str, Any], _n: str) -> list[str]:
    return [f"Связь с биржей снова в норме ({float(p.get('p95_ms', 0)):.0f} мс).",
            "Маркет-мейкинг и треугольный арбитраж снова работают."]


def _regime(m: re.Match[str], p: dict[str, Any], _n: str) -> list[str]:
    before, after = m.group(1), m.group(2)
    lines = [f"Рынок изменился: был «{regime_ru(before)}», теперь «{regime_ru(after)}»."]
    weights = {k: float(v) for k, v in (p.get("weights") or {}).items() if float(v) > 0}
    if weights:
        parts = [f"{strategy_ru(k)} {v:.0%}" for k, v in sorted(weights.items(), key=lambda kv: -kv[1])]
        lines.append("Бот перераспределил капитал: " + ", ".join(parts) + ".")
    scale = p.get("scale")
    if scale is not None and float(scale) < 1:
        lines.append(f"Общий риск снижен до {float(scale):.0%} от обычного.")
    lines.append(NOTHING_TO_DO)
    return lines


def _retrain(_m: re.Match[str], p: dict[str, Any], _n: str) -> list[str]:
    lines = ["Ежедневное обучение моделей закончилось."]
    for name, outcome in p.items():
        status = str(outcome).split(":", 1)[0].strip()
        what = {
            "promoted": "обновлена, новая версия точнее",
            "rejected": "новая версия не прошла проверку, работает прежний вариант",
            "rolled_back": "отключена, стала ошибаться чаще; бот работает по простым правилам",
            "skipped": "пока мало данных, обучение пропущено",
        }.get(status, status)
        lines.append(f"• {model_ru(name)}: {what}")
    lines.append(NOTHING_TO_DO)
    return lines


def _execution_failed(m: re.Match[str], _p: dict[str, Any], _n: str) -> list[str]:
    return [f"Не удалось открыть сделку по стратегии «{strategy_ru(m.group(1))}» ({m.group(2)}).",
            "Бот пропустил эту возможность и продолжает работу. " + NOTHING_TO_DO]


def _task_crashed(m: re.Match[str], p: dict[str, Any], _n: str) -> list[str]:
    task = m.group(1)
    lines = [f"Внутренний сбой: остановилась часть движка «{TASK_RU.get(task, 'служебная задача')}».",
             "Ошибка: " + _short_error(p.get("error"))]
    lines.append(UNLOCK_HINT if task in SAFETY_TASKS else "Остальная работа движка продолжается.")
    return lines


def _unlocked(_m: re.Match[str], p: dict[str, Any], _n: str) -> list[str]:
    return [f"Блокировка движка снята ({p.get('by') or 'оператор'}). Новые сделки снова разрешены."]


def _recovered(_m: re.Match[str], p: dict[str, Any], _n: str) -> list[str]:
    return [f"После перезапуска найдены незавершённые сделки ({_count(p.get('cycles'))}), "
            "бот снова их сопровождает.",
            "Можно посмотреть их в /oq. " + NOTHING_TO_DO]


def _risk_level(m: re.Match[str], p: dict[str, Any], _n: str) -> list[str]:
    old, new = m.group(1), m.group(2)
    why = _why_ru(str(p.get("why", "")))
    head = f"Уровень риска: {RISK_LEVEL_RU.get(old, old)} → {RISK_LEVEL_RU.get(new, new)}"
    lines = [head + (f" ({why})." if why else ".")]
    if new in RISK_LEVEL_MEANS:
        lines.append(RISK_LEVEL_MEANS[new])
    lines.append(CHECK_EXCHANGE if new in ("DEFENSIVE", "HARD") else NOTHING_TO_DO)
    return lines


def _margin_guard(_m: re.Match[str], p: dict[str, Any], _n: str) -> list[str]:
    return [f"Маржа на бирже близка к опасному уровню (использовано {p.get('mmr')} поддерживающей маржи).",
            f"Бот сокращает позиции на {p.get('cut')}, чтобы не допустить ликвидации.",
            CHECK_EXCHANGE]


def _kill(_m: re.Match[str], p: dict[str, Any], _n: str) -> list[str]:
    lines = ["Аварийная остановка движка выполнена.",
             "Причина: " + _kill_reason_ru(str(p.get("reason", ""))) + ".",
             f"Закрыто сделок: {_count(p.get('cycles'))}, позиций: {_count(p.get('positions'))}, "
             f"продано монет: {_count(p.get('coins'))}."]
    errors = _count(p.get("errors"))
    if errors:
        lines.append(f"Закрыть удалось не всё (ошибок: {errors}). {CHECK_EXCHANGE}")
    lines.append(UNLOCK_HINT)
    return lines


def _spot_shortfall(m: re.Match[str], p: dict[str, Any], _n: str) -> list[str]:
    return [f"Сверка с биржей: монет {m.group(1)} на счёте меньше, чем должно быть "
            f"(ожидалось {p.get('expected')}, есть {p.get('held')}).",
            "Бот закрывает связанные сделки.", CHECK_EXCHANGE]


def _rehedge(m: re.Match[str], _p: dict[str, Any], _n: str) -> list[str]:
    return [f"Сверка с биржей: позиция {m.group(1)} разошлась с учётом бота "
            "(например, после частичной ликвидации или ручной сделки).",
            "Бот выровнял страховку (хедж) сам. " + NOTHING_TO_DO]


def _model_load_failed(m: re.Match[str], _p: dict[str, Any], _n: str) -> list[str]:
    return [f"Модель «{model_ru(m.group(1))}» не загрузилась, бот работает по простым правилам.",
            "При следующем обучении модель создастся заново. " + NOTHING_TO_DO]


def _model_rolled_back(m: re.Match[str], _p: dict[str, Any], _n: str) -> list[str]:
    return [f"Модель «{model_ru(m.group(1))}» стала ошибаться чаще простых правил и отключена.",
            "Бот работает по простым правилам, при следующем обучении попробует снова. " + NOTHING_TO_DO]


def _emergency_unwind(_m: re.Match[str], p: dict[str, Any], _n: str) -> list[str]:
    strat = p.get("strategy")
    what = f" по стратегии «{strategy_ru(str(strat))}»" if strat else ""
    return [f"Экстренное закрытие сделки{what}: при исполнении что-то пошло не так, "
            "бот закрывает все её части по рынку.",
            "Если следом придёт сообщение о неполном закрытии, проверьте позиции на Bybit."]


def _unwind_incomplete(_m: re.Match[str], p: dict[str, Any], _n: str) -> list[str]:
    symbols = sorted({str(lg.get("symbol")) for lg in (p.get("legs") or []) if isinstance(lg, dict)
                      and lg.get("symbol")})
    lines = ["Экстренное закрытие сделки прошло не полностью: часть позиции осталась открытой."]
    if symbols:
        lines.append("Инструменты: " + ", ".join(symbols) + ".")
    lines.append(CHECK_EXCHANGE)
    return lines


def _recovery_failed(_m: re.Match[str], p: dict[str, Any], _n: str) -> list[str]:
    return ["После перезапуска не удалось восстановить незавершённую сделку, движок не запустился.",
            "Ошибка: " + _short_error(p.get("error")), CHECK_EXCHANGE]


Handler = Callable[[re.Match[str], dict[str, Any], str], list[str]]

RULES: list[tuple[re.Pattern[str], Handler]] = [
    (re.compile(r"^Engine started \((\w+), (\w+)\)$"), _engine_started),
    (re.compile(r"^Latency-critical strategies paused$"), _latency_paused),
    (re.compile(r"^Latency back to normal$"), _latency_ok),
    (re.compile(r"^Regime: (\w+) → (\w+)$"), _regime),
    (re.compile(r"^Daily retrain finished$"), _retrain),
    (re.compile(r"^Execution failed: (\w+) (.+)$"), _execution_failed),
    (re.compile(r"^Engine task '(\w+)' crashed$"), _task_crashed),
    (re.compile(r"^SYSTEM_LOCKED cleared$"), _unlocked),
    (re.compile(r"^Recovered open cycles after restart$"), _recovered),
    (re.compile(r"^Risk level (\w+) → (\w+)$"), _risk_level),
    (re.compile(r"^Margin Guard: reducing exposure$"), _margin_guard),
    (re.compile(r"^Kill-Switch executed$"), _kill),
    (re.compile(r"^Reconciliation: (\S+) spot shortfall$"), _spot_shortfall),
    (re.compile(r"^Reconciliation re-hedge (\S+)$"), _rehedge),
    (re.compile(r"^Model (\S+) could not be loaded, using heuristic$"), _model_load_failed),
    (re.compile(r"^Model (\S+) rolled back to heuristic$"), _model_rolled_back),
    (re.compile(r"^Emergency Unwind \S+$"), _emergency_unwind),
    (re.compile(r"^Unwind incomplete \S+$"), _unwind_incomplete),
    (re.compile(r"^Recovery failed \S+$"), _recovery_failed),
]


def humanize_alert(level: str, title: str, payload: dict[str, Any], note: str = "", limit: int = 3500) -> str:
    """Plain-Russian Telegram text for an engine alert. ``note`` explains the mode (used by 'Engine started')."""
    icon = LEVEL_ICON.get(level, "•")
    payload = payload or {}
    lines: list[str] | None = None
    for pattern, handler in RULES:
        m = pattern.match(title)
        if m:
            try:
                lines = handler(m, payload, note)
            except Exception:           # a malformed payload must never lose the alert
                lines = None
            break
    if lines is None:
        lines = [f"{ENGINE}: служебное событие «{title}».", "Подробности: /oq"]
    text = f"{icon} " + "\n".join(lines)
    return text if len(text) <= limit else text[: limit - 1] + "…"
