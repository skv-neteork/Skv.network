"""T83 light step_zero tests. Temporary SQLite DBs only; no ML models, no network."""
from datetime import datetime, timedelta, timezone
import json
import os
import sqlite3
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "mcp"))

from app.room.bridge import do_identify, finish_turn, mark_pack_seen, rest_step_zero_light
from app.room.identity import resolve_call
from app.room.schema import ensure
from app.step_zero_light import (
    LIGHT_MAX_CHARS,
    build_light_pack,
    check_turn_signal,
    get_agent_state,
    record_seen,
)

T0 = datetime(2026, 12, 11, 12, 0, 0, tzinfo=timezone.utc)


def _iso(dt: datetime) -> str:
    return dt.strftime("%Y-%m-%d %H:%M:%S")


def _make_db():
    conn = sqlite3.connect(":memory:")
    ensure(conn)
    conn.executescript(
        """
        CREATE TABLE profile_rows (
            id TEXT PRIMARY KEY, kind TEXT NOT NULL, text TEXT NOT NULL,
            scope TEXT NOT NULL DEFAULT 'global', status TEXT NOT NULL DEFAULT 'active',
            supersedes_id TEXT, superseded_by TEXT, source_event_ids TEXT NOT NULL DEFAULT '[]',
            author TEXT NOT NULL DEFAULT 'agent', agent_name TEXT, confidence REAL NOT NULL DEFAULT 0.9,
            priority INTEGER NOT NULL DEFAULT 2, keywords TEXT, reason TEXT,
            created_at TEXT NOT NULL, updated_at TEXT NOT NULL
        );
        CREATE TABLE profile_log (
            seq INTEGER PRIMARY KEY AUTOINCREMENT, profile_id TEXT, op TEXT,
            before_json TEXT, after_json TEXT, turn_event_id TEXT, author TEXT, at TEXT
        );
        CREATE TABLE profile_duties (
            id TEXT PRIMARY KEY, kind TEXT, event_id TEXT, signal TEXT, ref_ids TEXT,
            opened_turn INTEGER, status TEXT, resolution TEXT, resolved_at TEXT
        );
        CREATE TABLE summary_l1 (
            session_id TEXT, topic TEXT, summary_text TEXT, created_at TEXT,
            from_rowid INT, to_rowid INT
        );
        CREATE TABLE summary_l2_blocks (
            id INT, source TEXT, period_from TEXT, period_to TEXT,
            from_rowid INT, to_rowid INT, text TEXT
        );
        CREATE TABLE event_metadata (
            event_id TEXT, time_str TEXT, raw_dialogue TEXT
        );
        """
    )
    conn.commit()
    return conn


def _add_profile_row(conn, pid, kind, text, at, status="active", log_op="add"):
    conn.execute(
        "INSERT OR REPLACE INTO profile_rows (id, kind, text, scope, status, source_event_ids, author, created_at, updated_at) "
        "VALUES (?,?,?,'global',?,'[]','agent',?,?)",
        (pid, kind, text, status, at, at),
    )
    if log_op:
        conn.execute(
            "INSERT INTO profile_log (profile_id, op, after_json, author, at) VALUES (?,?,?, 'agent', ?)",
            (pid, log_op, json.dumps({"id": pid, "kind": kind, "text": text}), at),
        )
    conn.commit()


