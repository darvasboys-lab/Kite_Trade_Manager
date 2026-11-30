import datetime as dt
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from dhan_visual import current_positions as ledger
from dhan_visual import position_alert_service as service
from scripts import ccs_termux_notifications as bridge


class BackgroundAlertTests(unittest.TestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path=Path(tmp.name)/"positions.sqlite3"
        ledger.add_fill("TCS","Equity","",0,"Buy",100,100,path=self.path)
        ledger.save_plan("TCS",100,100,4,1,True,self.path)

    def test_background_monitor_reads_only_enabled_equity_symbols(self):
        access=SimpleNamespace(valid=lambda:True)
        ledger.add_fill("INFY","Equity","",0,"Buy",50,200,path=self.path)
        ledger.save_plan("INFY",200,50,4,1,False,self.path)
        fetch=Mock(return_value={"TCS":SimpleNamespace(price=101)})
        gen=service.enable(self.path)
        with patch.object(service,"open_for_alerts",return_value=True):
            prices,alerts=service.monitor_once(access,path=self.path,fetch=fetch,generation=gen)
            self.assertEqual(prices,{"TCS":101.})
            self.assertEqual(len(alerts),1)
            fetch.assert_called_once_with(access,["TCS"])
            self.assertEqual(service.monitor_once(access,path=self.path,fetch=fetch,generation=gen)[1],[])

    def test_stop_fences_publication_and_no_closed_market_requests(self):
        gen=service.enable(self.path)
        access=SimpleNamespace(valid=lambda:True)
        fetch=Mock()
        with patch.object(service,"open_for_alerts",return_value=False):
            self.assertEqual(service.monitor_once(access,path=self.path,fetch=fetch),({},[]))
        fetch.assert_not_called()
        service.request_stop(self.path)
        self.assertEqual(ledger.evaluate({"TCS":101},self.path,monitor_generation=gen),[])
        self.assertEqual(ledger.alerts(self.path),[])

    @unittest.skipUnless(os.name=="posix","POSIX worker lock")
    def test_single_monitor_lock(self):
        with service.guard(self.path) as first:
            self.assertTrue(first)
            with service.guard(self.path) as second:
                self.assertFalse(second)
        with service.guard(self.path) as third:
            self.assertTrue(third)

    def test_expired_token_exits_and_clears_control(self):
        if os.name!="posix":
            self.skipTest("POSIX service")
        self.assertTrue(service.run(SimpleNamespace(valid=lambda:False),path=self.path))
        self.assertEqual(service.control(self.path)[1],0)
        self.assertEqual(service.status(self.path)["state"],"FYERS login expired")

    def test_continuous_market_gate(self):
        from dhan_visual.ce_eod_remote import IST
        now=dt.datetime(2026,11,30,9,14,tzinfo=IST)
        self.assertFalse(service.open_for_alerts(now))
        self.assertTrue(service.open_for_alerts(now.replace(minute=15)))
        self.assertFalse(service.open_for_alerts(now.replace(hour=15,minute=30)))
        self.assertFalse(service.open_for_alerts(now.replace(day=29,minute=15)))

    def test_opt_in_delivery_and_retry_same_id(self):
        ledger.set_native_enabled(True,self.path)
        alert=ledger.evaluate({"TCS":101},self.path)[0]
        now=dt.datetime.fromisoformat(alert["created"]).timestamp()
        send=Mock(side_effect=[subprocess.TimeoutExpired("termux-notification",8),None])
        self.assertEqual(bridge.dispatch(self.path,"notification",now=now,send=send),"Delivery failed; will retry")
        self.assertEqual(ledger.delivery_counts(self.path),{"pending":1})
        self.assertEqual(bridge.dispatch(self.path,"notification",now=now+1,send=send),"Waiting for alerts")
        self.assertEqual(bridge.dispatch(self.path,"notification",now=now+31,send=send),"Notification sent")
        self.assertEqual(ledger.delivery_counts(self.path),{"sent":1})
        self.assertEqual(send.call_args_list[0].args[0],send.call_args_list[1].args[0])
        self.assertEqual(bridge.dispatch(self.path,"notification",now=now+40,send=send),"Waiting for alerts")
        self.assertEqual(send.call_count,2)

    def test_opt_out_and_stale_delivery(self):
        ledger.set_native_enabled(True,self.path)
        alert=ledger.evaluate({"TCS":101},self.path)[0]
        now=dt.datetime.fromisoformat(alert["created"]).timestamp()
        send=Mock()
        bridge.dispatch(self.path,"notification",now=now+901,send=send)
        self.assertEqual(ledger.delivery_counts(self.path),{"expired":1})
        ledger.add_fill("TCS","Equity","",0,"Buy",100,101,path=self.path)
        ledger.evaluate({"TCS":102},self.path)
        ledger.set_native_enabled(False,self.path)
        ledger.set_native_enabled(True,self.path)
        bridge.dispatch(self.path,"notification",now=now+5,send=send)
        self.assertEqual(ledger.delivery_counts(self.path),{"expired":1,"cancelled":1})
        send.assert_not_called()


if __name__=="__main__":
    unittest.main()
