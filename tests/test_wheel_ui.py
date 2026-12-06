"""Desk tab is the paper trading view: no wheel graphic, real stats, laptop cat."""
from __future__ import annotations

import re
from pathlib import Path

WEB = Path(__file__).resolve().parent.parent / "web"


def html() -> str:
    return (WEB / "index.html").read_text(encoding="utf-8")


def js() -> str:
    return (WEB / "app.js").read_text(encoding="utf-8")


def css() -> str:
    return (WEB / "styles.css").read_text(encoding="utf-8")


def at(hay: str, needle: str) -> int:
    i = hay.find(needle)
    assert i >= 0, f"missing {needle!r}"
    return i


def desk() -> str:
    h = html()
    return h.split('data-col="desk"', 1)[1].split('data-col="control"', 1)[0]


def test_desk_tab_is_first_and_default() -> None:
    h = html()
    tabs = h.split('id="deskTabs"', 1)[1].split("</nav>", 1)[0]
    assert at(tabs, 'data-tab="desk"') < at(tabs, 'data-tab="live"')
    assert at(tabs, 'data-tab="live"') < at(tabs, 'data-tab="control"')
    assert at(tabs, 'data-tab="control"') < at(tabs, 'data-tab="research"')
    assert 'id="deskLayout" data-tab="desk"' in h
    j = js()
    assert 'saved || "desk"' in j
    assert 'desk: ".col-desk"' in j


def test_existing_tabs_and_ids_still_exist() -> None:
    h = html()
    for el in ("deskTabs", "posCards", "hero", "execPanel", "catDock",
               "btnStart", "btnPause", "btnKill", "aiForm", "towerView"):
        assert f'id="{el}"' in h, f"missing #{el}"
    assert 'data-tab="desk"' in h
    assert 'data-tab="live"' in h
    assert 'data-tab="control"' in h
    assert 'data-tab="research"' in h


def test_header_cat_still_leads_the_brand() -> None:
    h = html()
    assert at(h, 'class="cat-dock"') < at(h, 'class="titles"')
    assert "cat-pixel/trader.gif" in h
    assert "cat-pixel/trader_sheet_64x64x12.png" in css()


def test_desk_header_uses_the_laptop_cat() -> None:
    d = desk()
    assert "/static/assets/cat-pixel/trader.gif" in d
    assert "Cat with a laptop" in d
    # wheel graphic is gone
    assert "grok-wheel" not in d
    assert 'id="grokWheel"' not in d
    assert "wheel-hub" not in d
    assert "wheel-ring" not in d
    assert "Grok Wheel" not in d


def test_desk_keeps_trading_widgets_and_log() -> None:
    d = desk()
    for el in ("wheelEquity", "wheelPaperBadge", "wheelMult", "wheelTrades",
               "wheelWL", "wheelAction", "wheelPos", "wheelSeen", "wheelSignals",
               "wheelPassed", "wheelBlocked", "wheelConv", "wheelChart",
               "wheelLog", "wheelLogToggle", "deskSeats"):
        assert f'id="{el}"' in d, f"missing #{el} on Desk"
    assert "tail -f wheel.log" in d
    assert "tap to expand" in d
    assert 'role="status"' in d
    assert "<form" not in d.lower()
    assert "/api/agent" not in d
    assert "/api/mode" not in d
    assert "/api/kill" not in d


def test_active_seat_is_a_compact_strip_not_a_wheel() -> None:
    d = desk()
    assert 'id="deskSeats"' in d
    assert 'data-seat="scanner"' in d
    assert 'data-seat="broker"' in d
    j = js()
    body = j.split("function renderWheel(s)", 1)[1].split("function render(s)", 1)[0]
    assert "#deskSeats .desk-seat" in body
    assert "#wheelRing" not in body
    c = css()
    assert ".desk-seat.is-active" in c
    assert ".grok-wheel" not in c
    assert ".wheel-ring" not in c


def test_wheel_renderer_is_status_only_and_binds_real_state() -> None:
    j = js()
    body = j.split("function renderWheel(s)", 1)[1].split("function render(s)", 1)[0]
    for path in ("/api/agent", "/api/mode", "/api/kill", "/api/reset", "/api/proposals"):
        assert path not in body, f"desk renderer must not call {path}"
    assert "starting_equity" in body
    assert "b.equity" in body
    assert "st.seen" in body
    assert "st.analyst_calls" in body
    assert "st.entries" in body
    assert "wheelConviction" in body
    assert "tf=1m" in j
    assert "emaSeries" in j
    assert '"Buy"' in j and '"Sell"' in j
    assert "initWheelLog" in j


def test_desk_fonts_are_at_least_13px() -> None:
    c = css()
    block = c.split("Desk home (read-only paper trading view)", 1)[1]
    sizes = re.findall(r"font-size:\s*([\d.]+)px", block)
    assert sizes, "expected font-size declarations in the desk CSS"
    too_small = [s for s in sizes if float(s) < 13]
    assert not too_small, f"desk fonts under 13px: {too_small}"


def test_cat_dock_still_never_hidden() -> None:
    c = css()
    assert "display: none" not in c.split(".cat-dock")[1].split("}")[0]
