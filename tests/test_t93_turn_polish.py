"""T93 turn polish: skill+hook copy, auto step_one, deferred reminders."""
import os
import sys
import tempfile
import time
import unittest

from app import shelves
from app import turn_layer as L
from app import turn_pack as tp
from app import turn_reminders as R


class SkillHookCopy(unittest.TestCase):
    def test_turn_short_has_hook_words(self):
        from app.mcp_public_tools import SHORT
        blob = SHORT["turn"].lower()
        for w in ("compressed", "note", "used_ids", "recap", "remind"):
            self.assertIn(w, blob, w)
        self.assertIn("seal", blob)


class AutoStepOne(unittest.TestCase):
    def test_gap_and_empty_recap_and_quiet_path(self):
        fd, path = tempfile.mkstemp(suffix=".db")
        os.close(fd)
        try:
            facts = [{"ev": "remember_a", "fact": "nginx keepalive is 75 seconds", "time": "2026-10-01"}]
            t0 = 1_000_000.0
            ctx = {"db": path, "user": "u", "session": "gap", "message": "nginx keepalive",
                   "recent_ids": [], "seen_fact_ids": [], "commits": [], "now": t0}
            first = {"facts": facts, "profile": ["rule one"], "verdict": "pass"}
            tp.finish(first, ctx)
            self.assertTrue(first.get("step_one"))
            quiet = {"facts": facts, "profile": ["rule one"], "verdict": "pass"}
            tp.finish(quiet, dict(ctx, now=t0 + 10, recap=[{"ref": "t1", "user": "u", "answer": "a"}]))
            self.assertNotIn("step_one", quiet)
            self.assertEqual(quiet.get("layer_mode"), "normal")
            idle = {"facts": facts, "profile": ["rule one"], "verdict": "pass"}
            tp.finish(idle, dict(ctx, now=t0 + 10 + 3600, recap=[{"ref": "t2", "user": "u", "answer": "b"}]))
            # T154: idle gap no longer triggers full step_one; only first/compressed/context_reset do.
            self.assertNotIn("step_one", idle)
            self.assertEqual(idle.get("layer_mode"), "normal")
            reset = {"facts": facts, "profile": ["rule one"], "verdict": "pass"}
            tp.finish(reset, dict(ctx, now=t0 + 20 + 3600, compressed=True))
            self.assertTrue(reset.get("step_one"))
            self.assertEqual(reset.get("layer_mode"), "step_one")
        finally:
            os.unlink(path)

    def test_empty_recap_fires_once(self):
        fd, path = tempfile.mkstemp(suffix=".db")
        os.close(fd)
        try:
            facts = [{"ev": "remember_a", "fact": "nginx keepalive is 75 seconds", "time": "2026-10-01"}]
            t0 = 2_000_000.0
            ctx = {"db": path, "user": "u2", "session": "er", "message": "nginx keepalive",
                   "recent_ids": [], "seen_fact_ids": [], "commits": [], "now": t0,
                   "recap": [{"ref": "t0", "user": "x", "answer": "y"}]}
            r1 = {"facts": facts, "profile": ["rule one"], "verdict": "pass"}
            tp.finish(r1, ctx)
            r2 = {"facts": facts, "profile": ["rule one"], "verdict": "pass"}
            tp.finish(r2, dict(ctx, now=t0 + 5, recap=""))
            # T154: empty recap does not fire step_one.
            self.assertNotIn("step_one", r2)
            r3 = {"facts": facts, "profile": ["rule one"], "verdict": "pass"}
            tp.finish(r3, dict(ctx, now=t0 + 10, recap=""))
            self.assertNotIn("step_one", r3)
        finally:
            os.unlink(path)

    def test_empty_recap_rearms_after_normal_turn(self):
        fd, path = tempfile.mkstemp(suffix=".db")
        os.close(fd)
        try:
            facts = [{"ev": "remember_a", "fact": "nginx keepalive is 75 seconds", "time": "2026-10-01"}]
            t0 = 3_000_000.0
            ctx = {"db": path, "user": "u3", "session": "er2", "message": "nginx keepalive",
                   "recent_ids": [], "seen_fact_ids": [], "commits": [], "now": t0,
                   "recap": [{"ref": "t0", "user": "x", "answer": "y"}]}
            tp.finish({"facts": facts, "profile": ["r"], "verdict": "pass"}, ctx)
            c1 = {"facts": facts, "profile": ["r"], "verdict": "pass"}
            tp.finish(c1, dict(ctx, now=t0 + 5, recap=""))
            # T154: empty recap does not fire step_one; explicit context_reset does.
            self.assertNotIn("step_one", c1)
            ok = {"facts": facts, "profile": ["r"], "verdict": "pass"}
            tp.finish(ok, dict(ctx, now=t0 + 10, recap=[{"ref": "t1", "user": "x", "answer": "z"}]))
            self.assertNotIn("step_one", ok)
            c2 = {"facts": facts, "profile": ["r"], "verdict": "pass"}
            tp.finish(c2, dict(ctx, now=t0 + 15, context_reset=True))
            self.assertTrue(c2.get("step_one"))
        finally:
            os.unlink(path)


