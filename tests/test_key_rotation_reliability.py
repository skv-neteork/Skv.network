"""Key rotation: line-scoped agent tokens, no 60s 401 cache, lock does not 503 a live key.

Temp SQLite only. Does not open /data/skv.
"""
import os
import sqlite3
import sys
import tempfile
import time
import unittest

from app import api_keys as A
from app.room.identity import find_by_token, identify, resolve_call, token_hash
from app.room.schema import ensure

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "mcp"))
import key_ok_cache  # noqa: E402


UID = "keyrot-test@local"


class _LockConn:
    def execute(self, *args, **kwargs):
        raise sqlite3.OperationalError("database is locked")

    def close(self):
        return None


class KeyRotationReliabilityTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.master = sqlite3.connect(os.path.join(self.tmp, "master.db"))
        self.master.execute(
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
        self.master.commit()
        self.account = os.path.join(self.tmp, "account.db")
        ac = sqlite3.connect(self.account)
        ensure(ac)
        ac.commit()
        ac.close()
        self._ensure = None
        import app.account_memory as am
        self._ensure = am.ensure_user_db
        am.ensure_user_db = lambda *a, **k: None
        A._USER_STALE.clear()
        key_ok_cache.KEY_OK_CACHE.clear()

    def tearDown(self):
        import app.account_memory as am
        am.ensure_user_db = self._ensure
        A._USER_STALE.clear()
        key_ok_cache.KEY_OK_CACHE.clear()
        self.master.close()

    def _insert_key(self, name, chain, kind="agent"):
        token = "sk_" + os.urandom(8).hex()
        self.master.execute(
            "INSERT INTO user_api_keys (user_id, api_key, is_active, key_prefix, label, chain_id, kind, name) "
            "VALUES (?,?,1,?,?,?,?,?)",
            (UID, A.hash_key(token), token[:7], name, chain, kind, name),
        )
        self.master.commit()
        rid = self.master.execute(
            "SELECT rowid FROM user_api_keys WHERE api_key=?",
            (A.hash_key(token),),
        ).fetchone()[0]
        return rid, token

    def _gate(self, api_key, agent_token, key_id, chain):
        """API key first. A failed key is 401 and never consults the agent token."""
        user = A.user_for(api_key, conn=self.master)
        if not user:
            return 401, None
        ac = sqlite3.connect(self.account)
        try:
            who = resolve_call(ac, "k%d" % key_id, chain, "Грок", agent_token=agent_token)
        finally:
            ac.close()
        return (200 if who.get("ok") else 401), who

    def test_rotate_accepts_new_key_and_old_agent_token(self):
        old, old_token = self._insert_key("Грок", "ch_line")
        ac = sqlite3.connect(self.account)
        named = identify(ac, "k%d" % old, "ch_line", "grok-chat")
        ac.commit()
        ac.close()
        secret = named["agent_token"]
        issued = A.rotate(UID, key_id=old, conn=self.master)
        new_id = self.master.execute(
            "SELECT rowid FROM user_api_keys WHERE api_key=?",
            (A.hash_key(issued["api_key"]),),
        ).fetchone()[0]
        self.assertEqual(A.user_for(issued["api_key"], conn=self.master), UID)
        status, who = self._gate(issued["api_key"], secret, new_id, "ch_line")
        self.assertEqual(status, 200)
        self.assertEqual(who["actor_id"], "grok-chat")
        self.assertEqual(who["name"], "grok-chat")

    def test_revoked_and_expired_key_is_401_with_a_live_token(self):
        old, old_token = self._insert_key("Грок", "ch_line")
        ac = sqlite3.connect(self.account)
        named = identify(ac, "k%d" % old, "ch_line", "grok-chat")
        ac.commit()
        ac.close()
        secret = named["agent_token"]
        issued = A.rotate(UID, key_id=old, conn=self.master)
        new_id = self.master.execute(
            "SELECT rowid FROM user_api_keys WHERE api_key=?",
            (A.hash_key(issued["api_key"]),),
        ).fetchone()[0]
        A.revoke(UID, key_id=old, conn=self.master)
        status, who = self._gate(old_token, secret, new_id, "ch_line")
        self.assertEqual(status, 401)
        self.assertIsNone(who)
        self.assertIsNone(A.user_for(old_token, conn=self.master))
        ac = sqlite3.connect(self.account)
        still = resolve_call(ac, "k%d" % new_id, "ch_line", "Грок", agent_token=secret)
        ac.close()
        self.assertTrue(still["ok"])

        old2, old2_token = self._insert_key("Грок2", "ch_line2")
        A.rotate(UID, key_id=old2, conn=self.master)
        self.master.execute(
            "UPDATE user_api_keys SET expires_at=? WHERE rowid=?",
            ("2000-01-01 00:00:00", old2),
        )
        self.master.commit()
        self.assertIsNone(A.user_for(old2_token, conn=self.master))

    def test_chain_is_primary_and_key_id_is_only_for_a_blank_chain(self):
        ac = sqlite3.connect(self.account)
        ac.execute(
            "INSERT INTO agents (id, key_id, chain_id, name, display_name, role, token_hash, created_at, last_seen_at) "
            "VALUES ('legacy','k-old','','legacy','legacy','assistant',?, '2026-12-01', '2026-12-01')",
            (token_hash("legacy-token"),),
        )
        ac.execute(
            "INSERT INTO agents (id, key_id, chain_id, name, display_name, role, token_hash, created_at, last_seen_at) "
            "VALUES ('lined','k-old','ch_line','lined','lined','assistant',?, '2026-12-01', '2026-12-01')",
            (token_hash("line-token"),),
        )
        ac.commit()
        blank = find_by_token(ac, "k-old", "ch_line", token_hash("legacy-token"))
        self.assertEqual(blank[0], "legacy")
        other_key = find_by_token(ac, "k-new", "ch_line", token_hash("legacy-token"))
        self.assertIsNone(other_key)
        lined = find_by_token(ac, "k-new", "ch_line", token_hash("line-token"))
        self.assertEqual(lined[0], "lined")
        wrong_line = find_by_token(ac, "k-old", "ch_other", token_hash("line-token"))
        self.assertIsNone(wrong_line)
        ac.close()

    def test_401_is_not_cached_for_60_seconds(self):
        calls = {"n": 0}

        def probe():
            calls["n"] += 1
            return False if calls["n"] == 1 else True

        self.assertFalse(key_ok_cache.check_key("sk_rotated", probe))
        self.assertNotIn("sk_rotated", key_ok_cache.KEY_OK_CACHE)
        self.assertTrue(key_ok_cache.check_key("sk_rotated", probe))
        self.assertEqual(calls["n"], 2)
        self.assertTrue(key_ok_cache.cached_ok("sk_rotated"))
        self.assertTrue(key_ok_cache.check_key("sk_rotated", probe))
        self.assertEqual(calls["n"], 2)

    def test_locked_db_keeps_a_known_good_key(self):
        _rid, token = self._insert_key("Грок", "ch_line")
        self.assertEqual(A.user_for(token, conn=self.master), UID)
        mode = self.master.execute("PRAGMA journal_mode").fetchone()[0].lower()
        busy = self.master.execute("PRAGMA busy_timeout").fetchone()[0]
        self.assertEqual(mode, "wal")
        self.assertGreaterEqual(busy, 5000)
        self.assertEqual(A.user_for(token, conn=_LockConn()), UID)
        A.revoke(UID, key_id=_rid, conn=self.master)
        self.assertIsNone(A.user_for(token, conn=self.master))
        with self.assertRaises(sqlite3.OperationalError):
            A.user_for(token, conn=_LockConn())

    def test_stale_user_expires(self):
        _rid, token = self._insert_key("Грок", "ch_line")
        self.assertEqual(A.user_for(token, conn=self.master), UID)
        A._USER_STALE[A.hash_key(token)] = (UID, time.monotonic() - A._USER_STALE_TTL_S - 1)
        with self.assertRaises(sqlite3.OperationalError):
            A.user_for(token, conn=_LockConn())


if __name__ == "__main__":
    unittest.main()
