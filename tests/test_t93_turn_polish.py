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
            self.assertTrue(idle.get("step_one"))
            idle["layer_mode"] = idle.get("layer_mode")
            self.assertEqual(idle.get("layer_mode"), "step_one")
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
            self.assertTrue(r2.get("step_one"))
            r3 = {"facts": facts, "profile": ["rule one"], "verdict": "pass"}
            tp.finish(r3, dict(ctx, now=t0 + 10, recap=""))
            self.assertNotIn("step_one", r3)
        finally:
            os.unlink(path)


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
