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

    def test_bare_id_and_prefixed_id_are_the_same_row(self):
        got = self.P.apply("u1", "u1::e1", "msg", "ans", [self._add()])
        full = got["profile_applied"][0]["id"]
        bare = full.replace("prof:", "")
        self.assertTrue(full.startswith("prof:"))
        self.assertTrue(bare.startswith("p_"))
        err_b, ops_b = self.P.validate(self.conn, "u1", [{"op": "confirm", "id": bare}])
        err_f, ops_f = self.P.validate(self.conn, "u1", [{"op": "confirm", "id": full}])
        self.assertFalse(list(err_b), list(err_b))
        self.assertFalse(list(err_f), list(err_f))
        self.assertEqual(ops_b[0]["id"], bare)
        self.assertEqual(ops_f[0]["id"], bare)
        got = self.P.apply("u1", "u1::e2", "msg", "ans", [{"op": "confirm", "id": bare}])
        self.assertFalse(got.get("profile_errors"), got.get("profile_errors"))
        self.assertEqual(got["duty_result"]["status"], "ACCEPTED")
        # Duty ref_ids with bare or prof:-prefixed row ids normalize cleanly without prof:prof:
        self.conn.execute(
            "INSERT INTO profile_duties (id, kind, status, ref_ids, opened_turn) VALUES (?,?,?,?,?)",
            ("pd_pref", "server_fallback", "open", json.dumps([full, bare]), 1),
        )
        self.conn.commit()
        listed = self.P.duties(self.conn, 1)
        d_pref = next(d for d in listed if d["id"] == "pd_pref")
        self.assertEqual(d_pref["ids"], [full, full])
        # Dismiss and row-duty close accept prof:-prefixed duty_id / row_id as well
        self.P._close_row_duties(self.conn, "  " + full + "  ")
        st = self.conn.execute("SELECT status FROM profile_duties WHERE id='pd_pref'").fetchone()[0]
        self.assertEqual(st, "resolved")
        self.conn.execute(
            "INSERT INTO profile_duties (id, kind, status, ref_ids, opened_turn) VALUES (?,?,?,?,?)",
            ("pd_dis", "profile_candidate", "open", "[]", 1),
        )
        self.conn.commit()
        err_d, ops_d = self.P.validate(self.conn, "u1", [{"op": "dismiss", "duty_id": "prof:pd_dis", "reason": "one-off request, not a rule"}])
        self.assertFalse(list(err_d), list(err_d))
        self.assertEqual(ops_d[0]["duty_id"], "pd_dis")

    def test_broken_profile_is_revise_without_draft_and_with_draft(self):
        import tempfile
        sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "mcp"))
        import mcp_skv
        ops = [{"op": "retract", "id": "p_missing", "reason": "no"}]
        seen = {}

        def fake(method, path, body=None, **kwargs):
            seen["path"] = path
            return {
                "ok": False,
                "errors": ["profile[0]: reason too short"],
                "profile_ignored": [{"op_index": 0, "reason": "reason_short"}],
            }

        old = mcp_skv._req
        mcp_skv._req = fake
        try:
            out = mcp_skv._no_draft_profile(ops, None)
            self.assertIsNone(mcp_skv._no_draft_profile("", None))
            self.assertIsNone(mcp_skv._no_draft_profile([], {}))
            self.assertIsNone(mcp_skv._no_draft_profile("[]", "null"))
            self.assertIsNone(mcp_skv._no_draft_profile("[ ]", "{ \n }"))
        finally:
            mcp_skv._req = old
        self.assertEqual(seen.get("path"), "/profile/precheck")
        self.assertEqual(out["verdict"], "revise")
        self.assertFalse(out["saved"])
        self.assertIsNone(out["seal"])
        self.assertTrue(out["profile_errors"])
        drafted = mcp_skv.profile_revise_response(ops, {
            "ok": False,
            "errors": ["profile[0]: reason too short"],
        })
        self.assertEqual(drafted["verdict"], "revise")
        self.assertTrue(drafted["profile_errors"])

        # Real _turn_core(draft="", compact=False and True) keeps context contract + posts l1_summary
        calls = []
        precheck_ok = False

        def fake_turn_req(method, path, body=None, **kwargs):
            calls.append((method, path, body))
            if path == "/profile/precheck":
                if precheck_ok:
                    return {"ok": True, "errors": []}
                return {
                    "ok": False,
                    "errors": ["profile[0]: reason too short"],
                    "profile_ignored": [{"op_index": 0, "reason": "reason_short"}],
                }
            if path == "/remember":
                return {"status": "ok", "l1_accepted": True}
            return {"results": []}

        patches = {
            "_req": fake_turn_req,
            "_not_installed_reply": lambda *a, **k: "",
            "_turn_hits": lambda *a, **k: ("q", [{"event_id": "u1::e1", "time": "2026-12-12", "summary": "saved fact"}]),
            "_board_relevant": lambda *a, **k: {},
            "_profile_rel": lambda *a, **k: {},
            "_ensure_gap_counts": lambda d, *a: d,
            "_last_seal": lambda: 10,
        }
        saved_attrs = {k: getattr(mcp_skv, k) for k in patches}
        with tempfile.TemporaryDirectory() as td:
            old_db = getattr(mcp_skv, "COMPACT_DB", "")
            mcp_skv.COMPACT_DB = os.path.join(td, "compact.db")
            for k, v in patches.items():
                setattr(mcp_skv, k, v)
            try:
                for is_compact in (False, True):
                    calls.clear()
                    raw_res = mcp_skv._turn_core(
                        user_message="hello", draft="", compact=is_compact,
                        profile=ops, l1_summary="A valid summary over forty chars explaining stage one.",
                        source_event_ids="e1",
                    )
                    res = json.loads(raw_res)
                    self.assertEqual(res["mode"], "context")
                    self.assertEqual(res["verdict"], "revise")
                    self.assertFalse(res["saved"])
                    self.assertTrue(res["facts"], is_compact)
                    self.assertIn("self_check", res)
                    self.assertTrue(res["profile_errors"])
                    self.assertTrue(any(p == "/remember" and b.get("l1_summary") for _, p, b in calls), is_compact)

                # Valid profile ops on a context-only turn are applied, not rejected for a missing draft.
                precheck_ok = True
                applied = []

                def fake_apply(uid, eid, user_msg="", answer="", ops=None, review=None, has_l2=False, author="agent", agent_name=""):
                    applied.append(ops)
                    return {"profile_applied": [{"op": "add", "result": "ACCEPTED"}], "profile_results": [{"op": "add", "status": "accepted"}]}

                import app.profile as _profile
                old_apply = _profile.apply
                old_user = mcp_skv.USER
                _profile.apply = fake_apply
                mcp_skv.USER = "u1"
                try:
                    for is_compact in (False, True):
                        applied.clear()
                        raw_ok = mcp_skv._turn_core(
                            user_message="hello", draft="", compact=is_compact,
                            profile=[self._add()],
                        )
                        res_ok = json.loads(raw_ok)
                        self.assertEqual(res_ok["mode"], "context")
                        self.assertNotEqual(res_ok.get("verdict"), "revise")
                        self.assertNotEqual((res_ok.get("profile_results") or [{}])[0].get("error"), "needs_draft")
                        self.assertTrue(applied, is_compact)
                        self.assertEqual(res_ok["profile_applied"][0]["result"], "ACCEPTED")
                finally:
                    _profile.apply = old_apply
                    mcp_skv.USER = old_user
            finally:
                mcp_skv.COMPACT_DB = old_db
                for k, v in saved_attrs.items():
                    setattr(mcp_skv, k, v)

    def test_split_portfolio_peels_a_profile_json_string(self):
        from app.t89_rules import split_portfolio
        raw = json.dumps([self._add()])
        kept, portfolio = split_portfolio(raw)
        self.assertEqual(portfolio, [])
        self.assertEqual(kept[0]["op"], "add")


if __name__ == "__main__":
    unittest.main()
