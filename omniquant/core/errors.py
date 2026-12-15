"""Exchange error taxonomy. Every gateway failure is mapped to exactly one class so callers can act on it."""
from __future__ import annotations


class ExchangeError(RuntimeError):
    def __init__(self, message: str, code: int | None = None) -> None:
        super().__init__(message)
        self.code = code


class RetryableError(ExchangeError):
    """Transient: network reset, 5xx, exchange restarting. Safe to retry idempotent reads."""


class RateLimitedError(RetryableError):
    def __init__(self, message: str, code: int | None = None, retry_after_s: float = 1.0) -> None:
        super().__init__(message, code)
        self.retry_after_s = retry_after_s


class UnknownOrderStateError(ExchangeError):
    """A write timed out: the order may or may not exist. Never resend; query by client order id."""


class OrderRejectedError(ExchangeError):
    """The exchange definitively refused the order (validation, balance, risk limit)."""


class FatalError(ExchangeError):
    """Credentials, permissions or protocol errors that require an operator."""


class SequenceGapError(RuntimeError):
    """An order book stream lost an update; the book is invalid until resynchronised."""


class TradingLockedError(RuntimeError):
    """The system is in SYSTEM_LOCKED state or a circuit breaker forbids the action."""


# Bybit V5 retCode classification (https://bybit-exchange.github.io/docs/v5/error)
RATE_LIMIT_CODES = frozenset({10006, 10018, 10403, 10429})
RETRYABLE_CODES = frozenset({10000, 10016, 10019, 170007, 170146})
FATAL_CODES = frozenset({10003, 10004, 10005, 10007, 10009, 10010, 10027, 33004})
ORDER_NOT_FOUND_CODES = frozenset({110001, 170213})
DUPLICATE_ID_CODES = frozenset({110072, 170141, 20006})


def classify(code: int, message: str) -> ExchangeError:
    if code in RATE_LIMIT_CODES:
        return RateLimitedError(message, code)
    if code in RETRYABLE_CODES:
        return RetryableError(message, code)
    if code in FATAL_CODES:
        return FatalError(message, code)
    return OrderRejectedError(message, code)
