import unittest
import tempfile
import os
import sqlite3
import json
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))
sys.path.insert(0, os.environ.get("ROOT", "/app"))


class TestProfileIgnoredReasons(unittest.TestCase):
    def setUp(self):
        self.db_fd, self.db_path = tempfile.mkstemp(suffix=".db")
        os.close(self.db_fd)
        self.conn = sqlite3.connect(self.db_path)
        self.conn.execute("CREATE TABLE event_metadata (event_id TEXT)")
        self.conn.commit()
        import app.profile as P
        self._P = P
        self._old_shared = P.SHARED_DB
        self._flags = self.db_path + ".flags"
        P.SHARED_DB = self._flags

    def tearDown(self):
        self.conn.close()
        self._P.SHARED_DB = self._old_shared
        for p in (self.db_path, self._flags):
            if p and os.path.exists(p):
                os.remove(p)

    def test_validate_profile_ignored_reasons(self):
        from app.profile import validate

        ops = [
            {"op": "add", "kind": "rule", "scope": "global", "text": "never wish a good shift", "ev": ["this"]},
            {"op": "add", "kind": "rule", "scope": "global", "text": "x" * 1000},
        ]
        res = validate(self.conn, "u1", ops, cur_eid="u1::e1")
        self.assertIsNotNone(res)
        errs, kept = res
        reasons = [x.get("reason") for x in getattr(errs, "ignored", [])]
        self.assertIn("drop_overlong", reasons)
        self.assertTrue(any(o.get("text") == "never wish a good shift" for o in kept))

        errs2, _kept2 = validate(self.conn, "u1", json.dumps([{"op": "add"}]))
        self.assertIsNotNone(errs2)
        errs3, _kept3 = validate(self.conn, "u1", "{")
        self.assertEqual(getattr(errs3, "ignored", [])[0]["reason"], "invalid_json")

    def test_precheck_profile_review_alias(self):
        from app.profile import precheck, drop_overlong

        res = precheck("u1", profile_review=[{"op": "add", "text": "test"}])
        self.assertIsInstance(res, dict)
        self.assertIn("profile_ignored", res)

        dropped = drop_overlong([
            {"op": "add", "text": "ok"},
            {"op": "add", "text": ""},
            {"op": "add", "text": "y" * 1000},
        ])
        self.assertEqual(dropped, [{"op": "add", "text": "ok"}])
        reasons = [x["reason"] for x in drop_overlong.last_ignored]
        self.assertEqual(reasons, ["empty_text", "drop_overlong"])


if __name__ == "__main__":
    unittest.main()
