"""Offline contract-cap and per-stock recovery tests."""
import tempfile
import unittest
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from dhan_visual import collar_ui as ui, scan_checkpoint as cp
from dhan_visual.collar import eligible_contracts, within_contract_cap
from dhan_visual.fyers_readonly import FyersDataError


def state():
    return dict(expiry="DEC-26", cap_rupees=700000,
                lots={"BIG":1000,"EDGE":1000,"SMALL":1000},
                all_symbols=["BIG","EDGE","SMALL"], symbols=[],
                cash={}, cash_index=0, stage="cash", index=0, count=0,
                rows=[], errors=0, over_cap=0, epoch=None, expiry_date=None,
                at="Pending", checkpoint_writer=cp.Writer("collar","example"))


class CollarRecoveryTests(unittest.TestCase):
    def setUp(self):
        temp=tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        p=patch.object(cp,"location",return_value=Path(temp.name)/"workspace.json")
        p.start()
        self.addCleanup(p.stop)

    def test_inclusive_cap_and_unknown_prices(self):
        self.assertTrue(within_contract_cap("700",1000,700000))
        self.assertFalse(within_contract_cap("700.01",1000,700000))
        self.assertFalse(within_contract_cap("NaN",1000,700000))
        self.assertEqual(eligible_contracts({"A":1000,"B":1000,"C":1000},
                         {"A":"700","B":"701"},700000),["A"])

    def test_price_filter_before_option_requests_and_resume(self):
        original=state()
        quotes={s:SimpleNamespace(price=Decimal(v)) for s,v in
                {"BIG":"701","EDGE":"700","SMALL":"500"}.items()}
        levels=SimpleNamespace(ema10=Decimal(450),ema20=Decimal(400),
                               ema50=Decimal(350),ema200=Decimal(300),
                               monthly_r1=Decimal(480),asof="2026-12-04")
        with patch.object(ui,"fetch_cash_quotes",return_value=quotes) as cash, \
             patch.object(ui,"resolve_expiry_timestamp",return_value=("123","2026-12-29")) as expiry, \
             patch.object(ui,"fetch_collar_chain",side_effect=[
                 (Decimal(700),{}), FyersDataError("FYERS market-data service is unreachable."),
                 (Decimal(500),{})]) as chain, \
             patch.object(ui,"fetch_daily_levels",return_value=levels) as history, \
             patch.object(ui,"collar_combinations",return_value=[{"reward":1}]):
            ui._scan_step(original,object())
            self.assertEqual(original["symbols"],["EDGE","SMALL"])
            chain.assert_not_called()
            history.assert_not_called()
            ui._scan_step(original,object())
            self.assertEqual(cp.read("collar","example")["index"],1)
            with self.assertRaises(FyersDataError):
                ui._scan_step(original,object())
            restored=state()
            self.assertTrue(ui._restore_checkpoint(restored,cp.read("collar","example")))
            self.assertEqual(restored["index"],1)
            self.assertEqual([r["symbol"] for r in restored["rows"]],["EDGE"])
            ui._scan_step(restored,object())
            self.assertEqual(restored["index"],2)
            self.assertEqual([r["symbol"] for r in restored["rows"]],["EDGE","SMALL"])
            self.assertEqual(cash.call_count,1)
            expiry.assert_called_once()
            self.assertEqual([c.args[1] for c in chain.call_args_list],["EDGE","SMALL","SMALL"])
            self.assertEqual([c.args[1] for c in history.call_args_list],["EDGE","SMALL"])
        self.assertEqual(cp.read("collar","example")["index"],2)

    def test_crossing_cap_skips_history(self):
        s=state()
        quotes={name:SimpleNamespace(price=Decimal(500)) for name in s["all_symbols"]}
        with patch.object(ui,"fetch_cash_quotes",return_value=quotes), \
             patch.object(ui,"resolve_expiry_timestamp",return_value=("123","2026-12-29")), \
             patch.object(ui,"fetch_collar_chain",return_value=(Decimal("700.01"),{})), \
             patch.object(ui,"fetch_daily_levels") as history:
            ui._scan_step(s,object())
            ui._scan_step(s,object())
            self.assertEqual(s["over_cap"],1)
            self.assertEqual(s["index"],1)
            history.assert_not_called()


if __name__ == "__main__":
    unittest.main()
