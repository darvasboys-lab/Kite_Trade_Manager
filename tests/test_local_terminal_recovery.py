import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch, Mock
from dhan_visual import local_terminal as terminal


class TerminalRecoveryTests(unittest.TestCase):
    def test_authenticated_listener_is_ready(self):
        with patch.object(terminal.http.client,"HTTPConnection") as connection:
            response=connection.return_value.getresponse.return_value
            response.status=401
            response.getheader.return_value='Basic realm="ttyd"'
            self.assertEqual(terminal.health(),"ready")

    def test_refused_connection(self):
        with patch.object(terminal.http.client,"HTTPConnection") as connection:
            connection.return_value.request.side_effect=ConnectionRefusedError
            self.assertEqual(terminal.health(),"stopped")

    def test_never_replace_occupied_port(self):
        for state in ("ready","unexpected","unreachable"):
            with patch.object(terminal,"health",return_value=state), patch.object(terminal.subprocess,"Popen") as spawn:
                self.assertEqual(terminal.recover(),state)
                spawn.assert_not_called()

    @unittest.skipUnless(os.name=="posix","Linux permissions")
    def test_private_password_permissions(self):
        with tempfile.TemporaryDirectory() as tmp:
            state=Path(tmp)
            password=state/"password"
            password.write_text("local-test\n")
            password.chmod(0o600)
            with patch.object(terminal,"STATE",state),patch.object(terminal,"PASSWORD",password):
                self.assertTrue(terminal.enrolled())
                password.chmod(0o644)
                self.assertFalse(terminal.enrolled())

    @unittest.skipUnless(os.name=="posix","Linux process recovery")
    def test_recover_stopped_listener(self):
        with tempfile.TemporaryDirectory() as tmp:
            state=Path(tmp)
            with patch.object(terminal,"health",side_effect=["stopped","stopped","ready"]), \
                 patch.object(terminal.shutil,"which",return_value="/usr/bin/ttyd"), \
                 patch.object(terminal,"_private_password",return_value="local-test"), \
                 patch.object(terminal,"LOCK",state/"lock"), \
                 patch.object(terminal,"LOG",state/"log"), \
                 patch.object(terminal.time,"monotonic",return_value=100.), \
                 patch.object(terminal.time,"sleep"), \
                 patch.object(terminal.subprocess,"Popen") as spawn:
                self.assertEqual(terminal.recover(),"ready")
                args=spawn.call_args.args[0]
                self.assertEqual(args[:5],["ttyd","-i","127.0.0.1","-p","7681"])
                self.assertIn("-O",args)
                self.assertIn("ccs:local-test",args)
                self.assertTrue(spawn.call_args.kwargs["start_new_session"])


if __name__=="__main__":
    unittest.main()
