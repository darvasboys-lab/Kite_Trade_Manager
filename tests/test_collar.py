"""Offline regression tests for the collar calculation engine."""
import unittest
from decimal import Decimal as D
from types import SimpleNamespace

from dhan_visual.collar import collar_combinations, trend_for


def row(strike, kind, bid, ask):
    return dict(symbol=f"NSE:TEST26DEC{strike}{kind}", bid=D(str(bid)),
                ask=D(str(ask)), oi=D(100), ltp=D("999"))


class CollarTests(unittest.TestCase):
    def setUp(self):
        self.chain = {
            (D(979), "PE"): row(979, "PE", 19, 20),
            (D(980), "PE"): row(980, "PE", 24, 25),
            (D(990), "PE"): row(990, "PE", 29, 30),
            (D(1000), "PE"): row(1000, "PE", 39, 40),
            (D(1010), "PE"): row(1010, "PE", 49, 50),
            (D(1000), "CE"): row(1000, "CE", 45, 46),
            (D(1070), "CE"): row(1070, "CE", 27, 28),
            (D(1100), "CE"): row(1100, "CE", 10, 11),
            (D(1120), "CE"): row(1120, "CE", 0, 9),
            (D(1130), "CE"): row(1130, "CE", 11, 9),
        }

    def test_all_valid_pairs_and_boundary(self):
        rows = collar_combinations(D(1000), self.chain, 500)
        self.assertEqual(len(rows), 6)
        self.assertEqual({r["pe"] for r in rows}, {980, 990, 1000})
        self.assertEqual({r["ce"] for r in rows}, {1070, 1100})
        self.assertTrue(all(r["pe_distance"] <= 2 for r in rows))

    def test_credit_example_and_expiry_payoff(self):
        r = next(r for r in collar_combinations(1000, self.chain, 500)
                 if r["pe"] == 980 and r["ce"] == 1070)
        self.assertAlmostEqual(r["credit"], 2)
        self.assertAlmostEqual(r["financed"], 108)
        self.assertAlmostEqual(r["risk"], 1.8)
        self.assertAlmostEqual(r["reward"], 7.2)
        self.assertAlmostEqual(r["rr"], 4)
        self.assertAlmostEqual(r["loss_rupees"], 9000)
        self.assertAlmostEqual(r["profit_rupees"], 36000)
        self.assertAlmostEqual(r["breakeven"], 998)
        self.assertAlmostEqual(r["net_cost"], 499000)
        self.assertFalse(r["anomaly"])

    def test_debit_can_exceed_two_percent_loss(self):
        r = next(r for r in collar_combinations(1000, self.chain, 500)
                 if r["pe"] == 980 and r["ce"] == 1100)
        self.assertAlmostEqual(r["risk"], 3.5)
        self.assertAlmostEqual(r["reward"], 8.5)
        self.assertAlmostEqual(r["credit"], -15)

    def test_apparent_nonnegative_floor_flag(self):
        self.chain[(D(1070), "CE")] = row(1070, "CE", 50, 51)
        r = next(r for r in collar_combinations(1000, self.chain, 500)
                 if r["pe"] == 980 and r["ce"] == 1070)
        self.assertTrue(r["anomaly"])
        self.assertIsNone(r["rr"])

    def test_empty_invalid_books(self):
        self.chain[(D(980), "PE")]["ask"] = None
        self.assertNotIn(980, {r["pe"] for r in collar_combinations(1000, self.chain, 500)})
        with self.assertRaises(ValueError):
            collar_combinations(0, self.chain, 500)
        with self.assertRaises(ValueError):
            collar_combinations(1000, self.chain, 0)

    def test_soft_bullish_levels(self):
        levels = SimpleNamespace(ema10=D(95), ema20=D(90), ema50=D(80),
                                 ema200=D(110), monthly_r1=D(120))
        self.assertEqual(trend_for(D(100), levels), "Strong")
        levels.ema10 = D(105)
        self.assertEqual(trend_for(D(100), levels), "Bullish")
        levels.ema50 = D(110)
        self.assertEqual(trend_for(D(100), levels), "Early")
        self.assertIsNone(trend_for(D(70), levels))
        levels.monthly_r1 = D(60)
        self.assertEqual(trend_for(D(70), levels), "Early")


if __name__ == "__main__":
    unittest.main()
