"""Snippet lengths: turn memory.hits body 240, memory_search summaries 380."""
import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "mcp"))

from app import memory_merge as MM
from app import search_v2
from app import turn_context as TC
from app.recall_polish import clip


class TestTurnHitSnippet(unittest.TestCase):
    def test_default_body_is_240(self):
        fact = "вывод " + ("слово " * 80)
        mem, _, _ = MM.build_memory(
            facts=[{"event_id": "u1::remember_1", "time": "2026-12-12", "score": 1.0, "fact": fact}])
        body = mem["hits"][0].split("] ", 1)[1]
        self.assertEqual(len(body), MM.HIT_SNIPPET_CHARS)
        self.assertEqual(MM.HIT_SNIPPET_CHARS, 240)
        self.assertTrue(body.endswith("…"))
        self.assertGreater(len(body), 100)

    def test_explicit_line_budget_still_bounds_the_whole_line(self):
        fact = "слово " * 80
        mem, _, _ = MM.build_memory(
            facts=[{"event_id": "u1::remember_1", "time": "2026-12-12", "score": 1.0, "fact": fact}],
            line_chars=130)
        self.assertLessEqual(len(mem["hits"][0]), 130)

    def test_normal_pack_clip_feeds_240(self):
        self.assertEqual(TC.PACK_NORMAL_CLIP, 240)
        facts = TC.compact_facts(
            [{"event_id": "u::remember_9", "summary": "R" * 400, "layer": "event", "score": 0.4}],
            "", message="what is the topic status now")
        piece = facts[0]["fact"].split(" [ev:")[0]
        self.assertEqual(len(piece.replace(" [cut]", "")), 240)


class TestSearchSnippet(unittest.TestCase):
    def test_match_window_is_380(self):
        raw = "a" * 1000
        s = search_v2._snippet(raw, "zzzz")
        self.assertEqual(search_v2.SEARCH_SNIPPET_CHARS, 380)
        self.assertEqual(s, "a" * 380 + "…")

    def test_summary_clip_is_380(self):
        text = "A sentence about the decision. " + ("more " * 100)
        out = clip(text, search_v2.SEARCH_SNIPPET_CHARS)
        self.assertGreater(len(out), 300)
        self.assertLessEqual(len(out), 380 + 2)

    def test_mcp_search_summary_cut_is_380(self):
        import mcp_skv
        text = ("слово " * 120).strip()
        out = mcp_skv._fact_text(text, whole=420, cut=380)
        body = out.replace(" [cut]", "")
        self.assertLessEqual(len(body), 380)
        self.assertGreater(len(body), 300)
        src = open(os.path.join(os.path.dirname(__file__), "..", "mcp", "tools_memory.py"), encoding="utf-8").read()
        self.assertIn("whole=420, cut=380", src)
        self.assertNotIn("(content or \"\")[:400]", src)


if __name__ == "__main__":
    unittest.main()
