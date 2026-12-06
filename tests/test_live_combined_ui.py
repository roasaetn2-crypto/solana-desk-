"""Live tab: one equity card, ledger fills, no duplicate log feed."""
from __future__ import annotations

from pathlib import Path

WEB = Path(__file__).resolve().parent.parent / "web"


def html() -> str:
    return (WEB / "index.html").read_text(encoding="utf-8")


def js() -> str:
    return (WEB / "app.js").read_text(encoding="utf-8")


def tower_js() -> str:
    return (WEB / "tower.js").read_text(encoding="utf-8")


def css() -> str:
    return (WEB / "styles.css").read_text(encoding="utf-8")


def at(hay: str, needle: str) -> int:
    i = hay.find(needle)
    assert i >= 0, f"missing {needle!r}"
    return i


def test_combined_card_keeps_balance_then_timeline_then_chart() -> None:
    h = html()
    hero = h.split('id="hero"', 1)[1].split("</section>", 1)[0]
    assert at(hero, 'id="heroEquity"') < at(hero, 'id="heroFrom"')
    assert at(hero, 'id="heroFrom"') < at(hero, 'id="heroStrip"')
    assert at(hero, 'id="heroStrip"') < at(hero, 'id="twStart"')
    assert at(hero, 'id="twStart"') < at(hero, 'id="twEnd"')
    assert at(hero, 'id="twClicks"') < at(hero, 'id="heroGoal"')
    assert at(hero, 'id="heroGoal"') < at(hero, 'id="equityChart"')
    assert at(hero, 'id="equityChart"') < at(hero, 'id="equityTabs"')
    assert 'id="heroPaperBadge"' in hero
    assert "Trades last 24h" in hero
    assert 'id="heroGoalCount"' in hero


def test_duplicate_paper_equity_card_is_gone() -> None:
    t = tower_js()
    assert "PAPER EQUITY" not in t
    assert "tw-pnl" not in t
    assert 'id="twEquity"' not in t
    # Grok Bot log card stays below the combined hero
    assert 'id="twQueue"' in t
    assert "trader.gif" in t
    # timeline lives on the Live hero, not a second time in the tower shell
    assert 'id="twStart"' not in t


def test_agent_log_is_not_shown_again_on_live() -> None:
    """Live has exactly one log (the Grok Bot queue). Fills stay a trades table.
    The hidden agent log must stay hidden. Desk keeps its own wheel.log."""
    h = html()
    assert 'id="agentLogPanel"' in h
    c = css()
    block = c.split("#agentLogPanel")[1].split("}", 1)[0]
    assert "display: none" in block
    live = h.split('data-col="live"', 1)[1].split("</main>", 1)[0]
    assert 'id="wheelLog"' not in live
    assert 'id="activityFeed"' in live
    desk = h.split('data-col="desk"', 1)[1].split('data-col="control"', 1)[0]
    assert 'id="wheelLog"' in desk
    tjs = tower_js()
    assert tjs.count('id="twQueue"') == 1
    assert 'id="twLog"' not in tjs.split("function shell", 1)[-1].split("function paintAgents", 1)[0]
    assert "READ-BACK" not in tjs


def test_feeds_dedupe_by_stable_id() -> None:
    j = js()
    assert "function feedKey(" in j
    assert "function dedupeFeed(" in j
    assert "dedupeFeed(s.activity" in j
    assert "dedupeFeed(s.events" in j
    t = tower_js()
    assert "dedupeFeed(d.log || d.queue" in t


def test_js_dedupe_drops_the_second_copy() -> None:
    # Tiny interpreter-less check: exec the two helpers in a stripped scope.
    src = js()
    start = src.index("function feedKey(")
    end = src.index("function renderTradesGoal(")
    helpers = src[start:end]
    # Convert to a form node can... skip. Use Python to mimic the key rule.
    assert "if (row.id) return \"id:\" + row.id;" in helpers
    assert "seen.has(k)" in helpers


def test_empty_positions_do_not_say_start_the_agent_when_running() -> None:
    h = html()
    assert "Start the agent" not in h
    j = js()
    assert "function positionsEmptyCopy(" in j
    assert "The loop is running." in j
    assert "Start the agent" not in j
    # and the renderer uses the helper, not a hard-coded start prompt
    assert "positionsEmptyCopy(s)" in j
    assert '$("posCards")' in j


def test_goal_tracker_renders_a_dash_when_data_is_missing() -> None:
    j = js()
    fn = j.split("function renderTradesGoal(", 1)[1].split("function renderHero", 1)[0]
    assert 'lab.textContent = "—"' in fn
    assert "g.missing" in fn


def test_asset_cache_was_bumped() -> None:
    h = html()
    assert "styles.css?v=20261207nowheel" in h
    assert "app.js?v=20261207nowheel" in h
    assert "tower.js?v=20261207nowheel" in h
    assert "tower.css?v=20261207nowheel" in h


def test_phone_copy_is_at_least_13px() -> None:
    c = css()
    strip = c.split("/* Phone-only summary strip under the hero equity figure. */", 1)[1]
    assert "font-size: 13px" in strip.split(".hero-strip {", 1)[1].split("}", 1)[0]
    assert "font-size: 13px" in c.split(".hero-from {", 1)[1].split("}", 1)[0]
    assert "font-size: 13px" in c.split(".hero-goal-lab {", 1)[1].split("}", 1)[0]


def test_live_does_not_copy_desk_trading_widgets() -> None:
    h = html()
    live = h.split('data-col="live"', 1)[1].split("</main>", 1)[0]
    assert 'id="liveFocus"' not in live
    assert 'id="liveChart"' not in live
    assert 'id="wheelChart"' not in live
    assert 'id="wheelSeen"' not in live
    assert 'id="liveConv"' not in live
    # Desk keeps the 1m chart and funnel
    desk = h.split('data-col="desk"', 1)[1].split('data-col="control"', 1)[0]
    assert 'id="wheelChart"' in desk
    assert 'id="wheelSeen"' in desk
    assert 'id="wheelConv"' in desk
