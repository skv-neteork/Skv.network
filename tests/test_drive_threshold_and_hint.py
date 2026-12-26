"""Targeted tests for Google Drive >16KB connected threshold, force_drive, and disconnected Drive hints."""
import json
import os
import shutil
import sys
import tempfile
import unittest
import urllib.error
from unittest.mock import patch

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, os.path.join(ROOT, "src"))
sys.path.insert(0, os.path.join(ROOT, "mcp"))

from app import drive_files as df, search_pack as sp, turn_pack as tp


class _Failing401Drive(df.MemoryDrive):
    def download(self, file_id: str, start: int = 0, end=None) -> bytes:
        raise urllib.error.HTTPError("https://www.googleapis.com/drive/v3/files", 401, "Unauthorized", {}, None)


class TestDriveThresholdAndHint(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self._old_base = df.META_BASE
        df.META_BASE = self.tmp
        self.tp_db = os.path.join(self.tmp, "tp.db")
        self.mem = df.MemoryDrive()
        self.tokens = df.MemTokens()

    def tearDown(self):
        df.META_BASE = self._old_base
        shutil.rmtree(self.tmp, ignore_errors=True)

    # 1. Storage threshold & force_drive
    def test_connected_text_over_16kb_auto_routes_to_drive(self):
        df.connect_token("u_conn", "line_a", "Line A", json.dumps({"access_token": "tok"}), self.tokens, self.mem)
        big_code = ("def f():\n    return 42\n" * 1000).encode("utf-8")  # > 16 KB, < 1 MB
        self.assertGreater(len(big_code), df.CONNECTED_TEXT_DRIVE_BYTES)
        self.assertLess(len(big_code), df.HEAVY_BYTES)

        res = df.place("u_conn", "line_a", "Line A", big_code, "module.py", "code file", mime="text/x-python", client=self.mem)
        self.assertTrue(res["ok"])
        self.assertEqual(res["where"], "drive")

    def test_connected_small_text_stays_in_memory_unless_force_drive(self):
        df.connect_token("u_conn", "line_a", "Line A", json.dumps({"access_token": "tok"}), self.tokens, self.mem)
        small_txt = b"hello world " * 100  # ~1.2 KB <= 16 KB
        r_mem = df.place("u_conn", "line_a", "Line A", small_txt, "note.txt", "short note", mime="text/plain", client=self.mem)
        self.assertTrue(r_mem["ok"])
        self.assertEqual(r_mem["where"], "memory")

        r_drv = df.place("u_conn", "line_a", "Line A", small_txt, "note.txt", "short note", mime="text/plain", client=self.mem, force_drive=True)
        self.assertTrue(r_drv["ok"])
        self.assertEqual(r_drv["where"], "drive")

    def test_disconnected_soft_behavior_preserved(self):
        # Not connected: 20 KB text stays in memory
        mid_txt = ("line of text\n" * 1800).encode("utf-8")  # ~23 KB
        self.assertGreater(len(mid_txt), df.CONNECTED_TEXT_DRIVE_BYTES)
        self.assertLess(len(mid_txt), df.HEAVY_BYTES)

        r_mem = df.place("u_off", "line_a", "Line A", mid_txt, "notes.md", "doc", mime="text/markdown", client=None)
        self.assertTrue(r_mem["ok"])
        self.assertEqual(r_mem["where"], "memory")

        # > 1 MB without Drive -> connect_drive
        heavy = b"a" * (df.HEAVY_BYTES + 10)
        r_heavy = df.place("u_off", "line_a", "Line A", heavy, "big.txt", "big", mime="text/plain", client=None)
        self.assertFalse(r_heavy["ok"])
        self.assertEqual(r_heavy["error"], "connect_drive")

        # Media/pdf without Drive -> connect_drive
        r_pdf = df.place("u_off", "line_a", "Line A", b"%PDF-1.4", "doc.pdf", "pdf", mime="application/pdf", client=None)
        self.assertFalse(r_pdf["ok"])
        self.assertEqual(r_pdf["error"], "connect_drive")

        # force_drive=True without Drive -> connect_drive
        r_force = df.place("u_off", "line_a", "Line A", b"small", "s.txt", "s", mime="text/plain", client=None, force_drive=True)
        self.assertFalse(r_force["ok"])
        self.assertEqual(r_force["error"], "connect_drive")

    def test_mcp_drive_tool_forwards_force_drive(self):
        import tools_drive
        captured = {}

        def fake_req(method, path, body=None, params=None):
            captured["method"] = method
            captured["path"] = path
            captured["body"] = body
            return {"ok": True, "where": "drive"}

        ns = {"_req": fake_req, "_uid_body": lambda d: d, "_dumps": json.dumps, "USER": "", "ENV_KEY": ""}
        tools_drive.bind(ns)
        out = json.loads(tools_drive.drive(action="put", name="tiny.txt", description="d", text="hi", force_drive=True))
        self.assertTrue(out["ok"])
        self.assertEqual(captured["path"], "/drive/put")
        self.assertTrue(captured["body"]["force_drive"])

    # 2. Disconnected Drive hints in turn, search_pack, and read_file
    def test_disconnected_hint_in_turn_pack_only_when_drive_hit_and_disconnected(self):
        drive_fact = {
            "event_id": "u_off::drive_gd1",
            "source": "drive",
            "summary": "[drive:gd1] scaling_plan.md (text, 24KB): architecture plan",
        }
        normal_fact = {
            "event_id": "u_off::remember_1",
            "source": "personal",
            "summary": "Regular memory note without drive",
        }

        # Case A: Drive disconnected + Drive hit -> drive_hint set and in guidance.optional
        r_hit = {"verdict": "pass", "facts": [drive_fact]}
        tp.finish(r_hit, {"db": self.tp_db, "user": "u_off", "session": "s1", "message": "plan", "recent_ids": [], "seen_fact_ids": [], "commits": []})
        self.assertIn("drive_hint", r_hit)
        self.assertIn("scaling_plan.md", r_hit["drive_hint"])
        self.assertIn("drive(action='connect')", r_hit["drive_hint"])
        self.assertTrue(any("scaling_plan.md" in x for x in r_hit["guidance"]["optional"]))

        # Case B: Drive disconnected + NO Drive hit -> zero spam
        r_no = {"verdict": "pass", "facts": [normal_fact]}
        tp.finish(r_no, {"db": self.tp_db, "user": "u_off", "session": "s2", "message": "hello", "recent_ids": [], "seen_fact_ids": [], "commits": []})
        self.assertNotIn("drive_hint", r_no)
        self.assertFalse(any("Google Диске" in x for x in r_no["guidance"]["optional"]))

        # Case C: Drive CONNECTED + Drive hit -> no reconnect hint
        df.connect_token("u_conn", "line_a", "Line A", json.dumps({"access_token": "tok"}), self.tokens, self.mem)
        r_conn = {"verdict": "pass", "facts": [drive_fact]}
        tp.finish(r_conn, {"db": self.tp_db, "user": "u_conn", "session": "s3", "message": "plan", "recent_ids": [], "seen_fact_ids": [], "commits": []})
        self.assertNotIn("drive_hint", r_conn)

    def test_disconnected_hint_in_search_pack(self):
        # Create minimal account db for search_pack.package()
        user_db = df.db_path("u_off")
        conn, own = df._open("u_off")
        conn.execute("CREATE TABLE IF NOT EXISTS event_metadata (event_id TEXT PRIMARY KEY, time_str TEXT, essence TEXT, raw_dialogue TEXT, status TEXT)")
        conn.commit()
        if own:
            conn.close()

        drive_hit = {
            "event_id": "drive:gd9",
            "source": "drive",
            "score": 0.9,
            "summary": "[drive:gd9] budget_2026.md (text, 30KB): budget details",
            "metadata": {"time_str": "2026-12-26"},
        }
        with patch.object(sp, "db_path", return_value=user_db):
            pkg = sp.package("u_off", [drive_hit], "budget")
        self.assertIn("drive_hint", pkg)
        self.assertIn("budget_2026.md", pkg["drive_hint"])
        self.assertIn("drive(action='connect')", pkg["drive_hint"])

        # Non-drive hit -> no drive_hint
        normal_hit = {"event_id": "u_off::ev1", "source": "personal", "score": 0.9, "summary": "regular note", "metadata": {}}
        with patch.object(sp, "db_path", return_value=user_db):
            pkg2 = sp.package("u_off", [normal_hit], "regular")
        self.assertNotIn("drive_hint", pkg2)

    def test_read_file_missing_or_expired_token_returns_connect_hint(self):
        df.connect_token("u_conn", "line_a", "Line A", json.dumps({"access_token": "tok"}), self.tokens, self.mem)
        placed = df.place("u_conn", "line_a", "Line A", b"hello drive", "hello.txt", "d", mime="text/plain", client=self.mem, force_drive=True)
        fid = placed["drive_file_id"]

        # Missing client (token absent/expired)
        r_none = df.read_file("u_conn", "line_a", fid, client=None)
        self.assertFalse(r_none["ok"])
        self.assertEqual(r_none["error"], "connect_drive")
        self.assertIn("drive(action='connect')", r_none.get("drive_hint", ""))

        # Expired token at download time (HTTP 401)
        r_401 = df.read_file("u_conn", "line_a", fid, client=_Failing401Drive())
        self.assertFalse(r_401["ok"])
        self.assertEqual(r_401["error"], "connect_drive")
        self.assertIn("drive(action='connect')", r_401.get("drive_hint", ""))


if __name__ == "__main__":
    unittest.main()
