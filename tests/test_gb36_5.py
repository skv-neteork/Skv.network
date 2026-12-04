"""GB-36 C5: an L1 can succeed without the event id this turn just created.

No network and no live database. The pack db and the event file are temp files.
"""
import json
import os
import sqlite3
import tempfile
import unittest

import sys
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

from app import turn_pack as tp


DRAFT = "stages done. decided the pack. outcome shipped. " + ("x" * 30)


def _pack_db():
    fd, path = tempfile.mkstemp(suffix=".db")
    os.close(fd)
    return path


def _events(ids):
    fd, path = tempfile.mkstemp(suffix=".db")
    os.close(fd)
    c = sqlite3.connect(path)
    c.execute("CREATE TABLE event_metadata (event_id TEXT)")
    c.executemany("INSERT INTO event_metadata VALUES (?)", [(i,) for i in ids])
    c.commit()
    c.close()
    return path


class TestGb36L1(unittest.TestCase):
    def setUp(self):
        self._paths = []

    def tearDown(self):
        for path in self._paths:
            try:
                os.remove(path)
            except OSError:
                pass

    def _keep(self, path):
        self._paths.append(path)
        return path

    def _finish(self, resp, **ctx):
        base = {
            "db": ctx.pop("db"),
            "user": "u",
            "session": "s",
            "message": "status",
            "seen_fact_ids": [],
            "recent_ids": [],
        }
        base.update(ctx)
        tp.finish(resp, base)
        return resp.get("summary_build") or {}

    def test_turn_without_the_new_event_id_passes(self):
        # This call used to return ok false, missing the id created inside the turn.
        db = self._keep(_pack_db())
        resp = {
            "mode": "answer",
            "verdict": "pass",
            "facts": [],
            "event_id": "user::remember_new",
            "summary_due": {"l1": "due", "l1_source_event_ids": "remember_old,remember_new"},
        }
        built = self._finish(resp, db=db, l1_summary=DRAFT, source_event_ids="remember_old")
        self.assertTrue(built["ok"], built.get("missing"))
        self.assertFalse(any(str(item).startswith("id:") for item in built.get("missing") or []))
        self.assertIn("remember_new", built["ids_from_recap"])
        self.assertIn("remember_old", built["ids_from_agent"])
        self.assertIn("remember_old", built["ids_used"])
        self.assertIn("remember_new", built["ids_used"])

    def test_string_and_list_collapse_prefixes(self):
        db = self._keep(_pack_db())
        string_resp = {
            "mode": "answer", "verdict": "pass", "facts": [],
            "summary_due": {"l1": "due", "l1_source_event_ids": "remember_a,remember_b"},
        }
        raw = "user::remember_a, remember_a\nuser::remember_b"
        built = self._finish(string_resp, db=db, l1_summary=DRAFT, source_event_ids=raw)
        self.assertTrue(built["ok"], built.get("missing"))
        self.assertEqual(built["ids_from_agent"], ["remember_a", "remember_b"])
        list_resp = {
            "mode": "answer", "verdict": "pass", "facts": [],
            "summary_due": {"l1": "due", "l1_source_event_ids": "remember_a"},
        }
        blob = json.dumps(["user::remember_a", "remember_a"])
        built = self._finish(list_resp, db=db, l1_summary=DRAFT, source_event_ids=blob)
        self.assertTrue(built["ok"], built.get("missing"))
        self.assertEqual(built["ids_from_agent"], ["remember_a"])
        py_list = {
            "mode": "answer", "verdict": "pass", "facts": [],
            "summary_due": {"l1": "due", "l1_source_event_ids": "remember_a"},
        }
        built = self._finish(py_list, db=db, l1_summary=DRAFT, source_event_ids=["user::remember_a", "remember_a"])
        self.assertEqual(built["ids_from_agent"], ["remember_a"])

    def test_frozen_list_is_reused_when_the_agent_sends_none(self):
        db = self._keep(_pack_db())
        remind = {
            "mode": "answer", "verdict": "pass", "facts": [],
            "summary_due": {"l1": "due", "l1_source_event_ids": "remember_old,remember_mid"},
        }
        asked = self._finish(remind, db=db)
        self.assertFalse(asked["ok"])
        self.assertIn("draft", asked["missing"])
        submit = {
            "mode": "answer", "verdict": "pass", "facts": [],
            "event_id": "user::remember_new",
        }
        built = self._finish(submit, db=db, l1_summary=DRAFT)
        self.assertTrue(built["ok"], built.get("missing"))
        self.assertEqual(built["ids_from_frozen"], ["remember_old", "remember_mid"])
        self.assertEqual(built["ids_from_agent"], [])
        self.assertIn("remember_new", built["ids_from_recap"])
        self.assertEqual(built["ids_used"], ["remember_old", "remember_mid", "remember_new"])

    def test_unknown_id_is_warned_and_does_not_fail(self):
        db = self._keep(_pack_db())
        events = self._keep(_events(["remember_old"]))
        resp = {
            "mode": "answer", "verdict": "pass", "facts": [],
            "event_id": "remember_new",
            "summary_due": {"l1": "due", "l1_source_event_ids": "remember_old,remember_new"},
        }
        built = self._finish(
            resp, db=db, events_db=events, l1_summary=DRAFT,
            source_event_ids="remember_old, remember_missing",
        )
        self.assertTrue(built["ok"], built.get("missing"))
        self.assertEqual(built["unknown_ids"], ["remember_missing"])
        self.assertIn("remember_missing", built["warning"])
        self.assertNotIn("remember_missing", built["ids_used"])
        self.assertIn("remember_new", built["ids_from_recap"])


if __name__ == "__main__":
    unittest.main()
