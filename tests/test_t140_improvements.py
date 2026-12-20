"""Focused unit tests for T140 + T139 FIFO L1 backlog improvements:
1. Board Notes: ALL open notes on full-board turn + optional TTL expiry & countdown.
2. Staggered 10-turn periodic cadence (8=Profile, 9=Board, 10=Project + project_map_skeleton).
3. Out-of-turn layer push ONLY when changed by ANOTHER actor (board, project, profile).
4. Chronological FIFO L1 Backlog Queue (oldest-first batches, internal gaps, chain_id isolation).
"""
import os
import sqlite3
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

from app import board
from app import profile as P
from app import project_map as PM
from app import shelves
from app import summary_package as SP
from app import turn_layer as L
from app.turn_pack.l1 import apply_l1_cover


class _KeepOpen:
    def __init__(self, conn):
        self._c = conn

    def close(self):
        return None

    def __getattr__(self, name):
        return getattr(self._c, name)


class TestBoardNotesAndTTL(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self._old_base = shelves.BASE_DIR
        shelves.BASE_DIR = self.tmp.name
        shelves._ready.clear()

    def tearDown(self):
        shelves.BASE_DIR = self._old_base
        shelves._ready.clear()
        self.tmp.cleanup()

    def test_full_board_shows_all_9_open_notes_and_respects_chain_isolation(self):
        uid = "t140_notes_all"
        topics = [
            ("Nginx proxy", "Upstream keepalive timeout configured for edge proxy"),
            ("Docker compose", "Container restart policy verified on staging host"),
            ("SQLite WAL", "Write ahead logging enabled for concurrent readers"),
            ("Backup cron", "Nightly snapshot uploaded to remote object bucket"),
            ("Vault rotation", "Secret rotation schedule documented for production keys"),
            ("Chrome ext", "Content script injects sidebar panel cleanly"),
            ("Graphify map", "AST knowledge graph rebuilt after refactoring"),
            ("Rate limiter", "Burst quota tuned for bursty webhook traffic"),
            ("TLS renewal", "Certbot auto renewal hook reloads ingress"),
        ]
        for i, (title, body) in enumerate(topics, 1):
            board.act(
                uid, f"N{i:02d}", "add",
                text=body,
                kind="note", title=title,
                project="skv", actor_id="agent-a", chain_id="chain_a",
            )
        # Note on another chain must NOT leak into chain_a
        board.act(
            uid, "N_OTHER", "add",
            text="Secret note on another memory line",
            kind="note", title="Other line note",
            project="skv", actor_id="agent-b", chain_id="chain_b",
        )

        # Full board view (compact=False) must include ALL 9 open notes of chain_a
        fv_full = board.folder_view(uid, "skv", compact=False, chain_id="chain_a")
        blob_full = "\n".join(fv_full["lines"])
        for i in range(1, 10):
            self.assertIn(f"N{i:02d}", blob_full, f"Missing open note N{i:02d} on full-board view")
        self.assertNotIn("N_OTHER", blob_full)

        # Compact view stays lean (3 notes max)
        fv_compact = board.folder_view(uid, "skv", compact=True, chain_id="chain_a")
        note_lines_compact = [ln for ln in fv_compact["lines"] if "[N0" in ln]
        self.assertEqual(len(note_lines_compact), 3)

        # Full-board slice_for (step_one) shows all 9 notes
        sl = board.slice_for(uid, "sess1", "skv", chain_id="chain_a")
        self.assertFalse(sl["board_unchanged"])
        sl_blob = "\n".join(sl["board"]["lines"])
        for i in range(1, 10):
            self.assertIn(f"N{i:02d}", sl_blob)
        self.assertNotIn("N_OTHER", sl_blob)

    def test_note_ttl_countdown_and_lazy_expiry(self):
        uid = "t140_notes_ttl"
        now = datetime.now(timezone.utc)
        exp_4h = (now + timedelta(hours=4, minutes=30)).strftime("%Y-%m-%dT%H:%M:%SZ")
        exp_past = (now - timedelta(minutes=5)).strftime("%Y-%m-%dT%H:%M:%SZ")

        # Timeless note
        board.act(uid, "N_PERM", "add", "Always keep this rule", "note", "Timeless note", project="skv", actor_id="a")
        # Active TTL note (4.5h remaining -> shows ttl:4h)
        board.act(uid, "N_TTL", "add", "Temporary deploy window", "note", "Deploy window", project="skv", actor_id="a", expires_at=exp_4h)
        # Relative ttl="6h" also works
        res_rel = board.act(uid, "N_REL", "add", "Relative ttl check", "note", "Relative TTL", project="skv", actor_id="a", ttl="6h")
        self.assertTrue(res_rel["item"].get("expires_at"))
        # Already-expired note
        board.act(uid, "N_EXP", "add", "Old temporary reminder", "note", "Expired note", project="skv", actor_id="a", expires_at=exp_past)

        fv = board.folder_view(uid, "skv", compact=False, now=now)
        blob = "\n".join(fv["lines"])
        self.assertIn("N_PERM", blob)
        self.assertIn("N_TTL", blob)
        self.assertIn("ttl:4h", blob)
        self.assertIn("N_REL", blob)
        self.assertNotIn("N_EXP", blob)

        # Verify lazy expiry marked N_EXP as status='expired' in DB
        all_rows = {i["item_id"]: i for i in board.items(uid, include_closed=True, now=now)}
        self.assertEqual(all_rows["N_EXP"]["status"], "expired")
        self.assertEqual(all_rows["N_EXP"]["closed_by"], "ttl")

        # Advance time past exp_4h -> N_TTL expires too, while N_PERM stays open
        later = now + timedelta(hours=5)
        fv_later = board.folder_view(uid, "skv", compact=False, now=later)
        blob_later = "\n".join(fv_later["lines"])
        self.assertIn("N_PERM", blob_later)
        self.assertNotIn("N_TTL", blob_later)

        # Clearing TTL with ttl="-" makes a note timeless
        board.act(uid, "N_REL", "update", ttl="-", actor_id="a")
        updated = {i["item_id"]: i for i in board.items(uid, include_closed=True, now=now)}["N_REL"]
        self.assertEqual(updated.get("expires_at") or "", "")


class TestStaggeredCadence(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self._old_base = shelves.BASE_DIR
        shelves.BASE_DIR = self.tmp.name
        shelves._ready.clear()
        self.flags_path = os.path.join(self.tmp.name, "flags.db")
        self._old_shared = P.SHARED_DB
        self._old_sem = P._sem_scores
        P.SHARED_DB = self.flags_path
        P._sem_scores = lambda *a, **k: {}

    def tearDown(self):
        P._sem_scores = self._old_sem
        P.SHARED_DB = self._old_shared
        shelves.BASE_DIR = self._old_base
        shelves._ready.clear()
        self.tmp.cleanup()

    def test_cadence_slot_exact_8_9_10_pattern(self):
        self.assertEqual(L.cadence_slot(1, base_turn=0, step_one=True), {"profile": True, "board": True, "project": True, "cycle_turn": 0})
        for t in range(1, 8):
            sl = L.cadence_slot(t, base_turn=0, step_one=False)
            self.assertEqual((sl["profile"], sl["board"], sl["project"], sl["cycle_turn"]), (False, False, False, t))
        self.assertEqual(L.cadence_slot(8, base_turn=0), {"profile": True, "board": False, "project": False, "cycle_turn": 8})
        self.assertEqual(L.cadence_slot(9, base_turn=0), {"profile": False, "board": True, "project": False, "cycle_turn": 9})
        self.assertEqual(L.cadence_slot(10, base_turn=0), {"profile": False, "board": False, "project": True, "cycle_turn": 10})
        # Next cycle repeats cleanly
        self.assertEqual(L.cadence_slot(18, base_turn=0)["profile"], True)
        self.assertEqual(L.cadence_slot(19, base_turn=0)["board"], True)
        self.assertEqual(L.cadence_slot(20, base_turn=0)["project"], True)

    def test_board_and_project_staggered_turns_9_and_10(self):
        uid = "t140_stagger_bp"
        P.set_flag(uid, True)
        board.act(uid, "N1", "add", "First open note", "note", "Note 1", project="skv", actor_id="a")
        res_pm = PM.apply_uid(uid, {"cmd": "+node", "kind": "area", "slug": "board", "title": "Board module", "summary": "Manages board"}, "skv", actor_id="a")
        self.assertTrue(res_pm.get("ok"), res_pm)
        P.apply(uid, "u::e1", "", "", [{"op": "add", "kind": "rule", "scope": "project:skv", "text": "Always run pytest sequentially on VPS"}], actor_id="a")

        # Turn 1 (step_one): both board and project layers attached
        t1 = board.slice_for(uid, "s1", "skv", actor_id="a")
        self.assertFalse(t1["board_unchanged"])
        self.assertIn("board", t1)
        self.assertIn("project_map_skeleton", t1)
        self.assertIn("project_profile", t1)

        # Turns 2..9 (cycle turns 1..8): lean (no full board, no project_map_skeleton)
        for turn_i in range(2, 10):
            ti = board.slice_for(uid, "s1", "skv", actor_id="a")
            self.assertTrue(ti["board_unchanged"], f"turn {turn_i} should be lean")
            self.assertNotIn("board", ti)
            self.assertNotIn("project_map_skeleton", ti)
            self.assertIn("project_folder", ti)

        # Turn 10 (cycle turn 9): full board ONLY (not project_map_skeleton)
        t10 = board.slice_for(uid, "s1", "skv", actor_id="a")
        self.assertFalse(t10["board_unchanged"])
        self.assertIn("board", t10)
        self.assertNotIn("project_map_skeleton", t10)

        # Turn 11 (cycle turn 10): full active project view + project_map_skeleton + project_profile
        t11 = board.slice_for(uid, "s1", "skv", actor_id="a")
        self.assertTrue(t11["board_unchanged"])
        self.assertNotIn("board", t11)
        self.assertIn("project_view", t11)
        self.assertIn("project_map_skeleton", t11)
        self.assertIn("project_profile", t11)

    def test_profile_staggered_turn_8_returns_all_active_rules(self):
        uid = "t140_stagger_prof"
        P.set_flag(uid, True)
        # Seed 7 distinct active profile rules
        rule_texts = [
            "Always answer in Russian unless the user writes in English",
            "Never restart production Docker containers without explicit confirmation",
            "Run pytest sequentially to protect VPS memory limits",
            "Use Graphify code map before scanning repository files",
            "Keep commit messages concise and focused on the single task",
            "Mask secrets with vault references before saving to memory",
            "Summarize long technical reports into bullet points with file links",
        ]
        ops = [{"op": "add", "kind": "rule", "text": t} for t in rule_texts]
        res = P.apply(uid, "u::e0", "", "", ops, actor_id="seed")
        self.assertFalse(res.get("profile_errors"), res)

        # Turn 1 (step_one): full profile (all 7 rules)
        r1 = P.relevant(uid, "hello", "", session="s_prof", actor_id="agent-a")
        self.assertTrue(r1.get("profile_full"))
        self.assertEqual(len(r1["profile"]), 7)

        # Turns 2..8 (cycle turns 1..7): lean topical (<=4 rows, not full)
        for turn_i in range(2, 9):
            rn = P.relevant(uid, "hello", "", session="s_prof", actor_id="agent-a")
            self.assertFalse(rn.get("profile_full"), f"turn {turn_i} must not be profile_full")
            self.assertLessEqual(len(rn.get("profile") or []), 4)

        # Turn 9 (cycle turn 8): full profile (all 7 rules)
        r9 = P.relevant(uid, "hello", "", session="s_prof", actor_id="agent-a")
        self.assertTrue(r9.get("profile_full"))
        self.assertEqual(len(r9["profile"]), 7)


class TestExternalActorOnlyPush(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self._old_base = shelves.BASE_DIR
        shelves.BASE_DIR = self.tmp.name
        shelves._ready.clear()
        self.flags_path = os.path.join(self.tmp.name, "flags.db")
        self._old_shared = P.SHARED_DB
        self._old_sem = P._sem_scores
        P.SHARED_DB = self.flags_path
        P._sem_scores = lambda *a, **k: {}

    def tearDown(self):
        P._sem_scores = self._old_sem
        P.SHARED_DB = self._old_shared
        shelves.BASE_DIR = self._old_base
        shelves._ready.clear()
        self.tmp.cleanup()

    def test_board_self_edit_waits_for_cadence_external_edit_pushes_with_marker(self):
        uid = "t140_actor_board"
        # Boot grok-bot session (turn 1 = step_one)
        t1 = board.slice_for(uid, "s_grok", "skv", actor_id="grok-bot")
        self.assertFalse(t1["board_unchanged"])

        # Same actor (grok-bot) edits board -> next turn must NOT re-send full board
        board.act(uid, "T101", "add", "Own task", "task", "Grok task", project="skv", actor_id="grok-bot", session_id="s_grok")
        t2 = board.slice_for(uid, "s_grok", "skv", actor_id="grok-bot")
        self.assertTrue(t2["board_unchanged"])
        self.assertNotIn("board", t2)
        self.assertNotIn("board_changed_by", t2)

        # ANOTHER actor (gemini) edits board -> grok-bot's next turn MUST push full board with markers
        board.act(uid, "T102", "add", "External task", "task", "Gemini task", project="skv", actor_id="gemini")
        t3 = board.slice_for(uid, "s_grok", "skv", actor_id="grok-bot")
        self.assertFalse(t3["board_unchanged"])
        self.assertIn("board", t3)
        self.assertEqual(t3.get("board_changed_by"), "gemini")
        self.assertIn("T102", t3.get("board_changed_ids") or [])
        self.assertIn("T102", t3.get("board_changed_summary") or "")

    def test_project_self_edit_vs_external_edit(self):
        uid = "t140_actor_proj"
        board.slice_for(uid, "s_grok", "skv", actor_id="grok-bot")

        # Same actor edits project map -> no out-of-turn push
        r_own = PM.apply_uid(uid, {"cmd": "+node", "kind": "area", "slug": "own_mod", "title": "Own mod", "summary": "Mine"}, "skv", actor_id="grok-bot")
        self.assertTrue(r_own.get("ok"), r_own)
        t2 = board.slice_for(uid, "s_grok", "skv", actor_id="grok-bot")
        self.assertNotIn("project_map_skeleton", t2)
        self.assertNotIn("project_changed_by", t2)

        # Another actor edits project map -> out-of-turn push with marker
        r_ext = PM.apply_uid(uid, {"cmd": "+node", "kind": "area", "slug": "ext_mod", "title": "Ext mod", "summary": "From build"}, "skv", actor_id="build-agent")
        self.assertTrue(r_ext.get("ok"), r_ext)
        t3 = board.slice_for(uid, "s_grok", "skv", actor_id="grok-bot")
        self.assertIn("project_map_skeleton", t3)
        self.assertEqual(t3.get("project_changed_by"), "build-agent")
        self.assertTrue(t3.get("project_changed_ids"))

    def test_profile_self_edit_vs_external_edit(self):
        uid = "t140_actor_prof"
        P.set_flag(uid, True)
        P.apply(uid, "u::e0", "", "", [{"op": "add", "kind": "rule", "text": "Initial baseline rule for testing"}], actor_id="seed")

        # Turn 1 (step_one)
        P.relevant(uid, "q", "", session="s_grok", actor_id="grok-bot")

        # Same actor edits profile -> no out-of-turn push
        P.apply(uid, "u::e1", "", "", [{"op": "add", "kind": "rule", "text": "Self edited rule by grok-bot"}], actor_id="grok-bot", session_id="s_grok")
        t2 = P.relevant(uid, "q", "", session="s_grok", actor_id="grok-bot")
        self.assertNotIn("profile_changed_by", t2)
        self.assertFalse(t2.get("profile_full"))

        # Another actor edits profile -> out-of-turn push with marker
        P.apply(uid, "u::e2", "", "", [{"op": "add", "kind": "rule", "text": "External rule added by build-agent"}], actor_id="build-agent")
        t3 = P.relevant(uid, "q", "", session="s_grok", actor_id="grok-bot")
        self.assertEqual(t3.get("profile_changed_by"), "build-agent")
        self.assertTrue(t3.get("profile_changed_ids"))
        self.assertTrue(any("External rule added by build-agent" in ln for ln in t3.get("profile") or []))


class TestFIFOL1BacklogQueue(unittest.TestCase):
    def setUp(self):
        self.conn = sqlite3.connect(":memory:")
        self.conn.execute(
            "CREATE TABLE event_metadata (event_id TEXT PRIMARY KEY, time_str TEXT, essence TEXT, raw_dialogue TEXT, chain_id TEXT DEFAULT '')"
        )
        self.conn.execute(
            "CREATE TABLE summary_l1 (session_id TEXT PRIMARY KEY, user_id TEXT, topic TEXT, summary_text TEXT, "
            "summary_json TEXT, message_count INTEGER, created_at TEXT, from_rowid INTEGER, to_rowid INTEGER, chain_id TEXT DEFAULT '')"
        )
        self.conn.commit()

    def tearDown(self):
        self.conn.close()

    def _seed_events(self, start, end, chain_id=""):
        for i in range(start, end + 1):
            self.conn.execute(
                "INSERT INTO event_metadata (event_id, time_str, essence, raw_dialogue, chain_id) VALUES (?,?,?,?,?)",
                (f"u1::ev_{i}", f"2026-12-15 10:{i:02d}", f"ess {i}", f"Q: turn {i}\nA: ans {i}", chain_id),
            )
        self.conn.commit()

    def test_fifo_oldest_first_drains_backlog_then_resumes_normal_cadence(self):
        self._seed_events(1, 50)
        # Initial L1 covers 1..5
        self.conn.execute(
            "INSERT INTO summary_l1 (session_id, user_id, topic, summary_text, message_count, created_at, from_rowid, to_rowid) "
            "VALUES ('l1_init', 'u1', 'init', 'Initial L1 covering 1..5', 5, '2026-12-14', 1, 5)"
        )
        self.conn.commit()

        # Batch 1: must pick OLDEST uncovered 6..20 (NOT 36..50!)
        pkg1 = SP.build_l1_package(self.conn)
        self.assertIsNotNone(pkg1)
        self.assertTrue(pkg1["backlog"])
        self.assertEqual(pkg1["backlog_remaining"], 30)
        self.assertEqual(pkg1["source_event_ids"][0], "ev_6")
        self.assertEqual(pkg1["source_event_ids"][-1], "ev_20")
        self.assertEqual(pkg1["prev_l1"]["session_id"], "l1_init")

        # Save Batch 1 -> to_rowid MUST stop at 20, NOT jump to head=50
        self.conn.execute("INSERT INTO summary_l1 (session_id, user_id, topic, summary_text) VALUES ('l1_b1', 'u1', 'b1', 'Batch 1 summary 6..20')")
        dec1 = apply_l1_cover(self.conn, "Batch 1 summary 6..20", list(range(6, 21)), [50], "l1_b1", head=50)
        self.conn.commit()
        self.assertTrue(dec1["ok"])
        self.assertEqual(dec1["from_rowid"], 6)
        self.assertEqual(dec1["to_rowid"], 20)

        # Batch 2: next oldest 21..35, with prev_l1 = l1_b1
        pkg2 = SP.build_l1_package(self.conn)
        self.assertIsNotNone(pkg2)
        self.assertTrue(pkg2["backlog"])
        self.assertEqual(pkg2["backlog_remaining"], 15)
        self.assertEqual(pkg2["source_event_ids"][0], "ev_21")
        self.assertEqual(pkg2["source_event_ids"][-1], "ev_35")
        self.assertEqual(pkg2["prev_l1"]["session_id"], "l1_b1")

        self.conn.execute("INSERT INTO summary_l1 (session_id, user_id, topic, summary_text) VALUES ('l1_b2', 'u1', 'b2', 'Batch 2 summary 21..35')")
        dec2 = apply_l1_cover(self.conn, "Batch 2 summary 21..35", list(range(21, 36)), [50], "l1_b2", head=50)
        self.conn.commit()
        self.assertEqual(dec2["to_rowid"], 35)

        # Batch 3: final 36..50, backlog cleared (backlog=False, remaining=0)
        pkg3 = SP.build_l1_package(self.conn)
        self.assertIsNotNone(pkg3)
        self.assertFalse(pkg3["backlog"])
        self.assertEqual(pkg3["backlog_remaining"], 0)
        self.assertEqual(pkg3["source_event_ids"][0], "ev_36")
        self.assertEqual(pkg3["source_event_ids"][-1], "ev_50")
        self.assertEqual(pkg3["prev_l1"]["session_id"], "l1_b2")

        self.conn.execute("INSERT INTO summary_l1 (session_id, user_id, topic, summary_text) VALUES ('l1_b3', 'u1', 'b3', 'Batch 3 summary 36..50')")
        dec3 = apply_l1_cover(self.conn, "Batch 3 summary 36..50", list(range(36, 51)), [50], "l1_b3", head=50)
        self.conn.commit()
        self.assertEqual(dec3["to_rowid"], 50)

        # Caught up -> returns None until 10 new turns arrive
        self.assertIsNone(SP.build_l1_package(self.conn))
        self._seed_events(51, 59)  # 9 turns -> still not due
        self.assertIsNone(SP.build_l1_package(self.conn))
        self._seed_events(60, 60)  # 10th turn -> due again
        pkg4 = SP.build_l1_package(self.conn)
        self.assertIsNotNone(pkg4)
        self.assertEqual(pkg4["source_event_ids"][0], "ev_51")
        self.assertEqual(pkg4["source_event_ids"][-1], "ev_60")

    def test_fifo_detects_internal_uncovered_gap_before_max_to_rowid(self):
        self._seed_events(1, 50)
        # Simulate old bug: L1 #1 covers 1..5, L1 #2 jumped to 36..50 leaving 6..35 uncovered!
        self.conn.execute(
            "INSERT INTO summary_l1 (session_id, user_id, topic, summary_text, from_rowid, to_rowid) VALUES ('l1_1', 'u1', 't', 'Old L1 1..5', 1, 5)"
        )
        self.conn.execute(
            "INSERT INTO summary_l1 (session_id, user_id, topic, summary_text, from_rowid, to_rowid) VALUES ('l1_recent', 'u1', 't', 'Recent L1 36..50', 36, 50)"
        )
        self.conn.commit()

        pkg = SP.build_l1_package(self.conn)
        self.assertIsNotNone(pkg)
        self.assertEqual(pkg["source_event_ids"][0], "ev_6")
        self.assertEqual(pkg["source_event_ids"][-1], "ev_20")
        self.assertEqual(pkg["prev_l1"]["session_id"], "l1_1")
        self.assertEqual(pkg["pending_total"], 30)

    def test_fifo_respects_chain_id_isolation(self):
        self._seed_events(1, 12, chain_id="chain_a")
        self._seed_events(13, 24, chain_id="chain_b")

        pkg_a = SP.build_l1_package(self.conn, chain_id="chain_a")
        self.assertIsNotNone(pkg_a)
        self.assertEqual(pkg_a["count"], 12)
        self.assertEqual(pkg_a["source_event_ids"][0], "ev_1")
        self.assertEqual(pkg_a["source_event_ids"][-1], "ev_12")

        pkg_b = SP.build_l1_package(self.conn, chain_id="chain_b")
        self.assertIsNotNone(pkg_b)
        self.assertEqual(pkg_b["count"], 12)
        self.assertEqual(pkg_b["source_event_ids"][0], "ev_13")
        self.assertEqual(pkg_b["source_event_ids"][-1], "ev_24")


if __name__ == "__main__":
    unittest.main()
