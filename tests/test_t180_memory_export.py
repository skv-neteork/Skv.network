"""T180: Full account memory export (1 ZIP with per-line folders) & Google Drive backup + retention."""
import json
import os
import shutil
import sqlite3
import sys
import tempfile
import unittest
import zipfile

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, os.path.join(ROOT, "src"))
sys.path.insert(0, os.path.join(ROOT, "mcp"))


def _make_account_db(path: str) -> None:
    from app import archive_store
    conn = sqlite3.connect(path)
    conn.execute("""CREATE TABLE event_metadata (
        event_id TEXT PRIMARY KEY, chain_id TEXT, timestamp TEXT, topic TEXT, essence TEXT, raw_dialogue TEXT
    )""")
    conn.execute("""CREATE TABLE event_archive (
        event_id TEXT PRIMARY KEY, raw_dialogue TEXT, archived_at TEXT, body_z BLOB, purged INTEGER DEFAULT 0
    )""")
    conn.execute("CREATE TABLE summary_l1 (id TEXT PRIMARY KEY, chain_id TEXT, summary TEXT, created_at TEXT)")
    conn.execute("CREATE TABLE summary_l2 (id TEXT PRIMARY KEY, chain_id TEXT, summary TEXT, created_at TEXT)")
    conn.execute("CREATE TABLE board_items (id TEXT PRIMARY KEY, chain_id TEXT, kind TEXT, status TEXT, title TEXT, text TEXT)")
    conn.execute("CREATE TABLE profile_rows (id TEXT PRIMARY KEY, chain_id TEXT, kind TEXT, status TEXT, text TEXT)")
    conn.execute("CREATE TABLE profile_log (seq INTEGER PRIMARY KEY, profile_id TEXT, op TEXT)")
    conn.execute("CREATE TABLE drive_files (id TEXT PRIMARY KEY, chain_id TEXT, name TEXT, web_link TEXT, description TEXT)")

    # Active events on two memory lines, including a critical mark and accidental secrets to verify scrubbing
    conn.execute(
        "INSERT INTO event_metadata VALUES (?,?,?,?,?,?)",
        ("ev_a1", "line_a", "2026-12-20 10:00:00", "auth", ">>> Always use HTTPS",
         ">>> Always use HTTPS. Never leak sk_live12345678901234567890 or api_key=mysecretpassword123"),
    )
    conn.execute(
        "INSERT INTO event_metadata VALUES (?,?,?,?,?,?)",
        ("ev_b1", "line_b", "2026-12-21 11:00:00", "work", "Project B milestone", "Q: Status? A: Green."),
    )
    # Cold archived (>90d) event on line_a (zlib compressed, purged=0) + purged event (purged=1, must be excluded)
    conn.execute(
        "INSERT INTO event_metadata VALUES (?,?,?,?,?,?)",
        ("ev_old1", "line_a", "2026-06-15 09:00:00", "history", "Old decision", "[archived] ev_old1"),
    )
    conn.execute(
        "INSERT INTO event_archive VALUES (?,?,?,?,?)",
        ("ev_old1", "", "2026-10-01 00:00:00", archive_store.z("Q: Old note? A: Decompressed cold archive text!"), 0),
    )
    conn.execute(
        "INSERT INTO event_metadata VALUES (?,?,?,?,?,?)",
        ("ev_purged", "line_a", "2025-01-01 00:00:00", "old", "Purged", "[archived] ev_purged"),
    )
    conn.execute(
        "INSERT INTO event_archive VALUES (?,?,?,?,?)",
        ("ev_purged", "", "2025-06-01 00:00:00", archive_store.z("MUST NOT APPEAR"), 1),
    )

    conn.execute("INSERT INTO summary_l1 VALUES ('l1_1', 'line_a', 'L1 summary A', '2026-12-20')")
    conn.execute("INSERT INTO summary_l2 VALUES ('l2_1', 'line_a', 'L2 map A', '2026-12-20')")
    conn.execute("INSERT INTO board_items VALUES ('T1', 'line_a', 'task', 'open', 'Ship T180', 'Backup ZIP')")
    conn.execute("INSERT INTO profile_rows VALUES ('p1', '', 'RULE', 'active', 'Keep replies concise')")
    conn.execute("INSERT INTO drive_files VALUES ('df1', 'line_a', 'spec.pdf', 'https://drive.google.com/file/d/df1/view', 'Spec doc')")
    conn.commit()
    conn.close()


