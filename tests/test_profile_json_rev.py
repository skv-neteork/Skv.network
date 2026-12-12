"""JSON profile ops must move profile_version, including confirm and dismiss."""
import json
import os
import sqlite3
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))


class _Open:
    def __init__(self, conn):
        self._c = conn

    def close(self):
        return None

    def __getattr__(self, name):
        return getattr(self._c, name)


class ProfileJsonRev(unittest.TestCase):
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
        import app.cube_consent as cc
        self._cc = cc
        self._old_observe = cc.observe
        cc.observe = lambda *a, **k: None

    def tearDown(self):
        self.P._db = self._old_db
        self.P.SHARED_DB = self._old_shared
        self._cc.observe = self._old_observe
        self.conn.close()
        for path in (self.db_path, self.flags):
            if path and os.path.exists(path):
                os.remove(path)

    def _add(self, text="always cite the event id"):
        op = {"op": "add", "kind": "rule", "scope": "global", "text": text, "ev": ["this"]}
        return op

    def test_json_string_and_double_encoded_and_ops_wrapper_change_version(self):
        empty = self.P.version(self.conn)
        one = json.dumps([self._add("always cite the event id")])
        got = self.P.apply("u1", "u1::e1", "msg", "ans", one)
        self.assertFalse(got.get("profile_errors"), got.get("profile_errors"))
        self.assertNotEqual(got["profile_version"], empty)
        self.assertEqual(got["duty_result"]["status"], "ACCEPTED")
        v1 = got["profile_version"]

        wrapped = {"ops": [self._add("always name the file before editing")]}
        got = self.P.apply("u1", "u1::e2", "msg", "ans", wrapped)
        self.assertFalse(got.get("profile_errors"), got.get("profile_errors"))
        self.assertNotEqual(got["profile_version"], v1)

        blob = json.dumps(json.dumps([self._add("always run the narrow test")]))
        got = self.P.apply("u1", "u1::e3", "msg", "ans", blob)
        self.assertFalse(got.get("profile_errors"), got.get("profile_errors"))
        self.assertEqual(got["duty_result"]["status"], "ACCEPTED")

    def test_confirm_and_dismiss_move_version_in_the_same_second(self):
        got = self.P.apply("u1", "u1::e1", "msg", "ans", [self._add()])
        pid = got["profile_applied"][0]["id"]
        v1 = got["profile_version"]
        got = self.P.apply("u1", "u1::e2", "msg", "ans", [{"op": "confirm", "id": pid}])
        self.assertFalse(got.get("profile_errors"), got.get("profile_errors"))
        self.assertNotEqual(got["profile_version"], v1)
        self.assertEqual(got["duty_result"]["status"], "ACCEPTED")

        self.conn.execute(
            "INSERT INTO profile_duties (id, kind, event_id, signal, status, opened_turn) VALUES (?,?,?,?,?,?)",
            ("pd_one", "profile_candidate", "u1::e1", "always", "open", 1),
        )
        self.conn.commit()
        before = self.P.version(self.conn)
        got = self.P.apply(
            "u1", "u1::e3", "msg", "ans",
            [{"op": "dismiss", "duty_id": "pd_one", "reason": "not a lasting rule"}],
        )
        self.assertFalse(got.get("profile_errors"), got.get("profile_errors"))
        self.assertNotEqual(got["profile_version"], before)
        status = self.conn.execute("SELECT status FROM profile_duties WHERE id='pd_one'").fetchone()[0]
        self.assertEqual(status, "resolved")

    def test_short_retract_does_not_move_version(self):
        got = self.P.apply("u1", "u1::e1", "msg", "ans", [self._add()])
        pid = got["profile_applied"][0]["id"]
        v1 = got["profile_version"]
        got = self.P.apply("u1", "u1::e2", "msg", "ans", [{"op": "retract", "id": pid, "reason": "no"}])
        self.assertTrue(got.get("profile_errors"))
        self.assertEqual(got["duty_result"]["status"], "REJECTED")
        self.assertTrue(got["duty_result"]["missing"])
        self.assertEqual(self.P.version(self.conn), v1)

    def test_repeat_add_is_accepted_noop_and_closes_the_duty(self):
        got = self.P.apply("u1", "u1::e1", "msg", "ans", [self._add("always cite the event id")])
        pid = got["profile_applied"][0]["id"].replace("prof:", "")
        self.conn.execute(
            "INSERT INTO profile_duties (id, kind, event_id, signal, ref_ids, status, opened_turn) VALUES (?,?,?,?,?,?,?)",
            ("pd_row", "profile_unconfirmed", "u1::e1", "rule", json.dumps([pid]), "open", 1),
        )
        self.conn.commit()
        before = self.P.version(self.conn)
        got = self.P.apply("u1", "u1::e2", "msg", "ans", [self._add("always cite the event id")])
        self.assertFalse(got.get("profile_errors"), got.get("profile_errors"))
        self.assertEqual(got["duty_result"]["status"], "ACCEPTED_NOOP")
        self.assertNotEqual(got["profile_version"], before)
        status = self.conn.execute("SELECT status FROM profile_duties WHERE id='pd_row'").fetchone()[0]
        self.assertEqual(status, "resolved")

    def test_repeat_add_closes_a_profile_candidate(self):
        text = "always keep the candidate event"
        got = self.P.apply("u1", "u1::e1", "msg", "ans", [self._add(text)])
        self.assertFalse(got.get("profile_errors"), got.get("profile_errors"))
        self.conn.execute(
            "INSERT INTO profile_duties (id, kind, event_id, signal, status, opened_turn) VALUES (?,?,?,?,?,?)",
            ("pd_cand", "profile_candidate", "u1::e9", "always", "open", 1),
        )
        self.conn.commit()
        op = self._add(text)
        op["ev"] = ["u1::e9"]
        got = self.P.apply("u1", "u1::e9", "msg", "ans", [op])
        self.assertEqual(got["duty_result"]["status"], "ACCEPTED_NOOP")
        status = self.conn.execute("SELECT status FROM profile_duties WHERE id='pd_cand'").fetchone()[0]
        self.assertEqual(status, "resolved")

    def test_bare_brace_stays_invalid_json(self):
        errs, _kept = self.P.validate(self.conn, "u1", "{")
        self.assertEqual(getattr(errs, "ignored", [])[0]["reason"], "invalid_json")

    def test_split_portfolio_peels_a_profile_json_string(self):
        from app.t89_rules import split_portfolio
        raw = json.dumps([self._add()])
        kept, portfolio = split_portfolio(raw)
        self.assertEqual(portfolio, [])
        self.assertEqual(kept[0]["op"], "add")


if __name__ == "__main__":
    unittest.main()
