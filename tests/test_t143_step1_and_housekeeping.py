"""T143 tests:
  - Part 1: Full Step 1 (`compressed=true` -> `layer_mode="step_one"`) with 10 raw turns,
    up to 10 L1 strictly before raw, up to 5 L2 strictly before L1 & raw (ZERO chronological overlap),
    plus constitution, board, profile, and active project.
  - Part 2: Periodic housekeeping duty (silent below thresholds, smart triggers, 3-5 concrete
    stale candidates, batch cleanup in one call for board & profile, and clean_ok/cleanup_ok
    fast exit with cooldown).
"""
import datetime as _dt
import json
import os
import shutil
import sqlite3
import sys
import tempfile
import unittest
from unittest import mock

_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
_SRC = os.path.join(_ROOT, "src")
_MCP = os.path.join(_ROOT, "mcp")
for _p in (_SRC, _MCP):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from app import board as BD
from app import housekeeping as HK
from app import profile as PF
from app import shelves as SH
from app import step_one_pack as S1
from app import turn_pack as TP
import tools_board as TB


def _iso_days_ago(days, base_dt=None):
    base = base_dt or _dt.datetime(2026, 12, 21, 12, 0, 0, tzinfo=_dt.timezone.utc)
    dt = base - _dt.timedelta(days=days)
    return dt.strftime("%Y-%m-%d %H:%M:%S")


class _IsolatedShelfTestCase(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="skv_t143_")
        self.orig_base = SH.BASE_DIR
        self.orig_pf_base = getattr(PF, "BASE_DIR", None)
        SH.BASE_DIR = self.tmpdir
        self.uid = "t143_user"
        self.pack_db = os.path.join(self.tmpdir, "turn_pack.db")
        self.user_db = os.path.join(self.tmpdir, SH._name(self.uid) + ".db")
        # Create empty shelf DB file so board.shelf_exists(uid) returns True
        conn = sqlite3.connect(self.user_db)
        conn.close()

    def tearDown(self):
        SH.BASE_DIR = self.orig_base
        shutil.rmtree(self.tmpdir, ignore_errors=True)


