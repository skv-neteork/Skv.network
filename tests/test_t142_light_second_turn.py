"""Focused tests for Part A (T140 follow-up: L1/L2 summary window on turns 1-7)
and Part B (T142: lightweight 2nd turn + msg_ref upsert + 0-3 answer_check).
"""
import os
import sqlite3
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

from app import account_memory as AM
from app import rest_turn as RT
from app import turn_layer as L
from app import turn_pack as TP


class TestPartASummaryWindow(unittest.TestCase):
    def test_summary_window_open_turns_1_to_7_closed_8_9_10(self):
        for t in range(1, 8):
            self.assertTrue(L.summary_window_open(t, base_turn=0, step_one=False), f"turn {t} should allow summary_due")
        for t in (8, 9, 10, 18, 19, 20):
            self.assertFalse(L.summary_window_open(t, base_turn=0, step_one=False), f"turn {t} must defer summary_due")

    def test_turn_pack_finish_suppresses_summary_due_and_l1_overdue_on_8_9_10(self):
        fd, pack_db = tempfile.mkstemp(suffix=".db")
        os.close(fd)
        try:
            ctx_base = {
                "db": pack_db,
                "user": "t142_part_a_u",
                "session": "s_part_a",
                "message": "check status of deployment",
                "recent_ids": [],
                "seen_fact_ids": [],
                "commits": [],
                "cooldown_k": 1,
            }
            # Turn 1 is step_one (sets layer_base = 1)
            r1 = {"verdict": "pass", "saved": True, "facts": [{"ev": "e1", "fact": "deploy ok"}]}
            TP.finish(r1, dict(ctx_base))
            self.assertTrue(r1.get("step_one"))

            # Advance turns 2..11 (cycle_turn = turn_no - 1: turns 2..8 -> cycle 1..7, turns 9..11 -> cycle 8, 9, 10)
            for step in range(2, 12):
                cycle = step - 1  # layer_base == 1 => offset = step - 1 => cycle_turn 1..10
                resp = {
                    "verdict": "pass",
                    "saved": True,
                    "seal": f"🔐 SKV | #{step:03d}·abcd | [READ ✓] [VERIFY ✓] [CORRECT ✓] [OUTPUT ✓]",
                    "facts": [{"ev": f"e{step}", "fact": f"fact {step}"}],
                    "summary_due": {
                        "l1": "L1 due (22 turns)",
                        "l1_pending": 22,
                        "l1_package": {"batch_size": 10, "source_event_ids": ["e1", "e2"]},
                        "l1_source_event_ids": "e1,e2",
                    },
                    "duties": [
                        {"id": "l1_overdue", "kind": "summary", "do": "write L1 now", "source_event_ids": "e1,e2"},
                        {"id": "cube_harvest", "kind": "cube", "do": "check cube"},
                    ],
                }
                TP.finish(resp, dict(ctx_base))
                duty_ids = [d.get("id") for d in (resp.get("duties") or []) if isinstance(d, dict)]
                if cycle in (8, 9, 10):
                    self.assertNotIn("summary_due", resp, f"cycle_turn {cycle} must suppress summary_due")
                    self.assertNotIn("l1_overdue", duty_ids, f"cycle_turn {cycle} must suppress l1_overdue")
                    self.assertIn("cube_harvest", duty_ids, f"cycle_turn {cycle} must keep non-summary duties")
                else:
                    # Turns 1..7 keep summary_due (or l1_overdue duty)
                    has_summary = ("summary_due" in resp) or ("l1_overdue" in duty_ids)
                    self.assertTrue(has_summary, f"cycle_turn {cycle} should allow summary_due/l1_overdue")
        finally:
            os.unlink(pack_db)

    def test_explicit_l1_summary_accepted_on_turn_8(self):
        fd, pack_db = tempfile.mkstemp(suffix=".db")
        os.close(fd)
        try:
            ctx_base = {
                "db": pack_db,
                "user": "t142_part_a_explicit",
                "session": "s_part_a_exp",
                "message": "save my explicit L1",
                "recent_ids": [],
                "seen_fact_ids": [],
                "commits": [],
            }
            # Turn 1 (step_one, layer_base=1), then turns 2..8 (cycle 1..7)
            for step in range(1, 9):
                TP.finish({"verdict": "pass", "saved": True, "facts": []}, dict(ctx_base))

            # Turn 9 => cycle_turn 8 (profile slot): caller explicitly submits l1_summary
            resp8 = {
                "verdict": "pass",
                "saved": True,
                "saved_parts": ["t142_part_a_explicit::remember_9", "l1"],
                "facts": [],
                "summary_due": {"l1": "L1 due", "l1_pending": 20},
                "duties": [{"id": "l1_overdue", "kind": "summary", "do": "write L1"}],
            }
            ctx8 = dict(
                ctx_base,
                l1_summary="Stage 1: deployed nginx and verified TLS renewal.",
                l1_just_saved=True,
            )
            TP.finish(resp8, ctx8)
            # Explicit l1_summary was accepted (saved_parts preserved, no error) while summary_due is still deferred on turn 8
            self.assertIn("l1", resp8["saved_parts"])
            self.assertNotIn("l1_error", resp8)
            self.assertNotIn("summary_due", resp8)
        finally:
            os.unlink(pack_db)


