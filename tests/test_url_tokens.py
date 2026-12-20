"""URL tokens (skurl_) authenticate a chain and stay independent of the API key.

The plaintext token is never printed.
"""
import os
import sqlite3
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "mcp")))

from app import account_memory
from app import api_keys as A
from auth_asgi import path_key


UID = "url-token@local"


class UrlTokenTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.conn = sqlite3.connect(os.path.join(self.tmp, "master.db"))
        self.conn.execute(
            """CREATE TABLE user_api_keys (
                user_id TEXT NOT NULL,
                api_key TEXT PRIMARY KEY,
                is_active INTEGER DEFAULT 1,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                expires_at TIMESTAMP,
                key_prefix TEXT,
                label TEXT,
                chain_id TEXT,
                kind TEXT,
                name TEXT)"""
        )
        self.main = "sk_" + os.urandom(8).hex()
        self.conn.execute(
            "INSERT INTO user_api_keys (user_id, api_key, is_active, key_prefix, label, chain_id, kind, name) "
            "VALUES (?,?,1,?,?,?,?,?)",
            (UID, A.hash_key(self.main), self.main[:7], "main", "ch_url", "agent", "main"),
        )
        self.conn.commit()
        self._ensure = account_memory.ensure_user_db
        account_memory.ensure_user_db = lambda user_id, base_dir=None: None

    def tearDown(self):
        account_memory.ensure_user_db = self._ensure
        self.conn.close()

    def test_create_auth_revoke_and_main_key_still_works(self):
        issued = A.issue_url_token(UID, "ch_url", label="claude", conn=self.conn)
        self.conn.commit()
        token = issued["token"]
        self.assertTrue(token.startswith("skurl_"))
        self.assertNotIn(token, issued["id"])
        self.assertEqual(A.user_for(token, conn=self.conn), UID)
        chain = A.chain_for_token(token, conn=self.conn)
        self.assertEqual(chain[0], UID)
        self.assertEqual(chain[1], "ch_url")
        self.assertEqual(chain[3], "url")
        seen = self.conn.execute(
            "SELECT last_seen_at FROM url_tokens WHERE id=?", (issued["id"],)
        ).fetchone()[0]
        self.assertTrue(seen)
        listed = A.list_url_tokens(UID, conn=self.conn)
        self.assertEqual(listed[0]["id"], issued["id"])
        self.assertNotIn("token", listed[0])
        self.assertEqual(A.user_for(self.main, conn=self.conn), UID)
        self.assertEqual(path_key("/k/%s/mcp" % token), (token, "/mcp"))
        self.assertEqual(path_key("/k/%s/" % self.main)[0], self.main)
        self.assertIsNone(path_key("/k/demo/"))
        self.assertIsNone(path_key("/k/sk_short"))
        n = A.revoke_url_token(UID, issued["id"], conn=self.conn)
        self.conn.commit()
        self.assertEqual(n, 1)
        self.assertIsNone(A.user_for(token, conn=self.conn))
        self.assertEqual(A.user_for(self.main, conn=self.conn), UID)

    def test_expired_url_token_is_rejected(self):
        issued = A.issue_url_token(UID, "ch_url", ttl_hours=1, conn=self.conn)
        self.conn.execute(
            "UPDATE url_tokens SET expires_at=datetime('now', '-1 hour') WHERE id=?",
            (issued["id"],),
        )
        self.conn.commit()
        self.assertIsNone(A.user_for(issued["token"], conn=self.conn))
        self.assertIsNone(A.chain_for_token(issued["token"], conn=self.conn))

    def test_other_chain_is_not_this_user(self):
        self.conn.execute(
            "INSERT INTO user_api_keys (user_id, api_key, is_active, chain_id, kind, name) "
            "VALUES (?,?,1,?,?,?)",
            ("other@local", A.hash_key("sk_otherkeyvalue0001"), "ch_other", "agent", "main"),
        )
        self.conn.commit()
        issued = A.issue_url_token("other@local", "ch_other", conn=self.conn)
        self.conn.commit()
        self.assertEqual(A.user_for(issued["token"], conn=self.conn), "other@local")
        self.assertNotEqual(A.user_for(issued["token"], conn=self.conn), UID)
        with self.assertRaises(ValueError):
            A.issue_url_token(UID, "ch_other", conn=self.conn)


if __name__ == "__main__":
    unittest.main()
