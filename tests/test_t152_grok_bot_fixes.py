"""Tests for grok-bot reported fixes:
1. Single-step turn (user_message + draft with no prior 1st turn) keeps full L1 context + answer_check + seal.
2. l1_package is kept in ONE place (not duplicated in both duties and summary_due).
3. cubes essence is not truncated at 4 words / 25 chars ([cut]); allows ~160 chars.
"""
from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SRC = os.path.join(ROOT, "src")
MCP = os.path.join(ROOT, "mcp")
if SRC not in sys.path:
    sys.path.insert(0, SRC)
if MCP not in sys.path:
    sys.path.insert(0, MCP)

from app import account_memory as AM
from app import rest_turn as RT
from app import turn_layer as L
from app.turn_pack import core as TPC


class TestSingleStepTurnKeepsContext(unittest.TestCase):
    def test_shape_second_turn_strip_context_false_keeps_full_context_and_answer_check(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        uid = "u_single_step"
        db_path = os.path.join(tmp.name, uid + ".db")
        AM.queue_turn(
            tmp.name, uid, f"{uid}::remember_1",
            "How is Redis configured?",
            "Redis uses AOF persistence on port 6379.",
            time_str="2026-12-20 12:00",
        )
        facts = [{"ev": f"e{i}", "time": "2026-12-20", "fact": f"L1 fact #{i}"} for i in range(10)]
        resp = {
            "verdict": "pass",
            "saved": True,
            "event_id": f"{uid}::remember_99",
            "seal": "SKV | #99·abcd | [READ ✓]",
            "facts": facts,
            "cubes": [{"cube_id": "c1", "essence": "Redis AOF durability checklist"}],
            "board": {"lines": ["[T1] Check Redis"]},
            "profile": ["[prof:p1] concise"],
            "memory": {"hits": [{"ev": "e1", "text": "hit"}]},
        }
        out = L.shape_second_turn(
            resp,
            user=uid,
            user_message="Check our cache",
            answer="We use Redis on port 6379.",
            own_event_id=f"{uid}::remember_99",
            db_path=db_path,
            strip_context=False,
        )
        self.assertEqual(len(out["facts"]), 10)
        self.assertIn("cubes", out)
        self.assertIn("board", out)
        self.assertIn("profile", out)
        self.assertIn("memory", out)
        self.assertEqual(out["seal"], "SKV | #99·abcd | [READ ✓]")
        self.assertIn("server_time", out)
        self.assertNotIn("answer_check", out)
        self.assertNotIn("review_needed", out)

    def test_rest_turn_single_step_keeps_full_context_while_two_step_strips(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        rest_db = os.path.join(tmp.name, "rest_turn.db")
        seal_db = os.path.join(tmp.name, "seal_ctr.db")
        pack_db = os.path.join(tmp.name, "pack.db")
        mem_dir = os.path.join(tmp.name, "meta")
        os.makedirs(mem_dir, exist_ok=True)

        fake_hits = [
            {"event_id": f"u_ss::remember_{i}", "time": "2026-12-20 10:00", "score": 0.9 - i * 0.01, "summary": f"L1 fact number {i} about nginx", "source": "agent"}
            for i in range(1, 11)
        ]
        seq = [100]

        def fake_req(key, method, path, body=None, params=None, base=RT.BASE):
            if path == "/constitution/status":
                return {"installed": True, "installed_by": "u_ss"}
            if path == "/search":
                return {"results": fake_hits}
            if path == "/api/cubes/search":
                return {"results": [{"cube_id": "c_1", "essence": "Check nginx upstream timeouts before reload", "trust": "trusted"}]}
            if path == "/session/bootstrap":
                return {"continuity": {"raw": ""}}
            if path == "/remember":
                seq[0] += 1
                qres = AM.queue_turn(
                    mem_dir, "u_ss", f"u_ss::remember_{seq[0]}",
                    (body or {}).get("query") or "", (body or {}).get("response") or "",
                    msg_ref=(body or {}).get("msg_ref") or "",
                    chain_id=(body or {}).get("chain_id") or "",
                )
                return {
                    "status": "ok",
                    "saved": [qres["event_id"]],
                    "event_id": qres["event_id"],
                    "updated": qres["updated"],
                }
            return {"ok": True}

        with mock.patch.object(RT, "DB", rest_db), \
             mock.patch.object(RT, "SEAL_CTR_DB", seal_db), \
             mock.patch.object(RT, "COMPACT_DB", pack_db, create=True), \
             mock.patch.object(RT, "_seal_key", return_value=b"test-secret-key-ss"), \
             mock.patch.object(RT, "_req", side_effect=fake_req), \
             mock.patch.object(RT, "_turn_hits", return_value=("nginx", fake_hits)) as mock_hits, \
             mock.patch.object(RT, "_board_paint", side_effect=lambda res, *a, **kw: {**res, "board": {"lines": ["[T1] nginx"]}}), \
             mock.patch.object(RT, "_prof_rel", return_value={"profile": ["[prof:p1] concise"]}), \
             mock.patch("app.memory_v2.constitution_compact", return_value=""), \
             mock.patch.dict(os.environ, {"SKV_TURN_PACK_DB": pack_db}):

            # Single-step call: user_message + draft with NO prior 1st turn
            single = RT.turn(
                "sk_test",
                "Brand new single-step question about nginx",
                draft="Here is my single-step draft about nginx.",
                msg_ref="ss1",
                session_id="s_ss",
            )
            self.assertEqual(single.get("verdict"), "pass")
            self.assertTrue(single.get("saved"))
            self.assertTrue(single.get("seal"))
            self.assertIn("facts", single)
            self.assertEqual(len(single["facts"]), 10)
            self.assertIn("board", single)
            self.assertNotIn("_had_first_turn", single)

            # Two-step call: 1st turn (context only), then 2nd turn (draft)
            calls_before_first = mock_hits.call_count
            first = RT.turn("sk_test", "Two-step question about nginx", msg_ref="ts1", session_id="s_ss")
            self.assertEqual(first.get("mode"), "context")
            self.assertEqual(mock_hits.call_count, calls_before_first + 1)
            second = RT.turn(
                "sk_test",
                "Two-step question about nginx",
                draft="Here is my two-step answer about nginx.",
                msg_ref="ts1",
                session_id="s_ss",
            )
            self.assertEqual(mock_hits.call_count, calls_before_first + 1, "2nd turn must not run duplicate memory search")
            self.assertEqual(second.get("verdict"), "pass")
            self.assertTrue(second.get("seal"))
            self.assertNotIn("answer_check", second)
            for heavy_k in L.SECOND_TURN_STRIP_KEYS:
                self.assertNotIn(heavy_k, second, f"2nd turn must strip {heavy_k!r}")


class TestL1PackageDeduplication(unittest.TestCase):
    def test_shape_duties_keeps_l1_package_only_in_summary_due(self):
        pkg = {
            "mandatory": True,
            "count": 10,
            "source_event_ids": [f"remember_{i}" for i in range(1, 11)],
            "turns": [{"ev": f"remember_{i}", "q": f"Q{i}", "a": f"A{i}"} for i in range(1, 11)],
            "instruction": "Write L1 summary for these 10 turns.",
        }
        sd = {
            "l1": "L1 summary due (10 turns)",
            "l1_pending": 10,
            "l1_source_event_ids": ",".join(pkg["source_event_ids"]),
            "l1_package": pkg,
        }
        # Even if a caller accidentally puts a copy of summary_due inside duties:
        duties_out, _counts, _sent, sd_out = TPC.shape_duties(
            duties=[dict(sd), "other duty reminder"],
            summary_due=dict(sd),
        )
        self.assertIsInstance(sd_out, dict)
        self.assertEqual(sd_out.get("l1_package"), pkg)
        # duties_out must NOT contain l1_package anywhere
        self.assertNotIn("l1_package", json.dumps(duties_out, ensure_ascii=False))

    def test_rest_turn_does_not_duplicate_summary_due_into_duties(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        rest_db = os.path.join(tmp.name, "rest_turn.db")
        seal_db = os.path.join(tmp.name, "seal_ctr.db")
        pack_db = os.path.join(tmp.name, "pack.db")
        pkg = {
            "mandatory": True,
            "count": 10,
            "source_event_ids": ["e1", "e2", "e3", "e4", "e5", "e6", "e7", "e8", "e9", "e10"],
            "turns": [{"ev": f"e{i}", "q": f"Q{i}", "a": f"A{i}"} for i in range(1, 11)],
            "instruction": "Summarize these 10 turns.",
        }
        sd = {
            "l1": "L1 due",
            "l1_pending": 10,
            "l1_source_event_ids": "e1,e2,e3,e4,e5,e6,e7,e8,e9,e10",
            "l1_package": pkg,
        }

        def fake_req(key, method, path, body=None, params=None, base=RT.BASE):
            if path == "/constitution/status":
                return {"installed": True, "installed_by": "u_dup"}
            if path == "/search":
                return {"results": []}
            if path == "/api/cubes/search":
                return {"results": []}
            if path == "/session/bootstrap":
                return {"continuity": {"raw": ""}}
            if path == "/remember":
                return {
                    "status": "ok",
                    "saved": ["u_dup::remember_10"],
                    "event_id": "u_dup::remember_10",
                    "updated": False,
                    "summary_due": dict(sd),
                }
            return {"ok": True}

        with mock.patch.object(RT, "DB", rest_db), \
             mock.patch.object(RT, "SEAL_CTR_DB", seal_db), \
             mock.patch.object(RT, "COMPACT_DB", pack_db, create=True), \
             mock.patch.object(RT, "_seal_key", return_value=b"test-secret-key-dup"), \
             mock.patch.object(RT, "_req", side_effect=fake_req), \
             mock.patch.object(RT, "_turn_hits", return_value=("", [])), \
             mock.patch.object(RT, "_board_paint", side_effect=lambda res, *a, **kw: res), \
             mock.patch.dict(os.environ, {"SKV_TURN_PACK_DB": pack_db}):

            res = RT._turn_inner("sk_test", "hello", draft="world", session_id="s_dup")
            raw_json = json.dumps(res, ensure_ascii=False)
            self.assertEqual(raw_json.count('"l1_package"'), 1)
            self.assertIn("l1_package", res.get("summary_due") or {})
            self.assertNotIn("l1_package", json.dumps(res.get("duties") or [], ensure_ascii=False))


class TestCubeEssenceNotTruncatedAt4Words(unittest.TestCase):
    def test_mcp_tools_turn_essence_limit_is_at_least_120_chars(self):
        import common as mcp_common
        long_ess = (
            "Always verify systemd unit EnvironmentFile and restart both skv_api and "
            "skv-mcp-public after deploying turn_layer changes so both REST and MCP pick it up."
        )
        # 156 chars: must NOT be truncated at 25 chars (4 words)
        trimmed = mcp_common._trim_words(long_ess, 160)
        self.assertEqual(trimmed, long_ess)
        self.assertNotIn("[cut]", trimmed)

        # Verify tools_turn.py source uses >= 120 (not 25) for cube essence
        with open(os.path.join(MCP, "tools_turn.py"), "r", encoding="utf-8") as fh:
            src = fh.read()
        self.assertNotIn('_trim_words(str(c.get("essence") or c.get("title") or c.get("topic") or ""), 25)', src)
        self.assertIn('_trim_words(str(c.get("essence") or c.get("title") or c.get("topic") or ""), 160)', src)


if __name__ == "__main__":
    unittest.main()
