"""Сбои Telegram — одна строка, опоздавшие задачи сопровождения не выбрасываются."""
from __future__ import annotations

import asyncio
import logging
from types import SimpleNamespace

from telegram.error import BadRequest, NetworkError, TimedOut

from tradebot import tg_errors


def test_transient_errors_are_one_warning_without_stack(caplog):
    caplog.set_level(logging.WARNING, logger="tradebot")
    asyncio.run(tg_errors.on_error(None, SimpleNamespace(error=NetworkError("Bad Gateway"))))
    rec = [r for r in caplog.records if r.name == "tradebot"]
    assert len(rec) == 1 and rec[0].levelno == logging.WARNING and rec[0].exc_info is None
    assert tg_errors.is_transient(TimedOut())


def test_real_errors_keep_the_stack(caplog):
    caplog.set_level(logging.WARNING, logger="tradebot")
    err = ValueError("сломалось")
    asyncio.run(tg_errors.on_error(None, SimpleNamespace(error=err)))
    rec = [r for r in caplog.records if r.name == "tradebot"]
    assert rec[-1].levelno == logging.ERROR and rec[-1].exc_info
    # BadRequest в PTB — подкласс NetworkError, но это ошибка запроса, не сети.
    assert not tg_errors.is_transient(BadRequest("chat not found"))


def test_late_job_runs_instead_of_being_dropped():
    """Запас по умолчанию у APScheduler — 1 с; опоздание на 1–5 с выбрасывало
    минуту сопровождения позиций (прод 30.12: десять минут подряд)."""
    assert tg_errors.JOB_KWARGS["misfire_grace_time"] >= 30
    assert tg_errors.JOB_KWARGS["coalesce"] is True


def test_bot_uses_the_job_kwargs_and_error_handler():
    src = open("tradebot/bot.py", encoding="utf-8").read()
    assert src.count("job_kwargs=jk") == 4
    assert "add_error_handler(tg_errors.on_error)" in src
