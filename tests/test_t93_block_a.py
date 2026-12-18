"""T93 Block A: sealed recap gaps, empty duty do, active_project lookup."""
import os
import tempfile
import unittest
from unittest.mock import patch

from app import board
from app import duty_now as D
from app import seal_gap as sg
from app import shelves


class SealedRecapNoGap(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        os.environ["SKV_SEAL_GAP_DB"] = os.path.join(self.tmp, "gap.db")
        os.environ["SKV_SEAL_LOG"] = os.path.join(self.tmp, "seals.log")
        sg._sync_key = None

    def test_verbatim_sealed_recap_does_not_open_a_gap(self):
        user = "t93a-seal"
        body = "the shipped answer"
        sg.record_issued(user, 42, "da38", body, event_id="remember_42", via="test")
        recap = body + "\n🔐 SKV | #42·da38 | [READ ✓] [VERIFY ✓]"
        first = sg.observe(user, "tok", [{"text": recap, "ref": "t1u"}])
        self.assertEqual(first["results"][0]["status"], "ok")
        self.assertEqual(first["unsealed_gaps"], 0)
        total = first["unsealed_gaps_total"]
        second = sg.observe(user, "tok", [{"text": recap, "ref": "t2u"}])
        self.assertEqual(second["unsealed_gaps"], 0)
        self.assertEqual(second["unsealed_gaps_total"], total)
        self.assertIsNone(second["duty"])

    def test_paraphrase_recap_with_journal_seal_is_not_a_gap(self):
        user = "t93a-para"
        sg.record_issued(user, 7, "ab12", "original body", event_id="remember_7", via="test")
        recap = "later recap of that work\n🔐 SKV | #7·ab12"
        note = sg.observe(user, "tok", [{"text": recap, "ref": "t9u"}])
        self.assertEqual(note["results"][0]["status"], "ok")
        self.assertEqual(note["unsealed_gaps"], 0)
        self.assertEqual(note["unsealed_gaps_total"], 0)
        self.assertIsNone(note["duty"])

    def test_wrong_code_on_known_n_is_still_a_gap(self):
        user = "t93a-bad"
        sg.record_issued(user, 3, "abcd", "body", event_id="remember_3", via="test")
        note = sg.observe(user, "tok", [{"text": "other\n🔐 SKV | #3·ffff", "ref": "t3u"}])
        self.assertEqual(note["results"][0]["status"], "repeated")
        self.assertEqual(note["unsealed_gaps"], 1)


class EmptyDutyDo(unittest.TestCase):
    def test_duty_rules_with_empty_do_never_appears_in_duty_now(self):
        state = {"miss": {}, "turn": 0, "urgent_turn": 0}
        out = D.apply(
            {"saved": True, "duties": [{"id": "duty_rules", "rules": ["RULE L1: send l1"], "do": ""}]},
            {"state": state, "message": "tick"},
        )
        self.assertNotIn("duty_now", out)

    def test_empty_do_reminder_is_omitted_every_turn(self):
        state = {"miss": {"other": 0}, "turn": 0, "urgent_turn": 0}
        for n in range(5):
            out = D.apply(
                {"saved": True, "duties": [{"id": "duty_rules", "severity": "critical", "rules": ["x"]}]},
                {"state": state, "message": "n%s" % n},
            )
            self.assertNotIn("duty_now", out, n)
            self.assertEqual(int(state["miss"].get("other") or 0), 0)

    def test_real_do_still_shows(self):
        state = {"miss": {}, "turn": 0, "urgent_turn": 0}
        out = D.apply(
            {"saved": True, "duties": [{"id": "extra", "do": "do the thing"}]},
            {"state": state, "message": "go"},
        )
        self.assertEqual(out["duty_now"]["do"], "do the thing")


class ActiveProjectLookup(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self._old = shelves.BASE_DIR
        shelves.BASE_DIR = self.tmp.name
        shelves._ready.clear()

    def tearDown(self):
        shelves.BASE_DIR = self._old
        shelves._ready.clear()
        self.tmp.cleanup()

    def test_session_project_returns_empty_on_conn_error(self):
        with patch.object(board, "_conn", side_effect=RuntimeError("no db")):
            self.assertEqual(board.session_project("u1", "s"), "")

    def test_slice_for_always_sets_active_project(self):
        uid = "t93a-proj"
        out = board.slice_for(uid, "sess", "skv")
        self.assertEqual(out["active_project"], "skv")
        self.assertIn("board_version", out)

    def test_slice_for_survives_inner_error(self):
        with patch.object(board, "board_version", side_effect=RuntimeError("hash fail")):
            out = board.slice_for("u1", "s", "inbox")
        self.assertEqual(out["active_project"], "inbox")
        self.assertTrue(out.get("board_unchanged"))


if __name__ == "__main__":
    unittest.main()
