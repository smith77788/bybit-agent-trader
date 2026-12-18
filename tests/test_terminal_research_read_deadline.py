"""Signed offline saved-report deadline with and without transport cancellation."""
import asyncio
import os
import shutil

import pytest


@pytest.mark.parametrize("ignore_abort", [False, True])
def test_signed_terminal_read_deadline(ignore_abort):
    if os.environ.get("CHROME_BIN"):
        import playwright.async_api  # noqa: F401
    else:
        pytest.importorskip("playwright.async_api")
        if not shutil.which("chromium"):
            pytest.skip("Chromium is unavailable")
    from terminal_research_read_recovery_ui import main

    asyncio.run(main(ignore_abort=ignore_abort))
