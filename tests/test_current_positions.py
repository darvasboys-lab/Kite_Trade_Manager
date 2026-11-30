import tempfile
import unittest
from pathlib import Path
from dhan_visual import current_positions as p

class CurrentPositionTests(unittest.TestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path=Path(tmp.name)/"positions.db"
    def fill(self,side,qty,price,kind="Equity",expiry="",strike=0):
        p.add_fill("TCS",kind,expiry,strike,side,qty,price,path=self.path)
    def test_weighted_average_partial_exit_and_reversal(self):
        self.fill("Buy",100,100)
        self.fill("Buy",100,110)
        self.fill("Sell",50,120)
        row=p.positions(self.path)[0]
        self.assertEqual((row["qty"],row["avg"],row["realized"]),(150,105,750))
        self.fill("Sell",200,90)
        row=p.positions(self.path)[0]
        self.assertEqual((row["qty"],row["avg"],row["realized"]),(-50,90,-1500))
    def test_gmail_merge_persistent_duplicate_and_account_fence(self):
        self.fill("Buy",100,100)
        def merge(message,ref,account="test@example.com"):
            p.merge_email(account,message,ref,"TCS","Equity","",0,"Buy",100,101,path=self.path)
        merge("m1","2026-11-30:NSE:123")
        for message,ref,account in [("m1","different","test@example.com"),("m2","2026-11-30:NSE:123","test@example.com"),("m3","other","other@example.com")]:
            with self.assertRaises(ValueError):
                merge(message,ref,account)
        self.assertEqual(p.positions(self.path)[0]["qty"],200)
        self.assertEqual(p.reviewed("test@example.com",self.path),{"test@example.com:m1"})
    def test_add_ladder_waits_for_confirmed_fills_and_never_reanchors(self):
        self.fill("Buy",100,100)
        p.save_plan("TCS",100,100,4,1,True,self.path)
        self.assertEqual(p.evaluate({"TCS":100.99},self.path),[])
        a=p.evaluate({"TCS":101},self.path)[0]
        self.assertEqual((a["direction"],a["stage"],a["qty"]),("add",1,100))
        p.acknowledge(a["id"],self.path)
        self.assertEqual(p.evaluate({"TCS":105},self.path),[])
        self.fill("Buy",100,101)
        a=p.evaluate({"TCS":102},self.path)[0]
        self.assertEqual((a["stage"],a["trigger"]),(2,102))
        self.fill("Buy",100,102)
        self.assertEqual(p.evaluate({"TCS":103},self.path)[0]["stage"],3)
        self.fill("Buy",100,103)
        self.assertEqual(p.evaluate({"TCS":110},self.path),[])
    def test_downside_warns_uncovered_calls_and_waits_for_confirmed_reduction(self):
        self.fill("Buy",200,100)
        self.fill("Sell",200,5,"CE","DEC-26",110)
        p.save_plan("TCS",100,100,4,1,True,self.path)
        self.assertEqual(p.evaluate({"TCS":99.1},self.path),[])
        a=p.evaluate({"TCS":99},self.path)[0]
        self.assertEqual((a["direction"],a["qty"],a["stage"]),("reduce",100,1))
        self.assertTrue(a["coverage_warning"])
        self.assertEqual(p.evaluate({"TCS":97},self.path),[])
        self.fill("Sell",100,99)
        a=p.evaluate({"TCS":98},self.path)[0]
        self.assertEqual((a["direction"],a["stage"]),("reduce",2))
        self.fill("Sell",100,98)
        self.assertEqual(p.evaluate({"TCS":95},self.path),[])
    def test_explicit_execution_draft_and_ambiguous_notifications(self):
        body="Symbol: TCS\nInstrument: CE\nSide: Sell\nExecuted quantity: 100\nAverage execution price: ₹ 32.50\nExpiry: DEC-26\nStrike: 4000"
        draft=p.draft_from_text(body)
        self.assertEqual(draft,dict(symbol="TCS",kind="CE",expiry="DEC-26",strike=4000.,side="Sell",qty=100,price=32.5))
        self.assertIsNone(p.draft_from_text(body+"\nExecuted quantity: 200"))
        self.assertIsNone(p.draft_from_text(body.replace("Executed quantity","Order quantity")))
        self.assertIsNone(p.draft_from_text("Order placed for TCS BUY 100 shares"))
    def test_native_preference_opt_in(self):
        self.assertFalse(p.native_enabled(self.path))
        p.set_native_enabled(True,self.path)
        self.assertTrue(p.native_enabled(self.path))
        p.set_native_enabled(False,self.path)
        self.assertFalse(p.native_enabled(self.path))
    def test_disabled_and_missing_quotes_do_not_alert(self):
        self.fill("Buy",100,100)
        p.save_plan("TCS",100,100,4,1,False,self.path)
        self.assertEqual(p.evaluate({"TCS":150},self.path),[])
        p.save_plan("TCS",100,100,4,1,True,self.path)
        self.assertEqual(p.evaluate({},self.path),[])
        self.assertEqual(p.evaluate({"TCS":float("nan")},self.path),[])

if __name__=="__main__":
    unittest.main()
