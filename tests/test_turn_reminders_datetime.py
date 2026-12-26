"""Targeted tests for SKV turn_reminders date+time (MSK) and date-only compatibility."""
import os
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "src")))

from app import shelves
from app import turn_reminders as R

MSK = timezone(timedelta(hours=3))


class TurnRemindersDateTime(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self._old = shelves.BASE_DIR
        shelves.BASE_DIR = self.tmp.name
        shelves._ready.clear()

    def tearDown(self):
        shelves.BASE_DIR = self._old
        shelves._ready.clear()
        self.tmp.cleanup()

    def test_datetime_reminder_not_firing_before_hhmm_same_day(self):
        uid, sess = "dt1", "s"
        t_set = datetime(2026, 12, 26, 18, 23, tzinfo=MSK)
        t_1831 = datetime(2026, 12, 26, 18, 31, tzinfo=MSK)
        t_2159 = datetime(2026, 12, 26, 21, 59, 59, tzinfo=MSK)

        resp = {"verdict": "pass"}
        R.apply(resp, uid, sess, note="remind 2026-12-26 22:00: check video limit | quota resets | done", turn_n=1, now=t_set)
        self.assertNotIn("reminders", resp)

        resp2 = {"verdict": "pass"}
        R.apply(resp2, uid, sess, note="-", turn_n=2, now=t_1831)
        self.assertNotIn("reminders", resp2)

        resp3 = {"verdict": "pass"}
        R.apply(resp3, uid, sess, note="-", turn_n=3, now=t_2159)
        self.assertNotIn("reminders", resp3)

    def test_datetime_reminder_fires_at_and_after_hhmm_same_day(self):
        uid, sess = "dt2", "s"
        t_set = datetime(2026, 12, 26, 18, 23, tzinfo=MSK)
        t_2200 = datetime(2026, 12, 26, 22, 0, tzinfo=MSK)
        t_2205 = datetime(2026, 12, 26, 22, 5, tzinfo=MSK)

        R.apply({"verdict": "pass"}, uid, sess, note="remind 2026-12-26 22:00: check video limit", turn_n=1, now=t_set)

        at_due = {"verdict": "pass"}
        R.apply(at_due, uid, sess, note="-", turn_n=2, now=t_2200)
        self.assertEqual(len(at_due.get("reminders") or []), 1)
        rid = at_due["reminders"][0]["id"]
        self.assertEqual(at_due["reminders"][0]["do"], "check video limit")

        after_due = {"verdict": "pass"}
        R.apply(after_due, uid, sess, note="-", turn_n=3, now=t_2205)
        self.assertEqual(len(after_due.get("reminders") or []), 1)

        closed = {"verdict": "pass"}
        R.apply(closed, uid, sess, note="remind done %s" % rid, turn_n=4, now=t_2205)
        self.assertNotIn("reminders", closed)

    def test_datetime_variants_tz_and_midnight(self):
        uid, sess = "dt3", "s"
        t_set = datetime(2026, 12, 26, 18, 23, tzinfo=MSK)

        # Explicit MSK / МСК / ISO-T / UTC / +03:00
        for note in (
            "remind 2026-12-26 22:00 MSK: task msk",
            "remind 2026-12-26 22:00 МСК: task ru",
            "remind 2026-12-26T22:00: task iso",
            "remind 2026-12-26 19:00 UTC: task utc",
            "remind 2026-12-26 22:00+03:00: task offset",
            "remind today 22:00: task today",
        ):
            op, spec = R.parse_remind(note)
            self.assertEqual(op, "set", note)
            due_ts = R._due_at(spec["at"], t_set.timestamp())
            self.assertEqual(due_ts, datetime(2026, 12, 26, 22, 0, tzinfo=MSK).timestamp(), note)

        # Midnight 00:30 must not fall back to 09:00
        op, spec = R.parse_remind("remind 2026-12-27 00:30: midnight check")
        self.assertEqual(op, "set")
        R.add(uid, sess, spec, turn_n=1, now=t_set)
        self.assertEqual(R.due(uid, sess, turn_n=2, now=datetime(2026, 12, 27, 0, 29, tzinfo=MSK)), [])
        fired = R.due(uid, sess, turn_n=3, now=datetime(2026, 12, 27, 0, 30, tzinfo=MSK))
        self.assertEqual(len(fired), 1)
        self.assertEqual(fired[0]["do"], "midnight check")

    def test_date_only_reminder_backward_compatibility(self):
        uid, sess = "dt4", "s"
        t_set = datetime(2026, 12, 26, 18, 23, tzinfo=MSK)

        R.apply({"verdict": "pass"}, uid, sess, note="remind 2026-12-27: morning standup", turn_n=1, now=t_set)
        R.apply({"verdict": "pass"}, uid, sess, note="remind tomorrow: tomorrow task", turn_n=1, now=t_set)

        before_9 = {"verdict": "pass"}
        R.apply(before_9, uid, sess, note="-", turn_n=2, now=datetime(2026, 12, 27, 8, 59, tzinfo=MSK))
        self.assertNotIn("reminders", before_9)

        at_9 = {"verdict": "pass"}
        R.apply(at_9, uid, sess, note="-", turn_n=3, now=datetime(2026, 12, 27, 9, 0, tzinfo=MSK))
        dos = sorted(r["do"] for r in (at_9.get("reminders") or []))
        self.assertEqual(dos, ["morning standup", "tomorrow task"])

    def test_invalid_or_past_datetime_rejected(self):
        uid = "dt5"
        t_now = datetime(2026, 12, 26, 18, 23, tzinfo=MSK)
        with self.assertRaises(ValueError):
            R.add(uid, "s", {"do": "past today", "at": "2026-12-26 18:00"}, turn_n=1, now=t_now)
        with self.assertRaises(ValueError):
            R.add(uid, "s", {"do": "bad hour", "at": "2026-12-26 25:00"}, turn_n=1, now=t_now)
        with self.assertRaises(ValueError):
            R.add(uid, "s", {"do": "bad date", "at": "2026-02-30 12:00"}, turn_n=1, now=t_now)


if __name__ == "__main__":
    unittest.main()
