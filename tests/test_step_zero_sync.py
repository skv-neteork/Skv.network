"""Initial MEMORY_SYNC block on live step_zero pages. Temp DBs only."""
import ast
import os
import sqlite3
import tempfile
import unittest

from app.memory_pack888 import STEP_ZERO_PAGE_TEXT
from app.step_zero_rest import REST_PAGE_JSON, build_pages, group_pages
from app.step_zero_sync import MEMORY_SYNC, MEMORY_SYNC_MAX_CHARS


def _user(path):
    c = sqlite3.connect(path)
    c.executescript("""
    CREATE TABLE event_metadata (event_id TEXT, time_str TEXT, raw_dialogue TEXT);
    CREATE TABLE summary_l1 (session_id TEXT, topic TEXT, summary_text TEXT, created_at TEXT, from_rowid INT, to_rowid INT);
    CREATE TABLE summary_l2 (user_id TEXT, map_json TEXT);
    CREATE TABLE summary_l2_blocks (id INT, source TEXT, period_from TEXT, period_to TEXT, from_rowid INT, to_rowid INT, text TEXT);
    CREATE TABLE critical_auto (key TEXT, kind TEXT, value TEXT, context TEXT, event_id TEXT, time_str TEXT, hits INT);
    CREATE TABLE board_items (item_id TEXT, kind TEXT, title TEXT, body TEXT, status TEXT, updated_at TEXT, removed INT,
                              priority INT, parent_id TEXT, waiting_for TEXT, result TEXT, created_at TEXT);
    CREATE TABLE profile_rows (id TEXT, kind TEXT, text TEXT, scope TEXT, status TEXT, created_at TEXT);
    """)
    c.execute("INSERT INTO event_metadata VALUES ('e1','2026-11-09','hello pack')")
    c.commit()
    c.close()


def _shared(path):
    c = sqlite3.connect(path)
    c.executescript("""
    CREATE TABLE cubes_new (cube_id TEXT, essence TEXT, rules_markdown TEXT, created_by TEXT, status TEXT);
    CREATE TABLE user_api_keys (user_id TEXT, api_key TEXT, is_active INT, created_at TEXT, key_prefix TEXT, label TEXT);
    """)
    c.execute("INSERT INTO cubes_new VALUES ('cube_const_00_v1','essence','FULL CONST 00','system','verified')")
    c.commit()
    c.close()


class MemorySyncBlock(unittest.TestCase):
    def test_constant_is_compact_english(self):
        self.assertLessEqual(len(MEMORY_SYNC), MEMORY_SYNC_MAX_CHARS)
        lines = [ln for ln in MEMORY_SYNC.strip().splitlines() if ln.strip()]
        self.assertGreaterEqual(len(lines), 4)
        self.assertLessEqual(len(lines), 6)
        blob = MEMORY_SYNC.lower()
        for w in ("step_zero", "first turn", "buckets", "vault", "source of truth"):
            self.assertIn(w, blob, w)
        self.assertIn("[vault:name]", MEMORY_SYNC)
        self.assertIn("memory_import_text", MEMORY_SYNC)
        self.assertNotIn("password=", MEMORY_SYNC)

    def test_rest_build_pages_includes_sync_on_intro(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        udb = os.path.join(tmp.name, "u.db")
        sdb = os.path.join(tmp.name, "s.db")
        _user(udb)
        _shared(sdb)
        out = build_pages("sync@example.invalid", udb, sdb)
        self.assertTrue(out["ok"], out.get("error"))
        text = "\n".join(out["pages"])
        self.assertIn(MEMORY_SYNC.strip(), text)
        self.assertIn("=== PACK888", text)
        self.assertLess(text.find("INITIAL MEMORY SYNC"), text.find("=== PACK888"))
        grouped = group_pages(out["pages"], transport="plain")
        self.assertTrue(grouped)
        self.assertIn("INITIAL MEMORY SYNC", grouped[0])
        env = {"ok": True, "page": 1, "total_pages": len(grouped), "text": grouped[0], "error": ""}
        import json
        self.assertLessEqual(len(json.dumps(env, ensure_ascii=False, separators=(",", ":")).encode("utf-8")), REST_PAGE_JSON)
        self.assertLessEqual(len(out["pages"][0]), STEP_ZERO_PAGE_TEXT)

    def test_single_source_imported_by_rest_and_mcp(self):
        root = os.path.join(os.path.dirname(__file__), "..")
        with open(os.path.join(root, "src", "app", "step_zero_rest.py"), encoding="utf-8") as f:
            rest = f.read()
        with open(os.path.join(root, "mcp", "mcp_skv.py"), encoding="utf-8") as f:
            mcp = f.read()
        self.assertIn("from app.step_zero_sync import MEMORY_SYNC", rest)
        self.assertIn("from app.step_zero_sync import MEMORY_SYNC", mcp)
        self.assertNotIn("INITIAL MEMORY SYNC", rest)
        self.assertNotIn("INITIAL MEMORY SYNC", mcp)
        with open(os.path.join(root, "src", "app", "step_zero_sync.py"), encoding="utf-8") as f:
            tree = ast.parse(f.read())
        assigns = [n for n in tree.body if isinstance(n, ast.Assign)]
        names = [t.id for a in assigns for t in a.targets if isinstance(t, ast.Name)]
        self.assertIn("MEMORY_SYNC", names)


if __name__ == "__main__":
    unittest.main()
