"""C16 items 5 and 16: draft_summary column, L1 label in label_rows (regression), L2/L1 candidates, L1 vector rows."""
import os
import sqlite3
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "src")))
from app import ctx_label, ctx_lists, gloss_note  # noqa: E402


@mock.patch.dict(os.environ, {"SKV_MEMORY_V2": "0"})  # legacy ctx path
class G6(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.db = os.path.join(self.dir, "u1.db")
        c = sqlite3.connect(self.db)
        c.execute("CREATE TABLE event_metadata (event_id TEXT PRIMARY KEY, time_str TEXT, essence TEXT, raw_dialogue TEXT, kind TEXT)")
        c.execute("CREATE TABLE summary_l1 (session_id TEXT, user_id TEXT, topic TEXT, summary_text TEXT, summary_json TEXT, message_count INTEGER, created_at TEXT, from_rowid INTEGER, to_rowid INTEGER)")
        c.execute("CREATE TABLE summary_l2_blocks (id INTEGER PRIMARY KEY, text TEXT, created_at TEXT)")
        c.execute("INSERT INTO event_metadata VALUES ('u1::e1','2026-12-01 10:00','→ fixed duty counters in duty_rules','Q: hi\\nA: ok','dialogue')")
        c.execute("INSERT INTO summary_l1 (summary_text, summary_json, created_at, from_rowid, to_rowid) VALUES (?,?,?,?,?)",
                  ("Title: Duty counters fix\nСделано: reset in duty_rules.py, tests", None, "2026-12-01 12:00:00", 1, 1))
        c.execute("INSERT INTO summary_l2_blocks (text, created_at) VALUES (?,?)",
                  ("duty_rules counters reset on close; archive_store keeps digests\nopen: deploy", "2026-12-02 09:00:00"))
        c.commit(); c.close()

    def test_label_rows_shows_l1_title(self):   # regression: title was computed after the connection was closed
        out = ctx_label.label_rows(self.db, [{"event_id": "u1::e1", "text": "x"}])
        self.assertIn("L1: Duty counters fix", out[0]["text"])
        self.assertIn("fixed duty counters", out[0]["text"])

    def test_digest_for_draft_wins(self):
        self.assertEqual(ctx_label.digest_for("→ a", "Q: b\nA: c", "the draft"), "the draft")
        self.assertEqual(ctx_label.digest_for("→ a", "Q: b\nA: c"), "a")

    def test_label_rows_prefers_draft_column(self):
        c = sqlite3.connect(self.db)
        c.execute("ALTER TABLE event_metadata ADD COLUMN draft_summary TEXT")
        c.execute("UPDATE event_metadata SET draft_summary='column digest wins' WHERE event_id='u1::e1'")
        c.commit(); c.close()
        out = ctx_label.label_rows(self.db, [{"event_id": "u1::e1", "text": "x"}])
        self.assertIn("column digest wins", out[0]["text"])

    def test_store_draft_field_adds_column(self):
        c = sqlite3.connect(self.db)
        self.assertTrue(gloss_note.store_draft_field(c, "u1::e1", "a digest"))
        c.commit()
        self.assertEqual(c.execute("SELECT draft_summary FROM event_metadata").fetchone()[0], "a digest")
        self.assertFalse(gloss_note.store_draft_field(c, "u1::e1", ""))
        c.close()

    def test_stamp_outcome_writes_column(self):
        c = sqlite3.connect(self.db)
        c.execute("UPDATE event_metadata SET raw_dialogue='Q: reset counters\\nA: reset duty_rules counters after l2_closed, tests pass'")
        c.commit(); c.close()
        got = gloss_note.stamp_outcome(self.db, "u1::e1", "Reset duty_rules counters after l2_closed, 11 tests pass in the copy", reembed=False)
        self.assertTrue(got)
        c = sqlite3.connect(self.db)
        self.assertIn("duty_rules", c.execute("SELECT draft_summary FROM event_metadata").fetchone()[0])
        c.close()

    def test_l2_candidates(self):
        r = ctx_label.l2_candidates(self.db, "duty_rules counters reset")
        self.assertEqual(r[0]["event_id"], "l2:1")
        self.assertTrue(r[0]["text"].startswith("[L2 | "))
        self.assertEqual(ctx_label.l2_candidates(self.db, "nothing common whatsoever"), [])
        os.environ["SKV_CTX_L2"] = "0"
        try:
            self.assertEqual(ctx_label.l2_candidates(self.db, "duty_rules counters reset"), [])
        finally:
            os.environ.pop("SKV_CTX_L2", None)
        self.assertEqual(ctx_label.l2_candidates(os.path.join(self.dir, "none.db"), "duty_rules counters"), [])

    def test_l1_row_by_id(self):
        r = ctx_label.l1_row_by_id(self.db, "l1:1", 0.8)
        self.assertEqual((r["event_id"], r["cos"]), ("l1:1", 0.8))
        self.assertIn("Duty counters fix", r["text"])
        self.assertIsNone(ctx_label.l1_row_by_id(self.db, "l1:99"))
        self.assertIsNone(ctx_label.l1_row_by_id(self.db, "u1::e1"))

    def test_attach_adds_l1_vector_row_and_l2(self):
        import types
        old = (ctx_lists._STORE, ctx_lists._index_ready, ctx_lists.for_turn, ctx_lists._LAST_VEC)
        fake = types.SimpleNamespace(search_l1=lambda user, vec, k=2: [("l1:1", 0.8), ("l1:7", 0.2)])
        import app
        app.semantic = fake
        try:
            ctx_lists._STORE = self.dir
            ctx_lists._index_ready = lambda u: True
            def ft(*a, **k):
                ctx_lists._LAST_VEC = [0.1]
                return [{"event_id": "u1::e1", "cos": 0.9, "text": "x"}], []
            ctx_lists.for_turn = ft
            os.environ["SKV_CTX_V2"] = "1"
            reply = ctx_lists.attach({}, "u1", message="duty_rules counters reset", session_id="s6")
        finally:
            ctx_lists._STORE, ctx_lists._index_ready, ctx_lists.for_turn, ctx_lists._LAST_VEC = old
            os.environ.pop("SKV_CTX_V2", None)
            del app.semantic
        lines = " | ".join(reply.get("ctx", {}).get("lines", []))
        self.assertIn("[L1 | ", lines)
        self.assertIn("[L2 | ", lines)


if __name__ == "__main__":
    unittest.main()

