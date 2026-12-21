"""T145 unit tests for 3 live production bugfixes:
1. L1 frozen-set / active FIFO batch coverage when source_event_ids is omitted.
2. Drop duplicate `text` field from `folder_view` / `project_view` (keep `lines`).
3. Accept plain string or list of strings as profile add shorthand + document in MCP turn schema.
"""
from __future__ import annotations

import os
import sqlite3
import sys
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
for p in (os.path.join(ROOT, "src"), os.path.join(ROOT, "mcp")):
    if p not in sys.path:
        sys.path.insert(0, p)

from app import board, profile, shelves
from app.summary_package import build_l1_package, find_uncovered_l1_rows
from app.turn_pack import apply_l1_cover, l1_cover_rowids
import mcp_skv


class _OpenConn:
    def __init__(self, c):
        self._c = c

    def __getattr__(self, name):
        return getattr(self._c, name)

    def close(self):
        pass


def _make_l1_db(total_events: int, covered_upto: int = 10, user_id: str = "u_t145"):
    conn = sqlite3.connect(":memory:")
    conn.execute(
        "CREATE TABLE event_metadata ("
        "event_id TEXT PRIMARY KEY, time_str TEXT, raw_dialogue TEXT, essence TEXT)"
    )
    conn.execute(
        "CREATE TABLE summary_l1 ("
        "session_id TEXT PRIMARY KEY, user_id TEXT, topic TEXT, summary_text TEXT, "
        "summary_json TEXT, message_count INTEGER, created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP, "
        "from_rowid INTEGER, to_rowid INTEGER)"
    )
    for i in range(1, total_events + 1):
        conn.execute(
            "INSERT INTO event_metadata (rowid, event_id, time_str, raw_dialogue, essence) VALUES (?,?,?,?,?)",
            (i, f"{user_id}::e{i}", f"2026-12-21T10:{i:02d}:00Z", f"Turn {i} dialogue", f"Turn {i} essence"),
        )
    if covered_upto > 0:
        conn.execute(
            "INSERT INTO summary_l1 (session_id, user_id, topic, summary_text, message_count, from_rowid, to_rowid) "
            "VALUES (?,?,?,?,?,?,?)",
            ("s_prev", user_id, "session", "Previous L1 summary covering 1..10.", 10, 1, covered_upto),
        )
    conn.commit()
    return conn


