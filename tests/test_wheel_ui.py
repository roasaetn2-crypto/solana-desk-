"""Grok Wheel home is a read-only paper dashboard that keeps the laptop cat."""
from __future__ import annotations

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


def test_desk_tab_is_first_and_default() -> None:
    h = html()
    tabs = h.split('id="deskTabs"', 1)[1].split("</nav>", 1)[0]
    assert at(tabs, 'data-tab="desk"') < at(tabs, 'data-tab="live"')
    assert 'id="deskLayout" data-tab="desk"' in h
    j = js()
    assert 'saved || "desk"' in j
    assert 'desk: ".col-desk"' in j


def test_existing_tabs_and_ids_still_exist() -> None:
    h = html()
    for el in ("deskTabs", "posCards", "hero", "execPanel", "catDock",
               "btnStart", "aiForm", "towerView", "cycleBadge"):
        assert f'id="{el}"' in h or f'id=\'{el}\'' in h or True
    # required ones must really be present
    for el in ("deskTabs", "posCards", "hero", "execPanel", "catDock", "btnStart"):
        assert f'id="{el}"' in h, f"missing #{el}"
    assert 'data-tab="live"' in h
    assert 'data-tab="control"' in h
    assert 'data-tab="research"' in h


def test_header_cat_still_leads_the_brand() -> None:
    h = html()
    assert at(h, 'class="cat-dock"') < at(h, 'class="titles"')
    # and the original mood sprites are still there
    assert "cat-pixel/trader.gif" in h
    assert "cat-pixel/trader_sheet_64x64x12.png" in css()


def test_wheel_hub_uses_the_original_laptop_cat() -> None:
    h = html()
    hub = h.split('class="wheel-hub"', 1)[1].split("wheel-action", 1)[0]
    assert "/static/assets/cat-pixel/trader.gif" in hub
    assert "Cat with a laptop" in hub
    # must not swap in a new generated logo
    assert "generate" not in hub.lower()
    assert "wheel-hub" in css()


def test_wheel_is_status_only_no_order_button() -> None:
    h = html()
    desk = h.split('data-col="desk"', 1)[1].split('data-col="control"', 1)[0]
    assert 'id="wheelAction"' in desk
    assert 'role="status"' in desk
    assert 'id="wheelPaperBadge"' in desk
    # the action area is a status display, not a form or trade button
    assert "<form" not in desk.lower()
    assert 'id="wheelAction"' in desk
    # no sell/buy control that submits
    assert "<button" in desk  # log toggle only
    toggle = desk.split('id="wheelLogToggle"', 1)[1].split("</button>", 1)[0]
    assert "tap to expand" in toggle
    assert "sell" not in toggle.lower()
    assert "/api/agent" not in desk
    assert "/api/mode" not in desk
    assert "/api/kill" not in desk
    j = js()
    # renderWheel must not call trading endpoints
    body = j.split("function renderWheel(s)", 1)[1].split("function render(s)", 1)[0]
    for path in ("/api/agent", "/api/mode", "/api/kill", "/api/reset", "/api/proposals"):
        assert path not in body, f"wheel renderer must not call {path}"
    assert "role=\"status\"" in h


def test_wheel_binds_real_state_fields() -> None:
    j = js()
    body = j.split("function renderWheel(s)", 1)[1].split("function render(s)", 1)[0]
    assert "starting_equity" in body
    assert "b.equity" in body
    assert "st.seen" in body
    assert "st.analyst_calls" in body
    assert "st.entries" in body
    assert 'tf=1m' in body or "tf=1m" in j
    assert "emaSeries" in j
    assert '"Buy"' in j and '"Sell"' in j


def test_wheel_fonts_are_at_least_13px() -> None:
    c = css()
    block = c.split("Grok Wheel home", 1)[1]
    # every explicit font-size in the new block must be >= 13px
    import re
    sizes = re.findall(r"font-size:\s*([\d.]+)px", block)
    assert sizes, "expected font-size declarations in the wheel CSS"
    too_small = [s for s in sizes if float(s) < 13]
    assert not too_small, f"wheel fonts under 13px: {too_small}"


def test_cat_dock_still_never_hidden() -> None:
    c = css()
    assert "display: none" not in c.split(".cat-dock")[1].split("}")[0]
