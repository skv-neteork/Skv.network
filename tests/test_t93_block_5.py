"""T93 Block 5: 15-task cap, archive-by-link, pin_project, note merge."""
import tempfile
import unittest

from app import board, shelves


class TestT93Block5(unittest.TestCase):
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
        return dict(zip(board.FIELDS, row)) if row else None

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

    def test_open_task_cap_one_in_one_out(self):
        uid = "b5cap"
        board.act(uid, "", "add", "folder", kind="folder", title="cap", project="cap")
        ids = []
        for i in range(15):
            r = board.act(uid, "C%02d" % i, "add", "task %d" % i, "task", "Task %d" % i, project="cap")
            ids.append(r["id"])
        with self.assertRaises(ValueError) as ctx:
            board.act(uid, "C99", "add", "too many", "task", "Overflow", project="cap")
        msg = str(ctx.exception)
        self.assertIn("one in, one out", msg)
        self.assertIn("C00", msg)
        extra = board.act(uid, "C99", "add", "too many", "task", "Overflow", project="cap", override=True)
        self.assertEqual(extra["id"], "C99")
        board.act(uid, extra["id"], "remove")
        board.act(uid, ids[0], "done", result="archived oldest open task")
        ok = board.act(uid, "C16", "add", "room now", "task", "After close", project="cap")
        self.assertEqual(ok["id"], "C16")
        open_ids = [i["item_id"] for i in board.items(uid) if i.get("kind") == "task" and i.get("project") == "cap"]
        self.assertNotIn(ids[0], open_ids)
        self.assertEqual(self.item(uid, ids[0])["status"], "done")

    def test_grandfather_over_cap_read_update_close(self):
        uid = "b5grand"
        board.act(uid, "", "add", "folder", kind="folder", title="g", project="g")
        c = board._conn(uid)
        try:
            for i in range(16):
                iid = "G%02d" % i
                c.execute(
                    "INSERT INTO board_items (item_id, kind, title, body, status, updated_at, removed, project, created_at) "
                    "VALUES (?,?,?,?, 'todo', datetime('now'), 0, 'g', datetime('now'))",
                    (iid, "task", "g %d" % i, "body"),
                )
            c.commit()
        finally:
            c.close()
        row = self.item(uid, "G00")
        self.assertEqual(row["status"], "todo")
        board.act(uid, "G00", "update", text="still readable")
        self.assertIn("still readable", self.item(uid, "G00")["body"] or "")
        board.act(uid, "G01", "done", result="closed grandfathered task")
        self.assertEqual(self.item(uid, "G01")["status"], "done")
        with self.assertRaises(ValueError) as ctx:
            board.act(uid, "G99", "add", "new", "task", "New", project="g")
        self.assertIn("one in, one out", str(ctx.exception))

    def test_archive_by_link(self):
        uid = "b5arch"
        self.turn(uid, "edit /root/skv-core archive", session="a")
        board.act(uid, "A1", "add", "one", "task", "One", project="skv")
        board.act(uid, "A1", "done", result="finished the archive sample")
        view = board.folder_view(uid, "skv")
        self.assertGreaterEqual(view["archive_count"], 1)
        self.assertIn("board_list", view["archive"])
        blob = "\n".join(view["lines"])
        self.assertIn("archive:", blob)
        open_ids = [i["item_id"] for i in board.items(uid) if i.get("kind") == "task"]
        self.assertNotIn("A1", open_ids)
        self.assertEqual(self.item(uid, "A1")["status"], "done")
        closed = [i for i in board.items(uid, True) if i["item_id"] == "A1"]
        self.assertEqual(len(closed), 1)

    def test_pin_project_stays_across_turns(self):
        uid = "b5pin"
        board.act(uid, "", "add", "tires folder", kind="folder", title="Tires", project="tires")
        first = self.turn(uid, "edit /root/skv-core pin", session="p", note="pin skv")
        self.assertEqual(first["active_project"], "skv")
        self.assertTrue(first.get("pinned"))
        drift = self.turn(uid, "покраска дисков и шин", session="p", search_as="tires rims", note="-")
        self.assertEqual(drift["active_project"], "skv")
        self.assertTrue(drift.get("pinned"))
        un = self.turn(uid, "unpin now", session="p", note="unpin")
        self.assertFalse(un.get("pinned"))
        after = self.turn(uid, "покраска дисков и шин", session="p", search_as="tires rims", note="-")
        self.assertEqual(after["active_project"], "tires")

    def test_note_cap_merge_suggestion_and_merge(self):
        uid = "b5merge"
        packs = [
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
        ]
        first = None
        for i, text in enumerate(packs):
            got = self.turn(uid, "edit /root/skv-core note %d" % i, note=text, session="m", msg_ref="n%d" % i)
            self.assertTrue(got["saved"], got)
            if i == 0:
                first = got["note_result"]["result"]["id"]
        blocked = self.turn(uid, "edit /root/skv-core extra", note="orchid jasmine willow cedar", session="m", msg_ref="over")
        self.assertEqual(blocked["verdict"], "revise")
        self.assertIn("merge into", blocked["reason"])
        self.assertIn(first, blocked["reason"])
        body_before = self.item(uid, first)["body"] or ""
        merged = self.turn(
            uid, "edit /root/skv-core merge",
            note="merge into %s: extra dated paragraph here" % first,
            session="m", msg_ref="mg",
        )
        self.assertTrue(merged["saved"], merged)
        body = self.item(uid, first)["body"] or ""
        self.assertTrue(body.startswith(body_before) or body_before in body)
        self.assertIn("extra dated paragraph here", body)
        self.assertRegex(body, r"\[\d{4}-\d{2}-\d{2}\]")

    def test_reopen_respects_open_task_cap_and_switch_updates_pin(self):
        uid = "b5reopen"
        board.act(uid, "", "add", "folder", kind="folder", title="cap", project="cap")
        board.act(uid, "", "add", "folder2", kind="folder", title="other", project="other")
        for i in range(15):
            board.act(uid, "R%02d" % i, "add", "task %d" % i, "task", "Task %d" % i, project="cap")
        board.act(uid, "R99", "add", "extra", "task", "Extra", project="cap", override=True)
        board.act(uid, "R99", "done", result="closed extra")
        with self.assertRaises(ValueError) as ctx:
            board.act(uid, "R99", "reopen")
        self.assertIn("one in, one out", str(ctx.exception))

        self.turn(uid, "pin cap", session="sp", note="pin cap")
        sw = self.turn(uid, "switch other", session="sp", note="switch other")
        self.assertEqual(sw["active_project"], "other")
        self.assertTrue(sw.get("pinned"))
        nxt = self.turn(uid, "plain message without mentions", session="sp", search_as="general", note="-")
        self.assertEqual(nxt["active_project"], "other")


if __name__ == "__main__":
    unittest.main()
