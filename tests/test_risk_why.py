"""Risk rejects say why: the funnel gets a number-free key and stdout gets one line (read-only)."""
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from desk.solana_agent import SolanaAgent  # noqa: E402


def _agent():
    d = Path(tempfile.mkdtemp())
    return SolanaAgent(ledger=d / "p.json", bench_path=d / "b.db", live_ledger=d / "l.json")


class RiskWhy(unittest.TestCase):
    def test_key_strips_numbers(self):
        k = SolanaAgent._risk_why_key("ticket $1.37 below fee floor $2.0")
        self.assertEqual(k, "risk:ticket # below fee floor #")
        self.assertEqual(SolanaAgent._risk_why_key("max open positions"), "risk:max open positions")

    def test_note_counts_and_prints_without_changing_stats(self):
        a = _agent()
        th = SimpleNamespace(verdict="valid_setup", score=7)
        before = dict(a.stats)
        a._note_risk_why({"symbol": "ABC", "liquidity_usd": 4000, "age_minutes": 5}, th,
                         "ticket $1.37 below fee floor $2.0")
        self.assertEqual(a.funnel["risk:ticket # below fee floor #"], 1)
        self.assertEqual(a.stats, before)


if __name__ == "__main__":
    unittest.main()
