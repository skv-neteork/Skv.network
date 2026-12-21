"""T144 unit tests:
1. Overdue duty / protocol violation badges in the SKV seal + guidance.mandatory
   starting from the 2nd miss (>= 2 turns), while keeping 0/1st miss clean.
2. 240-char protection for L1/L2 summaries in turn_pack/core.py (window_map),
   mcp/common.py (_shrink / _dumps), and mcp/mcp_skv.py (_slim_centre / _fit_open_centres).
"""
from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
for p in (os.path.join(ROOT, "src"), os.path.join(ROOT, "mcp")):
    if p not in sys.path:
        sys.path.insert(0, p)

from app import turn_pack as tp
from app.turn_pack import core as tp_core
from app.turn_pack import steps as tp_steps
import common as mcp_common
import mcp_skv


BASE_SEAL = "🔐 SKV | #042·a1b2 | [READ ✓] [VERIFY ✓] [CORRECT ✓] [OUTPUT ✓]"


def _ctx(db_path, session="s1", message="status", duty="", duty_reason=""):
    return {
        "db": db_path,
        "user": "u_t144",
        "session": session,
        "message": message,
        "duty": duty,
        "duty_reason": duty_reason,
        "today": "2026-12-21",
        "recent_ids": [],
        "seen_fact_ids": [],
        "commits": [],
    }


