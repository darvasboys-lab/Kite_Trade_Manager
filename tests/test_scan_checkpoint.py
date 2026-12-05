"""Recovery is local, scoped, atomic and independent of accepted results."""
import json
import tempfile
import unittest
from pathlib import Path
from threading import Event
from types import SimpleNamespace
from unittest.mock import patch

from dhan_visual import scan_checkpoint as cp, mobile_refresh as refresh
from dhan_visual.fyers_readonly import FyersDataError
from dhan_visual.screener import Underlying
from dhan_visual.dhan_market import DhanUnderlying
from test_selective_scan import access, quotes, call, straddle, levels


class ScanCheckpointTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        loc = patch.object(cp, "location", return_value=self.root / "workspace.json")
        loc.start()
        self.addCleanup(loc.stop)
        gate = patch("dhan_visual.market_session.is_refresh_open", return_value=True)
        gate.start()
        self.addCleanup(gate.stop)
        self.filters = dict(expiry="DEC-26", maximum=7, minimum=2,
                            r1_filter="Include all stocks")

    def test_scope_changes_invalidate_checkpoint(self):
        a = access()
        lots = {"TCS":100}
        identity = cp.identity(a,"2026-12-05",self.filters,lots)
        self.assertTrue(cp.write("home",identity,{"index":12}))
        for other in (
            cp.identity(a,"2026-12-06",self.filters,lots),
            cp.identity(a,"2026-12-05",dict(self.filters,maximum=8),lots),
            cp.identity(a,"2026-12-05",self.filters,{"TCS":200}),
            cp.identity(a,"2026-12-05",self.filters,lots,force=True),
        ):
            self.assertIsNone(cp.read("home",other))
        self.assertEqual(cp.read("home",identity),{"index":12})
        raw = cp.path("home").read_text()
        self.assertNotIn(a.token,raw)
        self.assertNotIn(a.app_id,raw)
        cp.clear("home",identity)
        self.assertIsNone(cp.read("home",identity))

    def test_two_minute_interval_and_final_flush(self):
        writer=cp.Writer("home","demo")
        with patch.object(cp.time,"monotonic",side_effect=[1,60,121,122]):
            self.assertTrue(writer.save({"index":1}))
            self.assertTrue(writer.save({"index":2}))
            self.assertEqual(cp.read("home","demo")["index"],1)
            self.assertTrue(writer.save({"index":3}))
            self.assertEqual(cp.read("home","demo")["index"],3)
            self.assertTrue(writer.save({"index":4},force=True))
            self.assertEqual(cp.read("home","demo")["index"],4)
        cp.path("home").write_text("{truncated")
        self.assertIsNone(cp.read("home","demo"))

    def test_resume_after_option_chain_failure_skips_saved_cash(self):
        available=[DhanUnderlying(Underlying("TCS","TCS",{"DEC-26":100}),1)]
        with patch("dhan_visual.fyers_readonly.fetch_cash_quotes",return_value={"TCS":quotes()["TCS"]}) as cash, \
             patch("dhan_visual.selective_scan.resolve_expiry_timestamp",return_value=("123","2026-12-29")), \
             patch("dhan_visual.selective_scan.fetch_chain",side_effect=[FyersDataError("Interrupted"),(call(),straddle())]) as chain, \
             patch("dhan_visual.selective_scan.fetch_daily_levels",return_value=levels()):
            with self.assertRaises(FyersDataError):
                refresh.collect(access(),available,self.filters,"key",Event(),lambda *a:None,checkpoint_id="resume")
            saved=cp.read("home","resume")
            self.assertIn("TCS",saved["cash"])
            self.assertEqual(saved["calls"],{})
            result=refresh.collect(access(),available,self.filters,"key",Event(),lambda *a:None,checkpoint_id="resume")
            self.assertTrue(result["complete"])
            self.assertEqual(result["attempted"],{"TCS"})
            self.assertEqual(cash.call_count,1)
            self.assertEqual(chain.call_count,2)
            restored=refresh.collect(access(),available,self.filters,"key",Event(),lambda *a:None,checkpoint_id="resume")
            self.assertTrue(restored["complete"])
            self.assertEqual(chain.call_count,2)
        self.assertFalse((self.root/"workspace.json").exists())


if __name__ == "__main__":
    unittest.main()
