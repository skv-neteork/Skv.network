import unittest
import tempfile
import os
import sqlite3
import json
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))
sys.path.insert(0, os.environ.get("ROOT", "/app"))


class TestUsedEvLog(unittest.TestCase):
    def setUp(self):
        self.db_fd, self.db_path = tempfile.mkstemp(suffix=".db")
        os.close(self.db_fd)
        self.conn = sqlite3.connect(self.db_path)

    def tearDown(self):
        self.conn.close()
        if os.path.exists(self.db_path):
            os.remove(self.db_path)

    def test_match_used(self):
        from app.used_ev import match_used
        facts = [{"ev": "ev1", "text": "database optimization indexing performance"}, {"ev": "ev2", "text": "python web framework fastapi"}]
        answer = "We used sqlite indexing and optimization for ev1."
        used = match_used(answer, facts)
        self.assertIn("ev1", used)

    def test_log_delivered_and_used(self):
        from app.used_ev import log_delivered, log_used
        facts = [{"ev": "ev1", "text": "database optimization indexing performance"}]
        log_delivered(self.conn, "turn_1", facts)

        cur = self.conn.cursor()
        cur.execute("SELECT delivered, used FROM used_ev_log WHERE turn_ref='turn_1'")
        row = cur.fetchone()
        self.assertEqual(json.loads(row[0]), ["ev1"])
        self.assertIsNone(row[1])

        answer = "Database optimization indexing performance is key."
        log_used(self.conn, "turn_1", answer)

        cur.execute("SELECT delivered, used FROM used_ev_log WHERE turn_ref='turn_1'")
        row = cur.fetchone()
        self.assertIsNotNone(row)
        self.assertEqual(json.loads(row[0]), ["ev1"])
        self.assertEqual(json.loads(row[1]), ["ev1"])

    def test_never_raise(self):
        from app.used_ev import log_delivered, log_used
        try:
            log_delivered(None, "turn_2", [{"ev": "bad"}])
            log_used(None, "turn_2", "answer")
        except Exception as e:
            self.fail("Raised exception into turn: %s" % e)

    def test_explicit_id_and_used_fact_ids(self):
        from app.used_ev import match_used
        facts = [{"ev": "acc::ev9", "text": "zzzz"}]
        self.assertEqual(match_used("see ev9 please", facts), ["ev9"])
        self.assertEqual(match_used("no overlap here at all", facts, used_fact_ids=["ev9"]), ["ev9"])


if __name__ == "__main__":
    unittest.main()