class TestFix1L1OmittedSourceEventIds(unittest.TestCase):
    def test_omitted_source_ids_with_frozen_set_covers_batch_and_clears_due(self):
        # 1..10 covered, 11..22 uncovered (12 turns), 23 is the turn carrying l1_summary
        conn = _make_l1_db(total_events=23, covered_upto=10)
        new_sid = "mcp_new_l1"
        conn.execute(
            "INSERT INTO summary_l1 (session_id, user_id, topic, summary_text, message_count, from_rowid, to_rowid) "
            "VALUES (?,?,?,?,?,?,?)",
            (new_sid, "u_t145", "session", "L1 summary covering turns 11..22 and final outcome.", 1, 23, 23),
        )
        # Mirror memory_remember.py clearing provisional on_remember bounds before computing cover
        conn.execute("UPDATE summary_l1 SET from_rowid=NULL, to_rowid=NULL WHERE session_id=?", (new_sid,))

        frozen = [f"e{i}" for i in range(11, 23)]
        rows = l1_cover_rowids(conn, [], "u_t145", frozen, exclude_session_id=new_sid)
        self.assertEqual(rows, list(range(11, 23)))

        dec = apply_l1_cover(conn, "L1 summary covering turns 11..22 and final outcome.", rows, [23], new_sid, head=23)
        self.assertTrue(dec["ok"], dec)
        self.assertEqual(dec["from_rowid"], 11)
        self.assertEqual(dec["to_rowid"], 23)

        # Next turn: 11..23 are covered, no longer re-prompted as uncovered
        self.assertEqual(find_uncovered_l1_rows(conn), [])
        self.assertIsNone(build_l1_package(conn))

    def test_omitted_source_ids_without_frozen_set_uses_active_uncovered_batch(self):
        # Same live prod scenario when server pack_db has no frozen ids
        conn = _make_l1_db(total_events=23, covered_upto=10)
        new_sid = "mcp_no_freeze"
        conn.execute(
            "INSERT INTO summary_l1 (session_id, user_id, topic, summary_text, message_count, from_rowid, to_rowid) "
            "VALUES (?,?,?,?,?,?,?)",
            (new_sid, "u_t145", "session", "L1 summary covering turns 11..22 cleanly.", 1, 23, 23),
        )
        conn.execute("UPDATE summary_l1 SET from_rowid=NULL, to_rowid=NULL WHERE session_id=?", (new_sid,))

        rows = l1_cover_rowids(conn, [], "u_t145", [], exclude_session_id=new_sid)
        self.assertEqual(rows, list(range(11, 24)))

        dec = apply_l1_cover(conn, "L1 summary covering turns 11..22 cleanly.", rows, [23], new_sid, head=23)
        self.assertTrue(dec["ok"], dec)
        self.assertEqual(dec["from_rowid"], 11)
        self.assertEqual(dec["to_rowid"], 23)
        self.assertEqual(find_uncovered_l1_rows(conn), [])
        self.assertIsNone(build_l1_package(conn))

    def test_omitted_source_ids_fifo_backlog_advances_to_next_batch_and_updates_prev_l1(self):
        # 1..10 covered, 11..38 uncovered (28 turns backlog)
        conn = _make_l1_db(total_events=38, covered_upto=10)
        new_sid = "mcp_backlog_1"
        conn.execute(
            "INSERT INTO summary_l1 (session_id, user_id, topic, summary_text, message_count) VALUES (?,?,?,?,?)",
            (new_sid, "u_t145", "session", "First FIFO batch L1 summary for turns 11..25.", 1),
        )

        rows = l1_cover_rowids(conn, [], "u_t145", [], exclude_session_id=new_sid)
        self.assertEqual(rows, list(range(11, 26)))  # oldest 15 uncovered turns

        dec = apply_l1_cover(conn, "First FIFO batch L1 summary for turns 11..25.", rows, [38], new_sid, head=38)
        self.assertTrue(dec["ok"], dec)
        self.assertEqual(dec["from_rowid"], 11)
        self.assertEqual(dec["to_rowid"], 25)

        pkg = build_l1_package(conn)
        self.assertIsNotNone(pkg)
        self.assertEqual(pkg["from_rowid"], 26)
        self.assertEqual(pkg["to_rowid"], 38)
        self.assertEqual(pkg["prev_l1"]["session_id"], new_sid)

    def test_omitted_source_ids_closes_internal_uncovered_gap(self):
        # Simulate live prod after a prior broken L1 wrote (23, 23), leaving 11..22 uncovered
        conn = _make_l1_db(total_events=24, covered_upto=10)
        conn.execute(
            "INSERT INTO summary_l1 (session_id, user_id, topic, summary_text, message_count, from_rowid, to_rowid) "
            "VALUES (?,?,?,?,?,?,?)",
            ("s_broken", "u_t145", "session", "Old broken row", 1, 23, 23),
        )
        new_sid = "mcp_gap_fix"
        conn.execute(
            "INSERT INTO summary_l1 (session_id, user_id, topic, summary_text, message_count) VALUES (?,?,?,?,?)",
            (new_sid, "u_t145", "session", "Gap-closing L1 summary for turns 11..22.", 1),
        )

        rows = l1_cover_rowids(conn, [], "u_t145", [], exclude_session_id=new_sid)
        self.assertEqual(rows, list(range(11, 23)) + [24])

        dec = apply_l1_cover(conn, "Gap-closing L1 summary for turns 11..22.", rows, [24], new_sid, head=24)
        self.assertTrue(dec["ok"], dec)
        self.assertEqual(dec["from_rowid"], 11)
        self.assertEqual(dec["to_rowid"], 24)
        self.assertEqual(find_uncovered_l1_rows(conn), [])


