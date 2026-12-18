# Review instructions

Failure in this repo means an order reaches Bybit that the rules or the operator didn't allow (no stop, above a
limit, live instead of paper, a second time), money shown in the Mini App doesn't match the journal, or someone
outside `TELEGRAM_ALLOWED_USER_IDS` can read or control the account. That's always Important.

- A claim about behavior needs a file and a line as evidence.
- If a bug is part of a pattern, say so, so every case gets fixed.
- Orders: every path to the exchange goes through `RiskManager.plan()` and is rechecked on a fresh price; a
  retried or double-tapped request places one order, not two.
- Limits from `.env` can't go above the ceilings in `tradebot/config.py`.
- New API routes check the signed Telegram `initData` and the allowed IDs on the server.
- Changes outside the author's zone in `docs/COLLAB.md` should have a note in `docs/AGENT_MAILBOX.md`.
- A test deleted, skipped or loosened to get green is Important.
- Skip vendored code (`bybit-client/vendor`), lockfiles, and anything CI already checks.
- Style and naming are a Nit. Report five of those at most.
- On a new round, review only what changed since your last review.
