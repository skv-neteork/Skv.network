"""T93-ORIENT: helpers registry, workdesk in step_zero light, delta, agent status alert (own temp shelf, no prod data)."""
import os
import sqlite3
import tempfile
import unittest
from datetime import datetime, timedelta, timezone

from app import board, shelves, step_zero_light, workdesk
from app.room import schema as room_schema
from app.access_registry import ensure as ar_ensure

UID = "u_t93o"
CHAIN = "chain1"


def _ts(minutes_ago):
    return (datetime.now(timezone.utc) - timedelta(minutes=minutes_ago)).strftime("%Y-%m-%d %H:%M:%S")


class TestT93Orient(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self._old = shelves.BASE_DIR
        shelves.BASE_DIR = self.tmp.name
        shelves._ready.clear()
        self._env = {k: os.environ.get(k) for k in ("SKV_CTX_METRICS_DB", "SKV_WORKDESK_V1")}
        os.environ["SKV_CTX_METRICS_DB"] = os.path.join(self.tmp.name, "m.db")
        os.environ.pop("SKV_WORKDESK_V1", None)
        self.conn = shelves.connect(UID)
        self.conn.execute("CREATE TABLE IF NOT EXISTS event_metadata (event_id TEXT PRIMARY KEY, time_str TEXT, essence TEXT, status TEXT)")
        self.conn.execute("CREATE TABLE IF NOT EXISTS summary_l1 (session_id TEXT, user_id TEXT, topic TEXT, summary_text TEXT)")
        room_schema.ensure(self.conn)
        ar_ensure(self.conn)
        self.conn.commit()

    def tearDown(self):
        self.conn.close()
        for k, v in self._env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        shelves.BASE_DIR = self._old
        shelves._ready.clear()
        self.tmp.cleanup()

    def _agent(self, aid, name, minutes_ago):
        self.conn.execute(
            "INSERT INTO agents (id,key_id,chain_id,name,role,created_at,last_seen_at) VALUES (?,?,?,?,?,?,?)",
            (aid, "k1", CHAIN, name, "assistant", _ts(500), _ts(minutes_ago)))
        self.conn.commit()

    def test_helpers_registry_seeded_and_compact(self):
        workdesk.ensure_helpers(self.conn)
        workdesk.ensure_helpers(self.conn)   # idempotent
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM workdesk_helpers").fetchone()[0], 5)
        ids = {r[0] for r in self.conn.execute("SELECT helper_id FROM workdesk_helpers")}
        self.assertEqual(ids, {"build", "gemini_cli", "gemini_web", "polza", "graphify"})
        blk = workdesk.helpers_block(UID, compact=True, conn=self.conn)
        lines = blk.split("\n")
        self.assertEqual(len(lines), 5)
        self.assertTrue(all(len(x) <= 80 for x in lines))
        self.assertIn("Gemini CLI", blk)
        full = workdesk.helpers_block(UID, compact=False, conn=self.conn)
        self.assertGreater(len(full), len(blk))

    def test_step_zero_light_includes_workdesk_helpers_and_delta(self):
        board.act(UID, "P_TIRES", "add", "tire shop", "folder", "tires", project="tires")
        self._agent("a1", "grok-bot", 3)
        for i in range(1, 8):
            self.conn.execute("INSERT INTO event_metadata(event_id,time_str,essence) VALUES (?,?,?)", ("remember_%d" % i, "2026-12-13 04:0%d" % i, "event number %d essence" % i))
        self.conn.execute("INSERT INTO summary_l1(session_id,user_id,topic,summary_text) VALUES ('s','u','t','last L1 summary line')")
        self.conn.commit()
        plain = step_zero_light.build_light_pack(self.conn, key_id="k1", actor_id="a1")
        self.assertNotIn("WORKDESK", plain["text"])   # no uid: old behaviour unchanged
        out = step_zero_light.build_light_pack(self.conn, key_id="k1", actor_id="a1", uid=UID, chain_id=CHAIN, last_msg_ref="remember_3")
        text = out["text"]
        self.assertLessEqual(len(text), step_zero_light.LIGHT_MAX_CHARS)
        for needle in ("=== WORKDESK", "tires", "grok-bot", "=== HELPERS", "Gemini CLI", "=== DELTA", "event number 7", "+0 older" if False else "L1: last L1"):
            self.assertIn(needle, text)
        self.assertNotIn("event number 2 ", text)
        # no ref: no delta section
        self.assertNotIn("=== DELTA", step_zero_light.build_light_pack(self.conn, key_id="k1", actor_id="a1", uid=UID, chain_id=CHAIN)["text"])
        # unknown ref is a short hint, not an error
        self.assertIn("ref not found", step_zero_light.build_light_pack(self.conn, key_id="k1", actor_id="a1", uid=UID, chain_id=CHAIN, last_msg_ref="nope")["text"])
        # flag off: no new sections
        os.environ["SKV_WORKDESK_V1"] = "0"
        self.assertNotIn("WORKDESK", step_zero_light.build_light_pack(self.conn, key_id="k1", actor_id="a1", uid=UID, chain_id=CHAIN, last_msg_ref="remember_3")["text"])
        self.assertNotEqual(board.parse_note("waiting: need an answer")["op"], "waiting")

    def test_agent_waiting_status_and_silence_alert(self):
        self._agent("me", "grok-bot", 1)
        self._agent("b1", "build", 20)
        self.assertEqual(workdesk.SILENCE_MIN, 30)
        board.act(UID, "T1", "add", "long test run", "task", "Long test run", project="inbox")
        self.conn.execute("UPDATE board_items SET status='doing', claimed_by='b1' WHERE item_id='T1'")
        self.conn.commit()
        self.assertEqual(workdesk.agents_alert(UID, "me", CHAIN, conn=self.conn), "")   # 20 min < 30
        self.conn.execute("UPDATE agents SET last_seen_at=? WHERE id='b1'", (_ts(45),))
        self.conn.commit()
        al = workdesk.agents_alert(UID, "me", CHAIN, conn=self.conn)
        self.assertIn("build silent 45m on Long test run", al)
        self.assertLessEqual(len(al), 90)
        workdesk.set_agent_status(UID, "b1", "waiting", "answer from Deniz", conn=self.conn)
        self.assertEqual(workdesk.agents_alert(UID, "me", CHAIN, conn=self.conn), "build waiting on answer from Deniz")
        self.assertEqual(workdesk.agents_alert(UID, "b1", CHAIN, conn=self.conn), "")   # never about itself
        # 'waiting:' note marks the sender, a normal turn resets it, and the alert rides the payload
        self.assertEqual(board.parse_note("waiting: ждём ответ Дениза")["op"], "waiting")
        p = {"saved": True, "event_id": "e1"}
        board.paint_turn(p, UID, note="waiting: ждём ответ Дениза", user_message="hi", search_as="hi", session_id="s1", actor_id="me", chain_id=CHAIN, key_id="k1", draft="x")
        st = self.conn.execute("SELECT status, status_note FROM agents WHERE id='me'").fetchone()
        self.assertEqual(st[0], "waiting")
        self.assertIn("Дениза", st[1])
        self.assertEqual(p.get("agents_alert"), "build waiting on answer from Deniz")
        p2 = {"saved": True, "event_id": "e2"}
        board.paint_turn(p2, UID, note="-", user_message="hi", search_as="hi", session_id="s1", actor_id="me", chain_id=CHAIN, key_id="k1", draft="x")
        self.assertEqual(self.conn.execute("SELECT status FROM agents WHERE id='me'").fetchone()[0], "active")

    def test_access_registry_never_leaks_secrets(self):
        self.conn.execute(
            "INSERT INTO access_registry(access_id,service,purpose,locator,status,checked_at,confirmed_at,scope,basis,owner_id,chain_id,created_at,updated_at)"
            " VALUES ('A1','github','push access for repo','vault:SECRET_LOCATOR_XYZ','ok','2026-12-13','','scope','basis',?,?,'x','x')", (UID, CHAIN))
        self.conn.commit()
        d = workdesk.desk_summary(UID, CHAIN, 1400, conn=self.conn)
        self.assertIn("github:ok", d)
        for bad in ("SECRET_LOCATOR_XYZ", "push access", "vault:"):
            self.assertNotIn(bad, d)

    def test_split_account_and_shelf_dbs(self):
        from unittest.mock import patch
        room_path = os.path.join(self.tmp.name, "room.db")
        room_db = sqlite3.connect(room_path)
        room_schema.ensure(room_db)
        ar_ensure(room_db)
        room_db.execute(
            "INSERT INTO agents (id,key_id,chain_id,name,role,created_at,last_seen_at) VALUES (?,?,?,?,?,?,?)",
            ("b2", "k1", CHAIN, "build-split", "assistant", _ts(500), _ts(45)),
        )
        room_db.execute(
            "INSERT INTO access_registry(access_id,service,purpose,locator,status,checked_at,confirmed_at,scope,basis,owner_id,chain_id,created_at,updated_at)"
            " VALUES ('A2','polza','api','vault:SECRET_SPLIT','ok','2026-12-13','','s','b',?,?,'x','x')",
            (UID, CHAIN),
        )
        room_db.commit()
        board.act(UID, "T2", "add", "split db task", "task", "Split DB task", project="skv")
        c_shelf = shelves.connect(UID)
        try:
            c_shelf.execute("UPDATE board_items SET status='doing', claimed_by='b2' WHERE item_id='T2'")
            c_shelf.commit()
        finally:
            c_shelf.close()
        room_db.close()
        with patch("app.room.bridge.open_account", side_effect=lambda info: sqlite3.connect(room_path)):
            # conn=None forces production split-DB path
            summary = workdesk.desk_summary(UID, CHAIN, 1400, conn=None)
            self.assertIn("build-split", summary)
            self.assertIn("polza:ok", summary)
            self.assertNotIn("SECRET_SPLIT", summary)
            alert = workdesk.agents_alert(UID, "me", CHAIN, conn=None)
            self.assertIn("build-split silent 45m on Split DB task", alert)
            workdesk.set_agent_status(UID, "b2", "waiting", "waiting user", conn=None)
            self.assertEqual(workdesk.agents_alert(UID, "me", CHAIN, conn=None), "build-split waiting on waiting user")

        # Also verify build_light_pack when conn is room_db (no event_metadata) and events live on shelf
        c_shelf = shelves.connect(UID)
        try:
            c_shelf.execute("CREATE TABLE IF NOT EXISTS event_metadata (event_id TEXT PRIMARY KEY, time_str TEXT, essence TEXT, status TEXT)")
            c_shelf.execute("INSERT INTO event_metadata(event_id,time_str,essence) VALUES ('u_t93o::r1','2026-12-13 05:00','first')")
            c_shelf.execute("INSERT INTO event_metadata(event_id,time_str,essence) VALUES ('u_t93o::r2','2026-12-13 05:01','second missed event')")
            c_shelf.commit()
        finally:
            c_shelf.close()
        rc = sqlite3.connect(room_path)
        try:
            pack = step_zero_light.build_light_pack(rc, key_id="k1", actor_id="me", uid=UID, chain_id=CHAIN, last_msg_ref="r1")
            self.assertIn("=== DELTA since r1 ===", pack["text"])
            self.assertIn("second missed event", pack["text"])
        finally:
            rc.close()


if __name__ == "__main__":
    unittest.main()