class TestSealViolationBadges(unittest.TestCase):
    def test_zero_misses_keeps_seal_completely_unchanged(self):
        fd, path = tempfile.mkstemp(suffix=".db")
        os.close(fd)
        try:
            resp = {"verdict": "pass", "seal": BASE_SEAL, "facts": [], "duties": []}
            tp_core.finish(resp, _ctx(path, session="clean0"))
            self.assertEqual(resp["seal"], BASE_SEAL)
            for badge in tp_steps.VIOLATION_BADGE_ORDER:
                self.assertNotIn(badge, resp["seal"])
        finally:
            os.remove(path)

    def test_l1_badge_absent_on_1st_miss_present_on_2nd_and_clears_on_close(self):
        fd, path = tempfile.mkstemp(suffix=".db")
        os.close(fd)
        try:
            # Turn 1 (1st miss): clean seal, no [L1 ✗]
            r1 = {
                "verdict": "pass",
                "seal": BASE_SEAL,
                "facts": [],
                "summary_due": {"l1": "write L1 summary", "l1_pending": 8},
                "duties": [],
            }
            tp_core.finish(r1, _ctx(path, session="l1s"))
            self.assertEqual(r1["seal"], BASE_SEAL)

            # Turn 2 (2nd miss): [L1 ✗] appended + guidance.mandatory explains & gives close cmd
            r2 = {
                "verdict": "pass",
                "seal": BASE_SEAL,
                "facts": [],
                "summary_due": {"l1": "write L1 summary", "l1_pending": 9},
                "duties": [],
            }
            tp_core.finish(r2, _ctx(path, session="l1s"))
            self.assertEqual(r2["seal"], BASE_SEAL + " [L1 ✗]")
            mand = r2["guidance"]["mandatory"]
            self.assertTrue(any("[L1 ✗]" in line and "l1_summary" in line for line in mand), mand)

            # Turn 3: closed via duty="l1_nothing" -> badge cleared
            r3 = {
                "verdict": "pass",
                "seal": BASE_SEAL,
                "facts": [],
                "summary_due": {"l1": "write L1 summary", "l1_pending": 9},
                "duties": [],
            }
            tp_core.finish(r3, _ctx(path, session="l1s", duty="l1_nothing", duty_reason="covered"))
            self.assertEqual(r3["seal"], BASE_SEAL)
        finally:
            os.remove(path)

    def test_l2_badge_only_without_spurious_l1_badge(self):
        fd, path = tempfile.mkstemp(suffix=".db")
        os.close(fd)
        try:
            # Turn 1: clean
            r1 = {
                "verdict": "pass",
                "seal": BASE_SEAL,
                "facts": [],
                "summary_due": {"l2": "write L2 map", "l2_pending": 4},
                "duties": [],
            }
            tp_core.finish(r1, _ctx(path, session="l2s"))
            self.assertEqual(r1["seal"], BASE_SEAL)

            # Turn 2: [L2 ✗] present, [L1 ✗] NOT present
            r2 = {
                "verdict": "pass",
                "seal": BASE_SEAL,
                "facts": [],
                "summary_due": {"l2": "write L2 map", "l2_pending": 4},
                "duties": [],
            }
            tp_core.finish(r2, _ctx(path, session="l2s"))
            self.assertIn("[L2 ✗]", r2["seal"])
            self.assertNotIn("[L1 ✗]", r2["seal"])
            mand = r2["guidance"]["mandatory"]
            self.assertTrue(any("[L2 ✗]" in line and "l2_" in line for line in mand), mand)

            # Turn 3 (3rd miss): even if duty_close tried to stamp [L1 ✗], only [L2 ✗] appears
            r3 = {
                "verdict": "pass",
                "seal": BASE_SEAL,
                "facts": [],
                "summary_due": {"l2": "write L2 map", "l2_pending": 4},
                "duties": [],
            }
            tp_core.finish(r3, _ctx(path, session="l2s"))
            self.assertIn("[L2 ✗]", r3["seal"])
            self.assertNotIn("[L1 ✗]", r3["seal"])
        finally:
            os.remove(path)

    def test_housekeeping_vote_cube_and_gap_badges_from_2nd_miss(self):
        fd, path = tempfile.mkstemp(suffix=".db")
        os.close(fd)
        try:
            hk_duty = {
                "id": "housekeeping",
                "kind": "housekeeping",
                "priority": "low",
                "do": 'board(action="cleanup", ops=[...]) or turn(duty="cleanup_ok", duty_reason="reviewed")',
            }
            vote_duty = {"id": "rate_cube_1", "source": "rate", "do": "vote on cube_abc123"}
            cube_duty = {"id": "cube_harvest", "kind": "cube_harvest", "do": "create cube or duty=cube_nothing"}
            gap_duty = {"id": "unsealed_gap", "kind": "unsealed_gap", "refs": ["t10u"], "do": "send recap"}

            # Turn 1 (1st notice): NO violation badges in seal
            r1 = {
                "verdict": "pass",
                "seal": BASE_SEAL,
                "facts": [],
                "duties": [hk_duty, vote_duty, cube_duty, gap_duty],
            }
            tp_core.finish(r1, _ctx(path, session="all4"))
            self.assertEqual(r1["seal"], BASE_SEAL)

            # Turn 2 (2nd miss): all 4 badges appear in canonical order + guidance.mandatory entries
            r2 = {
                "verdict": "pass",
                "seal": BASE_SEAL,
                "facts": [],
                "duties": [hk_duty, vote_duty, cube_duty, gap_duty],
            }
            tp_core.finish(r2, _ctx(path, session="all4"))
            self.assertEqual(r2["seal"], BASE_SEAL + " [CLEAN ✗] [VOTE ✗] [CUBE ✗] [GAP ✗]")
            mand = r2["guidance"]["mandatory"]
            self.assertTrue(any("[CLEAN ✗]" in x and "cleanup_ok" in x for x in mand), mand)
            self.assertTrue(any("[VOTE ✗]" in x and "vote_nothing" in x for x in mand), mand)
            self.assertTrue(any("[CUBE ✗]" in x and "cube_nothing" in x for x in mand), mand)
            self.assertTrue(any("[GAP ✗]" in x and "recap=" in x for x in mand), mand)

            # Turn 3: ack housekeeping with cleanup_ok -> [CLEAN ✗] disappears, others stay
            r3 = {
                "verdict": "pass",
                "seal": BASE_SEAL,
                "facts": [],
                "duties": [hk_duty, vote_duty, cube_duty, gap_duty],
            }
            tp_core.finish(r3, _ctx(path, session="all4", duty="cleanup_ok", duty_reason="reviewed"))
            self.assertNotIn("[CLEAN ✗]", r3["seal"])
            self.assertIn("[VOTE ✗]", r3["seal"])
            self.assertIn("[CUBE ✗]", r3["seal"])
            self.assertIn("[GAP ✗]", r3["seal"])
        finally:
            os.remove(path)

    def test_missed_turns_triggers_gap_badge_on_2nd_miss(self):
        fd, path = tempfile.mkstemp(suffix=".db")
        os.close(fd)
        try:
            mt_duty = {"id": "missed_turns", "kind": "missed_turns", "n": 3, "refs": "t12u-t14u", "do": "send recap"}
            r1 = {"verdict": "pass", "seal": BASE_SEAL, "facts": [], "duties": [mt_duty]}
            tp_core.finish(r1, _ctx(path, session="mts"))
            self.assertEqual(r1["seal"], BASE_SEAL)

            r2 = {"verdict": "pass", "seal": BASE_SEAL, "facts": [], "duties": [mt_duty]}
            tp_core.finish(r2, _ctx(path, session="mts"))
            self.assertEqual(r2["seal"], BASE_SEAL + " [GAP ✗]")
            mand = r2["guidance"]["mandatory"]
            self.assertTrue(any("[GAP ✗]" in x and "recap=" in x for x in mand), mand)
        finally:
            os.remove(path)


