"""Fills must survive a restart by reading the paper ledger, not just memory.

The in-memory event deque is empty after a boot, but the hero already shows
closed trades from the book. These tests pin that the tape and the 24h
goal tracker use those real fills, and show '—' only when timestamps are gone.
"""
from __future__ import annotations

import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from desk.solana_agent import SolanaAgent, trades_last_24h


class ActivityLedger(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.d = Path(self.tmp.name)
        self.env = mock.patch.dict(os.environ, {"DESK_DATA_DIR": str(self.d)})
        self.env.start()
        self.a = SolanaAgent(ledger=self.d / "p.json", bench_path=self.d / "b.db",
                             live_ledger=self.d / "l.json")

    def tearDown(self):
        self.env.stop()
        self.tmp.cleanup()

    def test_fills_come_from_the_ledger_when_events_are_empty(self):
        self.a.broker.buy("MintA", "WOBBLZ", 5.0, 0.001)
        self.a.broker.sell("MintA", 1.0, 0.0009, "stop")
        self.a.events.clear()
        snap = self.a.broker.snapshot()
        self.assertEqual(len(snap["closed"]), 1)
        rows = self.a._activity({}, snap)
        exits = [r for r in rows if r["kind"] == "exit"]
        self.assertEqual(len(exits), 1)
        self.assertEqual(exits[0]["symbol"], "WOBBLZ")
        self.assertTrue(exits[0].get("backfilled"))
        self.assertIsNotNone(exits[0].get("id"))
        status = self.a.status()
        tape = [r for r in status["activity"] if r["kind"] == "exit" and r["symbol"] == "WOBBLZ"]
        self.assertEqual(len(tape), 1)

    def test_open_position_is_an_entry_on_the_tape(self):
        self.a.broker.buy("MintB", "QTC", 4.0, 0.002)
        self.a.events.clear()
        rows = self.a._activity({}, self.a.broker.snapshot())
        entries = [r for r in rows if r["kind"] == "entry"]
        self.assertEqual(len(entries), 1)
        self.assertEqual(entries[0]["symbol"], "QTC")
        self.assertAlmostEqual(entries[0]["usd"], 4.0)

    def test_event_rows_are_not_duplicated_from_the_ledger(self):
        self.a.emit("entry", "PAPER BUY $MARS", mint="MintC", symbol="MARS",
                    qty=10.0, fill=0.01, ticket_usd=5.0)
        self.a.broker.buy("MintC", "MARS", 5.0, 0.01)
        rows = self.a._activity({}, self.a.broker.snapshot())
        entries = [r for r in rows if r["kind"] == "entry" and r.get("mint") == "MintC"]
        self.assertEqual(len(entries), 1)
        self.assertFalse(entries[0].get("backfilled"))

    def test_trades_last_24h_counts_entries(self):
        now = time.time()
        got = trades_last_24h(
            events=[
                {"kind": "entry", "mint": "A", "time": now - 60},
                {"kind": "entry", "mint": "B", "time": now - 120},
                {"kind": "exit", "mint": "A", "time": now - 30},
                {"kind": "entry", "mint": "OLD", "time": now - 90000},
            ],
            positions=[],
            closed=[],
            now=now,
        )
        self.assertFalse(got["missing"])
        self.assertEqual(got["count"], 2)
        self.assertEqual(got["goal"], 50)

    def test_trades_last_24h_falls_back_to_closed_when_events_are_gone(self):
        now = time.time()
        got = trades_last_24h(
            events=[],
            positions=[],
            closed=[
                {"mint": "A", "symbol": "WOBBLZ", "pnl_usd": -0.4, "closed": now - 100},
                {"mint": "B", "symbol": "QTC", "pnl_usd": 0.1, "closed": now - 200},
                {"mint": "C", "symbol": "OLD", "pnl_usd": -0.2, "closed": now - 90000},
            ],
            now=now,
        )
        self.assertFalse(got["missing"])
        self.assertEqual(got["count"], 2)

    def test_trades_last_24h_is_dash_when_timestamps_are_missing(self):
        got = trades_last_24h(
            events=[],
            positions=[],
            closed=[{"mint": "A", "symbol": "WOBBLZ", "pnl_usd": -0.4}],
        )
        self.assertTrue(got["missing"])
        self.assertIsNone(got["count"])

    def test_empty_book_is_zero_not_missing(self):
        got = trades_last_24h(events=[], positions=[], closed=[])
        self.assertFalse(got["missing"])
        self.assertEqual(got["count"], 0)

    def test_status_exposes_the_24h_goal(self):
        self.a.broker.buy("MintD", "PULSAR", 3.0, 0.003)
        self.a.broker.sell("MintD", 1.0, 0.0025, "stop")
        self.a.events.clear()
        g = self.a.status()["trades_last_24h"]
        self.assertEqual(g["goal"], 50)
        self.assertFalse(g["missing"])
        self.assertEqual(g["count"], 1)


if __name__ == "__main__":
    unittest.main()