class TestPart1StepOneNonOverlapping(_IsolatedShelfTestCase):
    def _seed_memory_tiers(self):
        conn = sqlite3.connect(self.user_db)
        conn.execute(
            "CREATE TABLE IF NOT EXISTS event_metadata ("
            "event_id TEXT PRIMARY KEY, time_str TEXT, essence TEXT, "
            "raw_dialogue TEXT, kind TEXT DEFAULT 'dialogue', chain_id TEXT DEFAULT '')"
        )
        conn.execute(
            "CREATE TABLE IF NOT EXISTS summary_l1 ("
            "session_id TEXT PRIMARY KEY, user_id TEXT, topic TEXT, summary_text TEXT, "
            "summary_json TEXT, message_count INTEGER, created_at TEXT, "
            "from_rowid INTEGER, to_rowid INTEGER)"
        )
        conn.execute(
            "CREATE TABLE IF NOT EXISTS summary_l2_blocks ("
            "id INTEGER PRIMARY KEY AUTOINCREMENT, user_id TEXT, source TEXT, period_key TEXT, "
            "period_from TEXT, period_to TEXT, from_rowid INTEGER, to_rowid INTEGER, "
            "topics_json TEXT, text TEXT, created_at TEXT)"
        )

        base = _dt.datetime(2026, 11, 1, 10, 0, 0, tzinfo=_dt.timezone.utc)
        # 50 raw turns (rowids 1..50). Last 10 raw turns will be rowids 41..50.
        for i in range(1, 51):
            ts = (base + _dt.timedelta(hours=i * 6)).strftime("%Y-%m-%d %H:%M:%S")
            raw = f"User: Question number {i} about SKV architecture?\nAssistant: Answer {i} with concrete details.\n🔐 SKV | #{i:03d}·abcd | [READ ✓]"
            conn.execute(
                "INSERT INTO event_metadata (rowid, event_id, time_str, essence, raw_dialogue, kind, chain_id) "
                "VALUES (?, ?, ?, ?, ?, 'dialogue', 'main')",
                (i, f"{self.uid}::ev_{i}", ts, f"Essence {i}", raw),
            )

        # 12 non-overlapping L1 summaries covering rowids 17..40 (2 turns each):
        # (17..18), (19..20), ..., (39..40) -> top 10 strictly before 41 will be (21..22)..(39..40), so l1_min_rowid = 21!
        for idx in range(12):
            fr = 17 + idx * 2
            to = fr + 1
            ts = (base + _dt.timedelta(hours=to * 6 + 1)).strftime("%Y-%m-%d %H:%M:%S")
            conn.execute(
                "INSERT INTO summary_l1 (session_id, user_id, topic, summary_text, summary_json, message_count, created_at, from_rowid, to_rowid) "
                "VALUES (?, ?, ?, ?, ?, 2, ?, ?, ?)",
                (
                    f"l1_clean_{idx:02d}",
                    self.uid,
                    f"Topic {idx}",
                    f"L1 summary covering turns {fr} to {to}.",
                    json.dumps({"source_event_ids": [f"ev_{fr}", f"ev_{to}"]}),
                    ts,
                    fr,
                    to,
                ),
            )

        # 3 OVERLAPPING L1 summaries that MUST be excluded:
        # (a) overlaps raw by to_rowid (40..42 >= 41)
        conn.execute(
            "INSERT INTO summary_l1 (session_id, user_id, topic, summary_text, summary_json, message_count, created_at, from_rowid, to_rowid) "
            "VALUES (?, ?, ?, ?, ?, 3, ?, ?, ?)",
            ("l1_ov_rowid", self.uid, "OverlapRowid", "Overlaps raw by rowid", "{}", _iso_days_ago(1), 40, 42),
        )
        # (b) to_rowid is NULL, overlaps raw by source_event_ids (ev_45)
        conn.execute(
            "INSERT INTO summary_l1 (session_id, user_id, topic, summary_text, summary_json, message_count, created_at, from_rowid, to_rowid) "
            "VALUES (?, ?, ?, ?, ?, 2, ?, NULL, NULL)",
            (
                "l1_ov_src",
                self.uid,
                "OverlapSrc",
                "Overlaps raw by source_event_ids",
                json.dumps({"source_event_ids": ["ev_44", "ev_45"]}),
                (base + _dt.timedelta(hours=10)).strftime("%Y-%m-%d %H:%M:%S"),
            ),
        )
        # (c) to_rowid is NULL, no source_event_ids, overlaps raw by timestamp >= raw_min_time
        raw_min_ts = (base + _dt.timedelta(hours=41 * 6)).strftime("%Y-%m-%d %H:%M:%S")
        conn.execute(
            "INSERT INTO summary_l1 (session_id, user_id, topic, summary_text, summary_json, message_count, created_at, from_rowid, to_rowid) "
            "VALUES (?, ?, ?, ?, ?, 2, ?, NULL, NULL)",
            ("l1_ov_time", self.uid, "OverlapTime", "Overlaps raw by timestamp", "{}", raw_min_ts),
        )

        # 6 non-overlapping L2 blocks strictly before l1_min_rowid (21):
        # covering (1..3), (4..6), (7..9), (10..12), (13..15), (16..18) -> top 5 will be (4..6)..(16..18)
        for idx in range(6):
            fr = 1 + idx * 3
            to = fr + 2
            pf = (base + _dt.timedelta(hours=fr * 6)).strftime("%Y-%m-%d")
            pt = (base + _dt.timedelta(hours=to * 6)).strftime("%Y-%m-%d")
            conn.execute(
                "INSERT INTO summary_l2_blocks (user_id, source, period_key, period_from, period_to, from_rowid, to_rowid, topics_json, text, created_at) "
                "VALUES (?, 'agent', ?, ?, ?, ?, ?, '[]', ?, ?)",
                (self.uid, f"l2_clean_{idx}", pf, pt, fr, to, f"L2 block covering {fr}..{to}.", pt + " 23:00:00"),
            )

        # 2 OVERLAPPING L2 blocks that MUST be excluded:
        # (a) overlaps L1 window (to_rowid=25 >= 21)
        conn.execute(
            "INSERT INTO summary_l2_blocks (user_id, source, period_key, period_from, period_to, from_rowid, to_rowid, topics_json, text, created_at) "
            "VALUES (?, 'agent', 'l2_ov_l1', '2026-11-05', '2026-11-07', 19, 25, '[]', 'Overlaps L1 window', '2026-11-07 12:00:00')",
            (self.uid,),
        )
        # (b) overlaps raw window (to_rowid=45 >= 21)
        conn.execute(
            "INSERT INTO summary_l2_blocks (user_id, source, period_key, period_from, period_to, from_rowid, to_rowid, topics_json, text, created_at) "
            "VALUES (?, 'agent', 'l2_ov_raw', '2026-11-10', '2026-11-12', 41, 45, '[]', 'Overlaps raw window', '2026-11-12 12:00:00')",
            (self.uid,),
        )
        conn.commit()
        conn.close()

    def _seed_board_and_profile(self):
        BD.act(self.uid, action="add", kind="folder", project="alpha", title="Alpha Core", chain_id="main")
        BD.act(self.uid, action="add", kind="folder", project="ops", title="Operations", chain_id="main")
        BD.act(self.uid, action="add", kind="task", project="alpha", title="Implement T143 Step 1", chain_id="main")
        BD.act(self.uid, action="add", kind="note", project="alpha", title="Zero overlap design note", chain_id="main")
        BD.act(self.uid, action="add", kind="task", project="ops", title="Check backups", chain_id="main")

        PF.set_flag(self.uid, True)
        PF.apply(
            self.uid,
            "ev_50",
            "rules",
            "ok",
            [
                {"op": "add", "kind": "prohibition", "scope": "global", "text": "Never push to origin without explicit confirmation from Denis.", "ev": ["unlinked"], "unlinked_reason": "seeded test profile rule"},
                {"op": "add", "kind": "preference", "scope": "global", "text": "Keep answers concise and link touched files clearly. Always run targeted pytest on 4 GB VPS.", "ev": ["unlinked"], "unlinked_reason": "seeded test profile rule"},
            ],
            None,
            False,
            author="agent",
        )

    def test_compressed_step_one_returns_full_non_overlapping_package(self):
        self._seed_memory_tiers()
        self._seed_board_and_profile()

        resp = {"verdict": "pass", "saved": True, "facts": [], "active_project": "alpha"}
        ctx = {
            "db": self.pack_db,
            "user": self.uid,
            "session": "s_step1",
            "chain": "main",
            "events_db": self.user_db,
            "active_project": "alpha",
            "message": "Continue after context compression",
            "compressed": True,
            "recent_ids": [],
            "seen_fact_ids": [],
            "commits": [],
        }
        TP.finish(resp, ctx)

        self.assertEqual(resp.get("layer_mode"), "step_one")
        self.assertTrue(resp.get("step_one"))
        self.assertIn("step_one_context", resp)

        pkg = resp["step_one_context"]
        raw = pkg["raw_turns"]
        l1 = pkg["l1_summaries"]
        l2 = pkg["l2_summaries"]
        bounds = pkg["bounds"]

        # 1. Exact counts
        self.assertEqual(len(raw), 10)
        self.assertEqual(len(l1), 10)
        self.assertEqual(len(l2), 5)

        # 2. Chronological ordering within each tier
        raw_rids = [r["rowid"] for r in raw]
        self.assertEqual(raw_rids, list(range(41, 51)))

        l1_tos = [x["to_rowid"] for x in l1]
        self.assertEqual(l1_tos, sorted(l1_tos))
        self.assertEqual([x["from_rowid"] for x in l1], [21, 23, 25, 27, 29, 31, 33, 35, 37, 39])

        l2_tos = [x["to_rowid"] for x in l2]
        self.assertEqual(l2_tos, sorted(l2_tos))
        self.assertEqual(l2_tos, [6, 9, 12, 15, 18])

        # 3. ZERO chronological overlap between tiers
        raw_min = min(raw_rids)
        l1_min = min(x["from_rowid"] for x in l1)
        l1_max = max(l1_tos)
        l2_max = max(l2_tos)
        self.assertLess(l1_max, raw_min, "L1 must end strictly before the 10 raw turns")
        self.assertLess(l2_max, l1_min, "L2 must end strictly before the 10 L1 summaries")
        self.assertLess(l2_max, raw_min, "L2 must end strictly before raw turns")

        # Excluded overlapping entries counted and absent
        l1_sids = {x["session_id"] for x in l1}
        self.assertNotIn("l1_ov_rowid", l1_sids)
        self.assertNotIn("l1_ov_src", l1_sids)
        self.assertNotIn("l1_ov_time", l1_sids)
        self.assertGreaterEqual(bounds["excluded_l1_overlap"], 3)

        l2_texts = " ".join(x["text"] for x in l2)
        self.assertNotIn("Overlaps L1", l2_texts)
        self.assertNotIn("Overlaps raw", l2_texts)
        self.assertGreaterEqual(bounds["excluded_l2_overlap"], 2)

        # 4. Constitution + technical info
        const = pkg["constitution"]
        self.assertIn("version", const)
        self.assertIn("hash", const)
        self.assertIn("heartbeat", const)
        self.assertTrue(const.get("rules") or resp.get("constitution_full"))

        # 5. Board (open tasks + active project folder view + other projects summary)
        board = pkg["board"]
        self.assertIsInstance(board, dict)
        board_lines = "\n".join(board.get("lines") or [])
        self.assertIn("Implement T143 Step 1", board_lines)
        self.assertIn("other_projects:", board_lines)
        self.assertIn("ops", board_lines)

        # 6. Profile (cleaned/compact list)
        prof = pkg["profile"]
        self.assertIsInstance(prof, list)
        self.assertGreaterEqual(len(prof), 2)
        self.assertTrue(any("Never push to origin" in ln for ln in prof))

        # 7. Active project summary/map
        ap = pkg["active_project"]
        self.assertEqual(ap["slug"], "alpha")
        self.assertIn("alpha", ap["folder"])

    def test_clean_clip_avoids_mid_word_cuts(self):
        text = "Always run targeted pytest tests on the 4 GB VPS. Never run the full repository suite because it can trigger OOM."
        clipped = S1.clean_clip(text, 75)
        self.assertLessEqual(len(clipped), 75)
        # Should stop cleanly at sentence boundary
        self.assertTrue(clipped.endswith(".") or clipped.endswith("…"))
        self.assertNotIn("becau", clipped)