class StepZeroLightContentTests(unittest.TestCase):
    def test_constitution_short_form_10_to_15_lines(self):
        conn = _make_db()
        out = build_light_pack(conn, "k1", "agent-a", now=T0)
        self.assertTrue(out["ok"])
        self.assertTrue(out["light"])
        self.assertEqual(out["page"], 1)
        self.assertEqual(out["total_pages"], 1)
        self.assertTrue(out["done"])
        const_block = out["text"].split("\n\n")[0]
        lines = [ln for ln in const_block.splitlines() if ln.strip()]
        self.assertGreaterEqual(len(lines), 10)
        self.assertLessEqual(len(lines), 15)
        self.assertIn("CONSTITUTION v", lines[0])
        self.assertIn("constitution_get(page=1)", lines[0])
        self.assertIn("H:", const_block)
        self.assertIn("R00:", const_block)
        self.assertIn("R05:", const_block)

    def test_profile_delta_not_all_61_rows(self):
        conn = _make_db()
        t_init = _iso(T0 - timedelta(days=5))
        for i in range(61):
            _add_profile_row(conn, f"p_{i:02d}", "rule", f"Existing rule number {i:02d} for workflow", t_init)

        # Simulate agent-a completing full step_zero (snapshots profile_version + profile_seq)
        mark_pack_seen(conn, "k1", "agent-a", "s1", now=T0.timestamp())

        # No changes yet -> unchanged, none of the 61 rows dumped
        light1 = build_light_pack(conn, "k1", "agent-a", now=T0 + timedelta(minutes=5))
        self.assertIn("61 active, unchanged", light1["text"])
        self.assertNotIn("Existing rule number 00", light1["text"])
        self.assertNotIn("Existing rule number 60", light1["text"])
        self.assertLessEqual(len(light1["text"]), LIGHT_MAX_CHARS)

        # Add 2 new profile rows -> only those 2 appear in the diff
        t_new = _iso(T0 + timedelta(hours=1))
        _add_profile_row(conn, "p_new1", "prohibition", "Never restart prod without Deniz OK", t_new)
        _add_profile_row(conn, "p_new2", "decision", "Use light step_zero after compaction", t_new)

        light2 = build_light_pack(conn, "k1", "agent-a", now=T0 + timedelta(hours=2))
        self.assertIn("diff since v", light2["text"])
        self.assertIn("[prof:p_new1]", light2["text"])
        self.assertIn("[prof:p_new2]", light2["text"])
        self.assertIn("memory_search(query=\"prof:<id>\")", light2["text"])
        self.assertNotIn("Existing rule number 00", light2["text"])
        self.assertNotIn("Existing rule number 30", light2["text"])
        self.assertLessEqual(len(light2["text"]), LIGHT_MAX_CHARS)

        # Next light step_zero with no further edits -> unchanged again
        light3 = build_light_pack(conn, "k1", "agent-a", now=T0 + timedelta(hours=3))
        self.assertIn("63 active, unchanged", light3["text"])

        # A switched agent (no prior baseline) on same key still does NOT dump all 63 rows
        light_b = build_light_pack(conn, "k1", "agent-b", now=T0 + timedelta(hours=3))
        self.assertIn("63 active, top rules", light_b["text"])
        self.assertIn("more (", light_b["text"])
        self.assertLessEqual(len(light_b["text"]), LIGHT_MAX_CHARS)

    def test_memory_map_l2_and_last_48h_l1(self):
        conn = _make_db()
        conn.execute(
            "INSERT INTO summary_l2_blocks VALUES (10, 'chat', '2026-11-01', '2026-11-20', 1, 50, ?)",
            ("Milestone alpha shipped and verified.\nExtra second line.",),
        )
        conn.execute(
            "INSERT INTO summary_l2_blocks VALUES (11, 'chat', '2026-11-21', '2026-12-09', 51, 100, ?)",
            ("T83 design approved on 6.12.",),
        )
        # Recent L1 (within 48h)
        conn.execute(
            "INSERT INTO summary_l1 VALUES ('s_recent1', 'step_next', 'Closed duty next_step patch', ?, 101, 110)",
            (_iso(T0 - timedelta(hours=4)),),
        )
        conn.execute(
            "INSERT INTO summary_l1 VALUES ('s_recent2', 't83_plan', 'Agreed on 2500 char light pack', ?, 111, 120)",
            (_iso(T0 - timedelta(hours=47)),),
        )
        # Old L1 (>48h ago) -> excluded from list, counted in +N more
        conn.execute(
            "INSERT INTO summary_l1 VALUES ('s_old1', 'ancient', 'Old stage from 5 days ago', ?, 80, 90)",
            (_iso(T0 - timedelta(hours=120)),),
        )
        conn.commit()

        out = build_light_pack(conn, "k1", "agent-a", now=T0)
        text = out["text"]
        self.assertIn("[l2:11]", text)
        self.assertIn("T83 design approved on 6.12.", text)
        self.assertIn("[l2:10]", text)
        self.assertIn("[l1:s_recent1]", text)
        self.assertIn("[l1:s_recent2]", text)
        self.assertNotIn("s_old1", text)
        self.assertIn("+1 more", text)
        self.assertIn("memory_search", text)

    def test_open_items_board_and_duties_one_line_each(self):
        conn = _make_db()
        conn.execute(
            "INSERT INTO board_items (item_id, kind, title, status, removed, priority, waiting_for) VALUES (?,?,?,?,?,?,?)",
            ("b_open1", "task", "Implement T83 light step_zero", "doing", 0, 1, ""),
        )
        conn.execute(
            "INSERT INTO board_items (item_id, kind, title, status, removed, priority, waiting_for) VALUES (?,?,?,?,?,?,?)",
            ("b_open2", "task", "Review deploy checklist", "open", 0, 2, "Deniz"),
        )
        conn.execute(
            "INSERT INTO board_items (item_id, kind, title, status, removed, priority, waiting_for) VALUES (?,?,?,?,?,?,?)",
            ("b_done", "task", "Completed item", "done", 0, 1, ""),
        )
        conn.execute(
            "INSERT INTO board_items (item_id, kind, title, status, removed, priority, waiting_for) VALUES (?,?,?,?,?,?,?)",
            ("b_parked", "task", "Parked item", "parked", 0, 1, ""),
        )
        conn.execute(
            "INSERT INTO profile_duties VALUES ('pd_1', 'profile_candidate', 'u::ev_42', 'always mask secrets', NULL, 5, 'open', NULL, NULL)"
        )
        conn.execute(
            "INSERT INTO profile_duties VALUES ('pd_closed', 'profile_candidate', 'u::ev_10', 'already handled', NULL, 1, 'resolved', 'ok', '2026-12-10')"
        )
        conn.commit()

        out = build_light_pack(conn, "k1", "agent-a", now=T0)
        text = out["text"]
        self.assertIn("[board:b_open1]", text)
        self.assertIn("[board:b_open2]", text)
        self.assertIn("wait: Deniz", text)
        self.assertNotIn("b_done", text)
        self.assertNotIn("b_parked", text)
        self.assertIn("[duty:pd_1]", text)
        self.assertIn("[ev:ev_42]", text)
        self.assertNotIn("pd_closed", text)

    def test_strict_2500_char_cap_and_secret_masking(self):
        conn = _make_db()
        t_init = _iso(T0 - timedelta(days=2))
        for i in range(61):
            _add_profile_row(conn, f"p_{i:02d}", "rule", f"Rule {i:02d} with extra padding text for sizing", t_init)
        record_seen(conn, "k1", "agent-a", now=T0 - timedelta(hours=12))
        t_new = _iso(T0 - timedelta(hours=1))
        for i in range(12):
            _add_profile_row(
                conn,
                f"p_chg_{i:02d}",
                "rule",
                f"Changed rule {i:02d} token sk_1234567890abcdef1234567890",
                t_new,
            )
        for i in range(15):
            conn.execute(
                "INSERT INTO summary_l2_blocks VALUES (?, 'chat', '2026-11-01', '2026-11-30', ?, ?, ?)",
                (i + 1, i * 10 + 1, (i + 1) * 10, f"L2 headline {i:02d} describing a long milestone summary"),
            )
        for i in range(15):
            conn.execute(
                "INSERT INTO summary_l1 VALUES (?, 'work', ?, ?, ?, ?)",
                (f"s_{i:02d}", f"Stage {i:02d} detailed outcome for recent work", _iso(T0 - timedelta(hours=i + 1)), i * 5 + 1, i * 5 + 5),
            )
        for i in range(20):
            conn.execute(
                "INSERT INTO board_items (item_id, kind, title, status, removed, priority, waiting_for) VALUES (?,?,?,?,?,?,?)",
                (f"b_{i:02d}", "task", f"Open task {i:02d} with long description text", "open", 0, 2, ""),
            )
        for i in range(8):
            conn.execute(
                "INSERT INTO profile_duties VALUES (?, 'profile_candidate', 'u::ev_99', ?, NULL, ?, 'open', NULL, NULL)",
                (f"pd_{i:02d}", f"signal text {i:02d}", i),
            )
        conn.commit()

        from app.memory_pack888 import leak_names
        out = build_light_pack(conn, "k1", "agent-a", now=T0)
        self.assertLessEqual(len(out["text"]), LIGHT_MAX_CHARS)
        self.assertNotIn("sk_1234567890abcdef1234567890", out["text"])
        self.assertEqual(leak_names(out["text"]), [])
        self.assertIn("=== CONSTITUTION", out["text"])
        self.assertIn("=== PROFILE", out["text"])
        self.assertIn("=== MEMORY MAP", out["text"])
        self.assertIn("=== OPEN ITEMS", out["text"])
        self.assertIn("L2 [l2:", out["text"])
        self.assertIn("L1 [l1:", out["text"])
        self.assertIn("[board:", out["text"])
        self.assertIn("[duty:", out["text"])
        self.assertIn("more (", out["text"])


