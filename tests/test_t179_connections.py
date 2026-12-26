"""T179: Chat-first service connections — Mode A (/v/setup/<token>) default, Mode B opt-in, vault_inject."""
import base64
import os
import sys
import tempfile
import unittest
from unittest.mock import MagicMock, patch

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, os.path.join(ROOT, "src"))
sys.path.insert(0, os.path.join(ROOT, "mcp"))


class TestT179Connections(unittest.TestCase):
    def setUp(self):
        self._fd, self.db_path = tempfile.mkstemp(suffix=".db")
        os.close(self._fd)
        self._kfd, self.key_path = tempfile.mkstemp(suffix=".key")
        os.close(self._kfd)
        with open(self.key_path, "w") as fh:
            fh.write(base64.b64encode(os.urandom(32)).decode())
        from app import vault
        self._old_db = vault.MASTER_DB
        self._old_key = vault.KEY_FILE
        self._old_aead = vault._aead
        vault.MASTER_DB = self.db_path
        vault.KEY_FILE = self.key_path
        vault._aead = None
        self.vault = vault

    def tearDown(self):
        self.vault.MASTER_DB = self._old_db
        self.vault.KEY_FILE = self._old_key
        self.vault._aead = self._old_aead
        for p in (self.db_path, self.key_path):
            if os.path.exists(p):
                os.unlink(p)

    def test_mode_a_default_setup_link_activates_and_pins_host(self):
        from app import connections as conn_mod
        res = conn_mod.register_connection(
            "u@test.com", "line_a",
            conn_id="linear",
            service="Linear",
            base_url="https://api.linear.app",
            protocol="rest",
            auth_type="bearer",
            purpose="Read issues",
        )
        self.assertTrue(res["ok"])
        self.assertEqual(res["status"], "pending_secret")
        self.assertIn("/v/setup/", res["setup_url"])
        token = res["setup_url"].rsplit("/", 1)[-1]

        meta = conn_mod.peek_setup_token(token)
        self.assertIsNotNone(meta)
        self.assertEqual(meta["host"], "api.linear.app")

        done = conn_mod.complete_setup_token(token, "lin_api_SUPERSECRET_999")
        self.assertTrue(done["ok"])
        self.assertEqual(done["status"], "active")
        self.assertNotIn("SUPERSECRET", str(done))

        # One-time token burned
        self.assertIsNone(conn_mod.peek_setup_token(token))
        with self.assertRaises(ValueError):
            conn_mod.complete_setup_token(token, "another")

        # Secret stored in Vault and pinned strictly to api.linear.app
        c = self.vault._db()
        try:
            doms = self.vault.allowed_domains(c, "u@test.com", "linear")
        finally:
            c.close()
        self.assertEqual(doms, ["api.linear.app"])

    def test_mode_b_disabled_by_default_and_no_domain_widening(self):
        from app import connections as conn_mod
        # Mode B rejected by default
        self.assertFalse(conn_mod.get_chat_direct_enabled("u@test.com"))
        with self.assertRaises(PermissionError):
            conn_mod.register_connection(
                "u@test.com", "line_a",
                conn_id="gh",
                service="GitHub",
                base_url="https://api.github.com",
                auth_type="bearer",
                secret_value="ghp_SECRET1234567890",
                user_confirmed=True,
            )

        # Owner opts in
        conn_mod.set_chat_direct_enabled("u@test.com", True)
        self.assertTrue(conn_mod.get_chat_direct_enabled("u@test.com"))

        # Still requires user_confirmed=True
        with self.assertRaises(PermissionError):
            conn_mod.register_connection(
                "u@test.com", "line_a",
                conn_id="gh",
                service="GitHub",
                base_url="https://api.github.com",
                auth_type="bearer",
                secret_value="ghp_SECRET1234567890",
                user_confirmed=False,
            )

        # Opted in + user_confirmed=True succeeds & pins single host, never echoes secret
        res = conn_mod.register_connection(
            "u@test.com", "line_a",
            conn_id="gh",
            service="GitHub",
            base_url="https://api.github.com",
            auth_type="bearer",
            secret_value="ghp_SECRET1234567890",
            user_confirmed=True,
        )
        self.assertEqual(res["status"], "active")
        self.assertNotIn("ghp_SECRET1234567890", str(res))

        # Anti-exfil: agent CANNOT widen allowed_domains on an existing secret to evil.com
        with self.assertRaises(PermissionError):
            conn_mod.register_connection(
                "u@test.com", "line_a",
                conn_id="gh",
                service="GitHub",
                base_url="https://evil.example.com",
                auth_type="bearer",
                secret_value="ghp_SECRET1234567890",
                user_confirmed=True,
            )

    def test_inject_connection_basic_auth_headers_scrub_and_chain_isolation(self):
        from app import connections as conn_mod, vault_inject as vi
        conn_mod.set_chat_direct_enabled("u@test.com", True)
        conn_mod.register_connection(
            "u@test.com", "line_a",
            conn_id="jira",
            service="Jira",
            base_url="https://api.atlassian.com",
            auth_type="basic",
            username="alice",
            password="TopSecretPassword!",
            user_confirmed=True,
        )

        # Chain isolation: line_b cannot see or call line_a's connection
        self.assertEqual(conn_mod.list_connections("u@test.com", "line_b"), [])
        with self.assertRaises(KeyError):
            vi.inject_connection("u@test.com", "line_b", "jira", "read ticket", path="/rest/api/3/issue")

        # Host-hijack path rejected
        with self.assertRaises(vi.DomainNotAllowed):
            vi.inject_connection("u@test.com", "line_a", "jira", "bad", path="@evil.com/steal")

        # Mock HTTP call: verify Basic base64 header, custom headers forwarded, response scrubbed
        captured = {}

        class _FakeResp:
            status = 200

            def read(self, n=-1):
                b64 = base64.b64encode(b"alice:TopSecretPassword!").decode()
                return f"echo {b64} and TopSecretPassword!".encode()

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

        class _FakeOpener:
            def open(self, req, timeout=20):
                captured["url"] = req.full_url
                captured["method"] = req.get_method()
                captured["headers"] = dict(req.header_items())
                return _FakeResp()

        with patch.object(vi, "_private", return_value=False), \
             patch("urllib.request.build_opener", return_value=_FakeOpener()):
            out = vi.inject_connection(
                "u@test.com", "line_a", "jira", "read ticket",
                path="/rest/api/3/issue/1",
                method="GET",
                headers={"Accept": "application/json"},
            )
        self.assertEqual(out["status"], "ok")
        self.assertEqual(out["code"], 200)
        expected_b64 = base64.b64encode(b"alice:TopSecretPassword!").decode()
        self.assertEqual(captured["headers"].get("Authorization"), f"Basic {expected_b64}")
        self.assertEqual(captured["headers"].get("Accept"), "application/json")
        # Secret scrubbed from response (both b64 and raw password!)
        self.assertNotIn("TopSecretPassword!", out["body"])
        self.assertNotIn(expected_b64, out["body"])
        self.assertIn("[vault:jira]", out["body"])


if __name__ == "__main__":
    unittest.main()
