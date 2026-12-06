import os
import sqlite3
import sys
import tempfile
import unittest
from datetime import datetime
from unittest import mock

TEST_DIR = os.path.dirname(os.path.abspath(__file__))
SRC_DIR = os.path.join(TEST_DIR, "..", "src")
sys.path.insert(0, SRC_DIR)

from app import ctx_label, ctx_lists, ctx_v2  # noqa: E402


class C16G2Tests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.db_path = os.path.join(self._tmp.name, "metadata.db")
        self.env_keys = [
            "SKV_CTX_LABEL",
            "SKV_CTX_L1",
            "SKV_CTX_STATUS_RECENT",
            "SKV_CTX_WORDS",
            "SKV_CTX_V2",
        ]
        self.saved_env = {k: os.environ.get(k) for k in self.env_keys}
        os.environ["SKV_CTX_LABEL"] = "1"
        os.environ["SKV_CTX_L1"] = "1"
        os.environ["SKV_CTX_STATUS_RECENT"] = "1"
        os.environ["SKV_CTX_WORDS"] = "38"
        os.environ["SKV_CTX_V2"] = "1"
        self._create_tables()

    def tearDown(self):
        self._tmp.cleanup()
        for k in self.env_keys:
            os.environ.pop(k, None)
            if self.saved_env.get(k) is not None:
                os.environ[k] = self.saved_env[k]

    def _create_tables(self):
        conn = sqlite3.connect(self.db_path)
        conn.executescript(
            """
            CREATE TABLE event_metadata (
                event_id TEXT PRIMARY KEY,
                time_str TEXT,
                essence TEXT,
                raw_dialogue TEXT,
                kind TEXT
            );
            CREATE TABLE summary_l1 (
                session_id TEXT,
                user_id TEXT,
                topic TEXT,
                summary_text TEXT,
                summary_json TEXT,
                message_count INTEGER,
                created_at TIMESTAMP,
                from_rowid INTEGER,
                to_rowid INTEGER
            );
            """
        )
        conn.commit()
        conn.close()

    def _insert_event(self, event_id, time_str="", essence="", raw_dialogue="", kind=None):
        conn = sqlite3.connect(self.db_path)
        conn.execute(
            "INSERT OR REPLACE INTO event_metadata(event_id, time_str, essence, raw_dialogue, kind) "
            "VALUES (?,?,?,?,?)",
            (event_id, time_str, essence, raw_dialogue, kind),
        )
        conn.commit()
        rowid = conn.execute("SELECT rowid FROM event_metadata WHERE event_id=?", (event_id,)).fetchone()[0]
        conn.close()
        return rowid

    def _insert_summary(
        self,
        session_id,
        user_id="u1",
        summary_text="",
        summary_json=None,
        created_at="2025-01-01 10:00:00",
        from_rowid=0,
        to_rowid=0,
    ):
        conn = sqlite3.connect(self.db_path)
        conn.execute(
            "INSERT INTO summary_l1(session_id, user_id, topic, summary_text, summary_json, message_count, "
            "created_at, from_rowid, to_rowid) VALUES (?,?,?,?,?,?,?,?,?)",
            (session_id, user_id, "", summary_text, summary_json, 1, created_at, from_rowid, to_rowid),
        )
        conn.commit()
        conn.close()

    # ------------------------------------------------------------------
    # age_label buckets
    # ------------------------------------------------------------------
    def test_age_label_buckets(self):
        now = datetime(2025, 1, 1, 12, 0, 0)
        cases = [
            ("2025-01-01 11:00:00", "1ч"),
            ("2025-01-01 10:00:00", "2ч"),
            ("2024-12-30 12:00:00", "2д"),
            ("2024-11-22 12:00:00", "1мес"),
            ("2023-12-01 12:00:00", "1г"),
        ]
        for time_str, expected in cases:
            with self.subTest(time_str=time_str):
                self.assertEqual(ctx_label.age_label(time_str, now=now), expected)

    # ------------------------------------------------------------------
    # digest_for priority
    # ------------------------------------------------------------------
    def test_digest_for_priority(self):
        essence = "  →  alpha first  \n>> beta"
        raw = "A: answer line\nsecond line"
        self.assertEqual(ctx_label.digest_for(essence, raw), "alpha first")

        essence2 = "some text\n» gamma"
        raw2 = "A: delta"
        self.assertEqual(ctx_label.digest_for(essence2, raw2), "gamma")

        essence3 = "no arrow"
        raw3 = "A: epsilon"
        self.assertEqual(ctx_label.digest_for(essence3, raw3), "epsilon")

        raw4 = "no answer marker here"
        self.assertEqual(ctx_label.digest_for("", raw4), raw4[:60])

    # ------------------------------------------------------------------
    # l1_title json title vs fallback vs bad json title
    # ------------------------------------------------------------------
    def test_l1_title_json_vs_fallback_vs_bad_json(self):
        rowid = self._insert_event("e1")
        self._insert_summary(
            "s1",
            summary_text="Alpha beta gamma fallback",
            summary_json='{"title": "Alpha beta gamma"}',
            from_rowid=rowid,
            to_rowid=rowid,
        )
        conn = sqlite3.connect(self.db_path)
        try:
            self.assertEqual(ctx_label.l1_title(conn, rowid), "Alpha beta gamma")
        finally:
            conn.close()

        # invalid json title should fall back to summary_text title
        rowid2 = self._insert_event("e2")
        self._insert_summary(
            "s2",
            summary_text="Alpha beta gamma fallback",
            summary_json="not-json",
            from_rowid=rowid2,
            to_rowid=rowid2,
        )
        conn = sqlite3.connect(self.db_path)
        try:
            self.assertEqual(ctx_label.l1_title(conn, rowid2), "Alpha beta gamma fallback")
        finally:
            conn.close()

        # json title that fails check_l1_title falls back too
        rowid3 = self._insert_event("e3")
        self._insert_summary(
            "s3",
            summary_text="Alpha beta gamma fallback",
            summary_json='{"title": "x"}',
            from_rowid=rowid3,
            to_rowid=rowid3,
        )
        conn = sqlite3.connect(self.db_path)
        try:
            self.assertEqual(ctx_label.l1_title(conn, rowid3), "Alpha beta gamma fallback")
        finally:
            conn.close()

    # ------------------------------------------------------------------
    # label_rows
    # ------------------------------------------------------------------
    def _row_for_label(self, text="original"):
        return {"event_id": "ev1", "text": text}

    def test_label_rows_format_with_l1(self):
        rowid = self._insert_event(
            "ev1",
            time_str="2025-01-01 10:00:00",
            essence="",
            raw_dialogue="A: answer",
        )
        self._insert_summary("s1", summary_text="Alpha beta gamma", summary_json='{"title": "Alpha beta gamma"}',
                             from_rowid=rowid, to_rowid=rowid)
        with mock.patch.object(ctx_label, "l1_title", return_value="Alpha beta gamma"):
            out = ctx_label.label_rows(self.db_path, [self._row_for_label()], now=datetime(2025, 1, 1, 12, 0, 0))
        self.assertEqual(len(out), 1)
        self.assertTrue(out[0]["text"].startswith("[2ч | L1: Alpha beta gamma] "))

    def test_label_rows_format_without_l1(self):
        self._insert_event(
            "ev1",
            time_str="2025-01-01 10:00:00",
            essence="",
            raw_dialogue="A: answer",
        )
        with mock.patch.object(ctx_label, "l1_title", return_value=""):
            out = ctx_label.label_rows(self.db_path, [self._row_for_label()], now=datetime(2025, 1, 1, 12, 0, 0))
        self.assertEqual(len(out), 1)
        self.assertTrue(out[0]["text"].startswith("[2ч] "))

    def test_label_rows_add_raw_rule(self):
        raw_long = "A: short\n" + ("x " * 120)
        self._insert_event("ev1", time_str="2025-01-01 10:00:00", essence="", raw_dialogue=raw_long)
        with mock.patch.object(ctx_label, "l1_title", return_value=""):
            out = ctx_label.label_rows(self.db_path, [self._row_for_label()], now=datetime(2025, 1, 1, 12, 0, 0))
        self.assertEqual(len(out), 1)
        self.assertTrue(out[0]["text"].endswith(" (+raw)"))

    def test_label_rows_flag_off(self):
        os.environ["SKV_CTX_LABEL"] = "0"
        row = self._row_for_label()
        rows = [row]
        out = ctx_label.label_rows(self.db_path, rows)
        self.assertEqual(out, rows)
        self.assertEqual(out[0]["text"], "original")

    def test_label_rows_missing_db(self):
        missing = os.path.join(self._tmp.name, "does_not_exist.db")
        row = self._row_for_label()
        rows = [row]
        out = ctx_label.label_rows(missing, rows)
        self.assertEqual(out, rows)
        self.assertEqual(out[0]["text"], "original")

    def test_label_rows_does_not_mutate_input(self):
        self._insert_event("ev1", time_str="2025-01-01 10:00:00", essence="", raw_dialogue="A: answer")
        row = self._row_for_label()
        rows = [row]
        with mock.patch.object(ctx_label, "l1_title", return_value=""):
            out = ctx_label.label_rows(self.db_path, rows, now=datetime(2025, 1, 1, 12, 0, 0))
        self.assertEqual(rows[0]["text"], "original")
        self.assertNotIn("raw_text", rows[0])
        self.assertIsNot(out[0], row)

    # ------------------------------------------------------------------
    # l1_candidates
    # ------------------------------------------------------------------
    def _insert_l1_for_candidates(self):
        self._insert_summary("s1", summary_text="alpha beta gamma delta")
        self._insert_summary("s2", summary_text="alpha beta epsilon zeta")
        self._insert_summary("s3", summary_text="alpha gamma mu nu")
        # one irrelevant row
        self._insert_summary("s4", summary_text="foo bar baz qux")

    def test_l1_candidates_scoring_threshold(self):
        self._insert_l1_for_candidates()
        query = "alpha beta"
        out = ctx_label.l1_candidates(self.db_path, query, k=10)
        self.assertTrue(all(row["event_id"].startswith("l1:") for row in out))
        # only rows with at least two matching rare tokens should appear
        ids = [row["event_id"] for row in out]
        self.assertIn("l1:1", ids)
        self.assertIn("l1:2", ids)
        self.assertNotIn("l1:3", ids)
        self.assertNotIn("l1:4", ids)

    def test_l1_candidates_k_limit(self):
        self._insert_l1_for_candidates()
        query = "alpha beta"
        out = ctx_label.l1_candidates(self.db_path, query, k=2)
        self.assertEqual(len(out), 2)

    def test_l1_candidates_flag_off(self):
        self._insert_l1_for_candidates()
        os.environ["SKV_CTX_L1"] = "0"
        out = ctx_label.l1_candidates(self.db_path, "alpha beta", k=10)
        self.assertEqual(out, [])

    # ------------------------------------------------------------------
    # recent_rows order
    # ------------------------------------------------------------------
    def test_recent_rows_order(self):
        self._insert_event("ev1", essence="e1", raw_dialogue="raw one", kind="dialogue")
        self._insert_event("ev2", essence="e2", raw_dialogue="raw two", kind="dialogue")
        self._insert_event("ev3", essence="e3", raw_dialogue="raw three", kind="dialogue")
        out = ctx_label.recent_rows(self.db_path, n=5)
        self.assertEqual([row["event_id"] for row in out], ["ev3", "ev2", "ev1"])

    # ------------------------------------------------------------------
    # is_status
    # ------------------------------------------------------------------
    def test_is_status_true_short(self):
        self.assertTrue(ctx_label.is_status("ну что там", ""))

    def test_is_status_true_dash_with_long_message_is_false(self):
        long_msg = "очень длинное сообщение которое точно больше двадцати пяти символов"
        self.assertFalse(ctx_label.is_status(long_msg, "-"))

    def test_is_status_false_real_search_as(self):
        self.assertFalse(ctx_label.is_status("some question?", "real search query"))

    # ------------------------------------------------------------------
    # ctx_lists._build status path
    # ------------------------------------------------------------------
    def test_build_status_path_nonempty(self):
        store_dir = os.path.join(self._tmp.name, "store")
        os.makedirs(store_dir)
        old_store = ctx_lists._STORE
        old_account = ctx_lists._account
        ctx_lists._STORE = store_dir
        ctx_lists._account = lambda user: "statususer"
        self.addCleanup(lambda: setattr(ctx_lists, "_STORE", old_store))
        self.addCleanup(lambda: setattr(ctx_lists, "_account", old_account))

        # statususer.db with two recent rows, newest first
        path = os.path.join(store_dir, "statususer.db")
        conn = sqlite3.connect(path)
        conn.execute(
            "CREATE TABLE event_metadata (event_id TEXT PRIMARY KEY, time_str TEXT, essence TEXT, raw_dialogue TEXT, kind TEXT)"
        )
        conn.execute(
            "INSERT INTO event_metadata(event_id, essence, raw_dialogue, kind) VALUES ('a','','',NULL),('b','','',NULL)"
        )
        conn.commit()
        conn.close()

        # fake search that would be called only if the shortcut falls through
        fake_rows = [{"event_id": "fake", "cos": 0.9, "text": "fake"}]
        fake_fn = lambda text: fake_rows  # noqa: E731

        list_a, list_b = ctx_lists._build(
            "statususer",
            "ну что там",
            "-",
            "",
            search_fn=fake_fn,
            allow_ids=None,
        )
        self.assertEqual([row["event_id"] for row in list_a], ["b", "a"])
        self.assertEqual(list_b, [])

    def test_build_status_continues_when_empty(self):
        store_dir = os.path.join(self._tmp.name, "store")
        os.makedirs(store_dir)
        old_store = ctx_lists._STORE
        old_account = ctx_lists._account
        ctx_lists._STORE = store_dir
        ctx_lists._account = lambda user: "statususer"
        self.addCleanup(lambda: setattr(ctx_lists, "_STORE", old_store))
        self.addCleanup(lambda: setattr(ctx_lists, "_account", old_account))

        path = os.path.join(store_dir, "statususer.db")
        conn = sqlite3.connect(path)
        conn.execute(
            "CREATE TABLE event_metadata (event_id TEXT PRIMARY KEY, time_str TEXT, essence TEXT, raw_dialogue TEXT, kind TEXT)"
        )
        conn.commit()
        conn.close()

        fake_rows = [{"event_id": "ev1", "cos": 0.9, "text": "fact"}]
        fake_fn = lambda text: fake_rows  # noqa: E731

        list_a, list_b = ctx_lists._build(
            "statususer",
            "ну что там",
            "-",
            "",
            search_fn=fake_fn,
            allow_ids=None,
        )
        self.assertEqual(len(list_a), 1)
        self.assertEqual(list_a[0]["event_id"], "ev1")
        self.assertEqual(list_b, [])

    # ------------------------------------------------------------------
    # build_block default words from SKV_CTX_WORDS
    # ------------------------------------------------------------------
    def test_build_block_default_words_from_env(self):
        os.environ["SKV_CTX_WORDS"] = "5"
        list_a = [{"event_id": "e1", "text": "a b c d e f g h i j", "cos": 1.0}]
        block = ctx_v2.build_block(list_a, [])
        self.assertEqual(len(block["lines"]), 1)
        line = block["lines"][0]
        self.assertNotIn("j", line)
        self.assertNotIn("g", line)


if __name__ == "__main__":
    unittest.main()
