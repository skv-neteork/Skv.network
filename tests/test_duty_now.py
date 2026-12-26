"""One duty per turn, and a context gate from the fourth miss. No server draft."""
import json
import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

import app.duty_now as D


def _resp():
    return {
        "saved": True,
        "seal": "#001",
        "facts": [
            {"fact": "an old fact about the work", "ev": "e1"},
            {"kind": "prohibition", "fact": "never share secrets"},
        ],
        "cubes": [{"cube_id": "cube_abcdef1234", "essence": "how to ship"}],
        "duties": [{"id": "extra", "do": "something else"}],
        "summary_due": {"l2": "send the summary", "l1_source_event_ids": ["e1", "e2"]},
        "summary_build": {
            "level": 2, "ok": False, "marks": [">>> exact mark"],
            "missing": [">>> exact mark"], "source_event_ids": ["e1"],
        },
        "profile_duties": [],
        "profile_check": {"note": "stale"},
    }


class DutyNow(unittest.TestCase):
    def tearDown(self):
        D._REQ.set(None)
        D._STITCHED.set(None)
        D._RATE_NUDGED.set(None)

    def test_stitch_only_the_text_the_agent_sent(self):
        self.assertEqual(D.stitch_marks("hello", [">>> exact mark"]), "hello\n>>> exact mark")
        self.assertEqual(D.stitch_marks("hello\n>>> exact mark", [">>> exact mark"]), "hello\n>>> exact mark")
        tok = D.set_request(l2_edit="my own summary")
        try:
            old = D.marks_for
            D.marks_for = lambda user, ids: [">>> exact mark"]
            empty, body = D.prepare_summaries("u", "", "", ["e1"])
            self.assertEqual(empty, "")
            self.assertIn("my own summary", body)
            self.assertIn(">>> exact mark", body)
        finally:
            D.marks_for = old
            D.reset_request(tok)

    def test_gate_starts_on_the_fourth_miss_and_keeps_seal(self):
        state = {}
        for n in range(3):
            out = D.apply(_resp(), {"state": state, "message": "continue"})
            self.assertNotIn("context_gate", out, n)
            self.assertEqual(len(out["facts"]), 2)
            self.assertNotIn("duties", out)
            self.assertNotIn("summary_due", out)
            self.assertNotIn("summary_build", out)
            self.assertEqual(out["duty_now"]["kind"], "l2")
        out = D.apply(_resp(), {"state": state, "message": "continue"})
        self.assertEqual(out["context_gate"], "GATED")
        self.assertEqual(out["facts"], [{"kind": "prohibition", "fact": "never share secrets"}])
        self.assertEqual(out["cubes"], [])
        self.assertTrue(out["saved"])
        self.assertEqual(out["seal"], "#001")
        self.assertGreaterEqual(out["duty_now"]["reminded"], D.GATE_AT)

    def test_rejected_does_not_gate_and_names_the_missing_mark(self):
        state = {}
        tok = D.set_request(l2_edit="too short")
        try:
            for _ in range(4):
                out = D.apply(_resp(), {"state": state, "message": "continue"})
                self.assertEqual(out["duty_result"]["status"], "REJECTED")
                self.assertEqual(out["duty_result"]["missing"][0]["exact"], ">>> exact mark")
                self.assertNotIn("context_gate", out)
                self.assertEqual(len(out["facts"]), 2)
        finally:
            D.reset_request(tok)

    def test_same_call_accept_lifts_the_gate(self):
        state = {"miss": {"l2": 5}, "turn": 5, "urgent_turn": 0, "gate_kind": "l2"}
        body = _resp()
        body["summary_build"] = {"level": 2, "ok": True, "marks": [">>> exact mark"]}
        tok = D.set_request(l2_edit="this is my own summary and it is long enough")
        try:
            out = D.apply(body, {"state": state, "message": "continue"})
        finally:
            D.reset_request(tok)
        self.assertEqual(out["duty_result"]["status"], "ACCEPTED")
        self.assertNotIn("context_gate", out)
        self.assertEqual(len(out["facts"]), 2)
        self.assertEqual(out["duty_now"]["id"], "extra")
        self.assertNotEqual(out["duty_now"]["kind"], "l2")

    def test_urgent_once_per_ten_and_stop_passes(self):
        state = {"miss": {"l2": 4}, "turn": 4, "urgent_turn": 0, "gate_kind": "l2"}
        tok = D.set_request(urgent_context="1")
        try:
            out = D.apply(_resp(), {"state": state, "message": "need the facts"})
            self.assertEqual(out.get("urgent_context"), "used")
            self.assertNotIn("context_gate", out)
            self.assertEqual(len(out["facts"]), 2)
            out = D.apply(_resp(), {"state": state, "message": "need the facts"})
            self.assertEqual(out.get("urgent_context"), "spent")
            self.assertEqual(out["context_gate"], "GATED")
        finally:
            D.reset_request(tok)
        stopped = D.apply(_resp(), {"state": state, "message": "стоп"})
        self.assertNotIn("context_gate", stopped)
        self.assertEqual(len(stopped["facts"]), 2)

    def test_one_duty_and_vote_and_author_cube(self):
        body = _resp()
        body["profile_duties"] = [{"id": "pd_1", "do": "confirm the row", "ids": ["prof:p_1"]}]
        out = D.apply(body, {"state": {}, "message": "hi"})
        self.assertEqual(out["duty_now"]["kind"], "l2")
        self.assertGreaterEqual(out["duty_now"]["queued"], 1)
        vote = D.apply({"cube": {"cube_id": "cube_abcdef1234"}, "saved": True}, {"state": {}, "message": "hi"})
        self.assertEqual(vote["duty_now"]["kind"], "vote")
        self.assertEqual(vote["duty_now"]["draft"]["cube_id"], "cube_abcdef1234")
        cube = D.apply(
            {"duties": [{"id": "cube_harvest", "do": "publish a cube"}], "saved": True},
            {"state": {}, "message": "hi"},
        )
        self.assertEqual(cube["duty_now"]["kind"], "cube")
        self.assertTrue(str(cube["duty_now"]["draft"]["author_cube"]).startswith("cube_"))
        self.assertNotIn("l2_ok", json.dumps(cube["duty_now"]))

    def test_duty_ack_and_unsealed(self):
        tok = D.set_request(duty_ack="l2")
        try:
            out = D.apply(_resp(), {"state": {}, "message": "hi"})
            self.assertEqual(out["duty_result"]["status"], "REJECTED")
            self.assertEqual(out["duty_result"]["missing"][0]["field"], "text")
        finally:
            D.reset_request(tok)
        tok = D.set_request(unsealed_ack="all")
        try:
            out = D.apply(
                {"duties": [{"id": "missed_turns", "n": 3, "do": "send recap"}], "saved": True, "facts": [{"fact": "x"}]},
                {"state": {}, "message": "hi"},
            )
        finally:
            D.reset_request(tok)
        self.assertEqual(out["duty_result"]["status"], "ACCEPTED")
        self.assertNotIn("duty_now", out)
        tok = D.set_request(duty_ack="cube")
        try:
            denied = D.apply(
                {"duties": [{"id": "cube_harvest", "do": "publish a cube"}], "saved": True},
                {"state": {}, "message": "hi"},
            )
            self.assertEqual(denied["duty_result"]["status"], "REJECTED")
        finally:
            D.reset_request(tok)
        tok = D.set_request(duty_ack="cube", duty_reason="nothing to publish")
        try:
            ok = D.apply(
                {"duties": [{"id": "cube_harvest", "do": "publish a cube"}], "saved": True},
                {"state": {}, "message": "hi"},
            )
            self.assertEqual(ok["duty_result"]["status"], "ACCEPTED")
        finally:
            D.reset_request(tok)

    def test_verbose_keeps_the_old_blocks_and_401_is_untouched(self):
        out = D.apply(_resp(), {"state": {}, "message": "hi", "verbose": True})
        self.assertIn("duties", out)
        self.assertIn("duty_now", out)
        raw = {"status": 401, "error": "no", "duties": [{"id": "x"}]}
        self.assertEqual(D.apply(raw, {"state": {}}), raw)

    def test_l1_summary_closes_and_ok_without_text_is_rejected(self):
        body = _resp()
        body["summary_due"] = {"l1": "write the stages"}
        body["summary_build"] = {"level": 1, "ok": True, "marks": []}
        tok = D.set_request(l1_summary="stage one then stage two in my own words")
        try:
            out = D.apply(body, {"state": {}})
            self.assertEqual(out["duty_result"]["status"], "ACCEPTED")
            self.assertEqual(out["duty_result"]["id"], "l1")
        finally:
            D.reset_request(tok)
        state = {}
        tok = D.set_request(l2_ok=True)
        try:
            for _ in range(4):
                out = D.apply(_resp(), {"state": state, "message": "continue"})
                self.assertEqual(out["duty_result"]["status"], "REJECTED")
                self.assertEqual(out["duty_result"]["missing"][0]["field"], "l2_edit")
                self.assertNotIn("context_gate", out)
        finally:
            D.reset_request(tok)

    def test_gate_hides_the_memory_block(self):
        state = {"miss": {"l2": 3}, "turn": 3, "urgent_turn": 0, "gate_kind": "l2"}
        body = _resp()
        body["ctx"] = {"events": ["old day"], "note": "never leak the vault"}
        body["recall"] = ["yesterday"]
        body["cube_picks"] = [{"id": "cube_x"}]
        out = D.apply(body, {"state": state, "message": "continue"})
        self.assertEqual(out["context_gate"], "GATED")
        self.assertEqual(out["recall"], [])
        self.assertEqual(out["cube_picks"], [])
        self.assertNotIn("events", out["ctx"])
        self.assertIn("never leak the vault", out["ctx"]["note"])

    def test_empty_source_ids_use_the_frozen_set(self):
        import tempfile
        from app.turn_pack import _l1_freeze_save
        tmp = tempfile.mktemp(suffix=".db")
        _l1_freeze_save(tmp, "user-a", "s", ["ev9"])
        tok = D.set_request(l2_edit="agent text that is real")
        seen = {}
        old = D.marks_for
        try:
            def fake(user, ids):
                seen["ids"] = list(ids) if not isinstance(ids, str) else ids
                return [">>> frozen mark"]
            D.marks_for = fake
            _empty, body = D.prepare_summaries("user-a", "", "", None, session="s", db=tmp)
            self.assertIn("ev9", seen["ids"])
            self.assertIn(">>> frozen mark", body)
        finally:
            D.marks_for = old
            D.reset_request(tok)
            if os.path.exists(tmp):
                os.remove(tmp)

    def test_duplicate_blocks_shrink(self):
        fat = _resp()
        fat["profile_duties"] = [{"id": "pd_1", "kind": "profile_unconfirmed", "do": "confirm " * 40, "ids": ["prof:p_1"]}]
        fat["profile_check"] = {"note": "x" * 400}
        before = len(json.dumps(fat, ensure_ascii=False))
        out = D.apply(json.loads(json.dumps(fat)), {"state": {}, "message": "hi"})
        after = len(json.dumps(out, ensure_ascii=False))
        self.assertLess(after, before)
        self.assertIn("duty_now", out)

    def test_finish_rate_hint_across_http_and_shared_db(self):
        import sqlite3
        import tempfile
        from app import cubes_v2 as cv2

        fd, shared = tempfile.mkstemp(suffix=".db")
        os.close(fd)
        uid = "rate-user@example.invalid"
        try:
            c = sqlite3.connect(shared)
            c.execute("CREATE TABLE cubes_new (cube_id TEXT PRIMARY KEY, created_by TEXT, essence TEXT, status TEXT)")
            cv2.ensure(c)
            c.execute(
                "INSERT INTO cubes_new (cube_id, created_by, essence, status) VALUES (?,?,?,?)",
                ("cube_aa11bb22cc33", "other@example.invalid", "tip", "community"),
            )
            cv2.mark_used(c, uid, "cube_aa11bb22cc33", 1)
            hints = cv2.duty_hints(c, uid)
            self.assertTrue(any(h.startswith("• RATE:") for h in hints))
            just = list(cv2.take_rate_just())
            self.assertEqual(just, ["cube_aa11bb22cc33"])
            # ContextVar is now empty, simulating a separate HTTP/MCP process.
            self.assertEqual(cv2._RATE_JUST.get(), ())
            c.commit()
            c.close()

            # Higher-priority L1 wins duty_now -> finish_rate_hint must un-nudge in SHARED_DB.
            resp = {
                "saved": True,
                "summary_due": {"l1": "write L1", "l1_source_event_ids": ["remember_1"]},
                "duties": ["• RATE: new cubes cube_aa11bb22cc33 were opened/used by you."],
                "rate_nudged_now": just,
            }
            out = D.apply(resp, {"user": uid, "shared_db": shared, "state": {}})
            self.assertEqual(out["duty_now"]["kind"], "l1")
            self.assertNotIn("rate_nudged_now", out)

            c = sqlite3.connect(shared)
            self.assertEqual(cv2._state(c, uid)["rate_nudged"], [])
            cv2.on_remember(c, uid, 2, turn=True)
            self.assertEqual(cv2._state(c, uid).get("rate_ignored") or [], [])
            # Next turn with no L1: RATE is offered again and kept when vote is chosen.
            hints2 = cv2.duty_hints(c, uid)
            self.assertTrue(any(h.startswith("• RATE:") for h in hints2))
            just2 = list(cv2.take_rate_just())
            c.commit()
            c.close()

            vote_resp = {
                "saved": True,
                "duties": ["• RATE: new cubes cube_aa11bb22cc33 were opened/used by you."],
                "rate_nudged_now": just2,
            }
            out2 = D.apply(vote_resp, {"user": uid, "shared_db": shared, "state": {}})
            self.assertEqual(out2["duty_now"]["kind"], "vote")
            c = sqlite3.connect(shared)
            self.assertIn("cube_aa11bb22cc33", cv2._state(c, uid)["rate_nudged"])
            c.close()
        finally:
            if os.path.exists(shared):
                os.remove(shared)

    def test_duty_ack_closes_cube_harvest_and_aliases(self):
        import sqlite3
        from app import cubes_v2 as cv2
        from app.room import skills_harvest as sh
        from app.room.schema import ensure as room_ensure

        self.assertEqual(D.ack_to_duty("cube_harvest", "nothing reusable"), "cube_harvest")
        self.assertEqual(D.ack_to_duty("cube:cube_harvest", "nothing reusable"), "cube_harvest")
        self.assertEqual(D.ack_to_duty("skills_none", "nothing reusable"), "skills_none")
        self.assertEqual(D.ack_to_duty("cube", "nothing reusable"), "cube_nothing")
        self.assertEqual(D.ack_to_duty("cube_harvest", "no"), "")

        tok = D.set_request(duty_ack="cube_harvest", duty_reason="no")
        try:
            bad = D.apply({"duties": [sh.duty_item("DUTY cube_harvest")], "saved": True}, {"state": {}})
            self.assertEqual(bad["duty_result"]["status"], "REJECTED")
        finally:
            D.reset_request(tok)

        tok = D.set_request(duty_ack="cube_harvest", duty_reason="nothing reusable yet")
        try:
            good = D.apply({"duties": [sh.duty_item("DUTY cube_harvest")], "saved": True}, {"state": {}})
            self.assertEqual(good["duty_result"]["status"], "ACCEPTED")
            self.assertNotIn("duty_now", good)
        finally:
            D.reset_request(tok)

        conn = sqlite3.connect(":memory:")
        room_ensure(conn)
        t0 = 1_800_000_000.0
        self.assertIn("DUTY cube_harvest", sh.turn_note(conn, "k1", "a1", duty="", now=t0))
        self.assertEqual(sh.turn_note(conn, "k1", "a1", duty="cube_nothing", duty_reason="", now=t0 + 10), "")
        self.assertEqual(sh._row(conn, "k1", "a1")[3], "")
        self.assertEqual(sh.turn_note(conn, "k1", "a1", duty="cube_nothing", duty_reason="no", now=t0 + 11), "")
        self.assertEqual(sh._row(conn, "k1", "a1")[3], "")
        self.assertEqual(
            sh.turn_note(conn, "k1", "a1", duty=D.ack_to_duty("cube", "nothing to publish"), duty_reason="nothing to publish", now=t0 + 12),
            "",
        )
        self.assertEqual(sh._row(conn, "k1", "a1")[3], "cube_nothing")
        self.assertIn("DUTY cube_harvest", sh.turn_note(conn, "k1", "a2", duty="", now=t0))
        self.assertEqual(sh.turn_note(conn, "k1", "a2", duty=D.ack_to_duty("cube_harvest", "nothing to publish"), now=t0 + 10), "")
        self.assertEqual(sh._row(conn, "k1", "a2")[3], "cube_harvest")

        conn.execute("CREATE TABLE cubes_new (cube_id TEXT PRIMARY KEY, created_by TEXT, essence TEXT, status TEXT)")
        cv2.ensure(conn)
        cv2.on_remember(conn, "u1", 1, task_done=True, turn=True)
        self.assertEqual(cv2._state(conn, "u1")["pending_cube"], 1)
        cv2.on_remember(conn, "u1", 2, duty="cube_nothing", duty_reason="", turn=True)
        self.assertEqual(cv2._state(conn, "u1")["pending_cube"], 1)
        cv2.on_remember(conn, "u1", 3, duty="cube_nothing", duty_reason="no", turn=True)
        self.assertEqual(cv2._state(conn, "u1")["pending_cube"], 1)
        cv2.on_remember(conn, "u1", 4, duty="cube_nothing", duty_reason="nothing reusable", turn=True)
        self.assertEqual(cv2._state(conn, "u1")["pending_cube"], 0)
        cv2.on_remember(conn, "u2", 1, task_done=True, turn=True)
        self.assertEqual(cv2._state(conn, "u2")["pending_cube"], 1)
        cv2.on_remember(conn, "u2", 2, duty="cube_harvest", duty_reason="", turn=True)
        self.assertEqual(cv2._state(conn, "u2")["pending_cube"], 0)
        conn.close()

    def test_l2_edit_profile_review_after_third_l2_and_rest_drop(self):
        import shutil
        import sqlite3
        import tempfile
        from app import profile as P
        from app import rest_turn as RT

        tmp = tempfile.mkdtemp()
        prof_path = os.path.join(tmp, "prof.db")
        flags_path = os.path.join(tmp, "flags.db")
        old_shared = P.SHARED_DB
        old_prof_db = P._db
        old_req = RT._req
        old_db = RT._db
        old_rt_db = RT.DB
        old_compact = RT.COMPACT_DB
        old_seal_log = RT.SEAL_LOG
        old_next_seal = RT._next_seal
        old_seal_code = RT.seal_code
        old_board_rel = RT._board_rel
        old_note_board = RT._note_board_task
        old_with_room = RT._with_room
        old_hb = RT._hb if hasattr(RT, "_hb") else None
        old_const_hb = RT._const_heartbeat
        old_decorate = RT._decorate
        old_tp = os.environ.get("SKV_TURN_PACK_DB")
        old_gap = os.environ.get("SKV_SEAL_GAP_DB")
        P.SHARED_DB = flags_path
        RT.DB = os.path.join(tmp, "rt_st.db")
        RT.COMPACT_DB = os.path.join(tmp, "compact.db")
        RT.SEAL_LOG = os.path.join(tmp, "seals.log")
        RT._next_seal = lambda key, user, same=False: 1
        RT.seal_code = lambda user, n, text: "abcd"
        RT._board_rel = lambda *a, **k: {}
        RT._note_board_task = lambda *a, **k: None
        RT._with_room = lambda key, r, *a, **k: r
        RT._const_heartbeat = lambda res, *a, **k: res
        RT._decorate = lambda res, *a, **k: res
        os.environ["SKV_TURN_PACK_DB"] = os.path.join(tmp, "pack.db")
        os.environ["SKV_SEAL_GAP_DB"] = os.path.join(tmp, "gap.db")
        uid = "l2rev_test_isolated"

        def open_prof(_u):
            pc = sqlite3.connect(prof_path)
            pc.row_factory = sqlite3.Row
            P.ensure(pc)
            return pc

        P._db = open_prof
        try:
            P.set_flag(uid, True)
            c = P._db(uid)
            c.execute("CREATE TABLE IF NOT EXISTS event_metadata (event_id TEXT)")
            P._st_set(c, "l2_warned", 4)
            c.commit()
            c.close()

            remembered = []

            def fake_db():
                sc = sqlite3.connect(os.path.join(tmp, "rt_st.db"))
                sc.execute("create table if not exists st(user text primary key, last_user text, saved_t real, eid text, seal int, final text, verdict text)")
                return sc

            def fake_req(key, method, path, body=None, params=None, base=None):
                if path == "/constitution/status":
                    return {"installed_by": uid, "status": 200}
                if path == "/remember":
                    remembered.append(dict(body or {}))
                    return {
                        "status": "ok",
                        "saved": [uid + "::remember_1"],
                        "event_id": uid + "::remember_1",
                        "summary_due": {} if (body or {}).get("l2_map") else {"l2": "L2 due (10)"},
                    }
                return {"results": []}

            RT._req = fake_req
            RT._db = fake_db

            # 1) Single-field l2_edit succeeds even at l2_warned >= 3 when no candidates are open.
            ok_res = RT.turn(
                "sk_test", "hello", "draft reply", search_as="-",
                l2_edit="Headline: stage one completed and stage two verified cleanly.",
            )
            self.assertEqual(ok_res["verdict"], "pass")
            self.assertTrue(remembered[-1].get("l2_map"))
            self.assertEqual(ok_res["duty_result"]["status"], "ACCEPTED")

            # 2) Legacy l2_summary without profile_review is dropped by separable and must report REJECTED, not ACCEPTED.
            dropped = RT.turn(
                "sk_test", "hello again", "second reply", search_as="-",
                l2_summary="Headline: stage one completed and stage two verified cleanly.",
            )
            self.assertEqual(remembered[-1].get("l2_map"), "")
            self.assertEqual(dropped["duty_result"]["status"], "REJECTED")
            self.assertEqual(dropped["duty_result"]["missing"][0]["field"], "profile_review")

            # 3) Open profile_candidate rejects l2_edit cleanly with REJECTED (never ACCEPTED).
            c = P._db(uid)
            c.execute(
                "INSERT INTO profile_duties (id, kind, event_id, signal, status, opened_turn) VALUES (?,?,?,?,?,?)",
                ("pd_open1", "profile_candidate", uid + "::remember_1", "always", "open", 1),
            )
            c.commit()
            c.close()
            blocked = RT.turn(
                "sk_test", "third message", "third reply", search_as="-",
                l2_edit="Headline: stage one completed and stage two verified cleanly.",
            )
            self.assertFalse(blocked["saved"])
            self.assertEqual(blocked["verdict"], "revise")
            self.assertEqual(blocked["duty_result"]["status"], "REJECTED")
            self.assertIn("pd_open1", blocked["duty_result"]["missing"][0]["hint"])
        finally:
            P.SHARED_DB = old_shared
            P._db = old_prof_db
            RT._req = old_req
            RT._db = old_db
            RT.DB = old_rt_db
            RT.COMPACT_DB = old_compact
            RT.SEAL_LOG = old_seal_log
            RT._next_seal = old_next_seal
            RT.seal_code = old_seal_code
            RT._board_rel = old_board_rel
            RT._note_board_task = old_note_board
            RT._with_room = old_with_room
            RT._const_heartbeat = old_const_hb
            RT._decorate = old_decorate
            if old_tp is None:
                os.environ.pop("SKV_TURN_PACK_DB", None)
            else:
                os.environ["SKV_TURN_PACK_DB"] = old_tp
            if old_gap is None:
                os.environ.pop("SKV_SEAL_GAP_DB", None)
            else:
                os.environ["SKV_SEAL_GAP_DB"] = old_gap
            shutil.rmtree(tmp, ignore_errors=True)

    def test_l2_uncovered_window_marks_and_out_of_window_facts_ignored(self):
        import shutil
        import sqlite3
        import tempfile
        from app import duty_close as DC
        from app import turn_pack as tp

        tmp = tempfile.mkdtemp()
        ev_db = os.path.join(tmp, "u_ev.db")
        pack_db = os.path.join(tmp, "pack.db")
        try:
            c = sqlite3.connect(ev_db)
            c.execute("CREATE TABLE event_metadata (event_id TEXT, raw_dialogue TEXT)")
            c.execute("INSERT INTO event_metadata VALUES ('u::remember_1', 'User: hi\n>>> keep port 8089\nAssistant: ok')")
            c.execute("INSERT INTO event_metadata VALUES ('u::remember_2', 'User: next\nAssistant: done')")
            c.execute("CREATE TABLE summary_l1 (session_id TEXT PRIMARY KEY, summary_text TEXT, to_rowid INTEGER)")
            c.execute("INSERT INTO summary_l1 VALUES ('s1', 'Stage 1 done\n>>> keep port 8089', 2)")
            c.execute("CREATE TABLE summary_l2_blocks (id INTEGER PRIMARY KEY, source TEXT, to_rowid INTEGER)")
            c.execute("INSERT INTO summary_l2_blocks VALUES (1, 'agent', 0)")
            c.commit()
            c.close()

            # tp_l1_frozen is empty (as after L1 closed), yet prepare_summaries stitches the L2 window mark.
            tok = D.set_request(l2_edit="Headline: port configured and verified on staging.")
            try:
                l1_out, l2_out = D.prepare_summaries("u", "", "", None, session="s", db=pack_db, events_db=ev_db)
                self.assertEqual(l1_out, "")
                self.assertIn(">>> keep port 8089", l2_out)

                DC._save(pack_db, "u", "s", "l2", {"ignored": 3, "auto": 0})
                # Out-of-window search fact carries an unrelated >>> mark and key_ideas trigger words.
                resp = {
                    "verdict": "pass",
                    "saved": True,
                    "event_id": "u::remember_2",
                    "facts": [{
                        "ev": "remember_ancient_99",
                        "fact": ">>> ancient unrelated mark\nWe must always keep tea hot and I dream of quiet logs",
                    }],
                }
                tp.finish(resp, {
                    "db": pack_db, "events_db": ev_db, "user": "u", "session": "s",
                    "message": "status", "l2_summary": l2_out, "seen_fact_ids": [], "recent_ids": [],
                })
                self.assertTrue(resp["summary_build"]["ok"], resp["summary_build"].get("missing"))
                out = D.apply(resp, {"state_db": pack_db, "pack_db": pack_db, "user": "u", "session": "s"})
                self.assertEqual(out["duty_result"]["status"], "ACCEPTED")
                self.assertEqual(DC._load(pack_db, "u", "s", "l2")["ignored"], 0)
            finally:
                D.reset_request(tok)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def test_revise_and_context_never_fake_accepted_and_two_step_counts_once(self):
        # 1) saved=False / verdict="revise" due to invalid_ids must not emit fake ACCEPTED or clear gate.
        state = {"miss": {"cube": 4}, "turn": 4, "urgent_turn": 0, "gate_kind": "cube"}
        tok = D.set_request(duty_ack="cube", duty_reason="nothing reusable")
        try:
            rev = D.apply(
                {"verdict": "revise", "saved": False, "invalid_ids": ["fake_1"], "duties": [{"id": "cube_harvest", "do": "harvest"}]},
                {"state": state, "message": "hi"},
            )
            self.assertNotIn("duty_result", rev)
            self.assertEqual(state["miss"]["cube"], 4)
            self.assertEqual(state["gate_kind"], "cube")
        finally:
            D.reset_request(tok)

        # 2) REST mode="context" must not emit fake ACCEPTED when close fields were not saved yet.
        tok = D.set_request(l1_summary="Stage 1: checked the logs and verified the output cleanly.")
        try:
            ctx_res = D.apply(
                {"mode": "context", "facts": [{"fact": "x"}], "summary_due": {"l1": "write L1", "l1_source_event_ids": ["remember_1"]}},
                {"state": {}, "message": "hi"},
            )
            self.assertNotIn("duty_result", ctx_res)
            self.assertEqual(ctx_res["duty_now"]["kind"], "l1")
        finally:
            D.reset_request(tok)

        # 3) Two-step turn (mode="context" -> draft saved=True) increments miss by +1 per message, gating on 4th message.
        two_state = {}
        pd = [{"id": "pd_1", "do": "confirm prof:p_1", "ids": ["prof:p_1"]}]
        for msg_no in (1, 2, 3):
            step1 = D.apply(
                {"mode": "context", "facts": [{"fact": "useful"}], "profile_duties": pd},
                {"state": two_state, "message": "m%d" % msg_no},
            )
            self.assertNotIn("context_gate", step1)
            self.assertEqual(len(step1["facts"]), 1)
            step2 = D.apply(
                {"saved": True, "seal": "#%d" % msg_no, "facts": [{"fact": "useful"}], "profile_duties": pd},
                {"state": two_state, "message": "m%d" % msg_no},
            )
            self.assertNotIn("context_gate", step2)
            self.assertEqual(two_state["miss"]["profile"], msg_no)

        # Message 4: context fetch still has miss==3 (not gated yet); draft miss reaches 4 -> GATED; Message 5 context is GATED.
        m4_ctx = D.apply({"mode": "context", "facts": [{"fact": "useful"}], "profile_duties": pd}, {"state": two_state, "message": "m4"})
        self.assertNotIn("context_gate", m4_ctx)
        m4_save = D.apply({"saved": True, "seal": "#4", "facts": [{"fact": "useful"}], "profile_duties": pd}, {"state": two_state, "message": "m4"})
        self.assertEqual(m4_save["context_gate"], "GATED")
        self.assertEqual(m4_save["facts"], [])
        m5_ctx = D.apply({"mode": "context", "facts": [{"fact": "useful"}], "profile_duties": pd}, {"state": two_state, "message": "m5"})
        self.assertEqual(m5_ctx["context_gate"], "GATED")
        self.assertEqual(m5_ctx["facts"], [])

    def test_short_l1_rejected_before_watermark_and_closed_debt_clears_rejected(self):
        from app.turn_pack import copy_l1_error

        l1_text, l2_text, l1_err, l2_err = D.validate_remember_summaries("too short", "")
        self.assertEqual(l1_text, "")
        self.assertEqual(l2_text, "")
        self.assertIn("shorter than 40 characters", l1_err)
        self.assertIsNone(l2_err)

        resp = copy_l1_error({"saved": True, "summary_due": {"l1": "L1 due (16)", "l1_source_event_ids": ["remember_1"]}}, {"l1_error": l1_err})
        state = {}
        tok = D.set_request(l1_summary="too short")
        try:
            out = D.apply(resp, {"state": state, "message": "hi"})
        finally:
            D.reset_request(tok)
        self.assertEqual(out["duty_result"]["status"], "REJECTED")
        self.assertIsNotNone(state.get("rejected"))

        # If a previously rejected debt is later closed out-of-band (e.g. cube_vote), phantom P1 rejected clears.
        vote_state = {"miss": {}, "turn": 1, "urgent_turn": 0, "rejected": {"id": "vote", "kind": "vote", "missing": [{"field": "duty_reason"}]}}
        clean = D.apply({"saved": True, "facts": [{"fact": "ok"}]}, {"state": vote_state, "message": "next"})
        self.assertNotIn("duty_now", clean)
        self.assertIsNone(vote_state.get("rejected"))

    def test_duty_rules_and_empty_do_never_gate_but_a_real_debt_does(self):
        rules = {
            "saved": True,
            "facts": [{"fact": "keep this fact", "ev": "e1"}],
            "cubes": [{"cube_id": "cube_abcdef1234", "essence": "ship"}],
            "ctx": {"lines": ["m1 a real line"]},
            "duties": [{"id": "duty_rules", "rules": ["be brief"]}],
        }
        state = {"miss": {"other": 17}, "turn": 17, "gate_kind": "other"}
        for n in range(17):
            out = D.apply(dict(rules), {"state": state, "message": "tick %s" % n})
            self.assertNotIn("context_gate", out, n)
            self.assertNotIn("gate_info", out, n)
            self.assertEqual(out["facts"], rules["facts"])
            self.assertEqual(out["cubes"], rules["cubes"])
        self.assertEqual(int(state["miss"].get("other") or 0), 17)

        empty = {
            "saved": True,
            "facts": [{"fact": "keep this fact"}],
            "ctx": {"lines": ["m1"]},
            "duties": [{"id": "l1", "kind": "l1", "do": ""}],
        }
        empty_state = {"miss": {"l1": 17}, "turn": 17, "gate_kind": "l1"}
        out = D.apply(empty, {"state": empty_state, "message": "no action"})
        self.assertNotIn("context_gate", out)
        self.assertEqual(out["facts"][0]["fact"], "keep this fact")
        self.assertEqual(int(empty_state["miss"].get("l1") or 0), 17)

        other = {
            "saved": True,
            "facts": [{"fact": "keep this fact"}],
            "duties": [{"id": "extra", "do": "something else"}],
        }
        other_state = {"miss": {"other": 9}, "turn": 9}
        out = D.apply(other, {"state": other_state, "message": "other"})
        self.assertNotIn("context_gate", out)
        self.assertEqual(int(other_state["miss"].get("other") or 0), 9)

        due = {
            "saved": True,
            "facts": [{"fact": "hide me", "ev": "e1"}, {"kind": "prohibition", "fact": "never share secrets"}],
            "cubes": [{"cube_id": "cube_abcdef1234"}],
            "ctx": {"lines": ["m1"]},
            "summary_due": {"l1": "send the stages", "l1_source_event_ids": ["e1"]},
        }
        due_state = {"miss": {"l1": 3}, "turn": 3}
        out = D.apply(due, {"state": due_state, "message": "fourth"})
        self.assertEqual(out["context_gate"], "GATED")
        info = out["gate_info"]
        self.assertEqual(info["withheld"], ["memory.hits", "facts", "ctx", "cubes"])
        self.assertIn("l1", info["why"])
        self.assertIn("gate_at=4", info["why"])
        self.assertIn("4", info["why"])
        self.assertTrue(str(info["unlock_call"]).strip())
        self.assertIn("l1_summary", info["unlock_call"])
        self.assertEqual(out["cubes"], [])

        prof = {
            "saved": True,
            "facts": [{"fact": "hide me"}],
            "cubes": [{"cube_id": "cube_abcdef1234"}],
            "ctx": {"lines": ["m1"]},
            "profile_duties": [{"id": "pd_1", "do": "confirm or retract the row", "ids": ["prof:p_1"]}],
        }
        prof_state = {"miss": {"profile": 4}, "turn": 4, "gate_kind": "profile"}
        out = D.apply(prof, {"state": prof_state, "message": "still open"})
        self.assertEqual(out["context_gate"], "GATED")
        self.assertEqual(out["gate_info"]["withheld"], ["memory.hits", "facts", "ctx", "cubes"])
        self.assertIn("profile", out["gate_info"]["why"])
        self.assertEqual(out["gate_info"]["unlock_call"], "confirm or retract the row")

        # Legacy polluted gate_kind="other" is cleaned when not gated
        self.assertEqual(state.get("gate_kind"), "")

        # Cube with empty do + valid author_cube -> gates on 4th miss with non-empty unlock_call
        old_ac = D.author_cube
        try:
            D.author_cube = lambda raw="": raw or "cube_auth_123"
            cube_ok = {
                "saved": True,
                "facts": [{"fact": "hide me"}],
                "cubes": [{"cube_id": "cube_abcdef1234"}],
                "duties": [{"id": "cube", "kind": "cube", "do": ""}],
            }
            cube_state = {"miss": {"cube": 3}, "turn": 3}
            out_ok = D.apply(dict(cube_ok), {"state": cube_state, "message": "fourth cube"})
            self.assertEqual(out_ok["context_gate"], "GATED")
            self.assertIn("cube_get(cube_id=\"cube_auth_123\")", out_ok["gate_info"]["unlock_call"])

            # Cube with empty do AND empty author_cube -> uncloseable, NEVER gates or increments miss
            D.author_cube = lambda raw="": ""
            cube_bad = {
                "saved": True,
                "facts": [{"fact": "keep this fact"}],
                "duties": [{"id": "cube", "kind": "cube", "do": ""}],
            }
            bad_state = {"miss": {"cube": 5}, "turn": 5, "gate_kind": "cube"}
            out_bad = D.apply(dict(cube_bad), {"state": bad_state, "message": "uncloseable cube"})
            self.assertNotIn("context_gate", out_bad)
            self.assertNotIn("gate_info", out_bad)
            self.assertEqual(out_bad["facts"][0]["fact"], "keep this fact")
            self.assertEqual(bad_state["miss"]["cube"], 5)
            self.assertEqual(bad_state["gate_kind"], "")
        finally:
            D.author_cube = old_ac


if __name__ == "__main__":
    unittest.main()
