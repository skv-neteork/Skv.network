import json
import os
import tempfile
import unittest
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

from app import signal_log as SL
from app.turn_pack import select_facts


def _on_vals():
    return ("1", "on", "true", "yes")


class TestSignalLog(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="gb35sig_")
        self.path = os.path.join(self.dir, "turn_signals.jsonl")
        self._old = {k: os.environ.get(k) for k in ("SKV_SIGNAL_LOG", "SKV_SIGNAL_LOG_PATH", "SKV_SIGNAL_LOG_MAX")}
        os.environ.pop("SKV_SIGNAL_LOG", None)
        os.environ.pop("SKV_SIGNAL_LOG_PATH", None)
        os.environ.pop("SKV_SIGNAL_LOG_MAX", None)

    def tearDown(self):
        for k, v in self._old.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        SL._TURN.set(None)
        for name in os.listdir(self.dir):
            os.remove(os.path.join(self.dir, name))
        os.rmdir(self.dir)

    def _enable(self, max_bytes=None):
        os.environ["SKV_SIGNAL_LOG"] = "1"
        os.environ["SKV_SIGNAL_LOG_PATH"] = self.path
        if max_bytes is not None:
            os.environ["SKV_SIGNAL_LOG_MAX"] = str(max_bytes)

    def _lines(self, path=None):
        path = path or self.path
        with open(path, encoding="utf-8") as fh:
            return [json.loads(line) for line in fh if line.strip()]

    def test_flag_off_writes_nothing(self):
        self.assertFalse(SL.enabled())
        os.environ["SKV_SIGNAL_LOG_PATH"] = self.path
        SL.begin("query", "search as", "ref-1")
        SL.note_retrieval([("u::e1", 0.8)], [("u::e1", 1.2)])
        SL.note_fused([("e1", 0.5)], pre=[("e1", 0.4)])
        SL.note_drop("e1", "seen")
        self.assertFalse(SL.flush())
        self.assertFalse(os.path.exists(self.path))

    def test_one_line_top_and_drops(self):
        self._enable()
        long_q = "q" * 100
        SL.begin(long_q, "as " * 40, "msg-9", tier="1")
        SL.note_retrieval([("acct::e1", 0.91), ("e2", 0.2)], [("e1", 3.5), ("e2", 1.0)])
        SL.note_fused([("e2", 0.2), ("acct::e1", 0.9), ("e3", 0.1)], pre=[("e2", 0.25), ("e1", 0.4)])
        SL.note_drop("e9", "seen")
        SL.note_drop("e9", "seen")
        SL.note_removed([{"ev": "e8"}, {"ev": "e1"}], [{"ev": "e1"}], "diet")
        self.assertTrue(SL.flush())
        rows = self._lines()
        self.assertEqual(len(rows), 1)
        row = rows[0]
        self.assertEqual(len(row["query"]), 80)
        self.assertEqual(row["msg_ref"], "msg-9")
        self.assertEqual(row["tier"], "1")
        self.assertLessEqual(len(row["search_as"]), 80)
        top = [x for x in row["list"] if "final_score" in x]
        drops = [x for x in row["list"] if "drop" in x]
        self.assertEqual([x["ev"] for x in top], ["e2", "e1", "e3"])
        e1 = top[1]
        self.assertEqual(e1["vec_rank"], 1)
        self.assertEqual(e1["fts_rank"], 1)
        self.assertEqual(e1["bm25_q"], 3.5)
        self.assertIsNone(e1["bm25_a"])
        self.assertEqual(e1["s_q"], 0.91)
        self.assertIsNone(e1["s_a"])
        self.assertEqual(e1["rrf"], 0.4)
        self.assertEqual(e1["final_score"], 0.9)
        reasons = {(d["ev"], d["drop"]) for d in drops}
        self.assertEqual(reasons, {("e9", "seen"), ("e8", "diet")})
        self.assertFalse(SL.flush())

    def test_rotate_keeps_one_old_file(self):
        self._enable(max_bytes=1)
        SL.begin("one", "", "a")
        SL.note_drop("e1", "recent")
        self.assertTrue(SL.flush())
        SL.begin("two", "", "b")
        SL.note_drop("e2", "off_topic")
        self.assertTrue(SL.flush())
        SL.begin("three", "", "c")
        SL.note_drop("e3", "budget")
        self.assertTrue(SL.flush())
        self.assertTrue(os.path.isfile(self.path + ".1"))
        self.assertFalse(os.path.exists(self.path + ".2"))
        old = self._lines(self.path + ".1")
        cur = self._lines()
        self.assertEqual(old[0]["msg_ref"], "b")
        self.assertEqual(cur[0]["msg_ref"], "c")

    def test_missing_directory_is_not_created(self):
        self._enable()
        missing = os.path.join(self.dir, "nope", "turn_signals.jsonl")
        os.environ["SKV_SIGNAL_LOG_PATH"] = missing
        SL.begin("q", "", "m")
        SL.note_drop("e1", "budget")
        self.assertFalse(SL.flush())
        self.assertFalse(os.path.isdir(os.path.dirname(missing)))

    def test_select_facts_drop_reasons(self):
        self._enable()
        long = "zebra habitat is wide open country"
        facts = [
            {"ev": "e1", "fact": long},
            {"ev": "e2", "fact": "boats and sails cross the ocean"},
            {"ev": "e3", "fact": long + " north"},
            {"ev": "e4", "fact": long + " south"},
            {"ev": "e6", "fact": long + " west"},
            {"ev": "e7", "fact": long + " mid"},
            {"ev": "e5", "fact": long + " east", "reserve": True},
        ]
        SL.begin("tell me about zebra habitat please", "", "sel")
        kept = select_facts(
            facts,
            message="tell me about zebra habitat please",
            recent_ids=["e1"],
            seen_fact_ids=["e3"],
        )
        ids = [f["ev"] for f in kept]
        self.assertNotIn("e1", ids)
        self.assertNotIn("e2", ids)
        self.assertNotIn("e3", ids)
        self.assertTrue(SL.flush())
        drops = {(d["ev"], d["drop"]) for d in self._lines()[0]["list"] if "drop" in d}
        self.assertIn(("e1", "recent"), drops)
        self.assertIn(("e3", "seen"), drops)
        self.assertIn(("e2", "off_topic"), drops)
        self.assertIn(("e5", "budget"), drops)

    def test_hooks_are_flag_gated(self):
        root = os.path.join(os.path.dirname(__file__), "..", "src", "app")
        with open(os.path.join(root, "context_assembler.py"), encoding="utf-8") as fh:
            rank = fh.read()
        with open(os.path.join(root, "search_v2.py"), encoding="utf-8") as fh:
            hybrid = fh.read()
        self.assertIn("note_fused", rank)
        self.assertIn("SKV_SIGNAL_LOG", rank)
        self.assertIn("note_retrieval", hybrid)
        self.assertIn("SKV_SIGNAL_LOG", hybrid)


if __name__ == "__main__":
    unittest.main()
