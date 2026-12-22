"""T148 regression tests (fb_dc5efbd901b4):
1. Secondary chain inbox note-limit isolation (no board_note_blocked leak from primary chain).
2. No phantom draft_summary_missing hint/duty in turn when called with standard MCP params.

Temporary databases only. Never touches /data/skv.
"""
import json
import os
import sqlite3
import sys
import tempfile
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if os.path.join(ROOT, "src") not in sys.path:
    sys.path.insert(0, os.path.join(ROOT, "src"))
if os.path.join(ROOT, "mcp") not in sys.path:
    sys.path.insert(0, os.path.join(ROOT, "mcp"))

from app import api_keys
from app import board
from app import memory_lines
from app import shelves
from app import turn_context as tc
from app.turn_pack import next_step_for


class T148InboxNoteLimitIsolationTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.old_shelf = shelves.BASE_DIR
        self.old_master = memory_lines.MASTER
        self.old_ak_master = api_keys.MASTER_DB

        shelves.BASE_DIR = self.tmp.name
        self.master_path = os.path.join(self.tmp.name, "shared_master.db")
        memory_lines.MASTER = self.master_path
        api_keys.MASTER_DB = self.master_path

        self.uid = "t148_owner@example.com"
        self.primary_chain = "ch_primary_t148"
        self.secondary_chain = "ch_secondary_t148"

        conn = sqlite3.connect(self.master_path)
        try:
            conn.executescript(
                """
                CREATE TABLE user_api_keys (
                    user_id TEXT,
                    api_key TEXT,
                    is_active INTEGER,
                    created_at TEXT,
                    key_prefix TEXT,
                    label TEXT,
                    name TEXT,
                    kind TEXT,
                    chain_id TEXT,
                    expires_at TEXT
                );
                """
            )
            conn.execute(
                "INSERT INTO user_api_keys VALUES (?, 'sk_prim', 1, '2026-01-01', 'sk_p', 'main', 'main', 'agent', ?, NULL)",
                (self.uid, self.primary_chain),
            )
            conn.execute(
                "INSERT INTO user_api_keys VALUES (?, 'sk_sec', 1, '2026-01-01', 'sk_s', 'tires', 'tires', 'agent', ?, NULL)",
                (self.uid, self.secondary_chain),
            )
            conn.commit()
        finally:
            conn.close()

    def tearDown(self):
        shelves.BASE_DIR = self.old_shelf
        memory_lines.MASTER = self.old_master
        api_keys.MASTER_DB = self.old_ak_master
        self.tmp.cleanup()

    def _fill_primary_inbox(self, n=None):
        n = n if n is not None else board.MAX_OPEN_NOTES_PER_FOLDER
        topics = [
            "astronomy telescope mirror calibration",
            "botany greenhouse irrigation schedule",
            "carpentry oak workbench dovetail",
            "dentistry ceramic crown appointment",
            "economics central bank liquidity",
            "forestry pine timber inventory",
            "geology basalt sediment core",
            "hydrology river basin gauge",
            "immunology vaccine cold storage",
            "jewelry sapphire bezel setting",
            "kayaking fjord tide timetable",
            "logistics freight customs manifest",
        ]
        for i in range(n):
            # Mix legacy unscoped ('') notes and explicit primary-chain notes
            ch = "" if i < (n // 2) else self.primary_chain
            topic = topics[i % len(topics)]
            board.act(
                self.uid, "", "add",
                f"Record {i}: {topic} details_{i}",
                "note", f"Topic {i} {topic.split()[0]}", project="inbox", chain_id=ch,
            )

    def test_secondary_chain_not_blocked_when_primary_inbox_full(self):
        self._fill_primary_inbox(board.MAX_OPEN_NOTES_PER_FOLDER)

        # Primary chain IS blocked on 11th note
        prim_blocked = board.gate_note(
            self.uid,
            "Eleventh primary inbox note with fresh content zebra_11",
            user_message="save note",
            session_id="s_prim",
            chain_id=self.primary_chain,
        )
        self.assertIsNotNone(prim_blocked)
        self.assertTrue(prim_blocked.get("board_note_blocked"))

        # Secondary chain with empty inbox MUST NOT be blocked by gate_note or apply_turn
        sec_gate = board.gate_note(
            self.uid,
            "Secondary chain first inbox note about tire booking friday",
            user_message="book tires",
            session_id="s_sec",
            chain_id=self.secondary_chain,
        )
        self.assertIsNone(sec_gate)

        sec_turn = board.apply_turn(
            self.uid,
            user_message="book winter tires",
            note="Secondary chain first inbox note about tire booking friday",
            draft="Booked winter tires for Friday morning.",
            session_id="s_sec",
            chain_id=self.secondary_chain,
        )
        self.assertEqual(sec_turn.get("verdict"), "pass")
        self.assertFalse(sec_turn.get("board_note_blocked"))

    def test_mcp_board_gate_passes_chain_id_for_secondary_chain(self):
        import mcp_skv as m

        self._fill_primary_inbox(board.MAX_OPEN_NOTES_PER_FOLDER)

        # Simulate MCP turn context on secondary chain
        fake_tr = {
            "room_who": {"actor_id": "grok-bot", "implicit": False, "multi": False, "soft_identify": False},
            "room_info": {"user_id": self.uid, "chain_id": self.secondary_chain, "key_id": "k2"},
        }
        with mock.patch.object(m, "_tr", return_value=fake_tr):
            blocked = m._board_gate(
                user_message="add tire note",
                note="Michelin R17 winter tires ordered for Friday appointment",
                session_id="s_mcp_sec",
                search_as="tire booking note",
                agent_token="tok_sec",
                saving=True,
                source="",
            )
        self.assertIsNone(blocked)

        # Same call on primary chain: NOTE_CAP no longer aborts turn save (fb_f20dee860e4c),
        # so _board_gate returns None while paint_turn attaches board_note_warning on primary only.
        fake_tr_prim = {
            "room_who": {"actor_id": "grok-bot", "implicit": False, "multi": False, "soft_identify": False},
            "room_info": {"user_id": self.uid, "chain_id": self.primary_chain, "key_id": "k1"},
        }
        with mock.patch.object(m, "_tr", return_value=fake_tr_prim):
            blocked_prim = m._board_gate(
                user_message="add primary note",
                note="Another primary inbox note exceeding ten open notes limit",
                session_id="s_mcp_prim",
                search_as="primary note",
                agent_token="tok_prim",
                saving=True,
                source="",
            )
        self.assertIsNone(blocked_prim)
        painted_prim = board.paint_turn(
            {"saved": True, "seal": "SKV #1"}, self.uid,
            note="Another primary inbox note exceeding ten open notes limit",
            user_message="add primary note", search_as="primary note",
            session_id="s_mcp_prim", chain_id=self.primary_chain, draft="ok",
        )
        self.assertIn("board_note_warning", painted_prim)
        self.assertIn("10 открытых заметок", painted_prim["board_note_warning"])
        painted_sec = board.paint_turn(
            {"saved": True, "seal": "SKV #1"}, self.uid,
            note="Michelin R17 winter tires ordered for Friday appointment",
            user_message="add tire note", search_as="tire booking note",
            session_id="s_mcp_sec", chain_id=self.secondary_chain, draft="ok",
        )
        self.assertNotIn("board_note_warning", painted_sec)


class T148NoPhantomDraftSummaryHintTests(unittest.TestCase):
    def test_attach_gloss_never_emits_draft_summary_missing(self):
        res = {"verdict": "pass", "facts": [{"ev": "e1", "fact": "ok"}], "duties": [], "next_step": "answer"}
        tc.attach_gloss(res, {"stat": "filled", "duty": False, "summary_missing": True}, agent="t148_ag")
        self.assertNotIn("draft_summary_missing", str(res.get("next") or ""))
        self.assertNotIn("draft_summary_missing", json.dumps(res.get("duties") or []))
        self.assertNotIn("draft_summary", str(res.get("next_step") or ""))

    def test_next_step_for_does_not_emit_draft_summary_instruction(self):
        resp = {
            "verdict": "pass",
            "duties": ["draft_summary_missing: 5-8 words"],
        }
        ns = next_step_for(resp)
        self.assertNotIn("turn(draft_summary=", ns)

    def test_mcp_turn_long_draft_never_emits_draft_summary_missing(self):
        import mcp_skv as m
        import tools_turn as tt

        turn_tool = m.mcp._tool_manager.get_tool("turn")
        turn_props = set(turn_tool.parameters.get("properties", {}))
        self.assertNotIn("draft_summary", turn_props)

        long_draft = "This is a detailed engineering response " * 20
        self.assertGreater(len(long_draft), 300)

        plan = {"stat": "filled", "duty": False}
        captured_plans = []

        def fake_attach(result, p, agent="", path=None):
            captured_plans.append(dict(p or {}))
            return tc.attach_gloss(result, p, agent=agent, path=path)

        with mock.patch.object(tc, "current_plan", return_value=plan), \
             mock.patch.object(m, "_active_key", return_value="sk_test_t148"), \
             mock.patch.object(m, "_req", return_value={"installed": True, "installed_by": "t148@example.com", "event_id": "u::e1", "saved": True, "seal": "SKV-1", "verdict": "pass"}), \
             mock.patch.object(tt, "_not_installed_reply", return_value=None), \
             mock.patch.object(tt, "_turn_hits", return_value=("test query", [])), \
             mock.patch.object(tt, "_req", return_value={"event_id": "u::e1", "saved": True, "seal": "SKV-1", "verdict": "pass"}), \
             mock.patch.object(tt, "_board_gate", return_value=None), \
             mock.patch.object(tt, "_board_paint", side_effect=lambda payload, *a, **kw: payload), \
             mock.patch.object(tt, "_topics_chat", return_value=False), \
             mock.patch.object(tt, "_t84_pack", side_effect=lambda res, *a, **kw: res), \
             mock.patch.object(tc, "attach_gloss", side_effect=fake_attach):
            raw = tt.turn(
                user_message="Explain the fix in detail",
                draft=long_draft,
                search_as="explain fix details",
                msg_ref="t148-msg-1",
                agent_token="tok_t148",
            )

        out = json.loads(raw) if isinstance(raw, str) else raw
        blob = json.dumps(out, ensure_ascii=False)
        self.assertNotIn("draft_summary_missing", blob)
        self.assertNotIn("close duty draft_summary", blob)
        self.assertNotIn("summary_missing", plan)


if __name__ == "__main__":
    unittest.main()
