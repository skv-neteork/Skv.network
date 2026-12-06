import os
import sqlite3
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "src")))

from app import ctx_v2

try:
    from app import archive_store
except ImportError:
    archive_store = None


class C16G4Tests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.metrics_db = os.path.join(self.tmp.name, "ctx_metrics.db")
        os.environ["SKV_CTX_METRICS_DB"] = self.metrics_db
        os.environ["SKV_CTX_V2"] = "1"
        self.db_path = os.path.join(self.tmp.name, "account.db")
        conn = sqlite3.connect(self.db_path)
        conn.execute("CREATE TABLE event_metadata (event_id TEXT PRIMARY KEY, raw_dialogue TEXT, body_z TEXT)")
        conn.execute("CREATE TABLE summary_l1 (summary_text TEXT, from_rowid INTEGER, to_rowid INTEGER)")
        conn.commit()
        conn.close()
        self.session = "sess1"
        ctx_v2.reset_memory()

    def tearDown(self):
        os.environ.pop("SKV_CTX_METRICS_DB", None)
        os.environ.pop("SKV_CTX_V2", None)
        self.tmp.cleanup()
        ctx_v2.reset_memory()

    def _insert_plain_event(self, eid, raw, body_z="", summary_text=None, rid_from=None, rid_to=None):
        conn = sqlite3.connect(self.db_path)
        cur = conn.execute(
            "INSERT INTO event_metadata(event_id, raw_dialogue, body_z) VALUES (?,?,?)",
            (eid, raw or "", body_z),
        )
        rid = cur.lastrowid
        if summary_text is not None:
            if rid_from is None:
                rid_from = rid
            if rid_to is None:
                rid_to = rid
            conn.execute(
                "INSERT INTO summary_l1(summary_text, from_rowid, to_rowid) VALUES (?,?,?)",
                (summary_text, rid_from, rid_to),
            )
        conn.commit()
        conn.close()
        return rid

    def _insert_l1(self, rowid, text):
        conn = sqlite3.connect(self.db_path)
        conn.execute(
            "INSERT INTO summary_l1(rowid, summary_text, from_rowid, to_rowid) VALUES (?,?,?,?)",
            (rowid, text, 0, 0),
        )
        conn.commit()
        conn.close()

    def test_parse_short_ids_with_plus(self):
        self.assertEqual(ctx_v2.parse_short_ids("m1,+m3"), ["m1", "m3"])
        self.assertEqual(ctx_v2.parse_short_ids(["+m1", "m2"]), ["m1", "m2"])

    def test_parse_expand_ids_forms_and_max3(self):
        self.assertEqual(ctx_v2.parse_expand_ids("m1,+m3"), ["m3"])
        self.assertEqual(ctx_v2.parse_expand_ids(["+m1", "+m2", "+m3", "+m4"]), ["m1", "m2", "m3"])
        self.assertEqual(ctx_v2.parse_expand_ids('["+m1","+m2"]'), ["m1", "m2"])
        self.assertEqual(ctx_v2.parse_expand_ids("+m1, +m2"), ["m1", "m2"])

    def test_expand_items_plain_event(self):
        eid = "ev_plain"
        self._insert_plain_event(eid, "raw text " * 100, summary_text="L1 summary text " * 100)
        ctx_v2.save_map(self.session, {"m1": eid})
        items = ctx_v2.expand_items(self.session, ["m1"], self.db_path)
        self.assertEqual(len(items), 1)
        self.assertTrue(items[0]["l1"].startswith("L1 summary text"))
        self.assertLessEqual(len(items[0]["l1"]), 600)
        self.assertTrue(items[0]["raw"].startswith("raw text"))
        self.assertLessEqual(len(items[0]["raw"]), 1200)

    def test_expand_items_archived_event(self):
        if archive_store is None or not hasattr(archive_store, "z"):
            self.skipTest("archive_store unavailable")
        body_z = archive_store.z("archived original text for expansion " * 20)
        eid = "ev_arch"
        self._insert_plain_event(eid, "[archived] " + eid, summary_text="L1 summary " * 50)
        c = sqlite3.connect(self.db_path)
        c.execute("CREATE TABLE IF NOT EXISTS event_archive (event_id TEXT PRIMARY KEY, raw_dialogue TEXT, archived_at TEXT, body_z BLOB, purged INTEGER)")
        c.execute("INSERT INTO event_archive(event_id, body_z) VALUES (?,?)", (eid, body_z))
        c.commit(); c.close()
        ctx_v2.save_map(self.session, {"m1": eid})
        items = ctx_v2.expand_items(self.session, ["m1"], self.db_path)
        self.assertTrue(items)
        self.assertIn("archived original text", items[0]["raw"])

    def test_expand_items_l1_id(self):
        self._insert_l1(1, "z" * 1300)
        ctx_v2.save_map(self.session, {"m2": "l1:1"})
        items = ctx_v2.expand_items(self.session, ["m2"], self.db_path)
        self.assertEqual(len(items), 1)
        self.assertEqual(len(items[0]["l1"]), 1200)
        self.assertEqual(items[0]["raw"], "")

    def test_expand_items_unknown_sid(self):
        ctx_v2.save_map(self.session, {"m1": "ev_plain"})
        items = ctx_v2.expand_items(self.session, ["m_unknown"], self.db_path)
        self.assertEqual(items, [])

    def test_expand_items_missing_db(self):
        ctx_v2.save_map(self.session, {"m1": "ev_plain"})
        items = ctx_v2.expand_items(self.session, ["m1"], self.db_path + ".missing")
        self.assertEqual(items, [])

    def test_expand_items_3000_cap(self):
        ids = ["ev_%d" % i for i in range(4)]
        for e in ids:
            self._insert_plain_event(e, "a" * 2000)
        ctx_v2.save_map(self.session, {"m%d" % (i + 1): e for i, e in enumerate(ids)})
        items = ctx_v2.expand_items(self.session, ["m1", "m2", "m3", "m4"], self.db_path)
        self.assertEqual(len(items), 4)
        total = sum(len(i["l1"]) + len(i["raw"]) for i in items)
        self.assertLessEqual(total, 3000)
        self.assertEqual(len(items[0]["raw"]), 1200)
        self.assertLess(len(items[3]["raw"]), 1200)

    def test_maybe_attach_expand_and_hint(self):
        self._insert_l1(1, "L1 chunk " * 200)
        ctx_v2.save_map(self.session, {"m1": "ev_plain", "m2": "l1:1"})
        reply = {}
        list_a = [{"event_id": "ev_plain", "text": "hello there", "cos": 0.9}]
        out = ctx_v2.maybe_attach(
            reply,
            message="hello",
            search_as="test",
            associations="",
            session_id=self.session,
            used_ids="m1,+m2",
            db_path=self.db_path,
            list_a=list_a,
            list_b=[],
        )
        block = out["ctx"]
        self.assertTrue(block.get("expand"))
        self.assertEqual(len(block["expand"]), 1)
        self.assertEqual(block["expand"][0]["id"], "m2")
        self.assertEqual(block.get("expand_hint"), ctx_v2.EXPAND_HINT)
        self.assertIn("lines", block)
        self.assertIn("map", block)

    def test_metric_expand_then_used_rate(self):
        eid = "ev_used"
        self._insert_plain_event(eid, "raw" * 10, summary_text="sum" * 10)
        ctx_v2.save_map(self.session, {"m1": eid})
        reply = {}
        list_a = [{"event_id": eid, "text": "some text", "cos": 0.9}]
        ctx_v2.maybe_attach(
            reply,
            message="hello",
            session_id=self.session,
            used_ids="+m1",
            db_path=self.db_path,
            list_a=list_a,
            list_b=[],
        )
        stats = ctx_v2.expand_stats()
        self.assertEqual(stats["expanded"], 1)
        self.assertEqual(stats["used_after"], 0)

        ctx_v2.save_map(self.session, {"m1": eid})
        reply2 = {}
        ctx_v2.maybe_attach(
            reply2,
            message="next",
            session_id=self.session,
            used_ids="m1",
            db_path="",
            list_a=list_a,
            list_b=[],
        )
        stats = ctx_v2.expand_stats()
        self.assertEqual(stats["expanded"], 1)
        self.assertEqual(stats["used_after"], 1)
        self.assertEqual(stats["rate"], 1.0)

    def test_metric_not_used_rate_zero(self):
        eid = "ev_unused"
        self._insert_plain_event(eid, "raw" * 10, summary_text="sum" * 10)
        ctx_v2.save_map(self.session, {"m1": eid})
        reply = {}
        list_a = [{"event_id": eid, "text": "text", "cos": 0.9}]
        ctx_v2.maybe_attach(
            reply,
            message="hello",
            session_id=self.session,
            used_ids="+m1",
            db_path=self.db_path,
            list_a=list_a,
            list_b=[],
        )
        stats = ctx_v2.expand_stats()
        self.assertEqual(stats["expanded"], 1)
        self.assertEqual(stats["used_after"], 0)
        self.assertEqual(stats["rate"], 0.0)

    def test_metrics_db_separate_from_account_db(self):
        eid = "ev_sep"
        self._insert_plain_event(eid, "raw" * 10, summary_text="sum" * 10)
        ctx_v2.save_map(self.session, {"m1": eid})
        reply = {}
        list_a = [{"event_id": eid, "text": "text", "cos": 0.9}]
        ctx_v2.maybe_attach(
            reply,
            message="hello",
            session_id=self.session,
            used_ids="+m1",
            db_path=self.db_path,
            list_a=list_a,
            list_b=[],
        )
        self.assertTrue(os.path.exists(self.metrics_db))
        self.assertTrue(os.path.exists(self.db_path))
        self.assertNotEqual(os.path.abspath(self.metrics_db), os.path.abspath(self.db_path))

    def test_service_down_moves_service_after_normal(self):
        normal = {"event_id": "n1", "text": "hello", "cos": 1.0}
        service = {"event_id": "s1", "text": "tool result data", "cos": 1.0, "kind": "tool"}
        summary = {"event_id": "sum1", "text": "[l1] summary", "cos": 1.0, "kind": "l1"}
        result = ctx_v2.downrank([summary, service, normal])
        self.assertEqual(result[0], normal)
        self.assertEqual(result[1], service)
        self.assertEqual(result[2], summary)

    def test_summary_rows_still_last(self):
        service = {"event_id": "s1", "text": "tool result", "cos": 1.0, "kind": "tool"}
        summary = {"event_id": "sum1", "text": "[l1] summary", "cos": 1.0, "kind": "l1"}
        result = ctx_v2.downrank([summary, service])
        self.assertEqual(result[-1], summary)

    def test_service_down_off_keeps_old_order(self):
        os.environ["SKV_CTX_SERVICE_DOWN"] = "0"
        try:
            normal = {"event_id": "n1", "text": "hello", "cos": 1.0}
            service = {"event_id": "s1", "text": "tool result", "cos": 1.0, "kind": "tool"}
            summary = {"event_id": "sum1", "text": "[l1] summary", "cos": 1.0, "kind": "l1"}
            result = ctx_v2.downrank([summary, service, normal])
            self.assertEqual(result[0], service)
            self.assertEqual(result[1], normal)
            self.assertEqual(result[2], summary)
        finally:
            os.environ.pop("SKV_CTX_SERVICE_DOWN", None)


if __name__ == "__main__":
    unittest.main()
