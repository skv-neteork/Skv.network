import unittest
import tempfile
import os
import sqlite3
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))


class TestBoardTaskLinking(unittest.TestCase):
    def setUp(self):
        self.db_fd, self.db_path = tempfile.mkstemp(suffix=".db")
        os.close(self.db_fd)
        self.conn = sqlite3.connect(self.db_path)
        self.conn.execute("CREATE TABLE IF NOT EXISTS board_items (item_id TEXT PRIMARY KEY, status TEXT)")
        self.conn.commit()
        self._old_db = os.environ.get("SKV_BOARD_TASK_DB")
        os.environ["SKV_BOARD_TASK_DB"] = self.db_path

    def tearDown(self):
        self.conn.close()
        if self._old_db is None:
            os.environ.pop("SKV_BOARD_TASK_DB", None)
        else:
            os.environ["SKV_BOARD_TASK_DB"] = self._old_db
        if os.path.exists(self.db_path):
            os.remove(self.db_path)

    def test_extract_task_ids(self):
        from app.board_tasks import extract_task_ids

        self.assertEqual(extract_task_ids("Working on T85 and T83, also T85."), ["T85", "T83"])
        self.assertEqual(extract_task_ids("No tasks here."), [])
        self.assertEqual(extract_task_ids(""), [])

    def test_link_event_and_weight(self):
        from app.board_tasks import link_event, task_weight

        self.conn.execute("INSERT INTO board_items VALUES ('T85', 'doing')")
        self.conn.execute("INSERT INTO board_items VALUES ('T90', 'closed')")
        self.conn.commit()

        link_event(self.conn, "ev1", ["T85"])
        self.assertEqual(task_weight(self.conn, "ev1"), 1.15)

        link_event(self.conn, "ev2", ["T90"])
        self.assertEqual(task_weight(self.conn, "ev2"), 0.9)

        link_event(self.conn, "ev3", ["T85", "T90"])
        self.assertEqual(task_weight(self.conn, "ev3"), 1.15)

    def test_never_raise(self):
        from app.board_tasks import link_event, task_weight, note_turn, apply_task_weights

        link_event(None, "ev1", ["T85"])
        self.assertEqual(task_weight(None, "ev1"), 1.0)
        note_turn("", "", "T1")
        self.assertEqual(apply_task_weights(None, [("ev1", 1.0)], "T85"), [("ev1", 1.0)])

    def test_note_turn_explicit_or_doing(self):
        from app.board_tasks import note_turn

        self.conn.execute("INSERT INTO board_items VALUES ('T85', 'doing')")
        self.conn.commit()
        note_turn("u1", "ev9", "Working on T83", "")
        rows = [r[0] for r in self.conn.execute(
            "SELECT task_id FROM event_task WHERE event_id='ev9' ORDER BY task_id")]
        self.assertEqual(rows, ["T83"])

        note_turn("u1", "ev10", "no id here", "")
        rows = [r[0] for r in self.conn.execute(
            "SELECT task_id FROM event_task WHERE event_id='ev10'")]
        self.assertEqual(rows, ["T85"])

        note_turn("u1", "ev11", "finish T83", "", task_done=True)
        rows = sorted(r[0] for r in self.conn.execute(
            "SELECT task_id FROM event_task WHERE event_id='ev11'"))
        self.assertEqual(rows, ["T83", "T85"])

    def test_apply_task_weights(self):
        from app.board_tasks import apply_task_weights, link_event

        self.conn.execute("INSERT INTO board_items VALUES ('T85', 'doing')")
        self.conn.execute("INSERT INTO board_items VALUES ('T90', 'closed')")
        self.conn.commit()
        link_event(self.conn, "ev1", ["T85"])
        link_event(self.conn, "ev2", ["T90"])
        fused = [("ev2", 1.0), ("ev1", 0.99), ("ev3", 0.5)]
        out = apply_task_weights(self.conn, fused, "status of T85")
        self.assertEqual(out[0][0], "ev1")
        self.assertAlmostEqual(out[0][1], 0.99 * 1.15)
        self.assertAlmostEqual(dict(out)["ev2"], 0.9)
        self.assertAlmostEqual(dict(out)["ev3"], 0.5)

        closed_only = [("ev2", 1.0), ("ev3", 0.5)]
        same = apply_task_weights(self.conn, closed_only, "hello there")
        self.assertEqual(same, [("ev2", 1.0), ("ev3", 0.5)])

        near = apply_task_weights(self.conn, fused, "hello there")
        self.assertEqual(near[0][0], "ev1")
        self.assertAlmostEqual(near[0][1], 0.99 * 1.15)

    def test_rank_flag_default_off(self):
        path = os.path.join(os.path.dirname(__file__), "..", "src", "app", "context_assembler.py")
        with open(path, encoding="utf-8") as f:
            text = f.read()
        self.assertIn('"SKV_CA_TASKW": "0"', text)
        self.assertIn("def task_weight_fused", text)
        self.assertIn('if not _on("SKV_CA_TASKW")', text)


if __name__ == "__main__":
    unittest.main()