class TestPart2HousekeepingAndBatchCleanup(_IsolatedShelfTestCase):
    def _set_item_updated_at(self, item_id, ts):
        conn = sqlite3.connect(self.user_db)
        conn.execute("UPDATE board_items SET updated_at=?, created_at=? WHERE item_id=?", (ts, ts, item_id))
        conn.commit()
        conn.close()

    def test_silent_below_thresholds(self):
        BD.act(self.uid, action="add", kind="folder", project="skv", title="SKV")
        for i in range(3):
            BD.act(self.uid, action="add", kind="note", project="skv", title=f"Fresh note {i} with distinct content")
        now = _dt.datetime(2026, 12, 21, 12, 0, 0, tzinfo=_dt.timezone.utc)
        res = HK.evaluate(self.uid, active_project="skv", state={}, turn_no=1, now=now)
        self.assertIsNone(res)

    def test_board_near_cap_and_stale_triggers_with_candidates(self):
        BD.act(self.uid, action="add", kind="folder", project="skv", title="SKV")
        now = _dt.datetime(2026, 12, 21, 12, 0, 0, tzinfo=_dt.timezone.utc)
        ids = []
        topics = [
            "Postgres vacuum tuning strategy",
            "Nginx TLS certificate renewal plan",
            "Graphify incremental code index",
            "Redis cache eviction policy",
            "Backup encryption rotation schedule",
            "Docker memory cgroup limits",
            "MCP stdio framing diagnostics",
            "SQLite WAL checkpoint interval",
        ]
        for i, title in enumerate(topics):
            r = BD.act(self.uid, action="add", kind="note", project="skv", title=title)
            ids.append(r["id"])
            # Make older notes progressively older (18..11 days)
            self._set_item_updated_at(r["id"], _iso_days_ago(18 - i, base_dt=now))

        duty = HK.evaluate(self.uid, active_project="skv", state={}, turn_no=2, now=now)
        self.assertIsNotNone(duty)
        self.assertEqual(duty["id"], "housekeeping")
        self.assertTrue(any("board_notes_near_cap:skv(8/10)" in t for t in duty["triggers"]))
        self.assertTrue(any("stale_board_items:" in t for t in duty["triggers"]))

        cands = duty["candidates"]
        self.assertGreaterEqual(len(cands), 3)
        self.assertLessEqual(len(cands), 5)
        # Oldest candidate must be first
        self.assertEqual(cands[0]["id"], ids[0])
        self.assertGreaterEqual(cands[0]["age_days"], 17.5)

    def test_inbox_old_notes_and_profile_threshold_triggers(self):
        now = _dt.datetime(2026, 12, 21, 12, 0, 0, tzinfo=_dt.timezone.utc)
        # 6 old notes in inbox (> 5 threshold, > 7d old)
        for i in range(6):
            r = BD.act(self.uid, action="add", kind="note", project="inbox", title=f"Old inbox scratchpad item {i} alpha{i}")
            self._set_item_updated_at(r["id"], _iso_days_ago(10 + i, base_dt=now))

        duty_inbox = HK.evaluate(self.uid, active_project="inbox", state={}, turn_no=1, now=now)
        self.assertIsNotNone(duty_inbox)
        self.assertTrue(any("inbox_old_notes:6" in t for t in duty_inbox["triggers"]))
        self.assertGreaterEqual(len(duty_inbox["candidates"]), 3)
        self.assertLessEqual(len(duty_inbox["candidates"]), 5)

        # Profile > 25 entries trigger
        PF.set_flag(self.uid, True)
        c = PF._db(self.uid)
        try:
            for i in range(26):
                c.execute(
                    "INSERT INTO profile_rows (id, kind, scope, text, status, priority, author, confidence, source_event_ids, created_at, updated_at) "
                    "VALUES (?, 'preference', 'global', ?, 'active', 2, 'agent', 0.9, '[]', ?, ?)",
                    (f"p_{i:02d}", f"Distinct user preference rule number {i} for testing", _iso_days_ago(20 + i, base_dt=now), _iso_days_ago(20 + i, base_dt=now)),
                )
            c.commit()
        finally:
            c.close()

        duty_prof = HK.evaluate(self.uid, active_project="skv", state={}, turn_no=1, now=now)
        self.assertIsNotNone(duty_prof)
        self.assertTrue(any("profile_entries:26" in t for t in duty_prof["triggers"]))

    def test_batch_board_cleanup_and_profile_merge_in_one_call(self):
        BD.act(self.uid, action="add", kind="folder", project="skv", title="SKV")
        BD.act(self.uid, action="add", kind="folder", project="ops", title="Ops")
        t1 = BD.act(self.uid, action="add", kind="task", project="skv", title="Task to close")["id"]
        n1 = BD.act(self.uid, action="add", kind="note", project="skv", title="Note to keep and merge into")["id"]
        n2 = BD.act(self.uid, action="add", kind="note", project="skv", title="Duplicate note to merge")["id"]
        n3 = BD.act(self.uid, action="add", kind="note", project="inbox", title="Inbox note to move to ops")["id"]
        n4 = BD.act(self.uid, action="add", kind="note", project="skv", title="Obsolete note to remove")["id"]

        res = BD.act(
            self.uid,
            action="cleanup",
            ops=[
                {"op": "done", "id": t1, "result": "completed in sprint"},
                {"op": "merge", "id": n1, "source_id": n2},
                {"op": "move", "id": n3, "project": "ops"},
                {"op": "remove", "id": n4},
            ],
        )
        self.assertTrue(res["ok"])
        self.assertEqual(res["count"], 4)
        self.assertEqual(res["errors"], [])

        all_items = {it["item_id"]: it for it in BD.items(self.uid, include_closed=True)}
        self.assertEqual(all_items[t1]["status"], "done")
        self.assertIn("Duplicate note to merge", all_items[n1]["body"])
        self.assertEqual(all_items[n2]["status"], "cancelled")
        self.assertEqual(all_items[n3]["project"], "ops")
        self.assertNotIn(n4, all_items)

        # Verify MCP board() router forwards ops cleanly
        captured = {}
        with mock.patch.object(TB, "_req", side_effect=lambda m, p, b=None, params=None: captured.update({"m": m, "p": p, "b": b}) or {"ok": True}):
            with mock.patch.object(TB, "_room_block", return_value=""):
                with mock.patch.object(TB, "_uid_body", side_effect=lambda d: d):
                    with mock.patch.object(TB, "_dumps", side_effect=json.dumps):
                        TB.board(action="cleanup", ops=[{"op": "park", "id": t1}])
        self.assertEqual(captured["p"], "/board")
        self.assertEqual(captured["b"]["action"], "cleanup")
        self.assertEqual(captured["b"]["ops"], [{"op": "park", "id": t1}])

        # Verify profile merge in one op
        PF.set_flag(self.uid, True)
        r_add = PF.apply(
            self.uid, "ev_1", "rules", "ok",
            [
                {"op": "add", "kind": "preference", "scope": "global", "text": "Use Russian in chat replies.", "ev": ["unlinked"], "unlinked_reason": "test rule 1"},
                {"op": "add", "kind": "preference", "scope": "global", "text": "Keep replies concise and structured.", "ev": ["unlinked"], "unlinked_reason": "test rule 2"},
            ],
            None, False, author="agent",
        )
        p1 = r_add["profile_applied"][0]["id"]
        p2 = r_add["profile_applied"][1]["id"]
        r_merge = PF.apply(
            self.uid, "ev_2", "merge", "ok",
            [{"op": "merge", "ids": [p1, p2], "text": "Reply in concise, structured Russian.", "ev": ["unlinked"], "unlinked_reason": "housekeeping merge"}],
            None, False, author="agent",
        )
        self.assertEqual(len(r_merge["profile_applied"]), 1)
        self.assertEqual(r_merge["profile_applied"][0]["op"], "merge")
        active = PF.all_active_lines(self.uid)
        self.assertEqual(len(active), 1)
        self.assertIn("Reply in concise, structured Russian.", active[0])

    def test_cleanup_ok_and_clean_ok_clear_duty_and_enforce_cooldown(self):
        BD.act(self.uid, action="add", kind="folder", project="skv", title="SKV")
        now = _dt.datetime(2026, 12, 21, 12, 0, 0, tzinfo=_dt.timezone.utc)
        topics = [
            "Billing webhook retry backlog",
            "Frontend bundle size audit",
            "Keycloak session timeout policy",
            "Prometheus alert routing rules",
            "Terraform state lock cleanup",
            "Kafka consumer lag investigation",
            "Cloudflare WAF rate limiting",
            "Sentry sourcemap upload hook",
        ]
        for i, title in enumerate(topics):
            r = BD.act(self.uid, action="add", kind="note", project="skv", title=title)
            self._set_item_updated_at(r["id"], _iso_days_ago(20 - i, base_dt=now))

        base_ctx = {
            "db": self.pack_db,
            "user": self.uid,
            "session": "s_hk_cd",
            "active_project": "skv",
            "message": "check board status",
            "now": now.timestamp(),
            "recent_ids": [],
            "seen_fact_ids": [],
            "commits": [],
        }

        # Turn 1: fires housekeeping duty with concrete candidates
        r1 = {"verdict": "pass", "saved": True, "facts": [], "active_project": "skv"}
        TP.finish(r1, dict(base_ctx))
        hk1 = [d for d in (r1.get("duties") or []) if isinstance(d, dict) and d.get("id") == "housekeeping"]
        self.assertEqual(len(hk1), 1)
        self.assertGreaterEqual(len(hk1[0]["candidates"]), 3)

        # Turn 2: agent acknowledges with duty="cleanup_ok"
        r2 = {"verdict": "pass", "saved": True, "facts": [], "active_project": "skv"}
        TP.finish(r2, dict(base_ctx, duty="cleanup_ok", duty_reason="reviewed, all notes still relevant"))
        self.assertTrue(r2.get("housekeeping_ack"))
        hk2 = [d for d in (r2.get("duties") or []) if isinstance(d, dict) and d.get("id") == "housekeeping"]
        self.assertEqual(hk2, [])

        # Turns 3..21 (within COOLDOWN_TURNS=20 from turn 2 -> cooldown_until = 22): silent!
        for step in range(3, 22):
            ri = {"verdict": "pass", "saved": True, "facts": [], "active_project": "skv"}
            TP.finish(ri, dict(base_ctx))
            hki = [d for d in (ri.get("duties") or []) if isinstance(d, dict) and d.get("id") == "housekeeping"]
            self.assertEqual(hki, [], f"turn {step} must stay silent during cooldown")

        # Turn 22: cooldown expired -> fires again!
        r22 = {"verdict": "pass", "saved": True, "facts": [], "active_project": "skv"}
        TP.finish(r22, dict(base_ctx))
        hk22 = [d for d in (r22.get("duties") or []) if isinstance(d, dict) and d.get("id") == "housekeeping"]
        self.assertEqual(len(hk22), 1)

        # Turn 23: fast exit alias duty="clean_ok" also works!
        r23 = {"verdict": "pass", "saved": True, "facts": [], "active_project": "skv"}
        TP.finish(r23, dict(base_ctx, duty="clean_ok", duty_reason="still relevant"))
        self.assertTrue(r23.get("housekeeping_ack"))
        hk23 = [d for d in (r23.get("duties") or []) if isinstance(d, dict) and d.get("id") == "housekeeping"]
        self.assertEqual(hk23, [])


if __name__ == "__main__":
    unittest.main()
