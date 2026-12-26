"""T154 regression tests:
1. step_one trigger: only on new session/first turn, compressed=true, or context_reset=true.
   >=12h idle in the same session does NOT trigger full step_one; returns compact idle_delta
   only when other agents' events or board changes exist since last turn (omitted if nothing changed).
2. Payload dedup:
   - Project map text (e.g. MAP_SKV_CODE) included once (not repeated across project_map_text,
     project_view.map, project_view.lines, or step_one_context.board).
   - When active_project is set and project_view is included, empty inbox board is omitted.
   - Identical rule strings are not duplicated across profile and profile_strict.
3. Small polish:
   - deep_search hint and long hints are never truncated mid-word (e.g. 'memory_se').
   - Submitting recap=[...] that closes unsealed gaps (recap_saved > 0) clears/recalculates
     the unsealed_gap duty before building guidance.mandatory / next_step.
   - Untracked hallu_100_results.json is deleted.
"""
from __future__ import annotations

import os
import sqlite3
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from unittest import mock

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
for p in (os.path.join(ROOT, "src"), os.path.join(ROOT, "mcp")):
    if p not in sys.path:
        sys.path.insert(0, p)

from app import board as board_mod  # noqa: E402
from app import seal_gap  # noqa: E402
from app import step_one_pack  # noqa: E402
from app import turn_layer  # noqa: E402
from app.turn_pack import core as tp_core  # noqa: E402


def _make_events_db(path: str) -> None:
    conn = sqlite3.connect(path)
    conn.execute(
        "CREATE TABLE event_metadata ("
        "event_id TEXT, time_str TEXT, raw_dialogue TEXT, kind TEXT, essence TEXT, "
        "actor_agent_id TEXT, chain_id TEXT)"
    )
    conn.commit()
    conn.close()


