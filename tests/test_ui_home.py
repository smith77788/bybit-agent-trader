"""Статические проверки экранов «Главная» и «Рынки» (tradebot/static/ui-home)."""
import re
from pathlib import Path

STATIC = Path(__file__).parent.parent / "tradebot" / "static"
UI = STATIC / "ui-home"


def coin_list():
    src = (UI / "ui-home.js").read_text(encoding="utf-8")
    block = re.search(r"const COINS = new Set\(\s*\((.*?)\)\s*\.trim\(\)", src, re.S).group(1)
    return set("".join(re.findall(r'"([^"]*)"', block)).split())


def test_coin_list_matches_bundled_icons():
    files = {p.stem for p in (UI / "coins").glob("*.svg")}
    assert files and coin_list() == files
    assert all(re.fullmatch(r"[a-z0-9]+", name) for name in files)
    assert (UI / "coins" / "LICENSE.md").read_text(encoding="utf-8").startswith("Creative Commons")


def test_no_third_party_requests():
    for path in [UI / "ui-home.js", UI / "bridge.js", UI / "ui-home.css"]:
        text = path.read_text(encoding="utf-8")
        assert not re.search(r"https?://(?!www\.w3\.org)", text), path.name


def test_shell_loads_bridge_after_terminal():
    html = (STATIC / "index.html").read_text(encoding="utf-8")
    order = [html.index(x) for x in ("/static/terminal.js", "/static/ui-home/ui-home.js", "/static/ui-home/bridge.js")]
    assert order == sorted(order)
    assert "/static/ui-home/ui-home.css" in html


def test_no_runtime_llm_calls():
    js = (UI / "ui-home.js").read_text(encoding="utf-8") + (UI / "bridge.js").read_text(encoding="utf-8")
    assert "api/chat" not in js and '"chat"' not in js