class TestPartB1LightweightSecondTurn(unittest.TestCase):
    def _make_full_turn_response(self):
        return {
            "verdict": "pass",
            "saved": True,
            "event_id": "u1::remember_100",
            "updated": False,
            "seal": "🔐 SKV | #005·a1b2 | [READ ✓] [VERIFY ✓] [CORRECT ✓] [OUTPUT ✓]",
            "duties": [{"id": "cube_harvest", "do": "check cube"}],
            "duty_result": {"status": "ACCEPTED", "id": "l1"},
            "summary_due": {"l1": "L1 due (12 turns)", "l1_pending": 12},
            "next_step": "output the answer with the seal",
            "unsealed_gaps": 0,
            "unsealed_gaps_total": 0,
            # Heavy context layers that must be stripped on 2nd turn
            "constitution_full": "01 RULE ...",
            "constitution_manifest": "CONSTITUTION v5.ae7fff: ...",
            "profile": ["[prof:p1] likes concise replies"],
            "profile_strict": ["strict rule"],
            "profile_digest": "digest text",
            "project_profile": ["[prof:p2] project rule"],
            "board": {"lines": ["[T1] task"]},
            "project_map": "map indicator",
            "project_map_skeleton": "skeleton text",
            "memory": {"hits": [{"ev": "e1", "text": "hit"}]},
            "facts": [{"ev": "e1", "time": "2026-12-01", "fact": "nginx keepalive 75s"}],
            "facts_seen": ["e1"],
            "facts_note": "nothing found; A) memory_search(...)",
            "deep_search_call": 'memory_search(query="test", deep=true)',
            "cubes": [{"cube_id": "c1", "essence": "cube"}],
            "self_check": ["check 1"],
            "recalled": [{"ev": "e2", "fact": "recalled"}],
            "while_away": ["event while away"],
            "search_options": {"deep": True},
        }

    def test_shape_second_turn_strips_heavy_layers_and_keeps_controls(self):
        resp = self._make_full_turn_response()
        out = L.shape_second_turn(
            resp,
            user="u_nonexistent_t142",
            user_message="How is nginx configured?",
            answer="Nginx is configured cleanly.",
            own_event_id="u1::remember_100",
        )
        for k in L.SECOND_TURN_STRIP_KEYS:
            self.assertNotIn(k, out, f"2nd turn must omit heavy key {k!r}")
        for keep_k in (
            "verdict", "saved", "event_id", "updated", "seal", "duties",
            "duty_result", "summary_due", "next_step", "unsealed_gaps",
            "unsealed_gaps_total", "server_time",
        ):
            self.assertIn(keep_k, out, f"2nd turn must keep essential field {keep_k!r}")
        self.assertIs(out["updated"], False)
        self.assertNotIn("answer_check", out)

    def test_rest_turn_first_turn_and_single_call_recap_keep_full_context_while_second_turn_is_light(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        rest_db = os.path.join(tmp.name, "rest_turn.db")
        seal_db = os.path.join(tmp.name, "seal_ctr.db")
        pack_db = os.path.join(tmp.name, "pack.db")
        mem_dir = os.path.join(tmp.name, "meta")
        os.makedirs(mem_dir, exist_ok=True)

        fake_hits = [
            {"event_id": "u_t142::remember_1", "time": "2026-12-20 10:00", "score": 0.9, "summary": "Nginx uses port 8443", "source": "agent"},
        ]

        def fake_req(key, method, path, body=None, params=None, base=RT.BASE):
            if path == "/constitution/status":
                return {"installed": True, "installed_by": "u_t142"}
            if path == "/search":
                return {"results": fake_hits}
            if path == "/api/cubes/search":
                return {"results": [{"cube_id": "c_1", "essence": "check ports", "trust": "trusted"}]}
            if path == "/session/bootstrap":
                return {"continuity": {"raw": ""}}
            if path == "/remember":
                qres = AM.queue_turn(
                    mem_dir, "u_t142", f"u_t142::remember_{len(os.listdir(mem_dir)) + 10}",
                    (body or {}).get("query") or "", (body or {}).get("response") or "",
                    msg_ref=(body or {}).get("msg_ref") or "",
                    chain_id=(body or {}).get("chain_id") or "",
                    actor_id=(body or {}).get("agent_token") or "",
                    used_ids=(body or {}).get("used_ids") or "",
                    note=(body or {}).get("note") or "",
                )
                return {
                    "status": "ok",
                    "saved": [qres["event_id"]],
                    "event_id": qres["event_id"],
                    "updated": qres["updated"],
                }
            return {"ok": True}

        with mock.patch.object(RT, "DB", rest_db), \
             mock.patch.object(RT, "SEAL_CTR_DB", seal_db), \
             mock.patch.object(RT, "COMPACT_DB", pack_db, create=True), \
             mock.patch.object(RT, "_seal_key", return_value=b"test-secret-key-t142"), \
             mock.patch.object(RT, "_req", side_effect=fake_req), \
             mock.patch.object(RT, "_turn_hits", return_value=("nginx port", fake_hits)), \
             mock.patch.object(RT, "_board_paint", side_effect=lambda res, *a, **kw: {**res, "board": {"lines": ["[T1] board task"]}}), \
             mock.patch.object(RT, "_prof_rel", return_value={"profile": ["[prof:p1] concise"], "profile_digest": "digest"}), \
             mock.patch.dict(os.environ, {"SKV_TURN_PACK_DB": pack_db}):

            # 1) 1st turn (no answer/draft, no recap) -> FULL context preserved
            first = RT.turn("sk_test", "What port does nginx use?", session_id="s_t142")
            self.assertEqual(first.get("mode"), "context")
            self.assertIn("facts", first)
            self.assertIn("self_check", first)
            self.assertIn("board", first)

            # 2) Single-call recap turn (recap provided, NO answer/draft) -> FULL context preserved
            recap_turn = RT.turn(
                "sk_test",
                "Next question about nginx",
                recap=[{"ref": "t1u", "user": "prev q", "answer": "prev a"}],
                msg_ref="t2u",
                session_id="s_t142",
            )
            self.assertEqual(recap_turn.get("mode"), "context")
            self.assertIn("facts", recap_turn)
            self.assertIn("self_check", recap_turn)
            self.assertIn("board", recap_turn)

            # 3) 2nd turn (answer provided) -> lightweight response
            second = RT.turn(
                "sk_test",
                "What port does nginx use?",
                answer="Nginx uses port 8443.",
                msg_ref="t2u",
                session_id="s_t142",
            )
            self.assertEqual(second.get("verdict"), "pass")
            self.assertTrue(second.get("saved"))
            self.assertTrue(second.get("seal"))
            self.assertTrue(second.get("event_id"))
            # duty_now omits empty duties; when no duty is open, duties should not be bloated
            self.assertNotIn("duties", second)
            self.assertIn("server_time", second)
            self.assertIs(second.get("updated"), False)
            for heavy_k in L.SECOND_TURN_STRIP_KEYS:
                self.assertNotIn(heavy_k, second, f"2nd turn leaked heavy key {heavy_k!r}")


class TestPartB1AnswerCheck(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.uid = "u_anscheck"
        self.db_path = os.path.join(self.tmp.name, self.uid + ".db")
        AM.queue_turn(
            self.tmp.name, self.uid, f"{self.uid}::remember_1",
            "Where is Prometheus running?",
            "Prometheus runs on port 9090 behind Cloudflare tunnel.",
            time_str="2026-12-10 12:00",
        )
        AM.queue_turn(
            self.tmp.name, self.uid, f"{self.uid}::remember_2",
            "How is Redis configured?",
            "Redis uses AOF persistence on port 6379.",
            time_str="2026-12-11 14:00",
        )
        AM.queue_turn(
            self.tmp.name, self.uid, f"{self.uid}::remember_3",
            "Tell me about Graphify",
            "Graphify builds AST graph in /root/tools/graphify.",
            time_str="2026-12-12 16:00",
        )
        AM.queue_turn(
            self.tmp.name, self.uid, f"{self.uid}::remember_4",
            "Another Prometheus alert note",
            "Prometheus alertmanager sends alerts to Telegram.",
            time_str="2026-12-13 18:00",
        )

    def tearDown(self):
        self.tmp.cleanup()

    def test_answer_check_returns_hits_only_for_new_entities_capped_at_3(self):
        # Answer introduces new entities (Prometheus, Redis, Graphify) not in user_message
        hits = L.compute_answer_check(
            user=self.uid,
            user_message="Summarize our monitoring setup",
            answer="We monitor with Prometheus, cache in Redis, and map code with Graphify.",
            own_event_id=f"{self.uid}::remember_999",
            db_path=self.db_path,
        )
        self.assertGreaterEqual(len(hits), 1)
        self.assertLessEqual(len(hits), 3)
        for h in hits:
            self.assertEqual(set(h.keys()), {"ev", "time", "fact"})
            self.assertNotEqual(h["ev"], "remember_999")

    def test_answer_check_omitted_when_no_new_entities_or_no_hits(self):
        # Case 1: All distinctive terms were already in user_message
        resp1 = {"verdict": "pass", "saved": True, "facts": [{"ev": "e1", "fact": "x"}]}
        out1 = L.shape_second_turn(
            resp1,
            user=self.uid,
            user_message="Check Prometheus and Redis",
            answer="Checked Prometheus and Redis, done.",
            db_path=self.db_path,
        )
        self.assertNotIn("answer_check", out1)

        # Case 2: New entity exists in answer, but has 0 matches in memory
        resp2 = {"verdict": "pass", "saved": True}
        out2 = L.shape_second_turn(
            resp2,
            user=self.uid,
            user_message="Any updates?",
            answer="We deployed QuantumFluxCapacitor99 successfully.",
            db_path=self.db_path,
        )
        self.assertNotIn("answer_check", out2)


class TestPartB2MsgRefUpsert(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.uid = "u_upsert"
        self.db_path = os.path.join(self.tmp.name, self.uid + ".db")

    def tearDown(self):
        self.tmp.cleanup()

    def _row_count(self):
        with sqlite3.connect(self.db_path) as conn:
            return conn.execute("SELECT COUNT(*) FROM event_metadata").fetchone()[0]

    def _fetch_event(self, event_id):
        with sqlite3.connect(self.db_path) as conn:
            return conn.execute(
                "SELECT rowid, event_id, raw_dialogue, used_ids, turn_note FROM event_metadata WHERE event_id=?",
                (event_id,),
            ).fetchone()

    def test_queue_turn_upsert_overwrites_in_place_by_msg_ref(self):
        r1 = AM.queue_turn(
            self.tmp.name, self.uid, f"{self.uid}::remember_1001",
            "What is the deploy plan?",
            "Initial draft answer v1.",
            msg_ref="t42u",
            chain_id="chain_main",
            actor_id="agent_a",
            used_ids="m1",
            note="wip T42",
        )
        self.assertFalse(r1["updated"])
        eid1 = r1["event_id"]
        self.assertEqual(self._row_count(), 1)
        row1 = self._fetch_event(eid1)
        rowid1 = row1[0]
        self.assertIn("Initial draft answer v1.", row1[2])

        # Second call with SAME msg_ref + chain_id + actor_id -> overwrites in place!
        r2 = AM.queue_turn(
            self.tmp.name, self.uid, f"{self.uid}::remember_2002",
            "What is the deploy plan?",
            "Revised final answer v2 with Kubernetes rollout.",
            msg_ref="t42u",
            chain_id="chain_main",
            actor_id="agent_a",
            used_ids="m1,m2",
            note="done T42: rollout complete",
        )
        self.assertTrue(r2["updated"])
        self.assertEqual(r2["event_id"], eid1)
        self.assertEqual(self._row_count(), 1)
        row2 = self._fetch_event(eid1)
        self.assertEqual(row2[0], rowid1, "rowid must remain identical on in-place upsert")
        self.assertIn("Revised final answer v2 with Kubernetes rollout.", row2[2])
        self.assertNotIn("Initial draft answer v1.", row2[2])
        self.assertEqual(row2[3], "m1,m2")
        self.assertEqual(row2[4], "done T42: rollout complete")

        # Verify FTS index was updated in place (new term matches, old term does not)
        with sqlite3.connect(self.db_path) as conn:
            fts_new = conn.execute("SELECT event_id FROM events_fts WHERE events_fts MATCH '\"Kubernetes\"'").fetchall()
            fts_old = conn.execute("SELECT event_id FROM events_fts WHERE events_fts MATCH '\"Initial\"'").fetchall()
        self.assertEqual([x[0] for x in fts_new], [eid1])
        self.assertEqual(fts_old, [])

        # Different chain_id or empty msg_ref -> inserts a new row with updated=False
        r3 = AM.queue_turn(
            self.tmp.name, self.uid, f"{self.uid}::remember_3003",
            "What is the deploy plan?",
            "Different chain answer.",
            msg_ref="t42u",
            chain_id="chain_other",
            actor_id="agent_a",
        )
        self.assertFalse(r3["updated"])
        self.assertNotEqual(r3["event_id"], eid1)
        self.assertEqual(self._row_count(), 2)

        r4 = AM.queue_turn(
            self.tmp.name, self.uid, f"{self.uid}::remember_4004",
            "No msg_ref turn",
            "Empty ref answer.",
            msg_ref="",
        )
        self.assertFalse(r4["updated"])
        self.assertEqual(self._row_count(), 3)

    def test_rest_turn_twice_same_msg_ref_returns_updated_true_and_fresh_seal(self):
        rest_db = os.path.join(self.tmp.name, "rest_turn.db")
        seal_db = os.path.join(self.tmp.name, "seal_ctr.db")
        pack_db = os.path.join(self.tmp.name, "pack.db")
        seq = [100]

        def fake_req(key, method, path, body=None, params=None, base=RT.BASE):
            if path == "/constitution/status":
                return {"installed": True, "installed_by": self.uid}
            if path == "/search":
                return {"results": []}
            if path == "/api/cubes/search":
                return {"results": []}
            if path == "/session/bootstrap":
                return {"continuity": {"raw": ""}}
            if path == "/remember":
                seq[0] += 1
                qres = AM.queue_turn(
                    self.tmp.name, self.uid, f"{self.uid}::remember_{seq[0]}",
                    (body or {}).get("query") or "", (body or {}).get("response") or "",
                    msg_ref=(body or {}).get("msg_ref") or "",
                    chain_id=(body or {}).get("chain_id") or "",
                    actor_id=(body or {}).get("agent_token") or "",
                    used_ids=(body or {}).get("used_ids") or "",
                    note=(body or {}).get("note") or "",
                )
                return {
                    "status": "ok",
                    "saved": [qres["event_id"]],
                    "event_id": qres["event_id"],
                    "updated": qres["updated"],
                }
            return {"ok": True}

        with mock.patch.object(RT, "DB", rest_db), \
             mock.patch.object(RT, "SEAL_CTR_DB", seal_db), \
             mock.patch.object(RT, "COMPACT_DB", pack_db, create=True), \
             mock.patch.object(RT, "_seal_key", return_value=b"test-secret-key-upsert"), \
             mock.patch.object(RT, "_req", side_effect=fake_req), \
             mock.patch.object(RT, "_turn_hits", return_value=("", [])), \
             mock.patch.object(RT, "_board_paint", side_effect=lambda res, *a, **kw: res), \
             mock.patch.dict(os.environ, {"SKV_TURN_PACK_DB": pack_db}):

            res1 = RT.turn(
                "sk_test",
                "Confirm the release tag",
                answer="Draft release tag is v1.0.",
                msg_ref="t77u",
                session_id="s_up",
            )
            self.assertTrue(res1["saved"])
            self.assertIs(res1["updated"], False)
            self.assertEqual(self._row_count(), 1)
            eid1 = res1["event_id"]
            seal1 = res1["seal"]

            res2 = RT.turn(
                "sk_test",
                "Confirm the release tag",
                answer="Final release tag is v1.1-hotfix.",
                msg_ref="t77u",
                session_id="s_up",
            )
            self.assertTrue(res2["saved"])
            self.assertIs(res2["updated"], True)
            self.assertEqual(res2["event_id"], eid1)
            self.assertEqual(self._row_count(), 1)
            self.assertTrue(res2["seal"])
            self.assertNotEqual(res2["seal"], seal1, "updated answer must produce a fresh seal code")

            stored = self._fetch_event(eid1)
            self.assertIn("Final release tag is v1.1-hotfix.", stored[2])
            self.assertNotIn("Draft release tag is v1.0.", stored[2])


class TestT142PolishLiveFixes(unittest.TestCase):
    """T142 live-production polish:
    1) answer_check prioritizes TTL notes > fresh L1s > recent facts (skipping expired TTL notes).
    2) MCP 2nd turn strips duplicate facts before _dumps and preserves answer_check.
    3) No immediate 15-turn summary_due dump on 2nd turn when L1 was just accepted on 1st turn of same msg_ref.
    """

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = os.path.join(self.tmp.name, "polish_user.db")
        AM.ensure_user_db("polish_user", base_dir=self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def test_answer_check_prioritizes_ttl_notes_then_fresh_l1_then_recent_facts(self):
        from app import board, shelves
        old_base = shelves.BASE_DIR
        shelves.BASE_DIR = self.tmp.name
        shelves._ready.clear()
        try:
            # Seed active unexpired TTL note + expired TTL note on ZetaRouter99
            board.act(
                "polish_user", "", "add",
                "ZetaRouter99 failover IP is 10.77.0.9 until maintenance ends",
                "note", "ZetaRouter99 TTL",
                ttl="24h",
            )
            c = sqlite3.connect(self.db_path)
            try:
                c.execute(
                    "INSERT INTO board_items (item_id, kind, title, body, status, updated_at, removed, important, pinned, expires_at, project, chain_id) "
                    "VALUES (?, 'note', ?, ?, 'todo', '2026-12-01T00:00:00Z', 0, 0, 0, '2020-01-01T00:00:00Z', 'skv', '')",
                    ("N_EXP", "ZetaRouter99 expired", "ZetaRouter99 old expired note"),
                )
                c.execute(
                    "INSERT INTO summary_l1 (session_id, user_id, topic, summary_text, summary_json, message_count, created_at) "
                    "VALUES ('s1', 'polish_user', 'ZetaRouter99', 'Fresh L1: ZetaRouter99 firmware upgraded to v4.2', '{}', 10, '2026-12-20 20:00:00')"
                )
                c.commit()
            finally:
                c.close()

            AM.queue_turn(
                self.tmp.name, "polish_user", "polish_user::ev_fact_1",
                "ZetaRouter99 status?", "ZetaRouter99 port 8443 active.",
            )
            AM.queue_turn(
                self.tmp.name, "polish_user", "polish_user::ev_fact_2",
                "ZetaRouter99 logs?", "ZetaRouter99 rotated logs.",
            )

            hits = L.compute_answer_check(
                user="polish_user",
                user_message="Check the gateway",
                answer="Traffic now routes through ZetaRouter99.",
                own_event_id="polish_user::ev_own",
                limit=3,
                db_path=self.db_path,
            )
            self.assertEqual(len(hits), 3)
            self.assertTrue(hits[0]["fact"].startswith("[ttl_note] "), hits[0])
            self.assertNotEqual(hits[0]["ev"], "N_EXP")
            self.assertTrue(hits[1]["fact"].startswith("[L1] "), hits[1])
            self.assertIn(hits[2]["ev"], ("ev_fact_1", "ev_fact_2"))
        finally:
            shelves.BASE_DIR = old_base
            shelves._ready.clear()

    def test_mcp_t84_pack_and_second_turn_strip_facts_and_keep_answer_check(self):
        import json
        mcp_dir = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "mcp"))
        if mcp_dir not in sys.path:
            sys.path.insert(0, mcp_dir)
        import mcp_skv

        AM.queue_turn(
            self.tmp.name, "polish_user", "polish_user::ev_ac_1",
            "OrionGateway config?", "OrionGateway uses TLS 1.3 on port 9443.",
        )

        # Build a bulky 2nd-turn payload with 12 duplicate facts (>9000 chars if unstripped)
        big_facts = [
            {"ev": f"ev_old_{i}", "time": "2026-12-20", "fact": f"Duplicate old memory #{i} " + ("x" * 700)}
            for i in range(12)
        ]
        raw_in = json.dumps({
            "verdict": "pass",
            "saved": True,
            "updated": True,
            "event_id": "polish_user::ev_now",
            "seal": "🔐 SKV | #501·abcd | [READ ✓] [VERIFY ✓] [CORRECT ✓] [OUTPUT ✓]",
            "facts": big_facts,
            "memory": {"hits": [{"ev": "ev_old_0", "text": "dup"}]},
            "board": {"project": "skv", "lines": ["T1"]},
            "profile": [{"id": "p1", "text": "rule"}],
        }, ensure_ascii=False)

        pack_db = os.path.join(self.tmp.name, "mcp_pack.db")
        with mock.patch.dict(os.environ, {"SKV_TURN_PACK_DB": pack_db, "SKV_METADATA_DIR": self.tmp.name}), \
             mock.patch.object(mcp_skv, "_caller_id", return_value="polish_user"), \
             mock.patch.object(mcp_skv, "_ctx_attach", side_effect=lambda o, *a, **kw: o.update({"facts": big_facts, "memory": {"hits": [{"ev": "ev_old_0"}]}})):
            packed_str = mcp_skv._t84_pack(
                raw_in, "Check gateway", "s_mcp", "", "", "", "", False, "", "",
                msg_ref="t3091u", answer="Updated OrionGateway certificate.",
            )
            # Must remain valid JSON (not truncated by RESP_LIMIT) and have facts/memory stripped
            parsed = json.loads(packed_str)
            for k in ("facts", "memory", "board", "profile"):
                self.assertNotIn(k, parsed, f"{k} leaked from _t84_pack on 2nd turn")

            # Now run shape_second_turn as MCP wrapper does and verify facts & answer_check are both omitted on 2nd turn
            shaped = L.shape_second_turn(
                parsed,
                user="polish_user",
                user_message="Check gateway",
                answer="Updated OrionGateway certificate.",
                own_event_id="polish_user::ev_now",
                db_path=self.db_path,
            )
            final_str = mcp_skv._dumps(shaped)
            final_obj = json.loads(final_str)
            self.assertNotIn("facts", final_obj)
            self.assertNotIn("answer_check", final_obj)
            self.assertNotIn("review_needed", final_obj)

    def test_no_immediate_summary_due_dump_on_second_turn_after_l1_on_same_msg_ref(self):
        from app.turn_pack import core as tp_core
        pack_db = os.path.join(self.tmp.name, "tp_l1_same_msg.db")

        # 1st turn of msg_ref="t3091u": L1 summary submitted & accepted (no answer yet)
        r1 = {
            "mode": "context",
            "verdict": "pass",
            "saved": False,
            "_summary_posted": True,
            "l1_closed": True,
            "facts": [],
            "duties": [],
        }
        tp_core.finish(r1, {
            "db": pack_db,
            "user": "u_l1_same",
            "session": "s_l1_same",
            "message": "Ship the hotfix",
            "msg_ref": "t3091u",
            "l1_just_saved": True,
            "l1_summary": "Covered previous 15 turns.",
            "answer": "",
        })

        # 2nd turn of SAME msg_ref="t3091u" (with answer): backend tries to dump next 15-turn backlog
        backlog_pkg = {
            "l1": "Summarize next 15 turns",
            "l1_source_event_ids": [f"ev_{i}" for i in range(15)],
        }
        r2 = {
            "verdict": "pass",
            "saved": True,
            "event_id": "u_l1_same::ev_now",
            "seal": "🔐 SKV | #12·aaaa | [READ ✓] [VERIFY ✓] [CORRECT ✓] [OUTPUT ✓]",
            "summary_due": dict(backlog_pkg),
            "duties": [{"id": "l1_overdue", "text": "Summarize next 15 turns"}],
            "facts": [],
        }
        tp_core.finish(r2, {
            "db": pack_db,
            "user": "u_l1_same",
            "session": "s_l1_same",
            "message": "Ship the hotfix",
            "msg_ref": "t3091u",
            "answer": "Hotfix shipped cleanly.",
        })
        self.assertNotIn("summary_due", r2, "2nd turn of same msg_ref must not dump next summary_due right after L1")
        for d in (r2.get("duties") or []):
            self.assertFalse(L._is_summary_duty(d), f"summary duty leaked on 2nd turn: {d}")

        # Next user message (msg_ref="t3092u"): backlog batch MUST arrive normally
        r3 = {
            "mode": "context",
            "verdict": "pass",
            "saved": False,
            "summary_due": dict(backlog_pkg),
            "duties": [],
            "facts": [],
        }
        tp_core.finish(r3, {
            "db": pack_db,
            "user": "u_l1_same",
            "session": "s_l1_same",
            "message": "Now check metrics",
            "msg_ref": "t3092u",
            "answer": "",
        })
        self.assertIn("summary_due", r3, "next user message must receive the queued summary_due backlog")


if __name__ == "__main__":
    unittest.main()
