# BITCHANGE (bybit-agent-trader)

Railway builds `main` with the `Dockerfile` and runs one replica, because a second replica would trade at the
same time as the first. So work goes on a branch and into a PR to `main`; the owner merges.

Several agents work here in parallel, each in its own zone and branch prefix (`docs/COLLAB.md`). Stay in your
zone; changes to shared files (`webapp.py`, `bot.py`, `config.py`, `index.html`, `terminal.js`, `terminal.css`,
`Dockerfile`, `requirements*.txt`) go through `docs/AGENT_MAILBOX.md`, because that's where merge conflicts come from.

You're done when `bash scripts/check.sh` passes and you've followed `.claude/skills/verify/SKILL.md`. Put both
outputs in the PR. The full suite is `python -m pytest -q tests` plus the Mini App UI scripts listed in
`.github/workflows/paper-checks.yml`; CI runs all of it on every PR with no network, so tests can't depend on Bybit,
Telegram or Claude being reachable. If you couldn't run something, say it's unverified instead of reporting a pass.

Trading is `paper` by default. Real money needs `TRADING_MODE=live` together with `LIVE_TRADING_CONFIRM`; don't set
either, and don't use real Bybit keys, in a dev session. The risk limits in `tradebot/config.py` have hard ceilings
(see README "Ограничения стратегии"); loosening a ceiling is the owner's decision.

`.env` and `data/` hold real tokens, encrypted exchange keys and the trade journal; `.env.example` has the names.
