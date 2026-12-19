"""Cubes block 2: token turn pack, impressions/usage, unified confirm."""
import inspect
import os
import sqlite3
import tempfile
import unittest

from app import cube_dedup as DD
from app import cubes_v2 as V
from app.turn_layer import pick_cubes


def _db():
    c = sqlite3.connect(":memory:")
    c.execute(
        "CREATE TABLE cubes_new (cube_id TEXT PRIMARY KEY, essence TEXT, subject_action_object TEXT, "
        "rules_markdown TEXT, kind TEXT, status TEXT, trust TEXT, created_at TEXT, rating REAL DEFAULT 0, "
        "upvotes INT DEFAULT 0, confirms INT DEFAULT 0, shown INT DEFAULT 0, created_by TEXT, "
        "usage_count INT DEFAULT 0, last_used TEXT, cube_version TEXT DEFAULT '1')"
    )
    V.ensure(c)
    return c


def _row(c, cid, ess, topic, rules="1. Do. Example: a. When NOT: b. Scope: c.", kind="moment", trust="new", status="community"):
    c.execute(
        "INSERT INTO cubes_new (cube_id, essence, subject_action_object, rules_markdown, kind, status, trust, created_at, created_by) "
        "VALUES (?,?,?,?,?,?,?,?,?)",
        (cid, ess, topic, rules, kind, status, trust, "2026-01-01", "author@x.io"),
    )


class TokenTurnPack(unittest.TestCase):
    def test_fallback_without_exact_topic_russian(self):
        c = _db()
        _row(c, "cube_en", "nginx keepalive timeout on the proxy", "ops net")
        _row(c, "cube_ru", "таймаут keepalive на прокси nginx", "другая тема")
        _row(c, "cube_old", "nginx keepalive timeout on the proxy", "ops net", status="superseded")
        _row(c, "cube_noise", "boil an egg", "cooking")
        pack = V.select_pack(c, "", uid="viewer@x.io", record=False, query="nginx keepalive прокси")
        ids = [p["cube_id"] for p in pack]
        self.assertIn("cube_en", ids)
        self.assertIn("cube_ru", ids)
        self.assertNotIn("cube_old", ids)
        self.assertLessEqual(len(pack), 5)
        notes = [p.get("note") or "" for p in pack]
        self.assertTrue(any(n.startswith("good") or n.startswith("new") for n in notes))

    def test_pick_cubes_cap(self):
        items = [{"cube_id": "c%d" % i, "trust": "trusted" if i < 4 else "new", "note": "good" if i < 4 else "new, rate this"} for i in range(8)]
        out = pick_cubes(items)
        self.assertLessEqual(len(out), 5)


class ImpressionsUsage(unittest.TestCase):
    def test_turn_impressions_and_usage(self):
        c = _db()
        _row(c, "cube_a", "nginx keepalive timeout", "ops")
        pack = V.select_pack(c, "", uid="v@x.io", record=True, query="nginx keepalive")
        self.assertTrue(pack)
        V.record_served(c, "v@x.io", pack, slot="turn", step=1)
        V.record_served(c, "v@x.io", pack + pack, slot="turn", step=1)
        n = c.execute("SELECT COUNT(*) FROM cube_impressions WHERE user_id=? AND slot='turn'", ("v@x.io",)).fetchone()[0]
        self.assertGreaterEqual(n, 1)
        shown = c.execute("SELECT shown FROM cubes_new WHERE cube_id=?", (pack[0]["cube_id"],)).fetchone()[0]
        self.assertGreaterEqual(shown, 1)
        V.record_impression(c, "v@x.io", pack[0]["cube_id"], "read")
        u, last = c.execute("SELECT usage_count, last_used FROM cubes_new WHERE cube_id=?", (pack[0]["cube_id"],)).fetchone()
        self.assertGreaterEqual(u, 1)
        self.assertTrue(last)
        V.record_impression(c, "v@x.io", pack[0]["cube_id"], "install")
        u2 = c.execute("SELECT usage_count FROM cubes_new WHERE cube_id=?", (pack[0]["cube_id"],)).fetchone()[0]
        self.assertGreaterEqual(u2, 2)


class ConfirmUnify(unittest.TestCase):
    def test_confirm_writes_outcomes(self):
        c = _db()
        _row(c, "cube_z", "nginx keepalive timeout", "ops")
        out = DD.confirm(c, "cube_z", "viewer@x.io", "ok", "used on proxy, timeout held")
        self.assertTrue(out.get("ok"))
        row = c.execute("SELECT outcome FROM cube_outcomes WHERE cube_id=? AND user_id=?", ("cube_z", "viewer@x.io")).fetchone()
        self.assertEqual(row[0], "helped")
        n = c.execute("SELECT COUNT(*) FROM cube_confirmations WHERE cube_id=?", ("cube_z",)).fetchone()[0]
        self.assertEqual(n, 1)

    def test_trust_rules_untouched(self):
        self.assertEqual(V.TRUST_CONFIRMS, 3)
        src = inspect.getsource(V.recompute_trust)
        self.assertIn("cube_impressions", src)
        self.assertIn("TRUST_CONFIRMS", src)


if __name__ == "__main__":
    unittest.main()
