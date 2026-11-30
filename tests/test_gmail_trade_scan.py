import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from urllib.parse import parse_qs,urlsplit
import os
from dhan_visual import gmail_trade_scan as g

CONFIG={"client_id":"example.apps.googleusercontent.com","client_secret":"example-secret"}
def msg(sender="notifications@zerodha.com",subject="Trade notification",stamp=110):
    return {"id":"m1","internalDate":str(stamp*1000),"snippet":"Sample only",
            "payload":{"headers":[{"name":"From","value":sender},{"name":"Subject","value":subject}]}}

class GmailTradeTests(unittest.TestCase):
    def test_filter_cutoff_and_sender(self):
        self.assertIsNotNone(g.candidate(msg(),100))
        self.assertIsNone(g.candidate(msg(stamp=100),100))
        self.assertIsNone(g.candidate(msg(sender="x@zerodha.com.evil.test"),100))
        self.assertIsNone(g.candidate(msg(subject="Marketing news"),100))

    def test_client_json_exact_callback(self):
        raw=json.dumps({"web":{**CONFIG,"redirect_uris":[g.REDIRECT]}})
        self.assertEqual(g.client_config(raw),CONFIG)
        with self.assertRaises(g.GmailError):
            g.client_config(json.dumps({"installed":CONFIG}))

    def test_pkce_single_use_and_read_only(self):
        vault=SimpleNamespace(data={"client":CONFIG})
        vault.replace=lambda d: setattr(vault,"data",d)
        query=parse_qs(urlsplit(g.prepare(vault)).query)
        state=query["state"][0]
        self.assertEqual(query["scope"],[g.SCOPE])
        self.assertEqual(query["code_challenge_method"],["S256"])
        with patch.object(g,"request",side_effect=[{"scope":g.SCOPE,"access_token":"access","refresh_token":"refresh"},{"emailAddress":"test@example.org"}]) as req:
            self.assertEqual(g.consume(state,"test-code"),"test@example.org")
            self.assertIn("code_verifier",req.call_args_list[0].kwargs["data"])
            with self.assertRaises(g.GmailError):
                g.consume(state,"test-code")
        self.assertEqual(vault.data["refresh_token"],"refresh")

    def test_scan_read_only_queries_dedupe(self):
        vault=SimpleNamespace(data={"cutoff":100})
        with patch.object(g,"access_token",return_value="test"),patch.object(g,"request",side_effect=[
            {"messages":[{"id":"old"},{"id":"m1"}]},msg()]) as req:
            rows,more=g.scan(vault,seen=["old"])
        self.assertEqual(len(rows),1)
        self.assertFalse(more)
        self.assertTrue(all(c.args[0]=="GET" for c in req.call_args_list))
        self.assertIn("after:100",req.call_args_list[0].kwargs["params"]["q"])
        self.assertEqual(rows[0]["status"],"Review required")

    @unittest.skipUnless(os.name=="posix","Local Linux vault")
    def test_encrypted_vault(self):
        with tempfile.TemporaryDirectory() as tmp:
            path=Path(tmp)/"gmail.vault"
            vault=g.Vault.create("long-passphrase",CONFIG,path)
            vault.replace({**vault.data,"refresh_token":"secret-refresh-token"})
            self.assertNotIn(b"secret-refresh-token",path.read_bytes())
            self.assertEqual(g.Vault.unlock("long-passphrase",path).data["refresh_token"],"secret-refresh-token")
            with self.assertRaises(g.GmailError):
                g.Vault.unlock("wrong-passphrase",path)

if __name__=="__main__":
    unittest.main()