class TestT180MemoryExport(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.db_path = os.path.join(self.tmp, "acct.db")
        _make_account_db(self.db_path)

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_account_wide_zip_per_line_folders_cold_archive_and_zero_leaks(self):
        from app import memory_export as me
        res = me.build_export_zip("u@test.com", self.db_path, out_dir=self.tmp, include_connections=False)
        self.assertTrue(res["ok"])
        self.assertEqual(res["scope"], "full")
        self.assertEqual(res["lines"], ["line_a", "line_b"])
        self.assertEqual(res["counts"]["events_active"], 2)
        self.assertEqual(res["counts"]["events_cold_archive"], 1)

        # Verify zero secret leaks across every file in the ZIP
        self.assertEqual(me.verify_zip_no_leaks(res["zip_path"]), [])

        with zipfile.ZipFile(res["zip_path"], "r") as zf:
            names = set(zf.namelist())
            self.assertIn("manifest.json", names)
            self.assertIn("README.md", names)
            self.assertIn("account/profile.json", names)
            self.assertIn("account/PROFILE.md", names)
            self.assertIn("lines/line_a/json/events_active.json", names)
            self.assertIn("lines/line_a/json/events_cold_archive.json", names)
            self.assertIn("lines/line_a/markdown/timeline/2026-06.md", names)
            self.assertIn("lines/line_b/json/events_active.json", names)

            cold = json.loads(zf.read("lines/line_a/json/events_cold_archive.json").decode())
            self.assertEqual(len(cold), 1)
            self.assertEqual(cold[0]["event_id"], "ev_old1")
            self.assertIn("Decompressed cold archive text!", cold[0]["raw_dialogue"])

            # Purged event must NOT appear anywhere
            all_text = "\n".join(zf.read(n).decode("utf-8", "replace") for n in names)
            self.assertNotIn("MUST NOT APPEAR", all_text)
            self.assertNotIn("sk_live12345678901234567890", all_text)
            self.assertNotIn("mysecretpassword123", all_text)

    def test_chain_scoped_export_excludes_other_lines(self):
        from app import memory_export as me
        res = me.build_export_zip("u@test.com", self.db_path, chain_id="line_a", out_dir=self.tmp, include_connections=False)
        self.assertEqual(res["scope"], "chain:line_a")
        self.assertEqual(res["lines"], ["line_a"])
        with zipfile.ZipFile(res["zip_path"], "r") as zf:
            names = zf.namelist()
            self.assertTrue(any(n.startswith("lines/line_a/") for n in names))
            self.assertFalse(any(n.startswith("lines/line_b/") for n in names))

    def test_drive_backup_uploads_to_skv_backups_and_enforces_retention(self):
        from app import drive_files as df, memory_export as me
        mem = df.MemoryDrive()

        # Default retention_count is 12
        cfg = me.get_backup_config(self.db_path, "u@test.com")
        self.assertEqual(cfg["retention_count"], 12)
        self.assertEqual(cfg["cadence"], "off")

        # Set retention to 2 and run 3 backups -> oldest 1 pruned, 2 remain in SKV/Backups/
        me.set_backup_config(self.db_path, "u@test.com", cadence="weekly", retention_count=2)
        for _ in range(3):
            out = me.backup_to_drive("u@test.com", self.db_path, drive_client=mem, out_dir=self.tmp)
            self.assertTrue(out["ok"])
            self.assertEqual(out["retention_count"], 2)

        skv_id = mem.ensure_folder("SKV", None)
        b_id = mem.ensure_folder("Backups", skv_id)
        remaining = [f for f in mem.list_folder(b_id) if f["kind"] == "file"]
        self.assertEqual(len(remaining), 2)

        # Backup metadata persisted in backup_config
        cfg2 = me.get_backup_config(self.db_path, "u@test.com")
        self.assertEqual(cfg2["cadence"], "weekly")
        self.assertTrue(cfg2["last_backup_at"])
        self.assertTrue(cfg2["last_backup_drive_id"])


if __name__ == "__main__":
    unittest.main()
