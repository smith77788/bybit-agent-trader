"""Signed offline checks for contradictory Paper cycle snapshots."""
import asyncio
import os
import shutil

import pytest


@pytest.mark.parametrize("width", [320, 390, 430, 1280])
def test_paper_cycle_receipts_do_not_allow_actions_on_contradiction(width, monkeypatch):
    pytest.importorskip("playwright.async_api")
    chrome = os.environ.get("CHROME_BIN") or shutil.which("chromium")
    if not chrome:
        pytest.skip("Chromium is unavailable")
    monkeypatch.setenv("CHROME_BIN", chrome)
    from terminal_autopilot_read_scope_ui import check_cycle_totals

    asyncio.run(check_cycle_totals(width))
