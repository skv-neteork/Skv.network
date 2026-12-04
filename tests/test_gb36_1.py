"""GB-36 C1: every profile op returns an explicit result. No embed, no /data/skv."""
import os
import sqlite3
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "mcp"))

JUNK = "User said: «Правило Гугла о слое устойчивых фактов, нужен ли JSON»"


class _Open:
    """apply() closes the connection. Tests keep the same sqlite connection."""

    def __init__(self, conn):
        self._c = conn

    def close(self):
        return None

    def __getattr__(self, name):
        return getattr(self._c, name)


class TestGb36ProfileAcks(unittest.TestCase):
    def setUp(self):
        fd, self.db_path = tempfile.mkstemp(suffix=".db")
        os.close(fd)
        self.flags = self.db_path + ".flags"
        self.conn = sqlite3.connect(self.db_path)
        self.conn.execute("CREATE TABLE event_metadata (event_id TEXT)")
        import app.profile as P
        self.P = P
        self._old_shared = P.SHARED_DB
        self._old_db = P._db
        P.SHARED_DB = self.flags
        P.ensure(self.conn)
        P._db = lambda uid: _Open(self.conn)
        P.set_flag("u1", True)
        now = "2026-01-01 00:00:00"
        self.conn.execute(
            "INSERT INTO profile_rows (id, kind, text, scope, status, source_event_ids, author, confidence, priority, created_at, updated_at) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            ("p_21417be5", "rule", JUNK, "global", "active", "[]", "server_fallback", 0.55, 2, now, now),
        )
        self.conn.execute(
            "INSERT INTO profile_duties (id, kind, event_id, signal, status, opened_turn) VALUES (?,?,?,?,?,?)",
            ("pd_8dfa5a76", "profile_candidate", "e1", "question", "fallback", 1),
        )
        self.conn.execute(
            "INSERT INTO profile_duties (id, kind, event_id, signal, status, opened_turn) VALUES (?,?,?,?,?,?)",
            ("pd_c58da76c", "profile_unconfirmed", "e1", "confirm or retract", "open", 1),
        )
        self.conn.commit()

    def tearDown(self):
        self.P._db = self._old_db
        self.P.SHARED_DB = self._old_shared
        self.conn.close()
        for p in (self.db_path, self.flags):
            if p and os.path.exists(p):
                os.remove(p)

    def _status(self, table, key, col="status"):
        return self.conn.execute("SELECT %s FROM %s WHERE id=?" % (col, table), (key,)).fetchone()[0]

    def test_closed_dismiss_is_explicit_on_the_turn_tool(self):
        import mcp_skv
        ops = [{"op": "dismiss", "duty_id": "pd_8dfa5a76", "reason": "duty already closed as fallback"}]
        pc = self.P.precheck("u1", ops)
        self.assertTrue(pc.get("errors"))
        self.assertEqual(pc["profile_ignored"][0]["reason"], "duty_closed")
        self.assertEqual(pc["profile_results"][0]["status"], "rejected")
        self.assertEqual(pc["profile_results"][0]["error"], "duty_closed")
        self.assertIn("open", pc["profile_results"][0]["hint"])
        rev = mcp_skv.profile_revise_response(ops, pc)
        self.assertEqual(rev["verdict"], "revise")
        self.assertFalse(rev["saved"])
        self.assertIsNone(rev["seal"])
        self.assertEqual(rev["profile_results"][0]["error"], "duty_closed")
        self.assertEqual(rev["profile_results"][0]["op"], "dismiss")
        self.assertIn("profile_ignored", rev)

    def test_retract_with_duty_id_applies_through_the_turn_tool(self):
        import mcp_skv
        ops = [{"op": "retract", "id": "prof:p_21417be5", "duty_id": "pd_c58da76c", "reason": "question stored as a rule"}]
        pc = self.P.precheck("u1", ops)
        self.assertFalse(pc.get("errors"), pc.get("errors"))
        applied = self.P.apply("u1", "u1::e1", "", "", ops)
        self.assertFalse(applied.get("profile_errors"), applied.get("profile_errors"))
        fields = mcp_skv.profile_pass_fields(pc, {"status": "ok", **applied})
        self.assertEqual(fields["profile_results"][0]["status"], "applied")
        self.assertEqual(fields["profile_results"][0]["op"], "retract")
        self.assertEqual(fields["profile_results"][0]["id"], "prof:p_21417be5")
        self.assertEqual(fields["profile_results"][0]["duty_id"], "pd_c58da76c")
        self.assertEqual(self._status("profile_rows", "p_21417be5"), "retracted")
        self.assertEqual(self._status("profile_duties", "pd_c58da76c"), "resolved")

    def test_closed_duty_id_does_not_drop_retract(self):
        ops = [{"op": "retract", "id": "prof:p_21417be5", "duty_id": "pd_8dfa5a76", "reason": "question stored as a rule"}]
        applied = self.P.apply("u1", "u1::e1", "", "", ops)
        row = applied["profile_results"][0]
        self.assertEqual(row["status"], "applied")
        self.assertEqual(row["duty_status"], "fallback")
        self.assertEqual(self._status("profile_rows", "p_21417be5"), "retracted")
        self.assertEqual(self._status("profile_duties", "pd_8dfa5a76"), "fallback")

    def test_confirm_shape_applies(self):
        ops = [{"op": "confirm", "id": "prof:p_21417be5"}]
        applied = self.P.apply("u1", "u1::e1", "", "", ops)
        self.assertEqual(applied["profile_results"][0]["status"], "applied")
        self.assertEqual(applied["profile_results"][0]["op"], "confirm")
        self.assertEqual(self._status("profile_rows", "p_21417be5"), "active")

    def test_wrong_shapes_name_the_accepted_shape(self):
        import mcp_skv
        cases = [
            ([{"op": "delete", "id": "prof:p_21417be5"}], "bad_op"),
            ([{"op": "retract", "reason": "long enough"}], "missing_id"),
            ([{"op": "dismiss", "reason": "long enough reason"}], "missing_duty_id"),
            ([{"op": "retract", "prof_id": "prof:p_21417be5", "reason": "wrong key name"}], "bad_key"),
            ("dismiss this duty now", "invalid_json"),
            ([{"op": "retract", "id": "prof:p_21417be5", "reason": "no"}], "reason_short"),
        ]
        for ops, code in cases:
            pc = self.P.precheck("u1", ops)
            self.assertTrue(pc.get("errors"), ops)
            hit = pc["profile_results"][0]
            self.assertEqual(hit["status"], "rejected", ops)
            self.assertEqual(hit["error"], code, ops)
            self.assertTrue(hit.get("hint"), ops)
            rev = mcp_skv.profile_revise_response(ops, pc)
            self.assertEqual(rev["verdict"], "revise")
            self.assertEqual(rev["profile_results"][0]["error"], code)

    def test_valid_op_is_not_applied_when_a_sibling_is_rejected(self):
        ops = [
            {"op": "retract", "id": "prof:p_21417be5", "reason": "question stored as a rule"},
            {"op": "nope"},
        ]
        applied = self.P.apply("u1", "u1::e1", "", "", ops)
        self.assertEqual(applied["profile_results"][0]["error"], "not_applied")
        self.assertEqual(applied["profile_results"][1]["error"], "bad_op")
        self.assertEqual(self._status("profile_rows", "p_21417be5"), "active")

    def test_precheck_http_failure_is_not_a_silent_pass(self):
        import mcp_skv
        ops = [{"op": "retract", "id": "prof:p_21417be5", "duty_id": "pd_c58da76c", "reason": "question stored as a rule"}]
        rev = mcp_skv.profile_revise_response(ops, {"ok": False, "status": 503, "error": "down"})
        self.assertEqual(rev["verdict"], "revise")
        self.assertFalse(rev["saved"])
        self.assertEqual(rev["profile_results"][0]["error"], "precheck_failed")
        self.assertEqual(rev["profile_results"][0]["status"], "rejected")

    def test_old_precheck_without_results_still_surfaces_the_reason(self):
        import mcp_skv
        ops = [{"op": "dismiss", "duty_id": "pd_8dfa5a76", "reason": "duty already closed as fallback"}]
        pc = {"ok": False, "errors": ["profile[0]: duty pd_8dfa5a76 is already fallback"],
              "profile_ignored": [{"op_index": 0, "reason": "duty_closed"}]}
        rev = mcp_skv.profile_revise_response(ops, pc)
        self.assertEqual(rev["profile_results"][0]["error"], "duty_closed")
        self.assertIn("profile_ignored", rev)

    def test_layer_off_ack_reaches_the_turn_tool(self):
        import mcp_skv
        self.P.set_flag("u1", False)
        ops = [{"op": "dismiss", "duty_id": "pd_8dfa5a76", "reason": "duty already closed as fallback"}]
        pc = self.P.precheck("u1", ops)
        self.assertFalse(pc.get("errors"))
        self.assertEqual(pc["profile_results"][0]["error"], "profile_off")
        self.assertIsNone(mcp_skv.profile_revise_response(ops, pc))
        fields = mcp_skv.profile_pass_fields(pc, {"status": "ok"})
        self.assertEqual(fields["profile_results"][0]["status"], "rejected")
        self.assertEqual(fields["profile_results"][0]["error"], "profile_off")

    def test_fallback_does_not_make_a_rule_from_a_question(self):
        P = self.P
        self.assertTrue(P.is_rule_junk(JUNK))
        self.assertEqual(P._fallback_rows(JUNK, "правило"), [])
        self.assertEqual(P._extractive_row(JUNK, "правило"), [])
        for sample in (
            "Нужен ли JSON?",
            "Надо ли хранить это правилом?",
            "Как хранить факты?",
            "Do I need JSON for this layer?",
            "Should I store this as a rule?",
            "What is the stable fact layer?",
            "A short recap of the last turn",
            "Это пересказ обсуждения",
        ):
            self.assertTrue(P.is_rule_junk(sample), sample)
            self.assertEqual(P._fallback_rows(sample, "rule"), [])
        plain = "The owner always wants the answer in Russian."
        self.assertFalse(P.is_rule_junk(plain))
        row = P._extractive_row(plain, "owner")
        self.assertEqual(len(row), 1)
        self.assertNotIn("User said", row[0]["text"])
        self.assertNotEqual(row[0]["kind"], "fact")
        self.assertEqual(P._keep_fallback_rows(plain, [{"kind": "rule", "text": JUNK}]), [])
        self.assertEqual(P._keep_fallback_rows(JUNK, [{"kind": "prohibition", "text": "Never ask again."}]), [])
        self.assertEqual(P._keep_fallback_rows(plain, [{"kind": "fact", "text": "The owner runs a small studio"}]), [])
        self.assertEqual(P._keep_fallback_rows(plain, [{"kind": "decision", "text": "Is JSON needed?"}]), [])


if __name__ == "__main__":
    unittest.main()
