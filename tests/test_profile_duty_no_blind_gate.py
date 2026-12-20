"""Tests for Task 2: profile duties always include concrete rule IDs/texts/actions,
and empty/orphaned profile duties never trigger context_gate='GATED'."""
import json
import os
import sqlite3
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

from app import duty_close as DC
from app import duty_now as DN
from app import profile as P


class TestProfileDutyNoBlindGate(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = os.path.join(self.tmp.name, "test_u.db")
        self.conn = sqlite3.connect(self.db_path)
        P.ensure(self.conn)
        self.conn.execute(
            "CREATE TABLE IF NOT EXISTS event_metadata (event_id TEXT PRIMARY KEY, raw_dialogue TEXT)"
        )
        self.conn.commit()

    def tearDown(self):
        self.conn.close()
        self.tmp.cleanup()

    def test_profile_unconfirmed_includes_id_text_and_exact_close_syntax(self):
        self.conn.execute(
            "INSERT INTO profile_rows (id, kind, text, scope, status, author, source_event_ids, created_at, updated_at) "
            "VALUES (?,?,?,?,?,?,?,?,?)",
            ("p_abc12345", "rule", "Always reply in concise bullet points", "global", "active", "server_fallback", '["u::ev1"]', "2026-12-20", "2026-12-20"),
        )
        self.conn.execute(
            "INSERT INTO profile_duties (id, kind, event_id, signal, ref_ids, opened_turn, status) "
            "VALUES (?,?,?,?,?,?,?)",
            ("pd_11112222", "profile_unconfirmed", "u::ev1", "fallback", json.dumps(["p_abc12345"]), 1, "open"),
        )
        self.conn.commit()

        rows = P.duties(self.conn, tn=2)
        self.assertEqual(len(rows), 1)
        d = rows[0]
        self.assertEqual(d["id"], "pd_11112222")
        self.assertEqual(d["ids"], ["prof:p_abc12345"])
        self.assertEqual(len(d["rules"]), 1)
        self.assertEqual(d["rules"][0]["id"], "prof:p_abc12345")
        self.assertIn("concise bullet points", d["rules"][0]["text"])
        self.assertIn("prof:p_abc12345", d["do"])
        self.assertIn("pd_11112222", d["do"])
        self.assertIn('"op":"confirm"', d["do"])
        self.assertIn('"op":"retract"', d["do"])

        # present_one must NOT overwrite the concrete do with a blind generic string
        presented = DC.present_one([d, {"id": "vote", "do": "cube_vote"}])
        prof_shown = next(x for x in presented if isinstance(x, dict) and x.get("id") == "pd_11112222")
        self.assertIn("prof:p_abc12345", prof_shown["do"])
        self.assertIn("concise bullet points", prof_shown["do"])

        # duty_now.apply renders concrete ids + rules + how
        state = {"miss": {}, "turn": 0, "urgent_turn": 0}
        resp = DN.apply({"saved": True, "seal": "#1", "facts": [{"fact": "ok"}], "profile_duties": rows}, {"state": state})
        dn = resp.get("duty_now") or {}
        self.assertEqual(dn.get("id"), "pd_11112222")
        self.assertEqual(dn["draft"]["ids"], ["prof:p_abc12345"])
        self.assertEqual(dn["draft"]["rules"][0]["id"], "prof:p_abc12345")
        self.assertTrue(dn["draft"]["how"])

    def test_orphaned_profile_duty_is_auto_resolved_and_skipped(self):
        # Duty points to a missing/non-active profile row (or empty ref_ids)
        self.conn.execute(
            "INSERT INTO profile_duties (id, kind, event_id, signal, ref_ids, opened_turn, status) "
            "VALUES (?,?,?,?,?,?,?)",
            ("pd_34a5fb0c", "profile_unconfirmed", "u::ev9", "fallback", json.dumps([]), 1, "open"),
        )
        self.conn.commit()

        rows = P.duties(self.conn, tn=5)
        self.assertEqual(rows, [])
        status = self.conn.execute("SELECT status FROM profile_duties WHERE id='pd_34a5fb0c'").fetchone()[0]
        self.assertEqual(status, "resolved")

    def test_blind_empty_profile_duty_never_triggers_gated(self):
        # Reproduce exact live bug from 2026-12-20: pd_34a5fb0c with empty ids/how and generic do
        blind_duty = {
            "id": "pd_34a5fb0c",
            "kind": "profile",
            "do": "Profile: confirm, dismiss, or retract this duty. DONE, SNOOZE(N) with N from 1 to 50, or KEEP.",
            "ids": [],
        }
        state = {"miss": {"profile": 4}, "turn": 4, "urgent_turn": 0}
        for turn_i in range(5, 10):
            resp = DN.apply(
                {
                    "saved": True,
                    "seal": "#%d" % turn_i,
                    "facts": [{"ev": "e1", "fact": "important context"}],
                    "memory": {"hits": ["[m1 ev:e1] important context"], "shown": 1, "pool": 1},
                    "duties": [blind_duty],
                },
                {"state": state, "message": "hello"},
            )
            self.assertNotEqual(resp.get("context_gate"), "GATED")
            self.assertIsNone(resp.get("duty_now"))
            self.assertEqual(resp["memory"]["shown"], 1)


if __name__ == "__main__":
    unittest.main()