class RemindNoteBoard(unittest.TestCase):
    def test_remind_note_does_not_hit_board_note_cap(self):
        from app import board
        for sample in (
            "remind 10t: check backup | after deploy | backup ok",
            "remind tomorrow: ping build",
            "remind done r_12345678",
        ):
            self.assertEqual(board.parse_note(sample)["op"], "noop")


class Reminders(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self._old = shelves.BASE_DIR
        shelves.BASE_DIR = self.tmp.name
        shelves._ready.clear()

    def tearDown(self):
        shelves.BASE_DIR = self._old
        shelves._ready.clear()
        self.tmp.cleanup()

    def test_in_turns_silent_then_fires_then_done(self):
        uid, sess = "ru", "s"
        fd, path = tempfile.mkstemp(suffix=".db")
        os.close(fd)
        try:
            facts = [{"ev": "remember_a", "fact": "nginx keepalive is 75 seconds", "time": "2026-10-01"}]
            base = {"db": path, "user": uid, "session": sess, "message": "nginx keepalive",
                    "recent_ids": [], "seen_fact_ids": [], "commits": [],
                    "note": "remind 2t: check backup | after deploy | backup ok"}
            r1 = {"facts": facts, "profile": ["r"], "verdict": "pass"}
            tp.finish(r1, dict(base, recap=[{"ref": "a", "user": "u", "answer": "x"}]))
            self.assertNotIn("reminders", r1)
            r2 = {"facts": facts, "profile": ["r"], "verdict": "pass"}
            tp.finish(r2, dict(base, note="-", recap=[{"ref": "b", "user": "u", "answer": "y"}]))
            self.assertNotIn("reminders", r2)
            r3 = {"facts": facts, "profile": ["r"], "verdict": "pass"}
            tp.finish(r3, dict(base, note="-", recap=[{"ref": "c", "user": "u", "answer": "z"}]))
            self.assertTrue(r3.get("reminders"))
            rid = r3["reminders"][0]["id"]
            self.assertIn("check backup", r3["reminders"][0]["do"])
            r4 = {"facts": facts, "profile": ["r"], "verdict": "pass"}
            tp.finish(r4, dict(base, note="remind done %s" % rid, recap=[{"ref": "d", "user": "u", "answer": "w"}]))
            self.assertNotIn("reminders", r4)
        finally:
            os.unlink(path)

    def test_tomorrow_and_protected(self):
        uid = "rd"
        t0 = datetime_ts()
        R.add(uid, "s", {"do": "call dentist", "why": "pain", "close": "booked", "at": "tomorrow"}, turn_n=1, now=t0)
        silent = R.due(uid, "s", turn_n=1, now=t0 + 60)
        self.assertEqual(silent, [])
        fired = R.due(uid, "s", turn_n=1, now=t0 + 36 * 3600)
        self.assertEqual(len(fired), 1)
        self.assertEqual(fired[0]["do"], "call dentist")
        self.assertIn("reminders", L.PROTECTED)
        resp = {"seal": "S", "verdict": "pass", "reminders": fired, "extra_long_note": "Z" * 12000,
                "facts": [{"ev": "e1", "fact": "short"}]}
        L.apply_token_cap(resp, step_one=False)
        self.assertEqual(resp["reminders"][0]["do"], "call dentist")
        self.assertEqual(resp["seal"], "S")

    def test_reminder_status_list_closes_all(self):
        uid, sess = "rl", "s"
        rid1 = R.add(uid, sess, {"do": "first job", "in_turns": 1}, turn_n=1)
        rid2 = R.add(uid, sess, {"do": "second job", "in_turns": 1}, turn_n=1)
        resp = {"verdict": "pass"}
        R.apply(resp, uid, sess, note="-", reminder_status=[
            {"id": rid1, "s": "DONE"}, {"id": rid2, "status": "DONE"},
        ], turn_n=2)
        self.assertNotIn("reminders", resp)

    def test_past_due_at_rejected(self):
        uid = "rp"
        with self.assertRaises(ValueError):
            R.add(uid, "s", {"do": "old task", "at": "2020-01-01 09:00"}, turn_n=1, now=time.time())

    def test_apply_skips_set_on_revise(self):
        uid, sess = "rv", "s"
        resp = {"verdict": "revise", "saved": False}
        R.apply(resp, uid, sess, note="remind 2t: skip this | why | close", turn_n=1)
        self.assertEqual(R.due(uid, sess, turn_n=10), [])

    def test_add_idempotent_same_session_do(self):
        uid, sess = "ri", "s"
        a = R.add(uid, sess, {"do": "same job", "in_turns": 3}, turn_n=1)
        b = R.add(uid, sess, {"do": "same job", "in_turns": 3}, turn_n=1)
        self.assertEqual(a, b)


class JsonPolish(unittest.TestCase):
    def test_profile_drops_ids_in_project_profile(self):
        resp = {
            "project_profile": ["[prof:alpha] keep in project"],
            "profile": ["[prof:alpha] dup line", "[prof:beta] unique"],
        }
        L.polish_json(resp)
        self.assertEqual(resp["profile"], ["[prof:beta] unique"])

    def test_board_unchanged_pops_list(self):
        resp = {"board_unchanged": True, "board": [{"id": "n1"}]}
        L.polish_json(resp)
        self.assertNotIn("board", resp)

    def test_board_error_keeps_board(self):
        board = [{"id": "n1"}]
        resp = {"board_unchanged": True, "board": board, "board_error": "note cap"}
        L.polish_json(resp)
        self.assertEqual(resp["board"], board)
        resp2 = {"board_unchanged": True, "board": board, "board_note_blocked": True}
        L.polish_json(resp2)
        self.assertEqual(resp2["board"], board)

    def test_memory_hits_jaccard(self):
        a = "[m1 ev:remember_111 2026-12-19] nginx keepalive timeout is seventy five seconds on the proxy"
        b = "★ [m2 ev:remember_222 2026-12-19] nginx keepalive timeout is seventy five seconds on the proxy host"
        short1 = "[m3 ev:remember_333 2026-12-19] limit 10 tasks"
        short2 = "[m4 ev:remember_444 2026-12-19] limit 15 tasks"
        resp = {"memory": {"hits": [a, b, short1, short2, "unrelated cube vote"], "shown": 5, "pool": 5}}
        L.polish_json(resp)
        self.assertEqual(len(resp["memory"]["hits"]), 4)
        self.assertTrue(resp["memory"]["hits"][0].startswith("★"))
        self.assertEqual(resp["memory"]["shown"], 4)
        self.assertEqual(resp["memory"]["pool"], 4)

    def test_deep_search_call_quotes_intact(self):
        from app import turn_diet17 as D
        long_q = 'say "hello" (' + ("x" * 200) + ")"
        resp = D.attach_facts_hint({"facts": []}, message=long_q)
        call = resp.get("deep_search_call") or ""
        self.assertTrue(call.startswith("memory_search(query="))
        self.assertTrue(call.endswith(", deep=true)"))
        inner = call[len("memory_search(query="):-len(", deep=true)")]
        import json
        json.loads(inner)


def datetime_ts():
    return time.time()


class T75StillGreen(unittest.TestCase):
    def test_import_tools_list_cap(self):
        sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "mcp"))
        import mcp_skv as m
        tools = {t.name: t for t in m.mcp._tool_manager.list_tools()}
        from tests.test_t75_tools_list_size import EXPECTED_PARAMS, TOOLS_LIST_MAX, _tools_list_json
        self.assertEqual(set(tools), set(EXPECTED_PARAMS))
        raw = _tools_list_json(tools.values())
        self.assertLessEqual(len(raw), TOOLS_LIST_MAX)


if __name__ == "__main__":
    unittest.main()
