"""T93 block 2: turn-layer schedule, cube mix, birthdays, token caps."""
import json
import os
import tempfile
import unittest
from datetime import date

from app import board
from app import shelves
from app import turn_layer as L
from app import turn_pack as tp


class CubeMix(unittest.TestCase):
    def test_three_proven_two_fresh(self):
        items = (
            [{"cube_id": "p%d" % i, "trust": "trusted", "essence": "p"} for i in range(5)]
            + [{"cube_id": "f%d" % i, "fresh": True, "shown": 0, "essence": "n"} for i in range(4)]
            + [{"cube_id": "r1", "essence": "other"}]
        )
        out = L.pick_cubes(items)
        ids = [x["cube_id"] for x in out]
        self.assertEqual(len(out), 5)
        self.assertEqual(ids[:3], ["p0", "p1", "p2"])
        self.assertEqual(ids[3:], ["f0", "f1"])


class FactCap(unittest.TestCase):
    def test_normal_keeps_ten(self):
        facts = [{"ev": "remember_%d" % i, "fact": "fact %d about nginx keepalive" % i} for i in range(20)]
        out = L.cap_facts(facts)
        self.assertEqual(len(out), 10)
        self.assertEqual(out[0]["ev"], "remember_0")


class Cadence(unittest.TestCase):
    def test_from_last_shown_not_modulo(self):
        self.assertTrue(L.layers_due(1, None))
        self.assertFalse(L.layers_due(10, 1))  # 10 % 10 == 0, still not due
        self.assertTrue(L.layers_due(11, 1))   # 11 - 1 >= 10
        self.assertFalse(L.layers_due(20, 11))
        self.assertTrue(L.layers_due(21, 11))

    def test_step_one_always_due(self):
        self.assertTrue(L.layers_due(7, 6, step_one=True))

    def test_compressed_resets_counter_via_finish(self):
        fd, path = tempfile.mkstemp(suffix=".db")
        os.close(fd)
        try:
            facts = [{"ev": "remember_a", "fact": "nginx keepalive is 75 seconds", "time": "2026-10-01"}]
            ctx = {"db": path, "user": "u", "session": "cad", "message": "nginx keepalive",
                   "recent_ids": [], "seen_fact_ids": [], "commits": []}
            first = {"facts": facts, "profile": ["rule one"], "verdict": "pass"}
            tp.finish(first, ctx)
            self.assertTrue(first.get("step_one"))
            quiet = {"facts": facts, "profile": ["rule one"], "verdict": "pass"}
            tp.finish(quiet, dict(ctx))
            self.assertNotIn("step_one", quiet)
            self.assertNotIn("profile", quiet)
            reset = {"facts": facts, "profile": ["rule one"], "verdict": "pass"}
            tp.finish(reset, dict(ctx, compressed=True))
            self.assertTrue(reset.get("step_one"))
            self.assertIn("profile", reset)
        finally:
            os.unlink(path)


class Birthday(unittest.TestCase):
    def test_shown_on_matching_date(self):
        today = date(2026, 3, 8)
        extra = [{"ev": "remember_bday", "fact": "Grandma birthday is 8 March 1950"}]
        noise = [{"ev": "remember_%d" % i, "fact": "nginx fact %d" % i} for i in range(12)]
        resp = L.apply_payload({"facts": noise, "seal": "x", "verdict": "pass"},
                               {"today": today, "birthday_facts": extra})
        ids = [f["ev"] for f in resp["facts"]]
        self.assertIn("remember_bday", ids)
        self.assertLessEqual(len(resp["facts"]), 10)


class TokenCaps(unittest.TestCase):
    def test_normal_cap(self):
        facts = [{"ev": "e%d" % i, "fact": ("keepalive nginx " * 80)} for i in range(10)]
        resp = {"facts": facts, "seal": "KEEP-SEAL", "duty": "cube_nothing", "verdict": "pass",
                "desk": ["x" * 400], "while_away": "y" * 400}
        L.apply_token_cap(resp, step_one=False)
        self.assertEqual(resp["seal"], "KEEP-SEAL")
        self.assertEqual(resp["duty"], "cube_nothing")
        self.assertLessEqual(resp["layer_tokens"], 1500 + 50)

    def test_step_one_cap(self):
        facts = [{"ev": "e%d" % i, "fact": ("profile board project " * 100)} for i in range(10)]
        resp = {"facts": facts, "seal": "KEEP-SEAL", "duties": [{"id": "d1"}], "verdict": "pass",
                "constitution_full": "C" * 20000, "profile": ["p"] * 20}
        L.apply_token_cap(resp, step_one=True)
        self.assertEqual(resp["seal"], "KEEP-SEAL")
        self.assertTrue(resp.get("duties"))
        self.assertLessEqual(resp["layer_tokens"], 5000 + 80)