class TestFix2ProjectViewNoDuplicateText(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self._old_base = shelves.BASE_DIR
        shelves.BASE_DIR = self.tmp.name
        shelves._ready.clear()

    def tearDown(self):
        shelves.BASE_DIR = self._old_base
        shelves._ready.clear()
        self.tmp.cleanup()

    def test_folder_view_and_project_view_omit_duplicate_text(self):
        uid = "t145_board_uid"
        board.act(uid, "T1", "add", "First task body", "task", "Task one", project="skv", actor_id="a")
        board.act(uid, "N1", "add", "First note body", "note", "Note one", project="skv", actor_id="a")

        fv = board.folder_view(uid, "skv", compact=False)
        self.assertIsInstance(fv.get("lines"), list)
        self.assertTrue(len(fv["lines"]) >= 2)
        self.assertNotIn("text", fv)

        # Turn 1 (step 1) emits `board` without duplicate `text`
        t1 = board.slice_for(uid, "sess_t145", "skv")
        self.assertIn("board", t1)
        self.assertIn("lines", t1["board"])
        self.assertNotIn("text", t1["board"])

        # Advance to project cadence turn (turn 11) which emits `project_view`
        t_proj = None
        for _ in range(10):
            t_proj = board.slice_for(uid, "sess_t145", "skv")
        self.assertIn("project_view", t_proj)
        self.assertIn("lines", t_proj["project_view"])
        self.assertNotIn("text", t_proj["project_view"])


class TestFix3ProfileStringShorthandAndSchema(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.uid = "t145_prof_uid"
        self.db_path = os.path.join(self.tmp.name, f"{self.uid}.db")
        self.flags_path = os.path.join(self.tmp.name, "flags.db")
        self.conn = sqlite3.connect(self.db_path)
        self.conn.execute("CREATE TABLE event_metadata (event_id TEXT PRIMARY KEY)")
        self.conn.execute("INSERT INTO event_metadata VALUES (?)", (f"{self.uid}::e1",))
        self.conn.commit()
        self._old_shared = profile.SHARED_DB
        self._old_db = profile._db
        profile.SHARED_DB = self.flags_path
        profile.ensure(self.conn)
        profile._db = lambda _u: _OpenConn(self.conn)
        profile.set_flag(self.uid, True)

    def tearDown(self):
        profile._db = self._old_db
        profile.SHARED_DB = self._old_shared
        self.conn.close()
        self.tmp.cleanup()

    def test_list_of_strings_infers_kind_and_applies(self):
        ops = [
            "RULE: never push without explicit OK",
            "DECISION: keep SQLite per user",
            "FACT: owner VPS RAM is 4 GB",
            "Always reply concisely",
        ]
        errs, norm = profile.validate(self.conn, self.uid, ops, cur_eid=f"{self.uid}::e1")
        self.assertFalse(list(errs), list(errs))
        self.assertEqual([o["op"] for o in norm], ["add", "add", "add", "add"])
        self.assertEqual([o["kind"] for o in norm], ["rule", "decision", "fact", "rule"])
        self.assertEqual(norm[0]["text"], "never push without explicit OK")
        self.assertEqual(norm[1]["text"], "keep SQLite per user")
        self.assertEqual(norm[2]["text"], "owner VPS RAM is 4 GB")
        self.assertEqual(norm[3]["text"], "Always reply concisely")

        res = profile.apply(self.uid, f"{self.uid}::e1", "u", "a", ops)
        self.assertFalse(res.get("profile_errors"), res)
        self.assertEqual(len(res.get("profile_applied") or []), 4)

    def test_single_plain_string_shorthand_applies(self):
        errs, norm = profile.validate(
            self.conn, self.uid, "PROHIBITION: never run full-repo pytest on VPS", cur_eid=f"{self.uid}::e1"
        )
        self.assertFalse(list(errs), list(errs))
        self.assertEqual(len(norm), 1)
        self.assertEqual(norm[0]["op"], "add")
        self.assertEqual(norm[0]["kind"], "prohibition")
        self.assertEqual(norm[0]["text"], "never run full-repo pytest on VPS")

    def test_object_ops_and_invalid_inputs_unchanged(self):
        # Full object op still works alongside string shorthand
        mixed = [
            {"op": "add", "kind": "preference", "text": "Use Russian in chat", "scope": "global", "ev": ["this"]},
            "RULE: keep commits small",
        ]
        errs, norm = profile.validate(self.conn, self.uid, mixed, cur_eid=f"{self.uid}::e1")
        self.assertFalse(list(errs), list(errs))
        self.assertEqual(len(norm), 2)

        # Broken JSON and non-dict/non-string items still rejected
        errs_brace, _ = profile.validate(self.conn, self.uid, "{")
        self.assertEqual(getattr(errs_brace, "ignored", [])[0]["reason"], "invalid_json")

        errs_int, _ = profile.validate(self.conn, self.uid, [123])
        self.assertEqual(getattr(errs_int, "ignored", [])[0]["reason"], "not_a_dict")

    def test_mcp_turn_schema_describes_profile_param(self):
        mcp_skv._slim_tools()
        turn_tool = next(t for t in mcp_skv.mcp._tool_manager.list_tools() if t.name == "turn")
        prof_prop = turn_tool.parameters["properties"]["profile"]
        self.assertIn("description", prof_prop)
        self.assertIn("add", prof_prop["description"].lower())
        self.assertIn("string", prof_prop["description"].lower())


if __name__ == "__main__":
    unittest.main()
