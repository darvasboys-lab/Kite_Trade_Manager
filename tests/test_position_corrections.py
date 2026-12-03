import tempfile
import unittest
from pathlib import Path
from dhan_visual import current_positions as ledger
from dhan_visual.stock_strategy import Leg,payoff,payoff_summary

class PositionCorrectionTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path=Path(self.tmp.name)/"test.sqlite3"

    def test_edit_void_and_pause(self):
        p=self.path
        ledger.setup_position("TEST",[(100,100.)],5,500,1.,True,True,path=p)
        row=ledger.fills(path=p)[0]
        ledger.correct_fill(row["id"],row,("TEST","Equity","",0.,"Buy",120,101.),path=p)
        self.assertEqual(ledger.positions(p)[0]["qty"],120)
        self.assertFalse(ledger.plans(p)["TEST"]["enabled"])
        self.assertTrue(ledger.plan_needs_review("TEST",p))
        with self.assertRaises(ValueError):
            ledger.set_direction_alerts("TEST",True,True,p)
        with self.assertRaises(ValueError):
            ledger.correct_fill(row["id"],row,path=p)
        updated=ledger.fills(path=p)[0]
        ledger.correct_fill(updated["id"],updated,path=p)
        self.assertEqual(ledger.positions(p),[])
        with ledger.db(p) as con:
            self.assertEqual(con.execute("SELECT COUNT(*) FROM fill_corrections").fetchone()[0],2)

    def test_call_roll_and_payoff(self):
        p=self.path
        ledger.add_fill("TEST","Equity","",0.,"Buy",100,100.,path=p)
        ledger.record_call("TEST","DEC-26",110.,100,4.,path=p)
        rows=ledger.positions(p)
        legs=[Leg(r["kind"],"Buy" if r["qty"]>0 else "Sell",r["expiry"],r["strike"],abs(r["qty"]),r["avg"]) for r in rows]
        self.assertEqual(payoff(legs,120),1400.)
        self.assertEqual(payoff_summary(legs)["breakevens"],[96.])
        with self.assertRaises(ValueError):
            ledger.record_call("TEST","JAN-27",120.,100,5.,close=("DEC-26",110.,101,2.),path=p)
        ledger.record_call("TEST","JAN-27",120.,100,5.,close=("DEC-26",110.,100,2.),path=p)
        rows=ledger.positions(p)
        self.assertEqual(next(r for r in rows if r["expiry"]=="DEC-26")["realized"],200.)
        self.assertEqual(next(r for r in rows if r["expiry"]=="JAN-27")["qty"],-100)

    def test_gmail_reference_retained(self):
        p=self.path
        ledger.merge_email("account","message","TRADE123","TEST","Equity","",0.,"Buy",10,100.,path=p)
        row=ledger.fills(path=p)[0]
        ledger.correct_fill(row["id"],row,path=p)
        with self.assertRaises(ValueError):
            ledger.merge_email("account","other","TRADE123","TEST","Equity","",0.,"Buy",10,100.,path=p)

if __name__=="__main__":
    unittest.main()