class StepZeroLightTriggerAndTrackingTests(unittest.TestCase):
    def test_turn_signal_compacted_and_pause_over_6h_per_key_and_agent(self):
        conn = _make_db()

        # Brand new (k1, agent-a) normal turn -> no light hint
        h0 = check_turn_signal(conn, "k1", "agent-a", context_state="normal", now=T0)
        self.assertEqual(h0, "")

        # 5h59m later -> still no hint
        h1 = check_turn_signal(conn, "k1", "agent-a", context_state="normal", now=T0 + timedelta(hours=5, minutes=59))
        self.assertEqual(h1, "")

        # 6h01m after previous turn -> pause hint fires!
        h2 = check_turn_signal(conn, "k1", "agent-a", context_state="normal", now=T0 + timedelta(hours=12, minutes=1))
        self.assertIn("step_zero(light=true)", h2)
        self.assertIn(">6h", h2)
        self.assertLess(len(h2), 180)
        self.assertNotIn("=== CONSTITUTION", h2)

        # Next turn 1 min later -> no repeat hint
        h3 = check_turn_signal(conn, "k1", "agent-a", context_state="normal", now=T0 + timedelta(hours=12, minutes=2))
        self.assertEqual(h3, "")

        # Explicit context_state='compacted' -> short hint fires immediately
        h4 = check_turn_signal(conn, "k1", "agent-a", context_state="compacted", now=T0 + timedelta(hours=12, minutes=3))
        self.assertIn("step_zero(light=true)", h4)
        self.assertIn("compacted", h4.lower())
        self.assertLess(len(h4), 180)

        # Agent calls step_zero(light=true) after a 10h pause -> immediate next turn does NOT re-trigger >6h hint
        t_late = T0 + timedelta(hours=23)
        build_light_pack(conn, "k1", "agent-a", now=t_late)
        h5 = check_turn_signal(conn, "k1", "agent-a", context_state="normal", now=t_late + timedelta(minutes=1))
        self.assertEqual(h5, "")

        # Per-(key, agent_id) isolation: agent-b on k1 and agent-a on k2 are independent
        self.assertEqual(check_turn_signal(conn, "k1", "agent-b", context_state="normal", now=t_late), "")
        self.assertEqual(check_turn_signal(conn, "k2", "agent-a", context_state="normal", now=t_late), "")
        self.assertEqual(get_agent_state(conn, "k1", "agent-b")["profile_version"], "")
        self.assertEqual(get_agent_state(conn, "k2", "agent-a")["profile_version"], "")

    def test_finish_turn_emits_hint_without_dumping_pack(self):
        conn = _make_db()
        info = {"key_id": "k1", "chain_id": "ch1", "user_id": "u1", "key_name": "main"}
        ident = do_identify(info, conn, "agent-a", role="assistant", session_id="s1")
        who = resolve_call(conn, "k1", "ch1", "main", agent_token=ident["agent_token"], session_id="s1")

        # Simulate full step_zero done
        mark_pack_seen(conn, "k1", who["actor_id"], "s1", now=T0.timestamp())

        # Normal turn 10 min later -> no light hint, no step_zero_reminder
        r1 = finish_turn(
            conn, info, who, {"saved": True, "event_id": "ev1", "session_id": "s1"},
            context_state="normal", now=T0 + timedelta(minutes=10),
        )
        self.assertNotIn("next", r1)
        self.assertNotIn("step_zero_reminder", r1)

        # Compacted turn -> short next hint, NO pack dumped
        r2 = finish_turn(
            conn, info, who, {"saved": True, "event_id": "ev2", "session_id": "s1"},
            context_state="compacted", now=T0 + timedelta(minutes=15),
        )
        self.assertIn("step_zero(light=true)", r2.get("next") or "")
        self.assertNotIn("room_step_zero", r2)
        self.assertNotIn("mini_step_zero", r2)
        self.assertNotIn("=== CONSTITUTION", json.dumps(r2))

        # Pause >6h -> short next hint, NO pack dumped
        r3 = finish_turn(
            conn, info, who, {"saved": True, "event_id": "ev3", "session_id": "s1"},
            context_state="normal", now=T0 + timedelta(hours=8),
        )
        self.assertIn("step_zero(light=true)", r3.get("next") or "")
        self.assertNotIn("room_step_zero", r3)
        self.assertNotIn("=== CONSTITUTION", json.dumps(r3))

    def test_rest_step_zero_light_marks_seen_and_full_unchanged(self):
        conn = _make_db()
        info = {"key_id": "k1", "chain_id": "ch1", "user_id": "u1", "key_name": "main"}
        ident = do_identify(info, conn, "agent-a", role="assistant", session_id="s1")
        _add_profile_row(conn, "p_1", "rule", "Keep answers short", _iso(T0))

        out = rest_step_zero_light(info, conn, agent_token=ident["agent_token"], session_id="s1", now=T0)
        self.assertTrue(out["ok"])
        self.assertTrue(out["light"])
        self.assertEqual(out["total_pages"], 1)
        self.assertTrue(out["done"])
        self.assertLessEqual(len(out["text"]), LIGHT_MAX_CHARS)
        # Calling rest_step_zero_light marked agent_pack_seen -> subsequent turn gets no step_zero_reminder
        who = resolve_call(conn, "k1", "ch1", "main", agent_token=ident["agent_token"], session_id="s1")
        r = finish_turn(
            conn, info, who, {"saved": True, "event_id": "ev_after", "session_id": "s1"},
            context_state="normal", now=T0 + timedelta(minutes=5),
        )
        self.assertNotIn("step_zero_reminder", r)

    def test_turn_pack_next_step_surfaces_light_hint_without_overriding_urgent_duty(self):
        from app import turn_pack as tp
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        db = os.path.join(tmp.name, "tp.db")
        old_env = os.environ.get("SKV_TURN_PACK_DB")
        os.environ["SKV_TURN_PACK_DB"] = db
        try:
            # No urgent duty -> next_step carries light hint
            r1 = {"saved": True, "facts": [{"ev": "e1", "fact": "known"}], "next": "Context looks compacted: call step_zero(light=true)"}
            tp.finish(r1, {"user": "u1", "session": "s1", "message": "hello"})
            self.assertIn("step_zero(light=true)", r1.get("next_step") or "")

            # Urgent duty present -> next_step keeps duty close action, next keeps light hint
            r2 = {
                "saved": True,
                "facts": [{"ev": "e1", "fact": "known"}],
                "summary_due": "L1 due (12 uncovered).",
                "next": "Context looks compacted: call step_zero(light=true)",
            }
            tp.finish(r2, {"user": "u1", "session": "s2", "message": "hello"})
            self.assertTrue(str(r2.get("next_step") or "").startswith("close duty "))
            self.assertIn("step_zero(light=true)", r2.get("next") or "")
        finally:
            if old_env is None:
                os.environ.pop("SKV_TURN_PACK_DB", None)
            else:
                os.environ["SKV_TURN_PACK_DB"] = old_env

    def test_mcp_remote_step_zero_light_and_full_unchanged(self):
        import mcp_skv as m
        orig_req = m._req
        orig_local = m._ROOM_LOCAL
        orig_key = m._active_key
        calls = []
        try:
            m._ROOM_LOCAL = False
            m._active_key = lambda: "k-light-test"
            m._TRACK.pop("k-light-test", None)

            def fake_req(method, path, body=None, params=None, base=None):
                calls.append((method, path, body))
                if path == "/constitution/status":
                    return {"installed": True, "installed_by": "u@example.invalid"}
                if path == "/agent/step_zero":
                    if (body or {}).get("light"):
                        return {
                            "ok": True, "light": True, "page": 1, "total_pages": 1, "done": True,
                            "text": "=== CONSTITUTION v4.0 ===\nH: seal\n=== PROFILE ===\n",
                            "next": "light step_zero complete.", "profile_version": "abcd1234", "error": "",
                        }
                    return {
                        "ok": True, "page": 1, "total_pages": 2, "done": False,
                        "text": "=== PACK888 001/002 ===\nfull pack", "error": "",
                    }
                return {}

            m._req = fake_req
            # Light call sends light=True and returns 1 page done=True
            res_light = json.loads(m.step_zero(light=True, agent_token="tok1", session_id="s1"))
            self.assertTrue(res_light["light"])
            self.assertEqual(res_light["page"], 1)
            self.assertEqual(res_light["pages"], 1)
            self.assertTrue(res_light["done"])
            self.assertEqual(res_light["profile_version"], "abcd1234")
            sz_calls = [c[2] for c in calls if c[1] == "/agent/step_zero"]
            self.assertTrue(sz_calls[-1].get("light"))

            # Full call omits light and returns multi-page full pack unchanged
            res_full = json.loads(m.step_zero(page=1, agent_token="tok1", session_id="s1"))
            self.assertNotIn("light", res_full)
            self.assertEqual(res_full["pages"], 2)
            self.assertFalse(res_full["done"])
            sz_calls = [c[2] for c in calls if c[1] == "/agent/step_zero"]
            self.assertNotIn("light", sz_calls[-1])
        finally:
            m._req = orig_req
            m._ROOM_LOCAL = orig_local
            m._active_key = orig_key


if __name__ == "__main__":
    unittest.main()