class TestL1L2Protection240Chars(unittest.TestCase):
    def test_window_map_keeps_240_chars_and_trims_at_word_boundary(self):
        win = {"since": "2026-12-01", "until": "2026-12-31"}
        l1_235 = "[l1] " + ("alpha beta gamma delta epsilon zeta eta theta " * 5)
        l1_235 = l1_235[:235].rstrip()
        self.assertGreater(len(l1_235), 200)
        self.assertLessEqual(len(l1_235), 240)

        l2_long = "[l2] " + ("milestone summary word " * 15)
        self.assertGreater(len(l2_long), 260)

        facts = [
            {"layer": "l1", "ev": "ev_l1", "time": "2026-12-10", "fact": l1_235},
            {"layer": "l2", "ev": "ev_l2", "time": "2026-12-11", "fact": l2_long},
        ]
        rows = tp_core.window_map(facts, win)
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[0]["text"], l1_235)
        self.assertGreater(len(rows[0]["text"]), 180)
        self.assertGreater(len(rows[1]["text"]), 180)
        self.assertLessEqual(len(rows[1]["text"]), 240)
        # Word-boundary trim: does not end mid-word ("milestone" or "summary" or "word")
        last_word = rows[1]["text"].split()[-1]
        self.assertIn(last_word, ("milestone", "summary", "word"))

    def test_mcp_common_shrink_and_dumps_protect_l1_l2_at_240_chars(self):
        l1_236 = "[l1] " + ("decided architecture refactor and verified tests " * 5)
        l1_236 = l1_236[:236].rstrip()
        l2_238 = "[l2] " + ("project timeline completed phase one and two cleanly " * 5)
        l2_238 = l2_238[:238].rstrip()
        raw_verbose = "verbose raw dialogue detail " * 80

        # Direct _shrink at cap=180 protects L1/L2 while trimming raw_verbose to 180
        payload = {
            "seal": BASE_SEAL,
            "facts": [
                {"layer": "l1", "fact": l1_236},
                {"layer": "l2", "fact": l2_238},
                {"layer": "raw", "fact": raw_verbose},
            ],
            "l1_draft": "L1 stage summary " + ("detail " * 30),
            "notes": [raw_verbose for _ in range(10)],
        }
        shrunk = mcp_common._shrink(payload, 180)
        self.assertEqual(shrunk["facts"][0]["fact"], l1_236)
        self.assertEqual(shrunk["facts"][1]["fact"], l2_238)
        self.assertTrue(shrunk["facts"][2]["fact"].endswith("…(trimmed)"))
        self.assertLess(len(shrunk["facts"][2]["fact"]), 200)
        self.assertGreaterEqual(len(shrunk["l1_draft"].replace("…(trimmed)", "")), 220)

        # Full _dumps over RESP_LIMIT trims verbose notes first, keeping 236/238-char L1/L2 intact
        dumped = mcp_common._dumps(payload, limit=3500)
        parsed = json.loads(dumped)
        self.assertEqual(parsed["facts"][0]["fact"], l1_236)
        self.assertEqual(parsed["facts"][1]["fact"], l2_238)
        self.assertTrue(parsed["notes"][0].endswith("…(trimmed)"))

    def test_mcp_skv_fit_open_centres_and_slim_centre_keep_240_for_l1_l2(self):
        l1_238 = "[l1] " + ("completed migration step and checked backups " * 6)
        l1_238 = l1_238[:238].rstrip()
        l2_260 = "[l2] " + ("quarterly milestone review and deployment summary " * 6)
        raw_big = "raw conversation body " * 120

        # _slim_centre with cap=180 and cap=120 keeps >= 240 for L1/L2, shrinks raw to cap
        s_l1 = mcp_skv._slim_centre({"layer": "l1", "centre": {"text": l1_238}}, 180, False)
        s_l2 = mcp_skv._slim_centre({"layer": "l2", "centre": {"text": l2_260}}, 120, True)
        s_raw = mcp_skv._slim_centre({"layer": "raw", "centre": {"text": raw_big}}, 180, False)

        self.assertEqual(s_l1["content"], l1_238)
        self.assertEqual(len(s_l2["content"]), 240)
        self.assertEqual(len(s_raw["content"]), 180)

        # _fit_open_centres trims large non-L1/L2 results without cutting L1/L2 below 240
        out = {
            "window_set": False,
            "results": [
                {"event_id": "e1", "layer": "l1", "centre": {"text": l1_238}, "neighbours": ["n" * 1500]},
                {"event_id": "e2", "layer": "l2", "centre": {"text": l2_260}, "neighbours": ["n" * 1500]},
                {"event_id": "e3", "layer": "raw", "centre": {"text": raw_big}, "neighbours": ["n" * 1500]},
                {"event_id": "e4", "layer": "raw", "centre": {"text": raw_big}, "neighbours": ["n" * 1500]},
                {"event_id": "e5", "layer": "raw", "centre": {"text": raw_big}, "neighbours": ["n" * 1500]},
                {"event_id": "e6", "layer": "raw", "centre": {"text": raw_big}, "neighbours": ["n" * 1500]},
            ],
        }
        pack = lambda o: json.dumps(o, ensure_ascii=False, separators=(",", ":"))
        fitted = mcp_skv._fit_open_centres(out, pack, keep=5)
        self.assertIsNotNone(fitted)
        data = json.loads(fitted)
        self.assertEqual(data["results"][0]["content"], l1_238)
        self.assertGreaterEqual(len(data["results"][1]["content"]), 240)


if __name__ == "__main__":
    unittest.main()
