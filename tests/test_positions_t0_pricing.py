"""Dependency-free tests for the positions payoff pricing functions."""
import ast
import math
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

SOURCE=Path(__file__).resolve().parents[1]/"dhan_visual"/"current_positions_ui.py"
tree=ast.parse(SOURCE.read_text(encoding="utf-8"))
names={"_t0_option","_t0_iv","_t0_years","_t0_value","_t0_mark","_t0_assumed_snapshot"}
nodes=[node for node in tree.body if
       (isinstance(node,ast.FunctionDef) and node.name in names) or
       (isinstance(node,ast.Assign) and any(isinstance(t,ast.Name) and t.id=="_T0_RATE" for t in node.targets))]
ns={"math":math,"datetime":datetime,"timedelta":timedelta,"IST":timezone.utc,"clock_time":__import__("datetime").time}
exec(compile(ast.Module(body=nodes,type_ignores=[]),str(SOURCE),"exec"),ns)

class PositionsT0Tests(unittest.TestCase):
    def test_implied_vol_roundtrip(self):
        for kind in ("CE","PE"):
            for strike in (90.,100.,110.):
                mark=ns["_t0_option"](kind,100.,strike,.1,.30)
                self.assertAlmostEqual(ns["_t0_iv"](kind,100.,strike,.1,mark),.30,places=8)

    def test_invalid_mark(self):
        with self.assertRaises(ValueError):
            ns["_t0_iv"]("CE",100.,100.,.1,200.)

    def test_snapshot_anchor_and_expiry(self):
        stamp=datetime(2026,12,2,tzinfo=timezone.utc)
        expiry=stamp+timedelta(days=28)
        years=ns["_t0_years"](expiry,stamp)
        vol=.25
        mark=ns["_t0_option"]("CE",100.,105.,years,vol)
        legs=[SimpleNamespace(kind="Equity",side="Buy",units=100,price=95.,strike=0.),
              SimpleNamespace(kind="CE",side="Sell",units=100,price=3.,strike=105.)]
        snapshot=dict(spot=100.,stamp=stamp,expiry_at=expiry,
                      marks={(105.,"CE"):mark},vols={(105.,"CE"):vol},future_mark=None)
        self.assertAlmostEqual(ns["_t0_value"](legs,100.,snapshot,stamp),ns["_t0_mark"](legs,snapshot))
        for spot in (0.,90.,105.,120.):
            expected=100*(spot-95.)-100*(max(spot-105.,0.)-3.)
            self.assertAlmostEqual(ns["_t0_value"](legs,spot,snapshot,expiry),expected)

    def test_missing_quotes_still_produce_curve(self):
        now=datetime(2026,12,2,tzinfo=timezone.utc)
        legs=[SimpleNamespace(kind="CE",side="Sell",units=150,price=100.,strike=4300.)]
        snap=ns["_t0_assumed_snapshot"]("DEC-26",legs,4107.30,now,.30)
        self.assertTrue(snap["assumed"])
        self.assertTrue(math.isfinite(ns["_t0_value"](legs,4107.30,snap,now)))
        self.assertAlmostEqual(ns["_t0_value"](legs,4400.,snap,snap["expiry_at"]),0.)
        self.assertIsNone(ns["_t0_assumed_snapshot"]("NOV-26",legs,4107.30,now,.30))

    def test_zero_spot_put(self):
        self.assertAlmostEqual(ns["_t0_option"]("PE",0.,100.,.1,.2),100*math.exp(-.065*.1))

if __name__=="__main__":
    unittest.main()
