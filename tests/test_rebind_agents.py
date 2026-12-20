"""Rotation keeps the previous key alive and leaves agent rows on that key.

Run only through /root/gb35/runcore.sh. Prints no key material.
"""
import os
import sqlite3
import tempfile
import unittest

from app import api_keys as A
from app import shelves
from app.room.identity import identify, resolve_call
from app.room.schema import ensure


UID = "grace-test@local"


def _key_row(conn, token_hash):
    return conn.execute(
        "SELECT rowid, is_active, expires_at FROM user_api_keys WHERE api_key=?",
        (token_hash,),
    ).fetchone()


class RebindAgentsTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.old_base = shelves.BASE_DIR
        shelves.BASE_DIR = self.tmp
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
        self.account = os.path.join(self.tmp, "grace-testlocal.db")
        ac = sqlite3.connect(self.account)
        ensure(ac)
        ac.commit()
        ac.close()

    def tearDown(self):
        shelves.BASE_DIR = self.old_base
        self.master.close()

    def _insert_key(self, name, chain, kind="agent"):
        token = "sk_" + os.urandom(8).hex()
        self.master.execute(
            "INSERT INTO user_api_keys (user_id, api_key, is_active, key_prefix, label, chain_id, kind, name) "
            "VALUES (?,?,1,?,?,?,?,?)",
            (UID, A.hash_key(token), token[:7], name, chain, kind, name),
        )
        self.master.commit()
        return _key_row(self.master, A.hash_key(token))[0], token

    def _add_agent(self, key_id, name, chain, token_hash="abc"):
        ac = sqlite3.connect(self.account)
        ac.execute(
            "INSERT INTO agents (id, key_id, chain_id, name, display_name, role, token_hash, created_at, last_seen_at) "
            "VALUES (?,?,?,?,?,'assistant',?, '2026-12-01 00:00:00', '2026-12-01 00:00:00')",
            (name, key_id, chain, name, name, token_hash),
        )
        ac.commit()
        ac.close()

    def _names(self, key_id):
        ac = sqlite3.connect(self.account)
        rows = [r[0] for r in ac.execute(
            "SELECT name FROM agents WHERE key_id=? ORDER BY name", (key_id,)
        )]
        ac.close()
        return rows

    def test_rotate_keeps_the_old_key_and_its_agents(self):
        old, old_token = self._insert_key("Грок", "ch_this")
        other, _other_token = self._insert_key("Другая", "ch_other")
        self._add_agent("k%d" % old, "grok-chat", "ch_this")
        self._add_agent("k%d" % old, "grok-build", "ch_this")
        self._add_agent("k%d" % other, "other-bot", "ch_other")
        issued = A.rotate(UID, key_id=old, conn=self.master)
        self.assertTrue(issued["api_key"].startswith("sk_"))
        self.assertNotIn(issued["api_key"], ("", old_token))
        self.assertEqual(issued["chain_id"], "ch_this")
        self.assertEqual(issued["previous_id"], old)
        self.assertGreaterEqual(issued["grace_hours"], 1)
        self.assertTrue(issued["expires_at"])
        self.assertEqual(self._names("k%d" % old), ["grok-build", "grok-chat"])
        self.assertEqual(self._names("k%d" % other), ["other-bot"])
        new_id = _key_row(self.master, A.hash_key(issued["api_key"]))[0]
        self.assertEqual(self._names("k%d" % new_id), [])
        active, expires = self.master.execute(
            "SELECT is_active, expires_at FROM user_api_keys WHERE rowid=?", (old,)
        ).fetchone()
        self.assertEqual(active, 1)
        self.assertEqual(expires, issued["expires_at"])
        self.assertEqual(A.user_for(old_token, conn=self.master), UID)
        listed = A.list_keys(UID, conn=self.master)
        grace = [item for item in listed if item["id"] == old]
        self.assertEqual(len(grace), 1)
        self.assertTrue(grace[0]["grace"])
        self.assertEqual(
            [h["name"] for h in grace[0]["holders"]],
            ["grok-build", "grok-chat"],
        )

    def test_revoke_during_grace_is_immediate(self):
        old, old_token = self._insert_key("Грок", "ch_this")
        A.rotate(UID, key_id=old, conn=self.master)
        n = A.revoke(UID, key_id=old, conn=self.master)
        self.assertEqual(n, 1)
        active = self.master.execute(
            "SELECT is_active FROM user_api_keys WHERE rowid=?", (old,)
        ).fetchone()[0]
        self.assertEqual(active, 0)
        self.assertIsNone(A.user_for(old_token, conn=self.master))

    def test_line_token_resolves_on_the_new_key(self):
        old, _old_token = self._insert_key("Грок", "ch_this")
        from app.room.identity import token_hash
        secret = "agent-token-not-a-key"
        self._add_agent("k%d" % old, "grok-chat", "ch_this", token_hash(secret))
        issued = A.rotate(UID, key_id=old, conn=self.master)
        new_id = _key_row(self.master, A.hash_key(issued["api_key"]))[0]
        ac = sqlite3.connect(self.account)
        who = resolve_call(ac, "k%d" % new_id, "ch_this", "Грок", agent_token=secret)
        ac.close()
        self.assertTrue(who["ok"])
        self.assertEqual(who["actor_id"], "grok-chat")
        self.assertEqual(self._names("k%d" % old), ["grok-chat"])
        ac = sqlite3.connect(self.account)
        other = resolve_call(ac, "k%d" % new_id, "ch_other", "Грок", agent_token=secret)
        ac.close()
        self.assertEqual(other.get("error"), "BAD_TOKEN")

    def test_grace_key_is_not_rotated_again(self):
        old, _token = self._insert_key("Грок", "ch_this")
        A.rotate(UID, key_id=old, conn=self.master)
        with self.assertRaises(ValueError):
            A.rotate(UID, key_id=old, conn=self.master)
        active = self.master.execute(
            "SELECT is_active FROM user_api_keys WHERE rowid=?", (old,)
        ).fetchone()[0]
        self.assertEqual(active, 1)

    def test_new_key_without_a_token_asks_to_identify(self):
        old, _token = self._insert_key("Грок", "ch_this")
        self._add_agent("k%d" % old, "grok-chat", "ch_this")
        self._add_agent("k%d" % old, "grok-build", "ch_this")
        issued = A.rotate(UID, key_id=old, conn=self.master)
        new_id = _key_row(self.master, A.hash_key(issued["api_key"]))[0]
        ac = sqlite3.connect(self.account)
        who = resolve_call(ac, "k%d" % new_id, "ch_this", "Грок")
        self.assertEqual(who.get("error"), "IDENTIFY_REQUIRED")
        self.assertTrue(who.get("multi"))
        named = identify(ac, "k%d" % new_id, "ch_this", "grok-chat")
        self.assertEqual(named["name"], "grok-chat")
        self.assertTrue(named["agent_token"])
        kept = ac.execute("SELECT key_id FROM agents WHERE name='grok-chat'").fetchone()[0]
        self.assertEqual(kept, "k%d" % old)
        who = resolve_call(ac, "k%d" % new_id, "ch_this", "Грок", agent_token=named["agent_token"])
        ac.close()
        self.assertTrue(who["ok"])
        self.assertEqual(who["actor_id"], "grok-chat")
        self.assertEqual(self._names("k%d" % new_id), [])
        self.assertEqual(self._names("k%d" % old), ["grok-build", "grok-chat"])

    def test_session_key_is_not_rotated(self):
        sid, _token = self._insert_key("__session__", "session", kind="session")
        self._add_agent("k%d" % sid, "grok-chat", "session")
        with self.assertRaises(ValueError):
            A.rotate(UID, key_id=sid, conn=self.master)
        self.assertEqual(self._names("k%d" % sid), ["grok-chat"])
        active = self.master.execute(
            "SELECT is_active, expires_at FROM user_api_keys WHERE rowid=?", (sid,)
        ).fetchone()
        self.assertEqual(active, (1, None))


if __name__ == "__main__":
    unittest.main()