class TestT154StepOneTriggerAndIdleDelta(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = os.path.join(self.tmp.name, "tp.db")
        self.events_db = os.path.join(self.tmp.name, "events.db")
        _make_events_db(self.events_db)

    def tearDown(self):
        self.tmp.cleanup()

    def _pack(self, resp, **ctx_overrides):
        ctx = {
            "db": self.db_path,
            "user": "u_t154",
            "session": "sess_t154",
            "chain": "main",
            "actor": "gemini",
            "events_db": self.events_db,
            "message": "check status",
        }
        ctx.update(ctx_overrides)
        return tp_core._finish(resp, ctx)

    def test_step_one_only_on_first_compressed_or_context_reset(self):
        t0 = 1_760_000_000.0
        # 1) New session / first turn -> full step_one fires
        r1 = self._pack({"verdict": "pass"}, now=t0)
        self.assertTrue(r1.get("step_one"))
        self.assertEqual(r1.get("layer_mode"), "step_one")

        # 2) Normal turn 15 hours later (>12h) without compressed/reset -> NO full step_one, no delta if unchanged
        r2 = self._pack({"verdict": "pass"}, now=t0 + 15 * 3600)
        self.assertFalse(r2.get("step_one"))
        self.assertNotIn("step_one_context", r2)
        self.assertEqual(r2.get("layer_mode"), "normal")
        self.assertNotIn("idle_delta", r2)

        # 3) Explicit compressed=True -> full step_one fires
        r3 = self._pack({"verdict": "pass"}, compressed=True, now=t0 + 15 * 3600 + 60)
        self.assertTrue(r3.get("step_one"))
        self.assertEqual(r3.get("layer_mode"), "step_one")

        # 4) Explicit context_reset=True -> full step_one fires
        r4 = self._pack({"verdict": "pass"}, context_reset=True, now=t0 + 15 * 3600 + 120)
        self.assertTrue(r4.get("step_one"))
        self.assertEqual(r4.get("layer_mode"), "step_one")

    def test_idle_over_12h_returns_compact_delta_for_other_agent_and_board_changes(self):
        t0 = 1_760_000_000.0
        # Turn 1 establishes session at t0
        self._pack({"verdict": "pass"}, now=t0)

        # Insert 1 own event and 1 other-agent event after t0
        t_after = datetime.fromtimestamp(t0 + 3600, tz=timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
        conn = sqlite3.connect(self.events_db)
        conn.execute(
            "INSERT INTO event_metadata VALUES (?,?,?,?,?,?,?)",
            ("u_t154::ev_own", t_after, "User: hi\nAssistant: ok", "dialogue", "own note", "gemini", "main"),
        )
        conn.execute(
            "INSERT INTO event_metadata VALUES (?,?,?,?,?,?,?)",
            ("u_t154::ev_peer", t_after, "User: deploy\nAssistant: done", "dialogue", "grok finished T153", "grok", "main"),
        )
        conn.commit()
        conn.close()

        fake_board_items = [
            {
                "item_id": "T154",
                "kind": "task",
                "status": "doing",
                "project": "skv",
                "title": "Step one trigger polish",
                "updated_at": t_after,
            }
        ]
        with mock.patch.object(board_mod, "shelf_exists", return_value=True), \
             mock.patch.object(board_mod, "items", return_value=fake_board_items):
            r2 = self._pack({"verdict": "pass"}, now=t0 + 13 * 3600)

        self.assertFalse(r2.get("step_one"))
        self.assertNotIn("step_one_context", r2)
        self.assertIn("idle_delta", r2)
        delta = r2["idle_delta"]
        self.assertEqual(len(delta.get("events") or []), 1)
        self.assertEqual(delta["events"][0]["ev"], "ev_peer")
        self.assertEqual(delta["events"][0]["actor"], "grok")
        self.assertEqual(len(delta.get("board_changes") or []), 1)
        self.assertEqual(delta["board_changes"][0]["id"], "T154")


class TestT154PayloadDedup(unittest.TestCase):
    def test_project_map_text_not_repeated_three_times(self):
        map_text = (
            "Граф кода: /root/tools/graphify/out/graphify-out/graph.json "
            "(12.12: 8528 узлов, 18543 связи). Вопрос: graphify query."
        )
        resp = {
            "active_project": "skv",
            "project_map_text": {
                "id": "MAP_SKV_CODE",
                "project": "skv",
                "text": map_text,
                "updated_at": "2026-12-12 07:33:15",
            },
            "project_view": {
                "project": "skv",
                "map_id": "MAP_SKV_CODE",
                "map": map_text,
                "lines": [
                    "[folder] skv",
                    f"[MAP_SKV_CODE] {map_text}",
                    "[task T154] doing: step_one dedup",
                ],
            },
            "step_one_context": {
                "board": {
                    "project": "skv",
                    "map_id": "MAP_SKV_CODE",
                    "map": map_text,
                    "lines": [
                        f"[MAP_SKV_CODE] {map_text}",
                        "[task T154] doing: step_one dedup",
                    ],
                }
            },
        }
        turn_layer.polish_json(resp)
        # Full map text kept once in project_map_text
        self.assertEqual(resp["project_map_text"]["text"], map_text)
        # Stripped from project_view.map and project_view.lines
        self.assertNotIn("map", resp["project_view"])
        self.assertFalse(any("MAP_SKV_CODE" in ln for ln in resp["project_view"]["lines"]))
        self.assertIn("[task T154] doing: step_one dedup", resp["project_view"]["lines"])
        # Stripped from step_one_context.board too
        s1b = resp["step_one_context"]["board"]
        self.assertNotIn("map", s1b)
        self.assertFalse(any("MAP_SKV_CODE" in ln for ln in s1b["lines"]))

    def test_empty_inbox_board_omitted_when_active_project_and_project_view_present(self):
        for empty_board in (
            [],
            {},
            {"project": "inbox", "map": "", "connections": "", "lines": []},
            {"project": "inbox", "map": "", "connections": "", "lines": ["other_projects: skv (3)"]},
        ):
            resp = {
                "active_project": "skv",
                "project_view": {"project": "skv", "lines": ["[task T154] doing"]},
                "board": empty_board,
            }
            turn_layer.polish_json(resp)
            self.assertNotIn("board", resp, f"Expected empty inbox board {empty_board!r} to be dropped")

        # Non-empty board with real items is preserved
        resp_nonempty = {
            "active_project": "skv",
            "project_view": {"project": "skv", "lines": ["[task T154] doing"]},
            "board": {"project": "inbox", "lines": ["[task T99] todo: real inbox task"]},
        }
        turn_layer.polish_json(resp_nonempty)
        self.assertIn("board", resp_nonempty)

    def test_profile_and_profile_strict_dedup(self):
        rule_a = "[prof:p1] PROHIBITION: never git push without OK"
        rule_b = "[prof:p2] RULE: answer concisely"
        rule_c = "[prof:p3] PROHIBITION: never run full-repo pytest"

        # Exact duplicate -> profile_strict removed completely
        resp1 = {
            "profile": [rule_a, rule_b],
            "profile_strict": [rule_a],
        }
        turn_layer.polish_json(resp1)
        self.assertEqual(resp1["profile"], [rule_a, rule_b])
        self.assertNotIn("profile_strict", resp1)

        # Partial overlap -> only non-duplicate remains in profile_strict
        resp2 = {
            "profile": [rule_a, rule_b],
            "profile_strict": [rule_a, rule_c],
        }
        turn_layer.polish_json(resp2)
        self.assertEqual(resp2["profile"], [rule_a, rule_b])
        self.assertEqual(resp2["profile_strict"], [rule_c])


class TestT154PolishFixes(unittest.TestCase):
    def test_deep_search_hint_never_truncated_mid_word(self):
        hint = (
            "nothing reliable found -> call memory_search(query, search_as, deep=true) "
            "(deep search ~10-30 s) before saying you do not remember."
        )
        # deep_search is protected from token-cap slicing
        resp = {
            "verdict": "pass",
            "deep_search": hint,
            "extra_hint": "alpha beta gamma delta epsilon zeta eta theta iota kappa lambda mu nu xi omicron pi rho sigma tau",
            "seal": "🔐 SKV | #1·aaaa | [READ ✓]",
        }
        capped = turn_layer.apply_token_cap(resp, step_one=False, normal=60)
        self.assertEqual(capped["deep_search"], hint)
        # Generic clipped string is also never cut mid-word
        clipped = capped["extra_hint"]
        self.assertTrue(
            resp["extra_hint"] == clipped or "alpha beta gamma delta epsilon zeta eta theta iota kappa lambda mu nu xi omicron pi rho sigma tau".startswith(clipped + " ")
            or "alpha beta gamma delta epsilon zeta eta theta iota kappa lambda mu nu xi omicron pi rho sigma tau" == clipped,
            f"Unexpected mid-word clip: {clipped!r}",
        )

    def test_recap_saved_clears_unsealed_gap_before_guidance_and_next_step(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        db_path = os.path.join(tmp.name, "tp.db")
        gap_db = os.path.join(tmp.name, "seal_gap.db")
        gap_log = os.path.join(tmp.name, "seals.log")

        with mock.patch.dict(os.environ, {"SKV_SEAL_GAP_DB": gap_db, "SKV_SEAL_LOG": gap_log}):
            # 1) Open an unsealed gap for ref t10u
            note1 = seal_gap.observe("u_gap", "tok1", [{"ref": "t10u", "text": "Answer without seal"}])
            self.assertEqual(note1["unsealed_gaps"], 1)
            self.assertIsNotNone(note1["duty"])

            # 2) Close it via recap (same ref, close_refs=True)
            note2 = seal_gap.observe(
                "u_gap", "tok1", [{"ref": "t10u", "text": "Answer without seal"}], close_refs=True
            )
            self.assertEqual(note2["unsealed_gaps"], 0)
            self.assertIsNone(note2["duty"])

            # 3) Even if a stale unsealed_gap duty was still sitting in resp["duties"],
            #    turn_pack clears it when recap_saved > 0 before building guidance/next_step.
            resp = {
                "verdict": "pass",
                "recap_saved": 1,
                "unsealed_gaps": 1,
                "duties": [note1["duty"]],
            }
            out = tp_core._finish(
                resp,
                {
                    "db": db_path,
                    "user": "u_gap",
                    "session": "s_gap",
                    "actor": "tok1",
                    "message": "next question",
                    "recap": [{"ref": "t10u", "user": "q", "answer": "Answer without seal"}],
                },
            )
            self.assertEqual(out.get("unsealed_gaps"), 0)
            self.assertFalse(
                any(isinstance(d, dict) and d.get("id") == "unsealed_gap" for d in (out.get("duties") or []))
            )
            mandatory = (out.get("guidance") or {}).get("mandatory") or []
            self.assertFalse(any("unsealed" in str(m).lower() for m in mandatory), f"Stale mandatory: {mandatory}")
            self.assertNotIn("unsealed", str(out.get("next_step") or "").lower())

    def test_hallu_100_results_deleted(self):
        self.assertFalse(os.path.exists(os.path.join(ROOT, "hallu_100_results.json")))


if __name__ == "__main__":
    unittest.main()
