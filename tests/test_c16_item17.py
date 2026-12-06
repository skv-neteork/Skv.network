"""C16 item 17: duty_rules counters reset when a duty is closed (l2 / profile / dismissal), pause is close_pause (10)."""
import os
import sqlite3
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "src")))
os.environ.pop("SKV_DUTY_RULES", None)
from app import duty_rules as DR  # noqa: E402


class CloseResetTests(unittest.TestCase):
    def setUp(self):
        self.db = tempfile.mktemp(suffix=".db")
        self.nosh = "/nonexistent_shared.db"
        self._old_db = DR.DB

    def tearDown(self):
        DR.DB = self._old_db
        if os.path.exists(self.db):
            os.remove(self.db)

    def t(self, **kw):
        kw.setdefault("db", self.db); kw.setdefault("shared_db", self.nosh)
        return DR.on_turn("u@x", "s1", **kw) or {}

    def row(self, duty):
        c = sqlite3.connect(self.db)
        try:
            x = c.execute("select ignored, pinned, pending, done_n, snooze_until from dr_duty where user='u@x' and scope='s1' and duty=?", (duty,)).fetchone()
            n = c.execute("select turn_n from dr_scope where user='u@x' and scope='s1'").fetchone()
            return dict(zip(("ignored", "pinned", "pending", "done", "snooze"), x)), (n[0] if n else 0)
        finally:
            c.close()

    def pin(self, duty, n=8):
        """Ignore `duty` until it is pinned (MANDATORY)."""
        app = {duty: True}
        for _ in range(n):
            self.t(events={duty}, applicable=app)
        r, _ = self.row(duty)
        self.assertEqual(r["pinned"], 1)
        self.assertGreaterEqual(r["ignored"], 4)

    def mandatory(self, out, duty):
        return any(x.startswith("Overdue duty %s " % duty) for x in out.get("rules", []))

    def test_note_closed_resets_pinned_l2(self):
        self.pin("l2")
        self.assertTrue(DR.note_closed("u@x", "s1", "l2", db=self.db))
        r, n = self.row("l2")
        self.assertEqual((r["ignored"], r["pinned"], r["pending"]), (0, 0, 0))
        self.assertEqual(r["done"], 1)
        self.assertEqual(r["snooze"], n + 10)
        for _ in range(9):   # stale applicable/events flags do not bring the reminder back inside the pause
            out = self.t(events={"l2"}, applicable={"l2": True})
            self.assertFalse(any(x.startswith(("RULE L2:", "Overdue duty l2 ")) for x in out.get("rules", [])), out)
            self.assertEqual(self.row("l2")[0]["ignored"], 0)

    def test_note_closed_is_idempotent_after_on_turn_close(self):
        self.pin("l2")
        self.t(done={"l2"})
        r, _ = self.row("l2")
        self.assertEqual(r["done"], 1)
        self.assertFalse(DR.note_closed("u@x", "s1", "l2", db=self.db))
        self.assertEqual(self.row("l2")[0]["done"], 1)

    def test_on_turn_close_uses_pause_not_30(self):
        self.pin("l2")
        self.t(done={"l2"})
        r, n = self.row("l2")
        self.assertEqual(r["snooze"], n + 10)
        self.assertEqual((r["ignored"], r["pinned"]), (0, 0))

    def test_profile_add_closes_and_pauses(self):
        self.pin("profile")
        out = self.t(done={"profile"})
        self.assertFalse(self.mandatory(out, "profile"))
        r, n = self.row("profile")
        self.assertEqual((r["ignored"], r["pinned"], r["done"], r["snooze"]), (0, 0, 1, n + 10))

    def test_dismissal_rule_profile_resets_and_pauses_without_done(self):
        self.pin("profile")
        out = self.t(dismissed={"profile": "no lasting rule here"})
        self.assertFalse(self.mandatory(out, "profile"))
        r, n = self.row("profile")
        self.assertEqual((r["ignored"], r["pinned"], r["pending"]), (0, 0, 0))
        self.assertEqual(r["done"], 0)             # a rejected/dismissed reminder is not a done
        self.assertEqual(r["snooze"], n + 30)
        for _ in range(5):
            self.assertFalse(any(x.startswith(("RULE profile:", "Overdue duty profile ")) for x in self.t(events={"profile"}, applicable={"profile": True}).get("rules", [])))

    def test_signals_dismissal_needs_reason(self):
        _d, dis, _e, _a = DR.signals({"duty": "rule_profile", "duty_reason": "ok"}, {})
        self.assertEqual(dis, {})
        _d, dis, _e, _a = DR.signals({"duty": "rule_profile", "duty_reason": "nothing lasting said"}, {})
        self.assertIn("profile", dis)

    def test_signals_l2_close_forms(self):
        for f in ({"l2_map": "x"}, {"l2_summary": "x"}, {"l2_closed": True}, {"l2_ok": "yes"}, {"l2_action": "ok"}, {"l2_action": "edit: text"}):
            self.assertIn("l2", DR.signals(f, {})[0], f)
        self.assertNotIn("l2", DR.signals({"l2_closed": "false", "l2_action": "skip"}, {})[0])

    def test_cube_snooze_is_cooldown_once(self):
        self.pin("cube")
        self.t(done={"cube"})
        r, n = self.row("cube")
        self.assertEqual(r["snooze"], n + DR.cube_duty_cooldown())
        self.assertEqual((r["ignored"], r["pinned"], r["done"]), (0, 0, 1))

    def test_note_closed_unknown_duty_or_empty_user(self):
        self.assertFalse(DR.note_closed("u@x", "s1", "nope", db=self.db))
        self.assertFalse(DR.note_closed("", "s1", "l2", db=self.db))

    def test_settle_l2_closed_resets_counters(self):
        from app import duty_close
        self.pin("l2")
        DR.DB = self.db
        resp = {"l2_closed": True, "duties": []}
        duty_close.settle(resp, {}, tempfile.mktemp(suffix=".db"), "u@x", "s1", 5)
        r, _ = self.row("l2")
        self.assertEqual((r["ignored"], r["pinned"]), (0, 0))
        self.assertEqual(r["done"], 1)

    def test_settle_without_l2_closed_leaves_counters(self):
        from app import duty_close
        self.pin("l2")
        DR.DB = self.db
        before, _ = self.row("l2")
        duty_close.settle({"duties": []}, {}, tempfile.mktemp(suffix=".db"), "u@x", "s1", 5)
        self.assertEqual(self.row("l2")[0], before)


if __name__ == "__main__":
    unittest.main()

