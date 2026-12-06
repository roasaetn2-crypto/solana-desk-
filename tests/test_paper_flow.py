"""The paper profile that was starving the live desk, and the two unknown-pass gates."""
from __future__ import annotations

import unittest

from desk import rulebook, settings as st


class PaperFlow(unittest.TestCase):
    def test_flow_moves_the_gates_once_and_can_be_restored(self):
        keys = list(st.paper_flow_payload(0))
        before = {k: st.resolve(k, owner=True).get() for k in keys}
        saved = st._read(st._OVERRIDES, {})
        try:
            st._write(st._OVERRIDES, "operator_settings", {})
            moved = st.apply_paper_flow()
            self.assertEqual(moved["scalp.min_mcap_usd"]["new"], 2500)
            self.assertEqual(st.resolve("scalp.min_mcap_usd", owner=True).get(), 2500)
            self.assertFalse(st.resolve("rulebook.entry_trigger_gate", owner=True).get())
            self.assertTrue(st.resolve("scalp.pool_change_entry", owner=True).get())
            self.assertEqual(st.resolve("scalp.entry_style", owner=True).get(), "moving_candle")
            self.assertEqual(st.apply_paper_flow(), {})
        finally:
            for k, v in before.items():
                st.resolve(k, owner=True).set(v)
            st._write(st._OVERRIDES, "operator_settings", saved if isinstance(saved, dict) else {})


class PaperFlowRev2(unittest.TestCase):
    """Rev 2 resets only the two agent-set floors (liquidity and 1h trades).

    Both the scan keys (what /api/health.gates shows) and the swing keys (what
    the live swing lane actually filters on) move, because the live desk had
    5000 / 100 on both. Everything else in the saved bag stays put.
    """

    # Code defaults in config.py (SCAN / SWING inherit the same numbers).
    TARGETS = {
        "scan.min_liquidity_usd": 3_000,
        "scan.min_trades_h1": 30,
        "swing.min_liquidity_usd": 3_000,
        "swing.min_trades_h1": 30,
    }
    # Live values Romz said were "set in by grok", not by him.
    AGENT_SET = {
        "scan.min_liquidity_usd": 5_000,
        "scan.min_trades_h1": 100,
        "swing.min_liquidity_usd": 5_000,
        "swing.min_trades_h1": 100,
    }
    # Owner-set or otherwise out of scope: must survive the rev.
    PRESERVED = {
        "analyst.valid_score": 6,
        "scalp.enabled": False,
        "swing.min_mcap_usd": 5_000,
        "swing.max_mcap_usd": 2_000_000,
        "swing.min_volume_h1_usd": 1_000,
        "scan.min_volume_h1_usd": 1_000,
        "scan.min_mcap_usd": 5_000,
        "risk.max_daily_loss_pct": 0.0,
        "risk.max_daily_loss_usd": 0.0,
    }

    def test_rev2_changes_only_liquidity_and_trades_and_keeps_the_rest(self):
        keys = list(self.TARGETS) + list(self.PRESERVED) + [
            "paper.min_ticket_usd", "paper.floor_to_min_ticket"]
        before = {k: st.resolve(k, owner=True).get() for k in keys}
        saved = st._read(st._OVERRIDES, {})
        try:
            bag = {**self.PRESERVED, **self.AGENT_SET,
                   "paper.min_ticket_usd": 2.0, "paper.floor_to_min_ticket": False}
            for k, v in bag.items():
                s = st.resolve(k, owner=True)
                cv, _ = s.coerce(v)
                s.set(cv)
            st._write(st._OVERRIDES, "operator_settings", {
                "paper_flow": 1,
                "values": dict(bag),
            })
            expect = {**self.TARGETS, **st.PAPER_FLOW_DELTAS[3]}
            self.assertEqual(sorted(st.paper_flow_payload(1)), sorted(expect))
            moved = st.apply_paper_flow()
            self.assertEqual(set(moved), set(expect))
            self.assertEqual(moved["paper.min_ticket_usd"]["new"], 1.0)
            self.assertTrue(moved["paper.floor_to_min_ticket"]["new"])
            for k, new in self.TARGETS.items():
                self.assertEqual(moved[k]["old"], self.AGENT_SET[k], k)
                self.assertEqual(moved[k]["new"], new, k)
                self.assertEqual(st.resolve(k, owner=True).get(), new, k)
            for k, v in self.PRESERVED.items():
                self.assertEqual(st.resolve(k, owner=True).get(), v, k)
            written = st._read(st._OVERRIDES, {})
            self.assertEqual(written.get("paper_flow"), st.PAPER_FLOW_REV)
            for k, v in self.PRESERVED.items():
                self.assertEqual(written["values"][k], v, k)
            for k, new in self.TARGETS.items():
                self.assertEqual(written["values"][k], new, k)
            self.assertEqual(st.apply_paper_flow(), {})
            # A later boot must not rewrite the preserved bag.
            again = st._read(st._OVERRIDES, {})
            for k, v in self.PRESERVED.items():
                self.assertEqual(again["values"][k], v, k)
        finally:
            for k, v in before.items():
                st.resolve(k, owner=True).set(v)
            st._write(st._OVERRIDES, "operator_settings", saved if isinstance(saved, dict) else {})

    def test_payload_is_empty_once_the_rev_is_applied(self):
        self.assertEqual(st.paper_flow_payload(st.PAPER_FLOW_REV), {})
        self.assertTrue(set(st.PAPER_FLOW).isdisjoint(st.PAPER_FLOW_DELTAS[2]))


class UnknownPasses(unittest.TestCase):
    def test_volume_unknown_passes_only_when_asked(self):
        rulebook.RULEBOOK["volume_rising_gate"] = True
        rulebook.RULEBOOK["vol_unknown_pass"] = False
        t = {"mint": "M", "volume_m5": 100, "source": "geckoterminal"}
        self.assertEqual(rulebook.volume_gate(t, [], 1_000_000), "vol_unknown")
        rulebook.RULEBOOK["vol_unknown_pass"] = True
        self.assertIsNone(rulebook.volume_gate(t, [], 1_000_000))

    def test_lp_unknown_passes_only_when_asked_and_a_known_unlock_still_fails(self):
        rulebook.RULEBOOK["lp_gate"] = True
        rulebook.RULEBOOK["lp_unknown_pass"] = False
        rulebook.RULEBOOK["min_lp_locked_pct"] = 0.5
        self.assertEqual(rulebook.lp_gate({"lp_locked_pct": None}), "lp_unknown")
        rulebook.RULEBOOK["lp_unknown_pass"] = True
        self.assertIsNone(rulebook.lp_gate({}))
        self.assertEqual(rulebook.lp_gate({"lp_locked_pct": 0.10}), "lp_unlocked")
