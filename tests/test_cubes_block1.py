"""Cubes cleanup block 1: hide superseded, format gate, exact-dup merge (temp DB)."""
import os
import sqlite3
import tempfile
import unittest

from app import cube_suggest as CS
from app import cubes_v2 as V
from app.chain_skills import DEFAULT_AUTO_ATTACH


class HiddenSuperseded(unittest.TestCase):
    def test_hidden_status_and_sql(self):
        self.assertIn("superseded", V.HIDDEN_STATUS)
        self.assertIn("superseded", V.HIDDEN_SQL)
        self.assertIn("superseded", CS.HIDE)

    def test_select_pack_skips_superseded(self):
        c = sqlite3.connect(":memory:")
        c.execute(
            "CREATE TABLE cubes_new (cube_id TEXT, essence TEXT, subject_action_object TEXT, rules_markdown TEXT, "
            "kind TEXT, status TEXT, trust TEXT, created_at TEXT, rating REAL DEFAULT 0, upvotes INT DEFAULT 0, "
            "confirms INT DEFAULT 0, shown INT DEFAULT 0, created_by TEXT)"
        )
        V.ensure(c)
        c.execute(
            "INSERT INTO cubes_new (cube_id, essence, subject_action_object, rules_markdown, kind, status, trust, created_at) "
            "VALUES ('cube_old','Same lesson','topic x','1. Do Y. Example: a. When NOT: b. Scope: c.','moment','superseded','new','2026-01-01')"
        )
        c.execute(
            "INSERT INTO cubes_new (cube_id, essence, subject_action_object, rules_markdown, kind, status, trust, created_at) "
            "VALUES ('cube_live','Same lesson','topic x','1. Do Y. Example: a. When NOT: b. Scope: c.','moment','community','new','2026-02-01')"
        )
        pack = V.select_pack(c, "topic x", uid="u1", record=False)
        ids = [p.get("cube_id") for p in pack]
        self.assertNotIn("cube_old", ids)
        self.assertIn("cube_live", ids)

    def test_suggest_hide_includes_superseded(self):
        self.assertIn("superseded", CS.HIDE)

    def test_auto_attach_live_author(self):
        self.assertIn("cube_8ca30802c689", DEFAULT_AUTO_ATTACH)
        self.assertNotIn("cube_688c0ebbb3be", DEFAULT_AUTO_ATTACH)


class FormatGate(unittest.TestCase):
    def test_water_rejected(self):
        miss = V.format_missing("boil an egg for 9 minutes", "cool it", "moment")
        self.assertTrue(miss)
        self.assertIn("Example", miss)
        err = V.format_gate_error(miss)
        self.assertTrue(err.startswith("cube format: missing "))

    def test_r4_and_legacy_ok(self):
        self.assertEqual(V.format_missing(
            "At start of X do Y",
            "1. Do Y.\nExample: first touch.\nWhen NOT: prefs.\nScope: tools.",
            "moment"), [])
        self.assertEqual(V.format_missing(
            "Old clients still publish without new fields",
            "obvious: x. miss: y. instead: z. check: w.",
            "moment"), [])

    def test_skips_const_and_culture(self):
        self.assertEqual(V.format_missing("x", "short", "moment", cube_id="cube_const_00_v5"), [])
        self.assertEqual(V.format_missing("Culture: hello", "norm", "culture"), [])

    def test_russian_r4_ok_and_empty_fails(self):
        self.assertEqual(V.format_missing(
            "Если точного id нет, это не факт",
            "1. Нужно проверить источник.\nПример: цитата с датой.\nКогда не: догадка.\nОбласть: факты. Промах: выдумка. Всегда цитируй.",
            "moment"), [])
        miss = V.format_missing("просто текст без структуры", "коротко", "moment")
        self.assertTrue(miss)
        self.assertIn("Example", miss)


class MergeScript(unittest.TestCase):
    def test_dry_run_and_apply_on_temp_copy(self):
        import importlib.util
        path = os.path.join(os.path.dirname(__file__), "..", "ops", "merge_exact_cube_dups.py")
        spec = importlib.util.spec_from_file_location("merge_exact_cube_dups", path)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        fd, db = tempfile.mkstemp(suffix=".db")
        os.close(fd)
        self.addCleanup(lambda: os.path.isfile(db) and os.unlink(db))
        c = sqlite3.connect(db)
        c.execute(
            "CREATE TABLE cubes_new (cube_id TEXT PRIMARY KEY, essence TEXT, created_at TEXT, status TEXT, "
            "upvotes INT, shown INT, links_json TEXT, updated_at TEXT)"
        )
        c.execute("INSERT INTO cubes_new VALUES ('cube_a','Build simple emergency shelter','2026-01-01','community',0,0,'{}',NULL)")
        c.execute("INSERT INTO cubes_new VALUES ('cube_b','Build simple emergency shelter','2026-06-01','community',1,2,'{}',NULL)")
        c.execute("INSERT INTO cubes_new VALUES ('cube_c','Unique thing','2026-06-01','community',0,0,'{}',NULL)")
        c.commit()
        c.close()
        self.assertEqual(mod.main(["--db", db]), 0)
        c = sqlite3.connect(db)
        st = dict(c.execute("SELECT cube_id, status FROM cubes_new"))
        self.assertEqual(st["cube_a"], "community")
        self.assertEqual(mod.main(["--db", db, "--apply"]), 0)
        st = dict(c.execute("SELECT cube_id, status FROM cubes_new"))
        self.assertEqual(st["cube_b"], "community")
        self.assertEqual(st["cube_a"], "superseded")
        self.assertEqual(st["cube_c"], "community")
        by = c.execute("SELECT links_json FROM cubes_new WHERE cube_id='cube_a'").fetchone()[0]
        self.assertIn("cube_b", by)
        c.close()
        live = "/data/skv/metadata_store/shared_master.db"
        self.assertEqual(mod.main(["--db", live, "--apply"]), 2)


if __name__ == "__main__":
    unittest.main()
