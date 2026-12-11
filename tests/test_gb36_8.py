"""GB-36 C7: two dismiss ops, L1 cover, seal order, candidates, decimals. No /data/skv."""
import json
import os
import sqlite3
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "mcp"))


class _Open:
    def __init__(self, conn):
        self._c = conn

    def close(self):
        return None

    def __getattr__(self, name):
        return getattr(self._c, name)


class TestGb36C7(unittest.TestCase):
    def setUp(self):
        fd, self.db_path = tempfile.mkstemp(suffix=".db")
        os.close(fd)
        self.flags = self.db_path + ".flags"
        self.conn = sqlite3.connect(self.db_path)
        self.conn.execute("CREATE TABLE event_metadata (event_id TEXT, raw_dialogue TEXT)")
        import app.profile as P
        self.P = P
        self._old_shared = P.SHARED_DB
        self._old_db = P._db
        self._old_rows = P._fallback_rows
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
        self.P._fallback_rows = self._old_rows
        self._cc.observe = self._old_observe
        self.conn.close()
        for p in (self.db_path, self.flags):
            if p and os.path.exists(p):
                os.remove(p)

    def _duty(self, did, status="open", opened=1, event="u1::e1"):
        self.conn.execute(
            "INSERT INTO profile_duties (id, kind, event_id, signal, status, opened_turn) VALUES (?,?,?,?,?,?)",
            (did, "profile_candidate", event, "always", status, opened),
        )
        self.conn.commit()

    def _status(self, did):
        return self.conn.execute("SELECT status FROM profile_duties WHERE id=?", (did,)).fetchone()[0]

    def test_two_dismiss_ops_are_both_applied(self):
        self._duty("pd_one")
        self._duty("pd_two")
        ops = [
            {"op": "dismiss", "duty_id": "pd_one", "reason": "not a lasting rule"},
            {"op": "dismiss", "duty_id": "pd_two", "reason": "also not a lasting rule"},
        ]
        applied = self.P.apply("u1", "u1::e1", "", "", ops)
        self.assertFalse(applied.get("profile_errors"), applied.get("profile_errors"))
        rows = applied["profile_results"]
        self.assertEqual(len(rows), 2, rows)
        self.assertEqual([r["status"] for r in rows], ["applied", "applied"])
        self.assertEqual([r["duty_id"] for r in rows], ["pd_one", "pd_two"])
        self.assertEqual(self._status("pd_one"), "resolved")
        self.assertEqual(self._status("pd_two"), "resolved")

    def test_a_missing_result_is_an_explicit_error(self):
        raw = [
            {"op": "dismiss", "duty_id": "pd_one", "reason": "not a lasting rule"},
            {"op": "dismiss", "duty_id": "pd_two", "reason": "also not a lasting rule"},
        ]
        rows = self.P.profile_results(raw, [], [{"op": "dismiss", "duty_id": "pd_one", "op_index": 0}], done=True)
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[0]["status"], "applied")
        self.assertEqual(rows[1]["status"], "rejected")
        self.assertEqual(rows[1]["error"], "dropped")
        self.assertTrue(rows[1].get("hint"))

    def test_review_dismiss_does_not_hide_a_profile_dismiss(self):
        self._duty("pd_a")
        self._duty("pd_b")
        self._duty("pd_c")
        ops = [
            {"op": "dismiss", "duty_id": "pd_a", "reason": "not a lasting rule"},
            {"op": "dismiss", "duty_id": "pd_b", "reason": "also not a lasting rule"},
        ]
        review = [{"op": "dismiss", "duty_id": "pd_c", "reason": "third duty not lasting"}]
        applied = self.P.apply("u1", "u1::e1", "", "", ops, review)
        rows = applied["profile_results"]
        self.assertEqual([r["duty_id"] for r in rows], ["pd_a", "pd_b"])
        self.assertEqual([r["status"] for r in rows], ["applied", "applied"])
        self.assertEqual(self._status("pd_c"), "resolved")

    def test_dismissed_candidate_is_not_promoted(self):
        self.conn.execute(
            "INSERT INTO event_metadata (event_id, raw_dialogue) VALUES (?, ?)",
            ("u1::e9", "Q: From now on always write the seal first."),
        )
        self._duty("pd_old", status="resolved", opened=0, event="u1::e9")
        self.P._fallback_rows = lambda text, signal: [{"kind": "rule", "text": "Always write the seal first for this user"}]
        self.P._fallback_run("u1", [("pd_old", "u1::e9", "always")])
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM profile_rows").fetchone()[0], 0)
        self.assertEqual(self._status("pd_old"), "resolved")

    def test_fallback_does_not_write_an_undismissed_candidate(self):
        self.conn.execute(
            "INSERT INTO event_metadata (event_id, raw_dialogue) VALUES (?, ?)",
            ("u1::e8", "Q: From now on always write the seal first."),
        )
        self._duty("pd_due", status="fallback", opened=0, event="u1::e8")
        self.P._fallback_rows = lambda text, signal: [{"kind": "rule", "text": "Always write the seal first for this user"}]
        self.P._fallback_run("u1", [("pd_due", "u1::e8", "always")])
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM profile_rows").fetchone()[0], 0)
        n_open = self.conn.execute(
            "SELECT COUNT(*) FROM profile_duties WHERE kind='profile_unconfirmed' AND status='open'"
        ).fetchone()[0]
        self.assertEqual(n_open, 0)
        self.assertEqual(self._status("pd_due"), "fallback")

    def test_same_turn_dismiss_of_an_aged_candidate_is_not_queued(self):
        self.conn.execute(
            "INSERT INTO event_metadata (event_id, raw_dialogue) VALUES (?, ?)",
            ("u1::e7", "Q: From now on always write the seal first."),
        )
        self._duty("pd_age", status="open", opened=0, event="u1::e7")
        self.P._st_set(self.conn, "turn_n", 20)
        self.conn.commit()
        ops = [{"op": "dismiss", "duty_id": "pd_age", "reason": "not a lasting user rule"}]
        applied = self.P.apply("u1", "u1::e7", "", "", ops)
        self.assertEqual(applied["profile_results"][0]["status"], "applied")
        self.assertNotIn("pd_age", applied.get("profile_fallback_started") or [])
        self.assertEqual(self._status("pd_age"), "resolved")
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM profile_rows").fetchone()[0], 0)

    def test_valid_l1_covers_the_head_and_a_rejected_one_says_why(self):
        from app.turn_pack import apply_l1_cover, copy_l1_error
        c = sqlite3.connect(":memory:")
        c.execute("CREATE TABLE event_metadata (event_id TEXT)")
        for i in range(5):
            c.execute("INSERT INTO event_metadata (event_id) VALUES (?)", ("e%d" % i,))
        c.execute("CREATE TABLE summary_l1 (session_id TEXT PRIMARY KEY, summary_text TEXT, from_rowid INT, to_rowid INT)")
        c.execute("INSERT INTO summary_l1 (session_id, summary_text) VALUES ('s1', '')")
        c.execute("INSERT INTO summary_l1 (session_id, summary_text) VALUES ('s2', '')")
        decision = apply_l1_cover(c, "stages: done the work and the outcome", [1], [5], "s1", head=5)
        self.assertTrue(decision["ok"])
        self.assertEqual(decision["to_rowid"], 5)
        covered = c.execute("SELECT to_rowid FROM summary_l1 WHERE session_id='s1'").fetchone()[0]
        head = c.execute("SELECT MAX(rowid) FROM event_metadata").fetchone()[0]
        self.assertEqual(head - covered, 0)
        rejected = apply_l1_cover(c, "stages: nothing was tied to an event", [], [], "s2", head=5)
        self.assertFalse(rejected["ok"])
        self.assertTrue(rejected["error"])
        self.assertIsNone(c.execute("SELECT to_rowid FROM summary_l1 WHERE session_id='s2'").fetchone()[0])
        resp = copy_l1_error({"verdict": "pass"}, {"l1_error": rejected["error"]})
        self.assertEqual(resp["l1_error"], rejected["error"])
        c.close()

    def test_compact_json_starts_with_seal(self):
        from app.turn_pack import seal_first
        body = {"verdict": "pass", "saved": True, "compact": True, "event_id": "e1", "seal": "🔐 SKV | #2·abcd | [READ ✓]"}
        text = json.dumps(seal_first(body), ensure_ascii=False)
        self.assertTrue(text.startswith('{"seal":'))
        full = json.dumps(seal_first({"verdict": "pass", "seal": "🔐 SKV | #2·abcd"}), ensure_ascii=False)
        self.assertTrue(full.startswith('{"verdict":'))
        src_path = os.path.join(os.path.dirname(__file__), "..", "mcp", "mcp_skv.py")
        with open(src_path, encoding="utf-8") as fh:
            src = fh.read()
        self.assertIn("seal_first", src)
        wt = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "mcp"))
        sys.path.insert(0, wt)
        import mcp_skv
        if os.path.abspath(mcp_skv.__file__) == os.path.join(wt, "mcp_skv.py"):
            dumped = mcp_skv._dumps(dict(body))
            self.assertTrue(dumped.startswith('{"seal":'), dumped[:40])

    def test_agent_line_does_not_open_a_candidate(self):
        agent = "Instructions to Build: from now on log map usage in BUILD_PROGRESS."
        user = "From now on always answer in Russian, that is a lasting rule."
        self.P.apply("u1", "u1::ea", agent, "", None)
        self.assertEqual(
            self.conn.execute("SELECT COUNT(*) FROM profile_duties WHERE kind='profile_candidate' AND status='open'").fetchone()[0],
            0,
        )
        self.P.apply("u1", "u1::eu", user, "", None)
        self.assertEqual(
            self.conn.execute("SELECT COUNT(*) FROM profile_duties WHERE kind='profile_candidate' AND status='open'").fetchone()[0],
            1,
        )
        before = self.conn.execute("SELECT COUNT(*) FROM profile_duties WHERE kind='profile_candidate'").fetchone()[0]
        self.P.apply("u1", "u1::er", "", "From now on always answer in Russian, that is a lasting rule.", None)
        after = self.conn.execute("SELECT COUNT(*) FROM profile_duties WHERE kind='profile_candidate'").fetchone()[0]
        self.assertEqual(after, before)

    def test_plain_score_stays_and_a_key_is_masked(self):
        from app.secret_scrub import scrub
        from app.profile import secret_hit
        import mcp_skv
        score = "the score is 0.46"
        longer = "key is 0.4600"
        key = "My test key is sk-test-1234567890abcdef"
        self.assertEqual(scrub(score), score)
        self.assertEqual(scrub(longer), longer)
        self.assertNotIn("0.[SECRET]", scrub(score))
        self.assertNotIn("0.[SECRET]", scrub(longer))
        self.assertNotIn("0.[SECRET]", mcp_skv._mask_text(score))
        self.assertEqual(mcp_skv._mask_text(score), score)
        self.assertEqual(secret_hit(score), "")
        masked = scrub(key)
        self.assertIn("[SECRET]", masked)
        self.assertNotIn("sk-test-1234567890abcdef", masked)
        self.assertIn("[SECRET]", scrub("password is hunter2"))
        self.assertIn("[SECRET]", mcp_skv._mask_text("password is hunter2"))


if __name__ == "__main__":
    unittest.main()
