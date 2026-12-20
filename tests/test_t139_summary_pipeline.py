"""Tests for Task 3 (T139): L1/L2 summary packages in turn and removal of l1_auto/l2_auto suppression."""
import os
import sqlite3
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

from app import duty_close as DC
from app import duty_now as DN
from app import summary_package as SP


def _init_user_db(conn):
    conn.execute(
        "CREATE TABLE event_metadata (event_id TEXT PRIMARY KEY, time_str TEXT, essence TEXT, raw_dialogue TEXT)"
    )
    conn.execute(
        "CREATE TABLE summary_l1 (session_id TEXT, user_id TEXT, topic TEXT, summary_text TEXT, "
        "summary_json TEXT, message_count INTEGER, created_at TEXT, from_rowid INTEGER, to_rowid INTEGER)"
    )
    conn.execute(
        "CREATE TABLE summary_l2_blocks (id INTEGER PRIMARY KEY AUTOINCREMENT, user_id TEXT, source TEXT, "
        "from_rowid INTEGER, to_rowid INTEGER, text TEXT, created_at TEXT)"
    )
    conn.commit()


class TestT139SummaryPipeline(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.user_db_path = os.path.join(self.tmp.name, "user.db")
        self.pack_db_path = os.path.join(self.tmp.name, "pack.db")
        self.conn = sqlite3.connect(self.user_db_path)
        _init_user_db(self.conn)

    def tearDown(self):
        self.conn.close()
        self.tmp.cleanup()

    def test_l1_package_requires_10_to_15_turns_and_includes_prev_l1_and_instruction(self):
        # Seed 5 old events covered by previous L1
        for i in range(1, 6):
            self.conn.execute(
                "INSERT INTO event_metadata (event_id, time_str, essence, raw_dialogue) VALUES (?,?,?,?)",
                ("u1::ev_%d" % i, "2026-12-19 10:0%d" % i, "old %d" % i, "Q: old %d\nA: ans %d" % (i, i)),
            )
        self.conn.execute(
            "INSERT INTO summary_l1 (session_id, user_id, topic, summary_text, message_count, created_at, from_rowid, to_rowid) "
            "VALUES (?,?,?,?,?,?,?,?)",
            ("s_prev", "u1", "prior_work", "Previous L1 summary: agreed on architecture X.", 5, "2026-12-19 10:10", 1, 5),
        )
        # Add only 9 new turns -> not due yet
        for i in range(6, 15):
            self.conn.execute(
                "INSERT INTO event_metadata (event_id, time_str, essence, raw_dialogue) VALUES (?,?,?,?)",
                ("u1::ev_%d" % i, "2026-12-20 10:%02d" % i, "ess %d" % i, "Q: msg %d\nA: reply %d" % (i, i)),
            )
        self.conn.commit()
        self.assertIsNone(SP.build_l1_package(self.conn))

        # Add 10 more turns (19 uncovered total) -> package caps at 15 turns
        for i in range(15, 25):
            self.conn.execute(
                "INSERT INTO event_metadata (event_id, time_str, essence, raw_dialogue) VALUES (?,?,?,?)",
                ("u1::ev_%d" % i, "2026-12-20 11:%02d" % i, "ess %d" % i, "Q: msg %d\nA: reply %d" % (i, i)),
            )
        self.conn.commit()

        pkg = SP.build_l1_package(self.conn)
        self.assertIsNotNone(pkg)
        self.assertTrue(pkg["mandatory"])
        self.assertEqual(len(pkg["turns"]), 15)
        self.assertEqual(pkg["turns"][0]["event_id"], "ev_6")
        self.assertIn("Q: msg 6", pkg["turns"][0]["text"])
        self.assertEqual(pkg["turns"][-1]["event_id"], "ev_20")
        self.assertIsNotNone(pkg["prev_l1"])
        self.assertIn("architecture X", pkg["prev_l1"]["text"])
        self.assertIn("MANDATORY L1 SUMMARY", pkg["instruction"])
        self.assertIn("l1_summary=", pkg["instruction"])
        self.assertIn("critical=", pkg["instruction"])

        # Deliver through duty_now.apply
        state = {"miss": {}, "turn": 0, "urgent_turn": 0}
        resp = DN.apply(
            {
                "saved": True,
                "seal": "#1",
                "summary_due": {
                    "l1": DC.l1_due_line(19),
                    "l1_pending": 19,
                    "l1_source_event_ids": ",".join(pkg["source_event_ids"]),
                    "l1_package": pkg,
                },
            },
            {"state": state},
        )
        dn = resp.get("duty_now") or {}
        self.assertEqual(dn.get("kind"), "l1")
        self.assertTrue(dn["draft"]["mandatory"])
        self.assertEqual(len(dn["draft"]["turns"]), 15)
        self.assertIn("architecture X", dn["draft"]["prev_l1"]["text"])
        self.assertIn("MANDATORY L1 SUMMARY", dn["do"])

    def test_l2_package_requires_10_to_15_l1s_and_includes_ids_and_instruction(self):
        # Seed 12 L1 summaries after last agent L2 (to_rowid=0)
        for i in range(1, 13):
            self.conn.execute(
                "INSERT INTO summary_l1 (session_id, user_id, topic, summary_text, message_count, created_at, from_rowid, to_rowid) "
                "VALUES (?,?,?,?,?,?,?,?)",
                ("s_%d" % i, "u1", "topic_%d" % i, "L1 summary text #%d with concrete outcome." % i, 10, "2026-12-20", (i - 1) * 10 + 1, i * 10),
            )
        self.conn.commit()

        pkg = SP.build_l2_package(self.conn)
        self.assertIsNotNone(pkg)
        self.assertTrue(pkg["mandatory"])
        self.assertEqual(len(pkg["l1_summaries"]), 12)
        self.assertEqual(pkg["l1_summaries"][0]["id"], "l1:1")
        self.assertIn("concrete outcome", pkg["l1_summaries"][0]["text"])
        self.assertIn("MANDATORY L2 SUMMARY", pkg["instruction"])
        self.assertIn("l2_summary=", pkg["instruction"])

        # Deliver through duty_now.apply
        state = {"miss": {}, "turn": 0, "urgent_turn": 0}
        resp = DN.apply(
            {
                "saved": True,
                "seal": "#2",
                "summary_due": {
                    "l2": DC.l2_due_line(12),
                    "l2_pending": 12,
                    "l2_source_l1_ids": ",".join(pkg["source_l1_ids"]),
                    "l2_package": pkg,
                },
            },
            {"state": state},
        )
        dn = resp.get("duty_now") or {}
        self.assertEqual(dn.get("kind"), "l2")
        self.assertTrue(dn["draft"]["mandatory"])
        self.assertEqual(len(dn["draft"]["l1_summaries"]), 12)
        self.assertEqual(dn["draft"]["source_l1_ids"][0], "l1:1")
        self.assertIn("MANDATORY L2 SUMMARY", dn["do"])

    def test_legacy_l1_auto_and_l2_auto_flags_no_longer_suppress_duties(self):
        # Simulate legacy stuck rows with auto=1 in tp_duty_nag
        DC._save(self.pack_db_path, "u1", "mcp", "l1", {"ignored": 5, "last_shown": 1, "snooze_until": 0, "auto": 1, "draft": ""})
        DC._save(self.pack_db_path, "u1", "mcp", "l2", {"ignored": 5, "last_shown": 1, "snooze_until": 0, "auto": 1, "draft": ""})

        resp_l1 = {
            "summary_due": {"l1": "L1 due", "l1_pending": 15, "l1_source_event_ids": "ev_1,ev_2"},
            "duties": [],
        }
        out_l1 = DC.settle(resp_l1, {}, self.pack_db_path, "u1", "mcp", turn_no=10)
        self.assertFalse(out_l1.get("l1_auto"))
        self.assertIn("summary_due", out_l1)
        self.assertTrue(out_l1["summary_due"].get("l1") or out_l1["summary_due"].get("l1_pending"))
        reloaded_l1 = DC._load(self.pack_db_path, "u1", "mcp", "l1")
        self.assertEqual(reloaded_l1.get("auto"), 0)

        resp_l2 = {
            "summary_due": {"l2": "L2 due", "l2_pending": 12},
            "duties": [],
        }
        out_l2 = DC.settle(resp_l2, {}, self.pack_db_path, "u1", "mcp", turn_no=11)
        self.assertFalse(out_l2.get("l2_auto"))
        self.assertIn("summary_due", out_l2)
        self.assertTrue(out_l2["summary_due"].get("l2"))
        reloaded_l2 = DC._load(self.pack_db_path, "u1", "mcp", "l2")
        self.assertEqual(reloaded_l2.get("auto"), 0)


if __name__ == "__main__":
    unittest.main()
