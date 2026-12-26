"""T178: Visible SKV feedback — discoverability, zero-bloat hint, triage PATCH, attribution, daily digest."""
import asyncio
import importlib.util
import os
import sqlite3
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, os.path.join(ROOT, "src"))
sys.path.insert(0, os.path.join(ROOT, "mcp"))


def _load_evolver():
    spec = importlib.util.spec_from_file_location("evolver_mod", os.path.join(ROOT, "ops", "evolver.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class TestT178FeedbackVisibility(unittest.TestCase):
    def test_mcp_short_and_suggest_and_16_tools(self):
        from app import mcp_public_tools as pub
        from app import feature_offer as fo
        self.assertEqual(len(pub.VISIBLE), 16)
        self.assertIn("no secrets", pub.SHORT["feedback_submit"].lower())
        self.assertIn("feedback_submit", fo.SUGGEST)
        self.assertTrue(fo.SUGGEST["feedback_submit"].startswith("Suggest when:"))

    def test_step_zero_light_includes_feedback_line_within_budget(self):
        from app import step_zero_light as sz
        conn = sqlite3.connect(":memory:")
        out = sz.build_light_pack(conn, key_id="k1", actor_id="gemini", max_chars=sz.LIGHT_MAX_CHARS)
        self.assertTrue(out["ok"])
        self.assertLessEqual(len(out["text"]), sz.LIGHT_MAX_CHARS)
        self.assertIn("feedback_submit", out["text"])
        conn.close()

    def test_reactive_feedback_hint_zero_on_healthy_and_cooldown(self):
        from app import rest_turn as rt
        rt._FB_HINT_STATE.clear()
        # Healthy turns never emit feedback_hint
        for _ in range(5):
            r = {"verdict": "pass"}
            rt._maybe_feedback_hint(r, "u1")
            self.assertNotIn("feedback_hint", r)

        # Single revise does not emit yet; 2nd consecutive revise emits once
        r1 = {"verdict": "revise"}
        rt._maybe_feedback_hint(r1, "u1")
        self.assertNotIn("feedback_hint", r1)

        r2 = {"verdict": "revise"}
        rt._maybe_feedback_hint(r2, "u1")
        self.assertIn("feedback_hint", r2)
        self.assertIn("feedback_submit", r2["feedback_hint"])

        # Cooldown suppresses hint for next 9 turns even on degraded error
        for _ in range(9):
            r_deg = {"verdict": "pass", "degraded": True}
            rt._maybe_feedback_hint(r_deg, "u1")
            self.assertNotIn("feedback_hint", r_deg)

        # 10th turn after last hint fires again on friction
        r_again = {"verdict": "pass", "search_error": "timeout"}
        rt._maybe_feedback_hint(r_again, "u1")
        self.assertIn("feedback_hint", r_again)

    def test_submit_and_patch_feedback_owner_only_and_secret_scrub(self):
        from app import feedback_store as fs

        fd, db_path = tempfile.mkstemp(suffix=".db")
        os.close(fd)
        try:
            res = fs.save_feedback(
                db_path,
                user_id="user@example.com",
                agent_id="gemini-cli",
                fb_type="bug",
                title="Search timeout",
                description="Failed with key sk-ant-api03-SECRETVALUE1234567890ABCDEF",
                severity=3,
                component="search",
            )
            self.assertEqual(res["status"], "ok")
            self.assertEqual(res["agent_id"], "gemini-cli")
            self.assertEqual(res["component"], "search")
            fid = res["feedback_id"]

            # Verify secret scrubbed in DB
            conn = sqlite3.connect(db_path)
            row = conn.execute("SELECT agent_id, component, description, status FROM feedback_reports WHERE id=?", (fid,)).fetchone()
            conn.close()
            self.assertEqual(row[0], "gemini-cli")
            self.assertEqual(row[1], "search")
            self.assertNotIn("SECRETVALUE1234567890", row[2])
            self.assertEqual(row[3], "new")

            # Non-owner triage -> PermissionError (maps to 403)
            with self.assertRaises(PermissionError):
                fs.triage_feedback(db_path, fid, is_owner=False, status="triaged")

            # Owner triage -> ok + updates status, resolution_note, resolved_at
            patched = fs.triage_feedback(db_path, fid, is_owner=True, status="fixed", resolution_note="Added retry")
            self.assertTrue(patched["ok"])
            self.assertEqual(patched["status"], "fixed")

            conn = sqlite3.connect(db_path)
            row2 = conn.execute("SELECT status, resolution_note, resolved_at FROM feedback_reports WHERE id=?", (fid,)).fetchone()
            conn.close()
            self.assertEqual(row2[0], "fixed")
            self.assertEqual(row2[1], "Added retry")
            self.assertIsNotNone(row2[2])

            # Verify PATCH route exists in v7_cubes.py
            src = open(os.path.join(ROOT, "src", "app", "routers", "v7_cubes.py"), encoding="utf-8").read()
            self.assertIn('@router.patch("/feedback/{feedback_id}")', src)
        finally:
            os.unlink(db_path)

    def test_daily_digest_includes_24h_feedback(self):
        ev = _load_evolver()
        fd, db_path = tempfile.mkstemp(suffix=".db")
        os.close(fd)
        st_dir = tempfile.mkdtemp()
        try:
            conn = sqlite3.connect(db_path)
            conn.execute("""CREATE TABLE feedback_reports
                (id TEXT PRIMARY KEY, user_id TEXT, agent_id TEXT, type TEXT, title TEXT,
                 description TEXT, severity INTEGER, rating INTEGER, status TEXT DEFAULT 'new',
                 component TEXT DEFAULT '', created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP)""")
            conn.execute(
                "INSERT INTO feedback_reports (id, user_id, agent_id, type, title, description, severity, rating, status, component) "
                "VALUES ('fb_1', 'u1', 'grok-bot', 'bug', 'Slow search', 'Took 9s on cold line', 3, 7, 'new', 'search')"
            )
            conn.commit()
            conn.close()

            fb_block = ev.feedback_since(hours=24, db=db_path)
            self.assertIn("fb_1", fb_block)
            self.assertIn("by=grok-bot", fb_block)
            self.assertIn("comp=search", fb_block)
            self.assertIn("Slow search", fb_block)

            sent = {}

            def _fake_mail(subj, body):
                sent["subject"] = subj
                sent["body"] = body
                return True

            ok = ev.send_digest(
                force=True,
                mail_fn=_fake_mail,
                state_dir=st_dir,
                court_fn=lambda: "Court: 0 open cases.",
                health_fn=lambda: [],
                backup_fn=lambda: "backup.tar.gz.gpg ok",
                drive_fn=lambda: "Drive: sat ok",
                feedback_fn=lambda: fb_block,
            )
            self.assertTrue(ok)
            self.assertIn("Feedback: 1 new report(s)", sent["body"])
            self.assertIn("by=grok-bot", sent["body"])
            self.assertIn("Server: ok", sent["body"])
            self.assertIn("Backup: backup.tar.gz.gpg ok", sent["body"])
        finally:
            os.unlink(db_path)
            for fn in os.listdir(st_dir):
                os.unlink(os.path.join(st_dir, fn))
            os.rmdir(st_dir)


if __name__ == "__main__":
    unittest.main()
