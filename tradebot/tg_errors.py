"""Сбои связи с Telegram и расписание фоновых задач бота.

Прод 30.12–01.01 (журнал Railway):

* Каждую ночь около 01:12–01:15 UTC Telegram отвечал «Bad Gateway» на
  getUpdates. Обработчика ошибок у приложения не было, и python-telegram-bot
  писал «No error handlers are registered, logging exception.» с полным стеком
  на каждый сбой: чужой сбой выглядел как наша авария. Временные сбои сети —
  одна строка предупреждения; настоящие ошибки — по-прежнему со стеком.

* Сопровождение позиций (`job_manage`, раз в минуту) 49 раз за три дня было
  ПРОПУЩЕНО: «Run time of job … was missed by 0:00:01–0:00:05». У APScheduler
  запас на опоздание по умолчанию — 1 секунда, и если цикл событий был занят
  дольше, запуск не откладывался, а выбрасывался; 30.12 с 04:04 по 04:13 UTC
  подряд выпало десять минут сопровождения. Запас 30 секунд и слияние
  опоздавших запусков в один: задача выполняется чуть позже, а не никогда.
"""
from __future__ import annotations

import logging

from telegram.error import BadRequest, NetworkError, RetryAfter, TimedOut

log = logging.getLogger("tradebot")

# Для run_repeating(..., job_kwargs=JOB_KWARGS). misfire_grace_time — сколько
# секунд опоздания ещё допустимо; coalesce — несколько опоздавших запусков
# выполняются одним; max_instances=1 — следующий не стартует поверх идущего.
JOB_KWARGS = {"misfire_grace_time": 30, "coalesce": True, "max_instances": 1}


def is_transient(exc: BaseException | None) -> bool:
    """Временный сбой связи с Telegram (сеть, 502, таймаут, флуд-контроль). ЧИСТАЯ."""
    # BadRequest в python-telegram-bot — подкласс NetworkError, но это наша
    # ошибка в запросе (длина, разметка, чат), а не сбой связи.
    if isinstance(exc, BadRequest):
        return False
    return isinstance(exc, (NetworkError, TimedOut, RetryAfter))


async def on_error(update: object, context) -> None:
    """Обработчик ошибок приложения python-telegram-bot."""
    exc = getattr(context, "error", None)
    if is_transient(exc):
        log.warning("Telegram временно недоступен: %s: %s", type(exc).__name__, exc)
        return
    log.error("Ошибка обработки обновления Telegram", exc_info=exc)
