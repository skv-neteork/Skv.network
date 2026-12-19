"""POST /agent/shell stays off unless SKV_SHELL_ENABLED=1. No body token, no default owner."""
import os
import unittest
from pathlib import Path
from unittest.mock import patch

from app.agent_shell_gate import ShellDenied, check


class AgentShellDisabled(unittest.TestCase):
    def setUp(self):
        self._old = os.environ.pop("SKV_SHELL_ENABLED", None)

    def tearDown(self):
        if self._old is None:
            os.environ.pop("SKV_SHELL_ENABLED", None)
        else:
            os.environ["SKV_SHELL_ENABLED"] = self._old

    def test_default_is_403_and_does_not_run(self):
        with patch("subprocess.run") as run:
            with self.assertRaises(ShellDenied) as ctx:
                check({"cmd": "echo pwned", "token": "sk_from_body"})
            self.assertEqual(ctx.exception.status, 403)
            run.assert_not_called()

    def test_zero_flag_stays_off(self):
        os.environ["SKV_SHELL_ENABLED"] = "0"
        with patch("subprocess.run") as run:
            with self.assertRaises(ShellDenied) as ctx:
                check({"cmd": "id"}, authorization="Bearer sk_header")
            self.assertEqual(ctx.exception.status, 403)
            run.assert_not_called()

    def test_body_token_is_not_accepted(self):
        os.environ["SKV_SHELL_ENABLED"] = "1"
        with patch("subprocess.run") as run, patch("sqlite3.connect") as conn:
            with self.assertRaises(ShellDenied) as ctx:
                check({"cmd": "echo hi", "token": "sk_from_body"})
            self.assertEqual(ctx.exception.status, 401)
            conn.assert_not_called()
            run.assert_not_called()

    def test_route_maps_denial_before_subprocess(self):
        src = Path(__file__).resolve().parents[1].joinpath("src/app/routers/v7_agent.py").read_text(encoding="utf-8")
        start = src.index("async def agent_shell")
        end = src.index("@router.post(\"/agent/chat\")")
        body = src[start:end]
        self.assertLess(body.index("ShellDenied"), body.index("subprocess"))
        self.assertNotIn("denizchavdarov@gmail.com", body)
        self.assertNotIn('data.get("token"', body)
        self.assertIn("HTTPException(denied.status, denied.detail)", body)


if __name__ == "__main__":
    unittest.main()
