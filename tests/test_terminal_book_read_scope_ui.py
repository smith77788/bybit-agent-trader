"""Run the signed offline book regression in the browser-enabled paper checks."""
import asyncio
import os
import shutil

import pytest


def test_signed_terminal_book_read_scope():
    # Paper CI installs Playwright and sets CHROME_BIN. Never silently skip
    # broken CI browser configuration; only browserless local runs may skip.
    if os.environ.get("CHROME_BIN"):
        import playwright.async_api  # noqa: F401
    else:
        pytest.importorskip("playwright.async_api")
        if not shutil.which("chromium"):
            pytest.skip("Chromium is unavailable")
    from terminal_book_read_scope_ui import check

    asyncio.run(check())
