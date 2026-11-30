import tempfile
import unittest
from pathlib import Path
from dhan_visual import current_positions as p
from dhan_visual.mobile_cards import card_value

class PositionSetupTests(unittest.TestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path=Path(tmp.name)/"positions.sqlite3"
    def setup_plan(self,buy=True,reduce=True,mode="strike"):
        p.setup_position("TCS",[(100,100.),(50,101.)],5,500,1.,buy,reduce,
                         call=("DEC-26",110.,500,2.5),mode=mode,path=self.path)
    def test_weighted_average_and_remaining_ladder(self):
        self.setup_plan()
        rows=p.positions(self.path)
        equity=next(r for r in rows if r["kind"]=="Equity")
        call=next(r for r in rows if r["kind"]=="CE")
        self.assertEqual(equity["qty"],150)
        self.assertAlmostEqual(equity["avg"],15050/150)
        self.assertEqual((call["qty"],call["strike"],call["avg"]),(-500,110.,2.5))
        plan=p.plans(self.path)["TCS"]
        policy=p.policies(self.path)["TCS"]
        self.assertEqual((plan["anchor"],plan["max_batches"],policy["opening_done"]),(100.,5,2))
        schedule=p.batch_schedule(plan,policy,150)
        self.assertEqual(sum(r["quantity"] for r in schedule),350)
        self.assertEqual([r["batch"] for r in schedule],[3,4,5])
        self.assertAlmostEqual(schedule[-1]["trigger"],109.45)
        self.assertEqual(p.batch_schedule(plan,policy,200)[0]["remaining"],67)
        self.assertTrue(all(r["remaining"]==0 for r in p.batch_schedule(plan,policy,500)))
    def test_duplicate_or_invalid_setup_no_partial_writes(self):
        self.setup_plan()
        with self.assertRaises(ValueError):
            self.setup_plan()
        with self.assertRaises(ValueError):
            p.setup_position("INFY",[(50,100.)],5,100,1.,True,True,call=("DEC-26",110.,99,2.),path=self.path)
        self.assertEqual(len(p.positions(self.path)),2)
    def test_independent_direction_toggles_and_partial_progress(self):
        self.setup_plan(buy=False,reduce=True,mode="fixed")
        self.assertEqual(p.evaluate({"TCS":103},self.path),[])
        self.assertEqual(p.evaluate({"TCS":99},self.path)[0]["direction"],"reduce")
        p.set_direction_alerts("TCS",True,False,self.path)
        self.assertEqual(p.evaluate({"TCS":98},self.path),[])
        alert=p.evaluate({"TCS":102},self.path)[0]
        self.assertEqual((alert["direction"],alert["stage"],alert["qty"]),("add",2,117))
        p.add_fill("TCS","Equity","",0,"Buy",50,102.,path=self.path)
        self.assertEqual(p.evaluate({"TCS":104},self.path),[])
        p.add_fill("TCS","Equity","",0,"Buy",67,102.,path=self.path)
        self.assertEqual(p.evaluate({"TCS":103},self.path)[0]["stage"],3)
        self.assertEqual(p.evaluate({"TCS":110},self.path),[])
    def test_closed_call_blocks_old_buy_ladder(self):
        self.setup_plan(mode="fixed")
        p.add_fill("TCS","CE","DEC-26",110.,"Buy",500,2.,path=self.path)
        self.assertEqual(p.evaluate({"TCS":104},self.path),[])
    def test_direction_disable_cancels_queued_delivery(self):
        self.setup_plan(mode="fixed")
        p.set_native_enabled(True,self.path)
        p.evaluate({"TCS":102},self.path)
        self.assertEqual(p.delivery_counts(self.path),{"pending":1})
        p.set_direction_alerts("TCS",False,True,self.path)
        self.assertEqual(p.delivery_counts(self.path),{"cancelled":1})
    def test_two_decimal_display_without_rounding_values(self):
        self.assertEqual(card_value(123.456789,"CE strike"),"123.46")
        self.assertEqual(card_value(123,"CE strike"),"123.00")
        self.assertEqual(card_value(3.9876,"5%+ OTM CE (%)"),"3.99%")
        self.assertEqual(card_value(325,"Lot size"),"325")

if __name__=="__main__":
    unittest.main()
