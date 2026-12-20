"""Tests verifying turn compact mode is removed while keeping compact param backwards-compatible."""
import inspect
import os
import sys
import types
import unittest
from unittest.mock import patch

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

if "httpx" not in sys.modules:
    try:
        import httpx  # noqa: F401
    except ImportError:
        sys.modules["httpx"] = types.SimpleNamespace(
            Client=object, request=lambda *a, **kw: None, Timeout=lambda *a, **kw: None
        )

from app import memory_merge as MM
from app import mcp_public_tools as MPT
from app import rest_turn as RT


class TestTurnNoCompact(unittest.TestCase):
    def test_public_tool_description_omits_compact(self):
        self.assertNotIn("compact=true", MPT.SHORT["turn"])

    def test_rest_turn_accepts_and_ignores_compact_param(self):
        sig = inspect.signature(RT.turn)
        self.assertIn("compact", sig.parameters)
        self.assertIs(sig.parameters["compact"].default, False)

    def test_mcp_tools_turn_accepts_compact_and_removes_compact_branches(self):
        src_path = os.path.join(os.path.dirname(__file__), "..", "mcp", "tools_turn.py")
        with open(src_path, encoding="utf-8") as fh:
            src = fh.read()
        self.assertIn("compact: bool = False", src)
        self.assertNotIn('"compact": True', src)
        self.assertNotIn("if compact:\n        facts = _compact_facts", src)

    def test_rest_turn_returns_full_240_char_hits_with_or_without_compact(self):
        long_summary = (
            "Decision log: we evaluated the three options carefully and concluded that "
            "option B is strictly superior because it keeps full latency under 50ms while "
            "preserving auditability across every downstream consumer and never dropping "
            "the final conclusion at the end of the paragraph."
        )
        fake_hits = [
            {
                "event_id": "u1::remember_100",
                "time": "2026-12-20",
                "score": 0.95,
                "summary": long_summary,
                "layer": "event",
            }
        ]

        def _fake_req(key, method, path, **kw):
            if path == "/constitution/status":
                return {"installed": True, "installed_by": "u1"}
            return {}

        for compact_arg in (False, True):
            with patch.object(RT, "_req", side_effect=_fake_req), \
                 patch.object(RT, "_board_gate", return_value=None), \
                 patch.object(RT, "_turn_hits", return_value=("decision option", list(fake_hits))), \
                 patch.object(RT, "_board_rel", return_value={}), \
                 patch.object(RT, "_prof_rel", return_value={}), \
                 patch.object(RT, "_decorate", side_effect=lambda body, *a, **kw: body), \
                 patch.object(RT, "_stamp_user", side_effect=lambda body, *a, **kw: body), \
                 patch.object(RT, "_compact_facts", side_effect=AssertionError("compact_facts must not be called")), \
                 patch.dict(os.environ, {"SKV_MEMORY_V2": "1", "SKV_CTX_V2": "0"}):
                # Context-only turn (no draft) to exercise the full hit pipeline without DB writes
                out = RT._turn_inner(
                    "sk_test_key",
                    "what was the decision on option B?",
                    draft="",
                    compact=compact_arg,
                )
            self.assertNotIn("compact", out)
            self.assertEqual(out.get("mode"), "context")
            facts = out.get("facts") or []
            self.assertTrue(facts)
            # Also verify memory_merge produces full 240-char hit body from these facts
            mem, _, _ = MM.build_memory(facts=facts, query="decision option")
            self.assertTrue(mem.get("hits"))
            body = mem["hits"][0].split("] ", 1)[1]
            self.assertGreaterEqual(len(body), 200)
            self.assertLessEqual(len(body), MM.HIT_SNIPPET_CHARS)
            self.assertNotIn("[cut]", body)


if __name__ == "__main__":
    unittest.main()
