"""Use the standard Paper CI browser, without widening the workflow."""
import asyncio
import os
import shutil

import pytest


def test_position_links_do_not_cross_the_telegram_proof():
    if not (os.environ.get("CHROME_BIN") or shutil.which("chromium")):
        pytest.skip("requires the offline Paper CI Chromium browser")
    from terminal_autopilot_positions_ui import main

    asyncio.run(main())
