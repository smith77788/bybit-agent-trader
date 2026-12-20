---
name: verify
description: Check a change by really running BITCHANGE from a fresh clone, headless, in paper mode with test data only. Use after every change, before saying it's done or opening a PR.
---
# Verify a change by running it

Tests passing isn't the same as the bot working. Run the code you changed the way a user reaches it, with no
network to Bybit or Telegram and no real keys.

## 1. Set up (fresh clone, Ubuntu)
```bash
python3 -m venv .venv && . .venv/bin/activate          # Railway uses Python 3.12 (Dockerfile)
pip install -r requirements.txt -r requirements-dev.txt playwright==1.57.0
python -m playwright install chromium                   # only for Mini App screens
bash scripts/check.sh
```
If the package index is unreachable, stop here and report the change as unverified. Don't fake the rest.

## 2. Exercise the part you changed
Use `TRADING_MODE=paper`, a temp `DATA_DIR`, no `BYBIT_API_*`, no `ANTHROPIC_API_KEY` (rules decide without it).

- **Mini App screens (`tradebot/static/**`, `terminal.py`, `webapp.py`):** copy the pattern of the UI scripts, for
  example `tests/terminal_paper_cycle_setup_ui.py`: `terminal_app()` and the signed `header()` from
  `tests/test_terminal.py`, an aiohttp `TestServer`, Playwright on a 390 px mobile viewport, fake
  `window.Telegram.WebApp`. Take a screenshot of the screen you changed and click through the flow.
- **API routes:** the same `TestServer`, call the route with the signed header, print the JSON.
- **Risk, engine, autopilot, missions:** drive them with fake candles and a fake exchange, as the tests in
  `tests/` and `tests/omniquant/oq_fakes.py` do. Show the order plan or the refusal it produced.
- **Backtest / lab:** `python -m tradebot.bt_report` needs Bybit's public API; offline, feed saved candles the way
  `tests/test_bt_report.py` does.
- **`bybit-client` (Go):** `cd bybit-client && go test -mod=vendor ./...`.

For each change also try one thing that should be refused (an unknown Telegram ID, a stale confirmation, a
limit above its ceiling) and show the refusal.

## 3. Report
Put in the PR: the `scripts/check.sh` output, what you ran, what you saw (output or screenshot), the refusal
case, and anything you couldn't check.
