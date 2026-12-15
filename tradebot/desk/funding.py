"""Isolated adapter for the public Bybit V5 history client built by Docker."""
from __future__ import annotations

import json
import math
import subprocess
import time


CLIENT = "/usr/local/bin/bybit-funding"


class Unavailable(Exception):
    pass


def history(symbol):
    end = time.time_ns() // 1_000_000
    try:
        # The public client does not inherit any credentials from the bot.
        result = subprocess.run([CLIENT, symbol, str(end)], env={}, check=True, timeout=7,
                                stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        data = json.loads(result.stdout)
        rows = data["rates"]
        if data["symbol"] != symbol or not isinstance(rows, list) or not 1 <= len(rows) <= 8:
            raise Unavailable
        previous = 0
        for row in rows:
            ts, value = row["ts"], row["rate"]
            if (type(ts) is not int or not previous < ts <= end or type(value) not in (float, int)
                    or not math.isfinite(value)):
                raise Unavailable
            previous = ts
        return {"symbol": symbol, "rates": rows, "time": end}
    except (ValueError, KeyError, TypeError, OverflowError, OSError, subprocess.SubprocessError):
        raise Unavailable from None
