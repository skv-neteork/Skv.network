"""GB-36 C8. Flag off leaves the reply and the index text unchanged."""
import os
import sqlite3
import threading
import unittest

from app import ctx_v2 as C


class TestGb36C8(unittest.TestCase):
    def setUp(self):
        self._env = {k: os.environ.get(k) for k in list(os.environ) if k.startswith("SKV_CTX")}
        for k in list(self._env):
            os.environ.pop(k, None)
        C.reset_memory()

    def tearDown(self):
        for k in list(os.environ):
            if k.startswith("SKV_CTX"):
                os.environ.pop(k, None)
        for k, v in self._env.items():
            if v is not None:
                os.environ[k] = v
        C.reset_memory()

    def test_flag_off_is_the_same_object(self):
        reply = {"verdict": "pass", "seal": "🔐 SKV | #2·abcd"}
        out = C.maybe_attach(reply, message="hello", search_as="booking a flight", used_ids=["m1"])
        self.assertIs(out, reply)
        self.assertEqual(list(reply), ["verdict", "seal"])
        self.assertIn("🔐", C.index_text("keep 🔐 SKV | #2·abcd | [READ ✓]"))

    def test_two_lists_union_without_blending(self):
        a = [{"event_id": "a%d" % i, "text": "alpha %d" % i, "cos": 0.1} for i in range(10)]
        b = [{"event_id": "a0", "text": "dup", "cos": 0.9}]
        b += [{"event_id": "b%d" % i, "text": "beta %d" % i, "cos": 0.9 - i * 0.01} for i in range(9)]
        block = C.build_block(a, b, cos_b=0.45, zcut=False)
        ids = list(block["map"].values())
        self.assertEqual(ids[0], "a0")
        self.assertEqual(len([x for x in ids if x.startswith("a")]), 8)
        self.assertIn("b0", ids)
        self.assertNotIn("b8", ids)
        self.assertLessEqual(block["n"], 15)
        self.assertTrue(block["lines"][0].startswith("m1 "))
        self.assertLessEqual(len(block["lines"][0].split()), 26)

    def test_b_drops_below_the_floor_and_a_does_not(self):
        a = [{"event_id": "low", "text": "kept anyway", "cos": 0.1}]
        b = [{"event_id": "no", "text": "too low", "cos": 0.4}, {"event_id": "yes", "text": "high enough", "cos": 0.5}]
        block = C.build_block(a, b, cos_b=0.45, zcut=False)
        self.assertEqual(list(block["map"].values()), ["low", "yes"])

    def test_session_ids_are_excluded_before_the_top(self):
        a = [{"event_id": "e%d" % i, "text": "t %d" % i, "cos": 0.2} for i in range(9)]
        block = C.build_block(a, [], exclude=["e0"], cos_b=0.45, zcut=False)
        self.assertNotIn("e0", block["map"].values())
        self.assertEqual(len(block["map"]), 8)
        self.assertEqual(C.last_n_ids(["s", "s", "b", "c"], 2), ["s", "b"])

    def test_near_duplicate_vectors_drop(self):
        a = [{"event_id": "a", "text": "one", "cos": 0.2, "vec": [1.0, 0.0]}]
        b = [{"event_id": "b", "text": "two", "cos": 0.9, "vec": [0.99, 0.01]}]
        block = C.build_block(a, b, cos_b=0.45, zcut=False, dup=0.85)
        self.assertEqual(list(block["map"].values()), ["a"])

    def test_lists_run_together(self):
        started = {"a": threading.Event(), "b": threading.Event()}

        def fa():
            started["a"].set()
            self.assertTrue(started["b"].wait(1))
            return [{"event_id": "a", "text": "from a", "cos": 0.2}]

        def fb():
            started["b"].set()
            self.assertTrue(started["a"].wait(1))
            return [{"event_id": "b", "text": "from b", "cos": 0.9}]

        la, lb = C.fetch_lists(fa, fb)
        block = C.build_block(la, lb, cos_b=0.45, zcut=False)
        self.assertEqual(set(block["map"].values()), {"a", "b"})

    def test_used_ids_log_only(self):
        C.save_map("s", {"m1": "ev-1", "m2": "ev-2"})
        got = C.resolve_used("s", ["m1", "m9", "m1"])
        self.assertEqual(got, [{"id": "m1", "event_id": "ev-1"}])
        self.assertEqual(C.resolve_used("s", []), [])
        self.assertEqual(C.resolve_used("s", "m2, m0"), [{"id": "m2", "event_id": "ev-2"}])

    def test_strip_meta_keeps_a_score(self):
        raw = "the score is 0.46\n🔐 SKV | #2·abcd | [READ ✓]\nduty=cube_nothing\nrecap: tool did it\nverdict: pass\nreal line"
        cleaned = C.strip_meta(raw)
        self.assertIn("the score is 0.46", cleaned)
        self.assertIn("real line", cleaned)
        self.assertNotIn("🔐", cleaned)
        self.assertNotIn("duty=", cleaned)
        self.assertNotIn("recap:", cleaned)
        self.assertNotIn("verdict", cleaned)
        os.environ["SKV_CTX_V2"] = "1"
        self.assertNotIn("🔐", C.index_text(raw))

    def test_facts_use_their_own_floor(self):
        a = [{"event_id": "e1", "text": "event", "cos": 0.2}]
        facts = [
            {"event_id": "fact:low", "text": "STABLE FACT low", "cos": 0.50},
            {"event_id": "fact:ok", "text": "STABLE FACT ok", "cos": 0.60},
        ]
        block = C.build_block(a, [], facts=facts, fact_min=0.55, zcut=False)
        self.assertEqual(block["lines"][-1].split()[0], "f1")
        self.assertIn("fact:ok", block["map"].values())
        self.assertNotIn("fact:low", block["map"].values())

    def test_zscore_is_an_alternative_floor(self):
        scores = [0.0] * 20 + [10.0]
        stats = C.z_stats(scores, 2.5, 3.0)
        self.assertGreaterEqual(stats["top_z"], 3.0)
        self.assertFalse(stats["low"])
        b = [{"event_id": "spike", "text": "outlier", "cos": 10.0}]
        block = C.build_block([], b, b_scores=scores, zcut=True, z=2.5, z_low_value=3.0)
        self.assertIn("spike", block["map"].values())
        self.assertEqual(block["mark"], "")
        flat = C.z_stats([0.2, 0.2, 0.2], 2.5, 3.0)
        self.assertTrue(flat["low"])
        low = C.build_block([], [{"event_id": "flat", "text": "no", "cos": 0.2}], b_scores=[0.2, 0.2, 0.2, 0.2], zcut=True, z=2.5, z_low_value=3.0)
        self.assertEqual(low["mark"], "[LOW_CONFIDENCE]")
        self.assertEqual(low["lines"], [])

    def test_reminders(self):
        conn = sqlite3.connect(":memory:")
        first = C.enqueue_reminder(conn, "u", "call in 5 minutes", 0)
        again = C.enqueue_reminder(conn, "u", "call in 10 minutes", 1)
        self.assertFalse(first["duplicate"])
        self.assertTrue(again["duplicate"])
        self.assertEqual(first["id"], again["id"])
        shown = C.due_reminders(conn, "u", 0, k=3)
        self.assertEqual(shown[0]["status"], "PENDING_REVIEW")
        self.assertEqual(C.due_reminders(conn, "u", 2, k=3), [])
        self.assertEqual(len(C.due_reminders(conn, "u", 3, k=3)), 1)
        C.apply_reminder_status(conn, "u", 3, [{"id": first["id"], "s": "SNOOZE(2)"}])
        self.assertEqual(C.due_reminders(conn, "u", 4, k=1), [])
        self.assertEqual(len(C.due_reminders(conn, "u", 5, k=1)), 1)
        C.apply_reminder_status(conn, "u", 5, [{"id": "missing", "s": "DONE"}, {"id": first["id"], "s": "DONE"}])
        self.assertEqual(C.due_reminders(conn, "u", 9, k=1), [])
        other = C.enqueue_reminder(conn, "u", "bring the seal", 6)
        C.due_reminders(conn, "u", 6, k=2)
        C.apply_reminder_status(conn, "u", 6, [{"id": other["id"], "s": "KEEP"}])
        self.assertEqual(conn.execute("SELECT status FROM ctx_reminders WHERE id=?", (other["id"],)).fetchone()[0], "active")
        conn.close()

    def test_strip_fts_on_a_temp_db_refuses_live(self):
        conn = sqlite3.connect(":memory:")
        conn.execute("CREATE VIRTUAL TABLE events_fts_stem USING fts5(event_id UNINDEXED, body)")
        conn.execute("INSERT INTO events_fts_stem(event_id, body) VALUES (?,?)", ("e1", "hello 🔐 SKV | #1·abcd | [READ ✓]"))
        conn.execute("INSERT INTO events_fts_stem(event_id, body) VALUES (?,?)", ("e2", "the score is 0.46"))
        n = C.strip_fts(conn)
        self.assertEqual(n, 1)
        body = conn.execute("SELECT body FROM events_fts_stem WHERE event_id='e1'").fetchone()[0]
        self.assertNotIn("🔐", body)
        self.assertIn("hello", body)
        self.assertTrue(C.live_path("/data/skv/metadata_store/x.db"))
        self.assertFalse(C.live_path("/tmp/copy.db"))
        conn.close()

    def test_flag_on_adds_ctx_and_leaves_other_keys(self):
        os.environ["SKV_CTX_V2"] = "1"
        reply = {"seal": "s", "verdict": "pass"}
        C.maybe_attach(
            reply,
            message="hello",
            search_as="booking a flight, travel",
            list_a=[{"event_id": "e1", "text": "user asked about tickets", "cos": 0.2}],
            list_b=[{"event_id": "e2", "text": "doctor visit last year", "cos": 0.8}],
        )
        self.assertEqual(list(reply)[0], "seal")
        self.assertIn("ctx", reply)
        protocol = reply["ctx"]["protocol"]
        self.assertIn("Presumption of emptiness", protocol)
        self.assertIn("two-thesis formula", protocol)
        self.assertIn("memory's base language", protocol)
        self.assertIn(
            "User mentions checking a patient consult → search_as: "
            "Patient consultation in emergency department; doctor, medicine, user's work",
            protocol,
        )
        self.assertNotIn("гинеколог", protocol)
        self.assertNotIn("Презумпция пустоты", protocol)
        self.assertFalse(any("\u0400" <= ch <= "\u04FF" for ch in protocol))
        os.environ["SKV_CTX_PROMPT"] = "/tmp/does-not-exist-c8-prompt.md"
        self.assertEqual(C.protocol_text(), protocol)
        self.assertIn("m1", reply["ctx"]["map"])
        self.assertNotIn("🔐", reply["ctx"]["query"])
