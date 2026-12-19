"""Escalating FOCUS reminders after the same due item is shown twice quietly."""
import copy
import json
import tempfile
import unittest

from app import shelves, turn_reminders as R
from app.turn_layer import PROTECTED


class EscalatingReminders(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self._old = shelves.BASE_DIR
        shelves.BASE_DIR = self.tmp.name
        shelves._ready.clear()

    def tearDown(self):
        shelves.BASE_DIR = self._old
        shelves._ready.clear()
        self.tmp.cleanup()

    def _open(self):
        uid, sess = "esc", "s"
        rid = R.add(uid, sess, {"do": "check backup", "why": "deploy", "close": "ok", "in_turns": 1}, turn_n=1)
        return uid, sess, rid

    def test_first_two_shows_stay_quiet(self):
        uid, sess, rid = self._open()
        for _ in range(2):
            resp = {"verdict": "pass", "seal": "S"}
            R.apply(resp, uid, sess, note="-", turn_n=5)
            self.assertIn("reminders", resp)
            self.assertNotIn("focus", resp)
            blob = json.dumps(resp["reminders"], ensure_ascii=False)
            self.assertNotIn("FOCUS:", blob)
            self.assertEqual(resp["reminders"][0]["id"], rid)
            self.assertNotIn("focus", resp["reminders"][0])

    def test_third_show_is_focus(self):
        uid, sess, rid = self._open()
        for _ in range(2):
            R.apply({"verdict": "pass"}, uid, sess, note="-", turn_n=5)
        resp = {"verdict": "pass"}
        R.apply(resp, uid, sess, note="-", turn_n=5)
        line = resp["focus"][0]
        self.assertTrue(line.startswith("FOCUS:"))
        self.assertIn("[missed 3x]", line)
        self.assertIn('note="remind done %s"' % rid, line)
        self.assertIn("check backup", line)
        self.assertEqual(resp["reminders"][0]["focus"], line)
        self.assertIn("focus", PROTECTED)

    def test_remind_done_clears_focus(self):
        uid, sess, rid = self._open()
        for _ in range(3):
            R.apply({"verdict": "pass"}, uid, sess, note="-", turn_n=5)
        resp = {"verdict": "pass", "focus": ["stale"], "reminders": [{"id": rid}]}
        R.apply(resp, uid, sess, note="remind done %s" % rid, turn_n=6)
        self.assertNotIn("focus", resp)
        self.assertNotIn("reminders", resp)
        again = {"verdict": "pass"}
        R.apply(again, uid, sess, note="-", turn_n=7)
        self.assertNotIn("focus", again)
        self.assertNotIn("reminders", again)

    def test_no_due_reminders_leave_payload_unchanged(self):
        uid, sess = "empty", "s"
        before = {"verdict": "pass", "seal": "S", "facts": [{"ev": "e1", "fact": "x"}]}
        snap = copy.deepcopy(before)
        R.apply(before, uid, sess, note="-", turn_n=3)
        self.assertEqual(before, snap)


if __name__ == "__main__":
    unittest.main()