class BoardCadence(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self._old = shelves.BASE_DIR
        shelves.BASE_DIR = self.tmp.name
        shelves._ready.clear()

    def tearDown(self):
        shelves.BASE_DIR = self._old
        shelves._ready.clear()
        self.tmp.cleanup()

    def test_ten_from_last_shown(self):
        uid = "t93b2cad"
        flags = []
        proj_views = []
        for n in range(1, 12):
            out = board.slice_for(uid, "s", "skv")
            flags.append(out.get("board_unchanged"))
            proj_views.append("project_view" in out)
        # Turn 1: step_one -> full board
        self.assertFalse(flags[0])
        # Turns 2..9 (cycle turns 1..8): board stays unchanged
        self.assertTrue(all(flags[1:9]))
        # Turn 10 (cycle turn 9): full board
        self.assertFalse(flags[9])
        # Turn 11 (cycle turn 10): full active project view (board_unchanged=True)
        self.assertTrue(flags[10])
        self.assertTrue(proj_views[10])
        reset = board.slice_for(uid, "s", "skv", compressed=True)
        self.assertFalse(reset.get("board_unchanged"))


class SessionPersistenceAndBirthdayFetch(unittest.TestCase):
    def test_load_sess_persists_layer_shown_across_turns(self):
        fd, path = tempfile.mkstemp(suffix=".db")
        os.close(fd)
        try:
            facts = [{"ev": "remember_a", "fact": "nginx keepalive is 75 seconds", "time": "2026-10-01"}]
            ctx = {"db": path, "user": "u", "session": "persist_s", "message": "nginx keepalive",
                   "recent_ids": [], "seen_fact_ids": [], "commits": []}
            # Turn 1: first turn -> layers due, layer_shown = 1
            r1 = {"facts": facts, "profile": ["rule one"], "verdict": "pass"}
            tp.finish(r1, ctx)
            self.assertTrue(r1.get("step_one"))
            self.assertIn("profile", r1)

            # Turns 2..8 (cycle turns 1..7): not due yet -> profile omitted, proving _load_sess did not reset to first=True
            for turn_idx in range(2, 9):
                rn = {"facts": facts, "profile": ["rule one"], "verdict": "pass"}
                tp.finish(rn, dict(ctx))
                self.assertNotIn("step_one", rn, f"turn {turn_idx} must not be step_one")
                self.assertNotIn("profile", rn, f"turn {turn_idx} must suppress profile")

            # Turn 9 (cycle turn 8): staggered profile full cadence -> profile attached
            r9 = {"facts": facts, "profile": ["rule one"], "verdict": "pass"}
            tp.finish(r9, dict(ctx))
            self.assertIn("profile", r9)
        finally:
            os.unlink(path)

    def test_protected_fields_survive_aggressive_token_cap(self):
        resp = {
            "facts": [{"ev": "e1", "fact": "short"}],
            "seal": "SEAL-OK",
            "duty": "cube_nothing",
            "duty_now": {"id": "d1", "do": "x" * 200},
            "context_gate": "GATED",
            "gate_info": {"why": "w" * 200, "unlock_call": "u" * 200},
            "memory": {"hits": ["h" * 500] * 10},
            "verdict": "pass",
            "extra_long_note": "Z" * 10000,
        }
        L.apply_token_cap(resp, step_one=False)
        self.assertEqual(resp["seal"], "SEAL-OK")
        self.assertEqual(resp["duty"], "cube_nothing")
        self.assertEqual(resp["context_gate"], "GATED")
        self.assertIn("duty_now", resp)
        self.assertIn("gate_info", resp)
        self.assertIn("memory", resp)
        self.assertLess(len(resp["extra_long_note"]), 10000)


if __name__ == "__main__":
    unittest.main()
