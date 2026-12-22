"""T149 regression tests for feedback fixes (Dec 21-22, 2026):
- fb_43bb4d911f14: profile_review & source_event_ids present in MCP turn inputSchema
- fb_6e77c09af9fe: [L2 ✗] stays visible on normal turns, heavy slots, and cooldown turns
- fb_c91282a2d581: GPS coords rejected by phone extractor; l2_package deduped across turns
- fb_cd7eeb6173f3 + critical isolation: critical_auto & summary_l1 isolated by chain_id
- fb_f20dee860e4c + fb_44f0dbce6c6f: NOTE_CAP warns without failing turn, reason/warning untruncated, board list filters project
- fb_7211f316a5fe + fb_c4bba0ea3638: context_reset triggers step_one even with compressed=true + schema descriptions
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

from app import api_keys, board, critical_auto, duty_close, memory_lines, shelves, turn_layer, turn_pack


class T149FeedbackFixesTests(unittest.TestCase):
    def test_mcp_turn_schema_has_profile_review_and_descriptions(self):
        import mcp_skv as m
        t = next(x for x in m.mcp._tool_manager.list_tools() if x.name == "turn")
        props = t.parameters.get("properties") or {}
        for key in ("profile_review", "source_event_ids", "search_as", "recap", "context_state", "context_reset"):
            self.assertIn(key, props, f"Missing {key} in turn inputSchema")
            self.assertTrue(props[key].get("description"), f"Missing description for {key}")

    def test_critical_phone_rejects_gps_coords_and_preserves_real_phones(self):
        gps_text = "Координаты ворот бокса на Михайловской 144 (51.325461, 37.939568) для заезда."
        extracted = critical_auto.extract(gps_text)
        phones = [v for k, v, _c in extracted if k == "phone"]
        self.assertEqual(phones, [], f"GPS coords misclassified as phone: {phones}")
        self.assertTrue(critical_auto.is_junk("phone", "144 (51.325461", gps_text))

        real_text = "Позвони мастеру по номеру +7 (999) 123-45-67 завтра утром."
        real_phones = [v for k, v, _c in critical_auto.extract(real_text) if k == "phone"]
        self.assertEqual(len(real_phones), 1)
        self.assertIn("999", real_phones[0])

    def test_critical_and_l1_isolated_by_chain_id(self):
        with tempfile.TemporaryDirectory() as tmp:
            old_master = memory_lines.MASTER
            old_ak = api_keys.MASTER_DB
            master_path = os.path.join(tmp, "shared_master.db")
            user_db = os.path.join(tmp, "t149userexamplecom.db")
            memory_lines.MASTER = master_path
            api_keys.MASTER_DB = master_path
            try:
                mc = sqlite3.connect(master_path)
                mc.executescript(
                    """
                    CREATE TABLE user_api_keys (
                        user_id TEXT, api_key TEXT, is_active INTEGER, created_at TEXT,
                        key_prefix TEXT, label TEXT, name TEXT, kind TEXT, chain_id TEXT, expires_at TEXT
                    );
                    CREATE TABLE event_lines (user_id TEXT, event_id TEXT, chain_id TEXT);
                    CREATE TABLE summary_lines (user_id TEXT, tbl TEXT, skey TEXT, chain_id TEXT);
                    """
                )
                uid = "t149user@example.com"
                mc.execute("INSERT INTO user_api_keys VALUES (?, 'k1', 1, '2026-01-01', 'k1', 'main', 'main', 'agent', 'ch_main', NULL)", (uid,))
                mc.execute("INSERT INTO user_api_keys VALUES (?, 'k2', 1, '2026-01-01', 'k2', 'iso', 'iso', 'agent', 'ch_iso', NULL)", (uid,))
                mc.execute("INSERT INTO event_lines VALUES (?, 'ev_main_1', 'ch_main')", (uid,))
                mc.execute("INSERT INTO event_lines VALUES (?, 'ev_iso_1', 'ch_iso')", (uid,))
                mc.execute("INSERT INTO summary_lines VALUES (?, 'l1', 's_main_1', 'ch_main')", (uid,))
                mc.execute("INSERT INTO summary_lines VALUES (?, 'l1', 's_iso_1', 'ch_iso')", (uid,))
                mc.commit()
                mc.close()

                uc = sqlite3.connect(user_db)
                uc.executescript(
                    """
                    CREATE TABLE event_metadata (event_id TEXT, time_str TEXT, raw_dialogue TEXT, chain_id TEXT DEFAULT '');
                    CREATE TABLE summary_l1 (session_id TEXT PRIMARY KEY, user_id TEXT, topic TEXT, summary_text TEXT, from_rowid INTEGER, to_rowid INTEGER, created_at TEXT, chain_id TEXT DEFAULT '');
                    """
                )
                uc.execute("INSERT INTO event_metadata VALUES ('ev_main_1', '2026-12-21 10:00:00', 'Main event', 'ch_main')")
                uc.execute("INSERT INTO event_metadata VALUES ('ev_iso_1', '2026-12-21 10:05:00', 'Iso event', 'ch_iso')")
                uc.execute("INSERT INTO summary_l1 VALUES ('s_main_1', ?, 't', 'Main L1 secret T145', 1, 1, '2026-12-21 10:01:00', 'ch_main')", (uid,))
                uc.execute("INSERT INTO summary_l1 VALUES ('s_iso_1', ?, 't', 'Iso L1 tires', 2, 2, '2026-12-21 10:06:00', 'ch_iso')", (uid,))
                critical_auto.capture(uc, "ev_main_1", "2026-12-21 10:00:00", "Мой телефон +7 (911) 111-22-33", chain_id="ch_main")
                critical_auto.capture(uc, "ev_iso_1", "2026-12-21 10:05:00", "Телефон сервиса +7 (922) 444-55-66", chain_id="ch_iso")
                uc.commit()
                uc.close()

                with mock.patch.object(memory_lines, "db_file", return_value=user_db):
                    ro = sqlite3.connect(f"file:{user_db}?mode=ro", uri=True)
                    try:
                        memory_lines.shadow_conn(ro, uid, "ch_iso")
                        crit_vals = [r[0] for r in ro.execute("SELECT value FROM critical_auto").fetchall()]
                        l1_texts = [r[0] for r in ro.execute("SELECT summary_text FROM summary_l1").fetchall()]
                    finally:
                        ro.close()
                self.assertEqual(crit_vals, ["+7 (922) 444-55-66"])
                self.assertEqual(l1_texts, ["Iso L1 tires"])
            finally:
                memory_lines.MASTER = old_master
                api_keys.MASTER_DB = old_ak

    def test_l2_seal_persists_on_cooldown_and_l2_package_deduped(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = os.path.join(tmp, "tp.db")
            pkg = {"source_l1_ids": ["s1", "s2", "s3"], "l1_blocks": [{"id": "s1", "text": "x" * 200}]}

            # Turn 1 (step_one): full l2_package delivered
            r1 = {
                "seal": "🔐 SKV | #138·abcd | [READ ✓] [VERIFY ✓] [CORRECT ✓] [OUTPUT ✓]",
                "duties": [{"id": "duty_rules", "rules": ["Overdue duty l2 (reminded 37 times), do it now: ..."]}],
                "summary_due": {"l2": "L2 due", "l2_pending": 13, "l2_package": dict(pkg)},
            }
            turn_pack.finish(r1, {"db": db, "user": "u1", "session": "s1", "message": "hi", "compressed": True})
            self.assertIn("[L2 ✗]", r1["seal"])
            self.assertIn("l2_package", r1.get("summary_due") or {})

            # Turn 2 (normal turn, unchanged l2_package): [L2 ✗] MUST stay, l2_package MUST be deduped
            r2 = {
                "seal": "🔐 SKV | #139·bcde | [READ ✓] [VERIFY ✓] [CORRECT ✓] [OUTPUT ✓]",
                "duties": [{"id": "duty_rules", "rules": ["Overdue duty l2 (reminded 38 times), do it now: ..."]}],
                "summary_due": {"l2": "L2 due", "l2_pending": 13, "l2_package": dict(pkg)},
            }
            turn_pack.finish(r2, {"db": db, "user": "u1", "session": "s1", "message": "next", "recap": "done"})
            self.assertIn("[L2 ✗]", r2["seal"])
            self.assertNotIn("[L1 ✗]", r2["seal"])
            self.assertNotIn("l2_package", r2.get("summary_due") or {})
            self.assertTrue((r2.get("summary_due") or {}).get("l2_package_cached"))

    def test_reason_and_board_note_warning_never_truncated_by_token_cap(self):
        long_reason = "В папке inbox уже 10 открытых заметок: merge into N01; сначала закрой устаревшую (done/cancel <ID>: ...) или обнови существующую (update <ID>: ...)"
        resp = {
            "seal": "SKV #1",
            "reason": long_reason,
            "board_note_warning": long_reason + " | Organize inbox",
            "extra_big": "z" * 10000,
        }
        turn_layer.apply_token_cap(resp, step_one=False, normal=100)
        self.assertEqual(resp["reason"], long_reason)
        self.assertEqual(resp["board_note_warning"], long_reason + " | Organize inbox")

    def test_context_reset_triggers_step_one_with_compressed(self):
        resp = {"seal": "SKV #1"}
        turn_layer.apply_payload(resp, {"context_reset": True, "compressed": True, "user": ""})
        self.assertTrue(resp.get("step_one"))
        self.assertEqual(resp.get("layer_mode"), "step_one")

    def test_board_list_forwards_project_filter_and_trimmed_msg_accurate(self):
        import mcp_skv as _m  # noqa: F401 - ensures tools_board.bind() has run
        import tools_board as tb
        import common as cm
        captured = {}
        def fake_req(method, path, params=None):
            if path == "/board":
                captured["params"] = params
            return {"items": []}
        with mock.patch.object(tb, "_req", side_effect=fake_req):
            tb.board(action="list", project="inbox", status="todo")
        self.assertEqual((captured.get("params") or {}).get("project"), "inbox")
        self.assertEqual((captured.get("params") or {}).get("status"), "todo")

        big = {"a": "x" * 50000}
        trimmed = cm._dumps(big, limit=200)
        self.assertNotIn("detail/page", trimmed)

    def test_cube_search_supports_cyrillic_and_034_threshold_and_hides_const_noise(self):
        import mcp_skv as m
        raw = {
            "results": [
                {"cube_id": "cube_const_05_v1", "title": "const", "topic": "const", "content": "old", "score": 0.4},
                {"cube_id": "cube_const_05_v2", "title": "const", "topic": "const", "content": "new", "score": 0.4},
                {"cube_id": "cube_abc123", "title": "Опыт создания кубов", "topic": "кубы", "content": "Метод создания куба опыта", "score": 0.65},
            ]
        }
        with mock.patch.object(m, "_caller_id", return_value="u@example.com"), \
             mock.patch.object(m, "_cube_authors", return_value={}):
            ranked = m._rank_cubes("метод создания кубов", raw)
            self.assertEqual(ranked["n"], 1)
            self.assertEqual(ranked["results"][0]["cube_id"], "cube_abc123")
            self.assertEqual(ranked["hidden_superseded_versions"], [])

            # Cross-language vector fallback (Russian query -> English cube with strong vector score)
            raw_xlang = {
                "results": [
                    {"cube_id": "cube_en1", "title": "harvesting and authoring cubes", "topic": "cubes", "content": "Turn rework into compact cubes", "score": 0.72},
                ]
            }
            ranked_x = m._rank_cubes("как писать кубы опыта", raw_xlang)
            self.assertEqual(ranked_x["n"], 1)
            self.assertEqual(ranked_x["results"][0]["cube_id"], "cube_en1")


if __name__ == "__main__":
    unittest.main()
