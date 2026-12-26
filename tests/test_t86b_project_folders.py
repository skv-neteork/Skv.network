"""T86B project folders: migration, note verbs, cadence, no live metadata store."""
import os
import sqlite3
import tempfile
import unittest

from app import board, shelves, step_zero_light
from app.room import clock


PACKS = [
    "alpha bravo charlie delta",
    "echo foxtrot golf hotel",
    "india juliet kilo lima",
    "mike november oscar papa",
    "quebec romeo sierra tango",
    "uniform victor whiskey xray",
    "zircon quartz marble granite",
    "nebula pulsar quasar comet",
    "harbor meadow orchard valley",
    "cinder velvet copper bronze",
    "orchid jasmine willow cedar",
]


class TestT86B(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self._old = shelves.BASE_DIR
        shelves.BASE_DIR = self.tmp.name
        shelves._ready.clear()

    def tearDown(self):
        shelves.BASE_DIR = self._old
        shelves._ready.clear()
        self.tmp.cleanup()

    def item(self, uid, item_id):
        c = board._conn(uid)
        try:
            row = c.execute(
                "SELECT " + ", ".join(board.FIELDS) + " FROM board_items WHERE item_id=?",
                (item_id,),
            ).fetchone()
        finally:
            c.close()
        self.assertIsNotNone(row, item_id)
        return dict(zip(board.FIELDS, row))

    def note_ids(self, uid, project):
        c = board._conn(uid)
        try:
            rows = c.execute(
                "SELECT item_id FROM board_items WHERE removed=0 AND kind='note' AND coalesce(pinned,0)=0 "
                "AND coalesce(project,'inbox')=? AND lower(coalesce(status,'')) NOT IN ('done','parked','cancelled')",
                (project,),
            ).fetchall()
        finally:
            c.close()
        return [r[0] for r in rows]

    def turn(self, uid, message, note="-", session="s", **kw):
        return board.apply_turn(
            uid,
            user_message=message,
            search_as=kw.pop("search_as", "skv folder slice"),
            note=note,
            draft=kw.pop("draft", "saved answer text"),
            session_id=session,
            **kw,
        )

    def test_migration_keeps_chain_and_shows_the_map(self):
        uid = "t86buser"
        path = os.path.join(self.tmp.name, "t86buser.db")
        c = sqlite3.connect(path)
        c.execute(
            "CREATE TABLE board_items (item_id TEXT PRIMARY KEY, kind TEXT, title TEXT, body TEXT, "
            "status TEXT, updated_at TEXT, removed INTEGER DEFAULT 0, important INTEGER DEFAULT 0, "
            "parent_id TEXT DEFAULT '')"
        )
        rows = [
            ("T86", "task", "root", "root body", "todo", "", "T86"),
            ("T93", "task", "mid", "mid body", "todo", "T86", "T93"),
            ("T95", "task", "leaf", "leaf body", "todo", "T93", "T95"),
            ("B12", "task", "bee", "bee", "todo", "", "B12"),
            ("GB3", "task", "gee", "gee", "todo", "", "GB3"),
            ("MAP_SKV_CODE", "note", "old map", "old map body", "", "", "MAP"),
            ("R_server", "resource", "server", "server", "todo", "", "R"),
            ("R_ownerkey", "resource", "owner", "owner", "todo", "", "R"),
            ("R_backup", "resource", "backup", "backup", "todo", "", "R"),
            ("R_xai", "resource", "xai", "xai", "todo", "", "R"),
            ("Z9", "task", "other", "other", "todo", "", "Z9"),
        ]
        c.executemany(
            "INSERT INTO board_items (item_id, kind, title, body, status, updated_at, parent_id) VALUES (?,?,?,?,?,'',?)",
            [(a, b, c1, d, e, f) for a, b, c1, d, e, f, _tag in rows],
        )
        c.commit()
        c.close()

        board._conn(uid)
        self.assertEqual(self.item(uid, "T93")["parent_id"], "T86")
        self.assertEqual(self.item(uid, "T95")["parent_id"], "T93")
        for iid in ("T86", "T93", "T95", "B12", "GB3", "MAP_SKV_CODE", "R_server", "R_ownerkey", "R_backup", "R_xai"):
            self.assertEqual(self.item(uid, iid)["project"], "skv", iid)
        self.assertEqual(self.item(uid, "Z9")["project"], "inbox")
        mp = self.item(uid, "MAP_SKV_CODE")
        self.assertEqual(mp["kind"], "map")
        self.assertEqual(int(mp["pinned"] or 0), 1)
        self.assertNotIn("graph_stale", mp["body"] or "")
        self.assertEqual(self.item(uid, "P_SKV")["kind"], "folder")
        self.assertEqual(self.item(uid, "CONN_SKV")["kind"], "note")
        self.assertEqual(int(self.item(uid, "CONN_SKV")["pinned"] or 0), 1)

        c = board._conn(uid)
        try:
            c.execute("UPDATE board_items SET project='inbox' WHERE item_id='T95'")
            c.commit()
            n_mark = c.execute("SELECT count(*) FROM board_history WHERE action='migrate_t86b'").fetchone()[0]
        finally:
            c.close()
        board._conn(uid)
        self.assertEqual(self.item(uid, "T95")["project"], "inbox")
        self.assertEqual(self.item(uid, "T95")["parent_id"], "T93")
        c = board._conn(uid)
        try:
            self.assertEqual(c.execute("SELECT count(*) FROM board_history WHERE action='migrate_t86b'").fetchone()[0], n_mark)
            _hdr, opened, _duties = step_zero_light._open_items(c)
        finally:
            c.close()
        self.assertTrue(any("MAP_SKV_CODE" in a or "MAP_SKV_CODE" in b for a, b in opened))
        self.assertIn("MAP_SKV_CODE", board.focus(uid)["text"])

        first = self.turn(uid, "read /root/skv-core/src/app/board.py", session="mig")
        self.assertFalse(first["board_unchanged"])
        self.assertEqual(first["active_project"], "skv")
        blob = "\n".join(first["board"]["lines"])
        self.assertEqual(first["board"].get("map_id"), "MAP_SKV_CODE")
        self.assertIn("подключения", blob)
        self.assertLess(len(first["project_folder"].encode()), 180)

    def test_cadence_version_and_clock(self):
        uid = "t86bcadence"
        msg = "edit /root/skv-core today"
        versions = []
        flags = []
        for n in range(1, 12):
            got = self.turn(uid, msg, note="-", session="cad", msg_ref="c%d" % n)
            versions.append(got["board_version"])
            flags.append(got["board_unchanged"])
            self.assertEqual(got["active_project"], "skv")
            self.assertLess(len(got["project_folder"].encode()), 180)
            self.assertTrue(got["saved"])
            self.assertIsNotNone(got["seal"])
        self.assertFalse(flags[0])
        self.assertTrue(all(flags[1:9]))
        self.assertFalse(flags[9])
        self.assertTrue(flags[10])
        self.assertEqual(len(set(versions)), 1)
        self.assertNotIn("board", self.turn(uid, msg, note="-", session="cad", msg_ref="c2b"))
        forced = self.turn(uid, msg, note="-", session="cad", msg_ref="c6", compressed=True)
        self.assertFalse(forced["board_unchanged"])
        self.assertEqual(forced["board_version"], versions[0])
        self.assertIn("board", forced)

        noted = self.turn(uid, msg, note="folder slice stays on the active project", session="cad", msg_ref="note")
        self.assertTrue(noted["board_unchanged"])
        self.assertNotEqual(noted["board_version"], versions[0])
        self.assertNotIn("board", noted)
        other = self.turn(uid, msg, note="-", session="other-agent", msg_ref="par")
        self.assertEqual(other["board_version"], noted["board_version"])
        self.assertFalse(other["board_unchanged"])
        self.assertIn("board", other)

        c = board._conn(uid)
        try:
            c.execute("UPDATE board_items SET updated_at=datetime(updated_at, '+2 hours')")
            c.commit()
        finally:
            c.close()
        self.assertEqual(board.board_version(uid), noted["board_version"])
        ok = self.turn(uid, msg, note="map_ok", session="cad", msg_ref="mok")
        self.assertEqual(ok["board_version"], noted["board_version"])
        self.assertEqual(board.board_version(uid), noted["board_version"])

    def test_note_cap_idempotent_and_stamp(self):
        uid = "t86bnotes"
        msg = "edit /root/skv-core notes"
        stamped = "calendar rotation stays manual [by: grok-bot 1999-01-01]"
        made = self.turn(uid, msg, note=stamped, session="n", msg_ref="stamp", actor_id="real-actor")
        self.assertTrue(made["saved"], made)
        nid = made["note_result"]["result"]["id"]
        row = self.item(uid, nid)
        self.assertNotIn("[by:", row["body"] or "")
        self.assertNotIn("1999", row["body"] or "")
        self.assertEqual(row["created_by"], "real-actor")

        first_id = None
        for i, text in enumerate(PACKS[:9]):
            got = self.turn(uid, "edit /root/skv-core note %d" % i, note=text, session="n", msg_ref="m%d" % i, actor_id="real-actor")
            self.assertTrue(got["saved"], got)
            self.assertIsNotNone(got["seal"])
            if i == 0:
                first_id = got["note_result"]["result"]["id"]
        self.assertEqual(len(self.note_ids(uid, "skv")), 10)
        again = self.turn(uid, "edit /root/skv-core note fresh", note=PACKS[0], session="n", msg_ref="dup", actor_id="real-actor")
        self.assertTrue(again["saved"])
        self.assertEqual(again["note_result"]["result"].get("existing_id"), first_id)
        self.assertEqual(len(self.note_ids(uid, "skv")), 10)
        replay = self.turn(uid, "edit /root/skv-core note 0", note=PACKS[0], session="n", msg_ref="m0", actor_id="real-actor")
        self.assertIn("already exists", replay["note_result"]["result"].get("note") or "")
        self.assertEqual(len(self.note_ids(uid, "skv")), 10)
        ver = board.board_version(uid)
        blocked = self.turn(uid, "edit /root/skv-core note extra", note=PACKS[10], session="n", msg_ref="over", actor_id="real-actor")
        self.assertEqual(blocked["verdict"], "revise")
        self.assertFalse(blocked["saved"])
        self.assertIsNone(blocked["seal"])
        self.assertIn("10", blocked["reason"])
        self.assertEqual(len(self.note_ids(uid, "skv")), 10)
        self.assertEqual(board.board_version(uid), ver)
        self.assertEqual(int(self.item(uid, "CONN_SKV")["pinned"] or 0), 1)

    def test_done_cancel_pin_and_unknown(self):
        uid = "t86bclose"
        self.turn(uid, "edit /root/skv-core close", note="-", session="c", msg_ref="boot")
        board.act(uid, "T86", "add", "ship the folder slice", "task", "Ship folders", project="skv", actor_id="owner", chain_id="chain-1")
        board.act(uid, "T87", "add", "second card", "task", "Second", project="skv", actor_id="owner")
        board.act(uid, "T89", "add", "third card", "task", "Third", project="skv", actor_id="owner", chain_id="chain-1")
        c = board._conn(uid)
        try:
            c.execute(
                "UPDATE board_items SET claimed_by=?, lease_until=?, status='doing' WHERE item_id IN ('T86','T87')",
                ("other-agent", "2099-01-01 00:00:00"),
            )
            c.commit()
        finally:
            c.close()
        before = clock.iso(None)
        closed = self.turn(
            uid, "edit /root/skv-core close", note="done T86: shipped the folder slice",
            session="c", msg_ref="done", actor_id="closer", chain_id="chain-1",
        )
        after = clock.iso(None)
        self.assertTrue(closed["saved"], closed)
        row = self.item(uid, "T86")
        self.assertEqual(row["status"], "done")
        self.assertEqual(row["closed_by"], "closer")
        self.assertEqual(row["claimed_by"] or "", "")
        self.assertEqual(row["lease_until"] or "", "")
        self.assertTrue(before <= (row["closed_at"] or "") <= after)
        denied = self.turn(
            uid, "edit /root/skv-core close", note="done T87: shipped something else",
            session="c", msg_ref="deny", actor_id="closer",
        )
        self.assertFalse(denied["saved"])
        self.assertIsNone(denied["seal"])
        self.assertEqual(self.item(uid, "T87")["status"], "doing")
        short = self.turn(uid, "edit /root/skv-core close", note="cancel T89: x", session="c", msg_ref="short", actor_id="closer", chain_id="chain-1")
        self.assertEqual(short["verdict"], "revise")
        self.assertFalse(short["saved"])
        self.assertIsNone(short["seal"])
        cancelled = self.turn(
            uid, "edit /root/skv-core close", note="cancel T89: not needed anymore",
            session="c", msg_ref="can", actor_id="closer", chain_id="chain-1",
        )
        self.assertTrue(cancelled["saved"], cancelled)
        self.assertEqual(self.item(uid, "T89")["status"], "cancelled")
        self.assertEqual(self.item(uid, "T89")["closed_by"], "closer")
        fv = board.folder_view(uid, "skv", chain_id="chain-1")
        blob = "\n".join(fv.get("lines") or [])
        self.assertIn("cancel", blob)
        self.assertIn("✗", blob)
        c = board._conn(uid)
        try:
            _hdr, opened, _d = step_zero_light._open_items(c)
        finally:
            c.close()
        self.assertFalse(any("T89" in a or "T89" in b for a, b in opened))
        for iid in ("P_SKV", "MAP_SKV_CODE", "CONN_SKV"):
            blocked = self.turn(uid, "edit /root/skv-core close", note="done %s: cannot close this pin" % iid, session="c", msg_ref="pin" + iid, actor_id="closer", chain_id="chain-1")
            self.assertFalse(blocked["saved"], iid)
            self.assertIsNone(blocked["seal"])
        for action in ("park", "remove", "cancel"):
            with self.assertRaises(ValueError):
                board.act(uid, "P_SKV", action, result="nope here")
        unknown = self.turn(uid, "edit /root/skv-core close", note="done NOT_A_CARD: some result here", session="c", msg_ref="unk", actor_id="closer", chain_id="chain-1")
        self.assertEqual(unknown["verdict"], "revise")
        self.assertFalse(unknown["saved"])
        self.assertIsNone(unknown["seal"])
        self.assertIn("NOT_A_CARD", unknown["reason"])

    def test_refusals_hooks_secrets_and_folders(self):
        uid = "t86brules"
        msg = "edit /root/skv-core rules"
        self.turn(uid, msg, note="-", session="r", msg_ref="boot")
        before = len(self.note_ids(uid, "skv"))
        dash = self.turn(uid, msg, note="-", session="r", msg_ref="dash")
        self.assertTrue(dash["saved"])
        self.assertEqual(len(self.note_ids(uid, "skv")), before)
        for bad in ("done", "ok", "hello"):
            got = self.turn(uid, msg, note=bad, session="r", msg_ref="bad-" + bad)
            self.assertEqual(got["verdict"], "revise", bad)
            self.assertFalse(got["saved"])
            self.assertIsNone(got["seal"])
        for src in ("hook", "hook:site", "guard2_ext:chatgpt", "ext", "external_widget", ""):
            got = self.turn(uid, msg, note="", source=src, session="r", msg_ref="src-" + (src or "plain"))
            self.assertTrue(got["saved"], (src, got))
            self.assertIsNotNone(got["seal"])
        self.assertEqual(len(self.note_ids(uid, "skv")), before)
        ctx = board.apply_turn(uid, user_message=msg, search_as="skv folder slice", note="durable decision about folders", draft="", session_id="ctx")
        self.assertEqual(ctx["verdict"], "pass")
        self.assertTrue(ctx["saved"])
        self.assertIsNotNone(ctx["seal"])
        self.assertEqual(len(self.note_ids(uid, "skv")), before + 1)
        quiet = board.apply_turn(uid, user_message=msg, search_as="skv folder slice", note="-", draft="", session_id="ctx2")
        self.assertIn("board_version", quiet)
        self.assertNotIn("board_note_blocked", quiet)
        ident = self.turn(uid, msg, note="durable decision about folders", session="r", msg_ref="id", implicit=True, has_agents=True)
        self.assertEqual(ident.get("code"), "IDENTIFY_REQUIRED")
        self.assertFalse(ident["saved"])
        self.assertIsNone(ident["seal"])
        allowed = self.turn(uid, msg, note="-", session="r", msg_ref="id2", implicit=True, has_agents=True)
        self.assertTrue(allowed["saved"])
        plain = self.turn(uid, msg, note="plain account may store a decision", session="r", msg_ref="plain", implicit=True, has_agents=False, actor_id="")
        self.assertTrue(plain["saved"], plain)
        missing = self.turn(uid, msg, note="@nosuchfolder", session="r", msg_ref="miss")
        self.assertEqual(missing["verdict"], "revise")
        self.assertFalse(missing["saved"])
        self.assertFalse(board._folder_exists(uid, "nosuchfolder"))
        for bad in ("conn: grok-bot uses sk_ABCDEF", "conn: see https://example.com/x", "conn: mail user@example.com now", "conn: host 10.1.2.3 stays"):
            got = self.turn(uid, msg, note=bad, session="r", msg_ref="sec")
            self.assertEqual(got["verdict"], "revise", bad)
            self.assertFalse(got["saved"])
        good = self.turn(uid, msg, note="conn: grok-bot: Gmail, skv.network", session="r", msg_ref="conn")
        self.assertTrue(good["saved"], good)
        self.assertIn("skv.network", self.item(uid, "CONN_SKV")["body"])
        made = board.act(uid, "", "add", "marketing site", "folder", "Marketing", project="marketing")
        self.assertEqual(made["id"], "P_MARKETING")
        self.assertEqual(self.item(uid, "CONN_MARKETING")["kind"], "note")
        self.assertIn("цель", self.item(uid, "MAP_MARKETING")["body"])
        long_map = "map: " + ("marketing pages " * 80)
        self.assertGreater(len(long_map.split(":", 1)[1].strip()), 1200)
        refused = self.turn(uid, "hello marketing", note=long_map, session="mkt", msg_ref="map", search_as="[project:marketing]")
        self.assertEqual(refused["verdict"], "revise")
        self.assertFalse(refused["saved"])
        wide = "map: " + ("skv code map line " * 70)
        self.assertGreater(len(wide.split(":", 1)[1].strip()), 1200)
        self.assertLess(len(wide.split(":", 1)[1].strip()), 4000)
        accepted = self.turn(uid, msg, note=wide, session="r", msg_ref="wide")
        self.assertTrue(accepted["saved"], accepted)


if __name__ == "__main__":
    unittest.main()
