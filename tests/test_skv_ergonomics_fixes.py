"""Regression tests for SKV agent ergonomics fixes:
1. auto_step_one does not re-fire step_one on every Step-1 turn (empty recap) of an active session.
2. mcp/common.py:_dumps always returns valid JSON when over limit (never slices mid-string).
3. GET /board adds a non-leaking cross-chain hint when a requested project exists on another chain.
"""
from __future__ import annotations

import json
import os
import sys
import unittest
from unittest import mock

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
for p in (os.path.join(ROOT, "src"), os.path.join(ROOT, "mcp")):
    if p not in sys.path:
        sys.path.insert(0, p)

from app import turn_layer  # noqa: E402
import common as mcp_common  # noqa: E402


class TestSkvErgonomicsFixes(unittest.TestCase):
    def test_auto_step_one_does_not_refire_on_two_step_turns(self):
        st = {}
        t0 = 1_700_000_000.0
        # Turn 1 step 1 (first=True): step_one fires
        self.assertTrue(turn_layer.auto_step_one(st, recap="", first=True, existed=False, now=t0))
        # Turn 1 step 2 (recap present): step_one does not fire
        self.assertFalse(turn_layer.auto_step_one(st, recap="done step 1", first=False, existed=True, now=t0 + 15))
        # Turn 2 step 1 (recap="" right after step 2): must NOT re-fire step_one!
        self.assertFalse(turn_layer.auto_step_one(st, recap="", first=False, existed=True, now=t0 + 30))
        # Turn 2 step 2 (recap present)
        self.assertFalse(turn_layer.auto_step_one(st, recap="done step 2", first=False, existed=True, now=t0 + 45))
        # After idle >= gap_sec (1h): step_one DOES fire
        self.assertTrue(turn_layer.auto_step_one(st, recap="", first=False, existed=True, now=t0 + 4000, gap_sec=3600))

    def test_auto_step_one_legacy_state_without_last_at_fires_once(self):
        st = {"empty_recap_step": 0}
        t0 = 1_700_000_000.0
        self.assertTrue(turn_layer.auto_step_one(st, recap="", first=False, existed=True, now=t0))
        self.assertFalse(turn_layer.auto_step_one(st, recap="", first=False, existed=True, now=t0 + 10))

    def test_dumps_always_returns_valid_json_when_over_limit(self):
        big = {
            "seal": "SKV · #100·abcd · [READ ✓] [VERIFY ✓] [CORRECT ✓] [OUTPUT ✓]",
            "verdict": "pass",
            "step_one_context": {"constitution": "rule " * 4000, "raw_turns": ["t" * 500 for _ in range(30)]},
            "facts": [{"fact": f"fact {i} " + ("x" * 300)} for i in range(40)],
        }
        out = mcp_common._dumps(big, limit=600)
        self.assertLessEqual(len(out), 600)
        parsed = json.loads(out)
        self.assertEqual(parsed["seal"], big["seal"])
        self.assertTrue(parsed.get("_trimmed"))
        self.assertIn("step_one_context", parsed.get("_dropped_keys", []))

        # Tiny limit with single huge string still produces valid JSON
        tiny = mcp_common._dumps({"a": "x" * 50000}, limit=200)
        self.assertLessEqual(len(tiny), 200)
        parsed_tiny = json.loads(tiny)
        self.assertTrue(parsed_tiny.get("_trimmed"))

    def test_board_get_cross_chain_project_hint_without_leak(self):
        from app import board as _board

        all_items = [
            {"item_id": "T1", "title": "Secret HVWE task", "status": "todo", "project": "hvwe", "chain_id": "ch_other"},
            {"item_id": "T2", "title": "SKV task", "status": "todo", "project": "skv", "chain_id": "ch_curr"},
        ]
        # Requested project 'hvwe' is empty on current chain -> non-leaking hint
        hint = _board.cross_chain_project_hint(all_items, [], "hvwe")
        self.assertIn("another chain", hint)
        self.assertNotIn("Secret HVWE task", hint)
        self.assertNotIn("ch_other", hint)
        self.assertNotIn("T1", hint)

        # Project present on current chain -> no hint
        self.assertEqual(_board.cross_chain_project_hint(all_items, [all_items[1]], "skv"), "")

        # Non-existent project -> no hint
        self.assertEqual(_board.cross_chain_project_hint(all_items, [], "nonexistent"), "")


if __name__ == "__main__":
    unittest.main()
