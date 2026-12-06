import os
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
SRC = HERE.parent / "src"
sys.path.insert(0, str(SRC))

from app import archive_store


class TestC16G5(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.db_path = os.path.join(self.tmp.name, "test.db")
        self.conn = sqlite3.connect(self.db_path)
        self.addCleanup(self.conn.close)
        self._create_schema()

    def _create_schema(self):
        cur = self.conn.cursor()
        cur.executescript(
            """
            CREATE TABLE event_metadata (
                event_id TEXT PRIMARY KEY,
                time_str TEXT,
                essence TEXT,
                raw_dialogue TEXT,
                kind TEXT
            );
            CREATE TABLE events_fts_stem (event_id TEXT, body TEXT);
            CREATE TABLE events_fts (event_id TEXT, body TEXT);
            CREATE TABLE personal_vectors (event_id TEXT, v BLOB);
            CREATE TABLE summary_l1 (
                rowid INTEGER PRIMARY KEY AUTOINCREMENT,
                summary_text TEXT,
                from_rowid INT,
                to_rowid INT
            );
            """
        )
        self.conn.commit()

    def _insert_event(self, eid, time_str, essence="", raw="", kind=""):
        self.conn.execute(
            "INSERT INTO event_metadata(event_id, time_str, essence, raw_dialogue, kind) "
            "VALUES (?,?,?,?,?)",
            (eid, time_str, essence, raw, kind),
        )
        self.conn.commit()

    def _insert_fts_vec(self, eid):
        self.conn.execute(
            "INSERT INTO events_fts_stem(event_id, body) VALUES (?, ?)",
            (eid, "old stem"),
        )
        self.conn.execute(
            "INSERT INTO events_fts(event_id, body) VALUES (?, ?)",
            (eid, "old fts"),
        )
        self.conn.execute(
            "INSERT INTO personal_vectors(event_id, v) VALUES (?, ?)",
            (eid, b"vec"),
        )
        self.conn.commit()

    def _insert_summary(self, text="kept"):
        self.conn.execute(
            "INSERT INTO summary_l1(summary_text, from_rowid, to_rowid) VALUES (?,?,?)",
            (text, 1, 1),
        )
        self.conn.commit()

    def test_candidates_old_no_access_candidate(self):
        self._insert_event("old", "2020-01-01 10:00", "", "raw")
        with mock.patch.object(archive_store, "HOT_DAYS", 30):
            out = archive_store.candidates(self.conn, cutoff_days=90)
        self.assertEqual(out, ["old"])

    def test_candidates_old_recent_access_not_candidate(self):
        self.conn.execute(
            "CREATE TABLE event_access (event_id TEXT PRIMARY KEY, last_access TEXT)"
        )
        self.conn.execute(
            "INSERT INTO event_access(event_id, last_access) VALUES (?, datetime('now','-10 days'))",
            ("old_recent",),
        )
        self.conn.commit()
        self._insert_event("old_recent", "2020-01-01 10:30", "", "raw")
        with mock.patch.object(archive_store, "HOT_DAYS", 30):
            out = archive_store.candidates(self.conn, cutoff_days=90)
        self.assertNotIn("old_recent", out)

    def test_candidates_young_no_access_not_candidate(self):
        self._insert_event("young", "2999-01-01 10:00", "", "raw")
        with mock.patch.object(archive_store, "HOT_DAYS", 30):
            out = archive_store.candidates(self.conn)
        self.assertEqual(out, [])

    def test_candidates_old_old_access_candidate(self):
        self.conn.execute(
            "CREATE TABLE event_access (event_id TEXT PRIMARY KEY, last_access TEXT)"
        )
        self.conn.execute(
            "INSERT INTO event_access(event_id, last_access) VALUES (?, datetime('now','-100 days'))",
            ("old_access",),
        )
        self.conn.commit()
        self._insert_event("old_access", "2020-01-01 10:00", "", "raw")
        with mock.patch.object(archive_store, "HOT_DAYS", 30):
            out = archive_store.candidates(self.conn, cutoff_days=90)
        self.assertIn("old_access", out)

    def test_candidates_missing_event_access_table_candidate(self):
        self._insert_event("old_missing", "2020-01-01 10:00", "", "raw")
        with mock.patch.object(archive_store, "HOT_DAYS", 30):
            out = archive_store.candidates(self.conn)
        self.assertIn("old_missing", out)

    def test_hot_days_zero_disables_access_rule(self):
        self.conn.execute(
            "CREATE TABLE event_access (event_id TEXT PRIMARY KEY, last_access TEXT)"
        )
        self.conn.execute(
            "INSERT INTO event_access(event_id, last_access) VALUES (?, datetime('now','-10 days'))",
            ("old_hot0",),
        )
        self.conn.commit()
        self._insert_event("old_hot0", "2020-01-01 10:00", "", "raw")
        with mock.patch.object(archive_store, "HOT_DAYS", 0):
            out = archive_store.candidates(self.conn)
        self.assertIn("old_hot0", out)

    def test_note_access_upsert_and_l1_skip(self):
        count = archive_store.note_access(self.db_path, ["u1", "l1:x", "u2"])
        self.assertEqual(count, 2)

        rows = self.conn.execute(
            "SELECT event_id FROM event_access ORDER BY event_id"
        ).fetchall()
        self.assertEqual([r[0] for r in rows], ["u1", "u2"])

        for eid in ("u1", "u2"):
            last = self.conn.execute(
                "SELECT last_access FROM event_access WHERE event_id=?",
                (eid,),
            ).fetchone()
            self.assertIsNotNone(last)
            self.assertIsNotNone(last[0])

        self.assertIsNone(
            self.conn.execute(
                "SELECT 1 FROM event_access WHERE event_id='l1:x'"
            ).fetchone()
        )

        count2 = archive_store.note_access(self.db_path, ["u1"])
        self.assertEqual(count2, 1)

    def test_note_access_max_50_ids(self):
        ids = [f"u{i}" for i in range(60)]
        count = archive_store.note_access(self.db_path, ids)
        self.assertEqual(count, 50)
        n = self.conn.execute("SELECT count(*) FROM event_access").fetchone()[0]
        self.assertEqual(n, 50)

    def test_digest_ids_returns_set(self):
        self._insert_event("dig", "2020-01-01 10:00", "» retelling\n→ draft", "raw")
        self._insert_event("plain", "2020-01-01 10:00", "just text", "raw")
        result = archive_store.digest_ids(self.conn, ["dig", "plain"])
        self.assertEqual(result, {"dig"})

    def test_run_db_digest_keep_vectors_and_fts_note(self):
        with mock.patch.object(archive_store, "HOT_DAYS", 30), mock.patch.object(
            archive_store, "KEEP_DIGEST", True
        ):
            self._insert_event("dig", "2020-01-01 10:00", "» retelling\n→ draft", "raw1")
            self._insert_event("plain", "2020-01-01 11:00", "", "raw2")
            self._insert_fts_vec("dig")
            self._insert_fts_vec("plain")
            self._insert_summary("kept")

            record = {}

            def fake_compact(name, ids):
                record["ids"] = list(ids)
                return {}

            with mock.patch.object(
                archive_store, "compact_indexes", side_effect=fake_compact
            ), mock.patch.object(archive_store, "vacuum", return_value=False):
                result = archive_store.run_db(self.db_path, name="acct")

        self.assertEqual(set(record["ids"]), {"plain"})
        self.assertEqual(result["kept_digest"], 1)

        self.assertEqual(
            self.conn.execute(
                "SELECT count(*) FROM personal_vectors WHERE event_id='dig'"
            ).fetchone()[0],
            1,
        )
        self.assertEqual(
            self.conn.execute(
                "SELECT count(*) FROM personal_vectors WHERE event_id='plain'"
            ).fetchone()[0],
            0,
        )

        self.assertIsNotNone(
            self.conn.execute(
                "SELECT 1 FROM events_fts_stem WHERE event_id='dig'"
            ).fetchone()
        )
        self.assertIsNone(
            self.conn.execute(
                "SELECT 1 FROM events_fts_stem WHERE event_id='plain'"
            ).fetchone()
        )

        self.assertEqual(
            self.conn.execute(
                "SELECT count(*) FROM events_fts WHERE event_id='dig'"
            ).fetchone()[0],
            0,
        )
        self.assertEqual(
            self.conn.execute(
                "SELECT count(*) FROM events_fts WHERE event_id='plain'"
            ).fetchone()[0],
            0,
        )

        self.assertEqual(
            self.conn.execute("SELECT summary_text FROM summary_l1").fetchone()[0],
            "kept",
        )

    def test_run_db_flag_off_restores_old_behavior(self):
        with mock.patch.object(archive_store, "HOT_DAYS", 30), mock.patch.object(
            archive_store, "KEEP_DIGEST", False
        ):
            self._insert_event("dig", "2020-01-01 10:00", "» retelling\n→ draft", "raw1")
            self._insert_event("plain", "2020-01-01 11:00", "", "raw2")
            self._insert_fts_vec("dig")
            self._insert_fts_vec("plain")

            record = {}

            def fake_compact(name, ids):
                record["ids"] = list(ids)
                return {}

            with mock.patch.object(
                archive_store, "compact_indexes", side_effect=fake_compact
            ), mock.patch.object(archive_store, "vacuum", return_value=False):
                result = archive_store.run_db(self.db_path, name="acct")

        self.assertEqual(set(record["ids"]), {"dig", "plain"})
        self.assertEqual(result["kept_digest"], 0)

        self.assertEqual(
            self.conn.execute(
                "SELECT count(*) FROM personal_vectors WHERE event_id='dig'"
            ).fetchone()[0],
            0,
        )
        self.assertEqual(
            self.conn.execute(
                "SELECT count(*) FROM personal_vectors WHERE event_id='plain'"
            ).fetchone()[0],
            0,
        )

        self.assertIsNone(
            self.conn.execute(
                "SELECT 1 FROM events_fts_stem WHERE event_id='dig'"
            ).fetchone()
        )
        self.assertIsNone(
            self.conn.execute(
                "SELECT 1 FROM events_fts_stem WHERE event_id='plain'"
            ).fetchone()
        )

    def test_run_db_second_run_idempotent(self):
        with mock.patch.object(archive_store, "HOT_DAYS", 30), mock.patch.object(
            archive_store, "KEEP_DIGEST", True
        ):
            self._insert_event("dig", "2020-01-01 10:00", "» retelling\n→ draft", "raw1")
            self._insert_event("plain", "2020-01-01 11:00", "", "raw2")
            self._insert_fts_vec("dig")
            self._insert_fts_vec("plain")
            self._insert_summary("kept")

            record = {}

            def fake_compact(name, ids):
                record.setdefault("calls", []).append(list(ids))
                return {}

            with mock.patch.object(
                archive_store, "compact_indexes", side_effect=fake_compact
            ), mock.patch.object(archive_store, "vacuum", return_value=False):
                first = archive_store.run_db(self.db_path, name="acct")
                second = archive_store.run_db(self.db_path, name="acct")

        self.assertEqual(first["moved"], 2)
        self.assertEqual(first["purged"], 2)
        self.assertEqual(first["kept_digest"], 1)
        self.assertEqual(set(record["calls"][0]), {"plain"})

        self.assertEqual(second["moved"], 0)
        self.assertEqual(second["purged"], 0)
        self.assertEqual(second["kept_digest"], 0)
        self.assertEqual(record["calls"][1], [])


class NoteAccessHook(unittest.TestCase):
    def test_ctx_lists_note_access(self):
        import tempfile, sqlite3, os
        from app import ctx_lists
        d = tempfile.mkdtemp()
        path = os.path.join(d, "u1.db")
        sqlite3.connect(path).close()
        old = ctx_lists._STORE
        ctx_lists._STORE = d
        try:
            n = ctx_lists._note_access("u1", {"ctx": {"used_resolved": ["u1::e1", {"event_id": "u1::e2"}], "expand": [{"event_id": "l1:3"}]}})
            self.assertEqual(n, 2)
            rows = sqlite3.connect(path).execute("select event_id from event_access order by event_id").fetchall()
            self.assertEqual([r[0] for r in rows], ["u1::e1", "u1::e2"])
            self.assertEqual(ctx_lists._note_access("nobody", {"ctx": {"used_resolved": ["x"]}}), 0)
        finally:
            ctx_lists._STORE = old


if __name__ == "__main__":
    unittest.main()
