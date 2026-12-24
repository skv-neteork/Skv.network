"""T151: tests for open feedback fixes:
- fb_fdbb7a474ce1: board list project filter (text + source_links), active_project switch by slug, compressed=true cooldown
- fb_09d1a0d6f95a: living Project Map injection in turn + L1/L2 map_review + map_update
- fb_8c314d244626: live author cube_2e1639aa7e1e, compact cube rule, board update truncation warning
- fb_4585099e8f29 + fb_b1bbdd9dacf3: hyphenated Russian queries ('т-гипотеза', 'Т-пары') not flagged not_in_memory
- fb_09a99d2361d0: answer_check Tier-4 critical/profile match without 180-char cut + review_needed flag
"""
import os
import sqlite3
import sys
import tempfile
import unittest
from unittest import mock

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
for p in (os.path.join(ROOT, "src"), os.path.join(ROOT, "mcp")):
    if p not in sys.path:
        sys.path.insert(0, p)


class T151FeedbackFixesTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.orig_base = None
        from app import shelves
        self.orig_base = shelves.BASE_DIR
        shelves.BASE_DIR = self.tmp.name

    def tearDown(self):
        from app import shelves
        if self.orig_base is not None:
            shelves.BASE_DIR = self.orig_base
        self.tmp.cleanup()

    def test_board_render_and_source_links_filter_by_project(self):
        from app import board
        uid = "u_proj_filter"
        board.act(uid, action="create_folder", project="hvwe", title="HVWE")
        board.act(uid, action="create_folder", project="chizh-shina", title="Chizh Shina")
        t_hv = board.act(uid, action="add", title="HVWE pipeline", text="Run HVWE batch", project="hvwe")["id"]
        t_cs = board.act(uid, action="add", title="Chizh tire sync", text="Sync tires", project="chizh-shina")["id"]

        txt_hv = board.render(uid, tokens=2000, chain_id=None, project="hvwe")
        self.assertIn(t_hv, txt_hv)
        self.assertIn("HVWE pipeline", txt_hv)
        self.assertNotIn(t_cs, txt_hv)
        self.assertNotIn("Chizh tire sync", txt_hv)

        # MCP board_list filters source_links to matching project items
        import mcp_skv as _m  # noqa: F401
        import tools_board as tb
        import json

        def fake_req(method, path, params=None):
            if path == "/board":
                return {"items": [{"item_id": t_hv, "project": "hvwe"}], "text": txt_hv}
            if path == "/memory/source":
                return {"index": [
                    {"id": f"board:{t_hv}", "src": "ev1", "status": "open"},
                    {"id": f"board:{t_cs}", "src": "ev2", "status": "open"},
                ]}
            return {}

        with mock.patch.object(tb, "_req", side_effect=fake_req):
            raw = tb.board(action="list", project="hvwe")
        data = json.loads(raw)
        self.assertIn(f"board:{t_hv}", data["source_links"])
        self.assertNotIn(f"board:{t_cs}", data["source_links"])

    def test_active_project_switches_on_folder_slug_mention(self):
        from app import board
        uid = "u_active_proj"
        board.act(uid, action="create_folder", project="chizh-shina", title="Chizh Shina")
        board.act(uid, action="create_folder", project="hvwe", title="HVWE")
        # Even without explicit triggers: line, mentioning HVWE switches from chizh-shina -> hvwe
        proj = board.detect_project(uid, "Let's check HVWE pipeline status", "", "-", prev_project="chizh-shina")
        self.assertEqual(proj, "hvwe")
        # Generic message without project mention stays on prev_project
        stay = board.detect_project(uid, "ok looks good", "", "-", prev_project="hvwe")
        self.assertEqual(stay, "hvwe")
        # Mentioning chizh-shina (or space variant 'chizh shina') switches back
        back = board.detect_project(uid, "Update chizh shina pricing", "", "-", prev_project="hvwe")
        self.assertEqual(back, "chizh-shina")

    def test_compressed_true_consecutive_cooldown_and_context_reset_override(self):
        from app import turn_pack as tp
        from app.mcp_public_tools import SHORT
        self.assertIn("only after context compaction", SHORT["turn"].lower())

        fd, db_path = tempfile.mkstemp(suffix=".db", dir=self.tmp.name)
        os.close(fd)
        facts = [{"ev": "remember_1", "fact": "test fact", "time": "2026-12-23"}]
        t0 = 2_000_000.0
        base_ctx = {
            "db": db_path, "user": "u_comp", "session": "s_comp",
            "message": "short reply", "recent_ids": [], "seen_fact_ids": [], "commits": [],
        }
        # Turn 1: first turn with compressed=True -> step_one=True
        r1 = {"facts": facts, "verdict": "pass"}
        tp.finish(r1, dict(base_ctx, compressed=True, now=t0))
        self.assertTrue(r1.get("step_one"))

        # Turn 2: 20s later, agent still sends compressed=True -> suppressed (normal mode)
        r2 = {"facts": facts, "verdict": "pass"}
        tp.finish(r2, dict(base_ctx, compressed=True, now=t0 + 20, recap=[{"ref": "t1", "user": "u", "answer": "a"}]))
        self.assertNotIn("step_one", r2)
        self.assertEqual(r2.get("layer_mode"), "normal")

        # Turn 3: 30s later with explicit context_reset=True -> step_one=True
        r3 = {"facts": facts, "verdict": "pass"}
        tp.finish(r3, dict(base_ctx, compressed=True, context_reset=True, now=t0 + 30, recap=[{"ref": "t2", "user": "u", "answer": "a"}]))
        self.assertTrue(r3.get("step_one"))
        self.assertEqual(r3.get("layer_mode"), "step_one")

    def test_living_project_map_injection_and_l1_piggyback_update(self):
        from app import board
        uid = "u_living_map"
        board.act(uid, action="create_folder", project="hvwe", title="HVWE")
        board.update_project_map(uid, "hvwe", "Phase: v2 rollout\nEntry: /srv/hvwe/run.py\nDeprecated: old_v1.py")

        payload = {"saved": False, "mode": "context", "summary_due": {"l1": True}}
        painted = board.paint_turn(
            payload, uid, user_message="Check hvwe status", session_id="s_map",
        )
        self.assertEqual(painted.get("active_project"), "hvwe")
        self.assertIn("project_map_text", painted)
        self.assertIn("Entry: /srv/hvwe/run.py", painted["project_map_text"]["text"])
        self.assertIn("map_review", painted["summary_due"])
        self.assertIn("old_v1.py", painted["summary_due"]["map_review"]["text"])

        # Update via map_update in the same turn
        payload2 = {"saved": True, "mode": "save"}
        painted2 = board.paint_turn(
            payload2, uid, user_message="L1 done for hvwe", draft="Saved L1", session_id="s_map",
            map_update="Phase: v3 live\nEntry: /srv/hvwe/run_v3.py",
        )
        self.assertTrue(painted2.get("map_updated", {}).get("updated"))
        self.assertIn("run_v3.py", painted2["project_map_text"]["text"])

    def test_author_cube_id_compact_rule_and_board_truncation_warning(self):
        from app import board, cubes_v2, duty_now, duty_recipes, duty_rules, t89_rules
        from app.mcp_public_tools import SHORT
        self.assertIn("cube_2e1639aa7e1e", SHORT["cube_create"])
        self.assertEqual(t89_rules.AUTHOR_CUBE, "cube_2e1639aa7e1e")
        self.assertEqual(cubes_v2.LIVE_AUTHOR_CUBE, "cube_2e1639aa7e1e")
        self.assertEqual(duty_recipes.CUBE_OF_CUBES_FALLBACK, "cube_2e1639aa7e1e")
        self.assertEqual(duty_rules.AUTHOR_CUBE, "cube_2e1639aa7e1e")
        self.assertLess(len(duty_rules.rule_text("cube")), 150)

        uid = "u_trunc"
        it = board.act(uid, action="add", title="Note", text="short", kind="note")["id"]
        res = board.act(uid, item_id=it, action="update", text="A" * 2500)
        self.assertTrue(res.get("truncated"))
        self.assertIn("2000", res.get("warning", ""))
        self.assertIn("2500", res.get("warning", ""))

    def test_hyphenated_russian_query_not_flagged_not_in_memory(self):
        from app import t89_rules
        import mcp_skv as m
        results = [
            {"ev": "ev1", "score": 0.00726, "summary": "Обсуждали т гипотезу и её проверку на данных"},
            {"ev": "ev2", "score": 0.00510, "summary": "Т-гипотеза подтверждена"},
        ]
        out = {"results": results, "reliable_matches": True}
        t89_rules.apply_score_floor(out, results, query="т-гипотеза")
        self.assertTrue(out["reliable_matches"])
        self.assertNotIn("not_in_memory", out)
        self.assertGreater(m._rel("т-гипотеза", "обсуждали т гипотезу"), 0.0)
        self.assertGreater(m._rel("Т-пары", "проверяли т пары"), 0.0)

        # Unrelated low-score results are still flagged as not_in_memory
        out_bad = {"results": [{"ev": "ev3", "score": 0.004, "summary": "погода в москве"}], "reliable_matches": True}
        t89_rules.apply_score_floor(out_bad, out_bad["results"], query="т-гипотеза")
        self.assertFalse(out_bad["reliable_matches"])
        self.assertTrue(out_bad["not_in_memory"])

    def test_answer_check_critical_no_180_cut_and_review_needed(self):
        from app import turn_layer
        db_path = os.path.join(self.tmp.name, "u_ac.db")
        conn = sqlite3.connect(db_path)
        conn.execute("CREATE TABLE event_metadata (event_id TEXT, time_str TEXT, essence TEXT, raw_dialogue TEXT, kind TEXT)")
        long_crit = "CRITICAL: у билда нет лимита — " + ("очень важное уточнение про квоты и биллинг " * 6) + "КОНЕЦ_ФАКТА"
        conn.execute(
            "INSERT INTO event_metadata VALUES (?,?,?,?,?)",
            ("ev_crit_1", "2026-12-22 10:00", long_crit, long_crit, "critical"),
        )
        conn.commit()
        conn.close()

        checks = turn_layer.compute_answer_check(
            user="u_ac",
            user_message="Ок, что делаем?",
            answer="Отдам эту задачу билду на реализацию.",
            db_path=db_path,
        )
        self.assertTrue(checks)
        fact = checks[0]["fact"]
        self.assertGreater(len(fact), 180)
        self.assertIn("КОНЕЦ_ФАКТА", fact)

        resp = {"verdict": "pass", "saved": True}
        shaped = turn_layer.shape_second_turn(
            resp,
            user="u_ac",
            user_message="Ок, что делаем?",
            answer="Отдам эту задачу билду на реализацию.",
            db_path=db_path,
        )
        self.assertNotIn("answer_check", shaped)
        self.assertNotIn("review_needed", shaped)


if __name__ == "__main__":
    unittest.main()
