"""T93 block 3: reversible profile vs project split. Isolated temp SQLite only."""
import os
import sqlite3
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

from app import profile as P
from app import profile_split as S


class _Open:
    def __init__(self, conn):
        self._c = conn

    def close(self):
        return None

    def __getattr__(self, name):
        return getattr(self._c, name)


PERSONAL = "User drinks coffee with milk and talks in Russian."
SKV_RULE = "SKV architecture: consult Graphify map first; no runcore on prod without Deniz OK."
FIRM_RULE = "Firm painting shop: mix paint only after client sign-off."


class TestT93Block3(unittest.TestCase):
    def setUp(self):
        fd, self.db_path = tempfile.mkstemp(suffix=".db")
        os.close(fd)
        self.flags = self.db_path + ".flags"
        self.conn = sqlite3.connect(self.db_path)
        self._old_shared = P.SHARED_DB
        self._old_db = P._db
        P.SHARED_DB = self.flags
        P.ensure(self.conn)
        P._db = lambda uid: _Open(self.conn)
        P.set_flag("u1", True)
        now = "2026-01-01 00:00:00"
        for pid, kind, text in (
            ("p_person", "preference", PERSONAL),
            ("p_skv", "rule", SKV_RULE),
            ("p_firm", "rule", FIRM_RULE),
        ):
            self.conn.execute(
                "INSERT INTO profile_rows (id, kind, text, scope, status, source_event_ids, author, "
                "confidence, priority, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                (pid, kind, text, "global", "active", "[]", "agent", 0.9, 2, now, now),
            )
        self.conn.commit()

    def tearDown(self):
        P._db = self._old_db
        P.SHARED_DB = self._old_shared
        self.conn.close()
        for p in (self.db_path, self.flags):
            if p and os.path.exists(p):
                os.remove(p)

    def _ids(self, lines):
        return "\n".join(lines or [])

    def test_personal_stays_global(self):
        dry = S.relabel(self.conn, mode="dry-run", project="skv")
        ids = [c["id"] for c in dry["candidates"]]
        self.assertIn("p_skv", ids)
        self.assertNotIn("p_person", ids)
        S.relabel(self.conn, mode="apply", project="skv")
        out = P.relevant("u1", q="coffee", active_project="")
        blob = self._ids(out.get("profile"))
        self.assertIn("coffee", blob.lower())
        self.assertNotIn("Graphify", blob)
        blk = P.block("u1")
        self.assertIn("coffee", blk.lower())
        self.assertNotIn("Graphify", blk)

    def test_skv_does_not_leak_to_firm(self):
        S.relabel(self.conn, mode="apply", project="skv")
        skv = P.relevant("u1", q="architecture graphify", active_project="skv")
        firm = P.relevant("u1", q="architecture graphify", active_project="firm")
        self.assertIn("Graphify", self._ids(skv.get("profile")))
        self.assertNotIn("Graphify", self._ids(firm.get("profile")))
        glob = P.relevant("u1", q="architecture graphify", active_project="")
        self.assertNotIn("Graphify", self._ids(glob.get("profile")))
        lines = P.project_lines("u1", "skv")
        self.assertTrue(any("Graphify" in ln for ln in lines))
        self.assertFalse(P.project_lines("u1", "firm"))

    def test_dry_run_apply_idempotent_rollback(self):
        snap0 = S.dump_ids(S.snapshot(self.conn))
        n0 = self.conn.execute("SELECT count(*) FROM profile_rows").fetchone()[0]
        dry = S.relabel(self.conn, mode="dry-run", project="skv")
        self.assertEqual(dry["changed"], 0)
        snap1 = S.dump_ids(S.snapshot(self.conn))
        self.assertEqual(snap0, snap1)
        self.assertEqual(self.conn.execute("SELECT count(*) FROM profile_rows").fetchone()[0], n0)

        first = S.relabel(self.conn, mode="apply", project="skv")
        self.assertGreaterEqual(first["changed"], 1)
        self.assertEqual(first["deleted"], 0)
        self.assertEqual(self.conn.execute("SELECT count(*) FROM profile_rows").fetchone()[0], n0)
        scope = self.conn.execute("SELECT scope FROM profile_rows WHERE id='p_skv'").fetchone()[0]
        self.assertEqual(scope, "project:skv")
        person = self.conn.execute("SELECT scope FROM profile_rows WHERE id='p_person'").fetchone()[0]
        self.assertEqual(person, "global")

        second = S.relabel(self.conn, mode="apply", project="skv")
        self.assertEqual(second["changed"], 0)
        self.assertEqual(second["deleted"], 0)
        self.assertEqual(self.conn.execute("SELECT count(*) FROM profile_rows").fetchone()[0], n0)

        back = S.relabel(self.conn, mode="rollback", project="skv")
        self.assertGreaterEqual(back["changed"], 1)
        self.assertEqual(back["deleted"], 0)
        snap2 = S.dump_ids(S.snapshot(self.conn))
        # orig_scope/split_batch stay as reversible metadata; scope/status/text match original
        after = {r["id"]: r for r in S.snapshot(self.conn)}
        before = {r["id"]: r for r in [
            {"id": "p_person", "scope": "global", "status": "active", "text": PERSONAL},
            {"id": "p_skv", "scope": "global", "status": "active", "text": SKV_RULE},
            {"id": "p_firm", "scope": "global", "status": "active", "text": FIRM_RULE},
        ]}
        for pid, row in before.items():
            self.assertEqual(after[pid]["scope"], row["scope"])
            self.assertEqual(after[pid]["status"], row["status"])
            self.assertEqual(after[pid]["text"], row["text"])
        self.assertEqual(self.conn.execute("SELECT count(*) FROM profile_rows").fetchone()[0], n0)
        self.assertEqual(n0, 3)
        # dry-run never wrote a batch; identity of core labels restored
        self.assertIn("p_skv", snap2)


if __name__ == "__main__":
    unittest.main()
