import json
import os
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from app import memory_merge as MM
from app import ctx_v2 as CV2
from app import ctx_lists as CL


class TestCtxMerge(unittest.TestCase):
    def _make_db(self, td):
        db_path = os.path.join(td, "u1.db")
        conn = sqlite3.connect(db_path)
        conn.execute(
            "CREATE TABLE event_metadata (event_id TEXT PRIMARY KEY, time_str TEXT, essence TEXT, raw_dialogue TEXT)"
        )
        conn.execute(
            "CREATE TABLE summary_l1 (from_rowid INTEGER, to_rowid INTEGER, summary_text TEXT)"
        )
        rows = [
            ("u1::remember_1001", "2026-11-28 10:00", "Хирург клиника", "Full text: хирург, клиника, запись на вторник."),
            ("u1::remember_1002", "2026-11-28 11:00", "Свежий while_away", "Full text from while_away event 1002."),
            ("u1::remember_1003", "2026-11-28 12:00", "Сосед после 1002", "Neighbour event 1003 text."),
        ]
        conn.executemany("INSERT INTO event_metadata VALUES (?,?,?,?)", rows)
        conn.commit()
        conn.close()
        return db_path

    def test_build_memory_rrf_dedup_stars_and_size(self):
        facts = [
            {"event_id": "u1::e1", "time": "2026-11-28", "score": 1.0, "fact": "Хирург, клиника и приём [ev:e1]"},
            {"event_id": "u1::e2", "time": "2026-10-18", "score": 0.75, "fact": "Покраска дисков и реклама"},
            {"event_id": "u1::e3", "time": "2026-10-10", "score": 0.40, "fact": "Старый мета-ход без совпадения"},
        ]
        list_a = [
            {"event_id": "u1::e2", "date": "2026-10-18", "cos": 0.62, "text": "Покраска дисков и реклама"},
            {"event_id": "u1::e4", "date": "2026-11-20", "cos": 0.58, "text": "Ночной гнойник, дежурство"},
            {"event_id": "u1::e5", "date": "2026-11-21", "cos": 0.42, "text": "Обычный кандидат без звезды"},
        ]
        list_b = [
            {"event_id": "u1::e6", "date": "2026-11-22", "cos": 0.50, "text": "Кандидат из search_as"},
            {"event_id": "u1::e_low", "date": "2026-11-22", "cos": 0.30, "text": "Ниже порога b_cos=0.45"},
        ]
        mem, smap, alias = MM.build_memory(facts=facts, list_a=list_a, list_b=list_b, query="диски", search_as="покраска")
        self.assertEqual(mem["shown"], 6)
        self.assertEqual(mem["pool"], 6)
        self.assertNotIn("e_low", json.dumps(mem))
        # e2 appears in both facts and list_a -> highest RRF score -> m1
        self.assertTrue(mem["hits"][0].startswith("★ [m1 ev:e2 2026-10-18]"))
        self.assertEqual(smap["m1"], "u1::e2")
        # Max 3 stars
        stars = [h for h in mem["hits"] if h.startswith("★ ")]
        self.assertLessEqual(len(stars), 3)
        self.assertGreaterEqual(len(stars), 1)
        self.assertNotIn("search_options", mem)
        # Alias has top 3
        self.assertEqual(len(alias), 3)
        # Compact payload budget < 1.6 KB
        self.assertLess(len(json.dumps(mem, ensure_ascii=False).encode("utf-8")), 1600)

    def test_search_options_when_no_stars_or_empty(self):
        mem, _, _ = MM.build_memory(facts=[], list_a=[], list_b=[], query="шины", search_as="шиномонтаж")
        self.assertEqual(mem["hits"], [])
        self.assertEqual(len(mem["search_options"]), 2)
        self.assertIn("шиномонтаж", mem["search_options"][0])
        self.assertIn("memory_recall_later", mem["search_options"][1])

    def test_attach_flag_on_compact_vs_rest_alias(self):
        with tempfile.TemporaryDirectory() as td:
            self._make_db(td)
            fake_a = [{"event_id": "u1::remember_1001", "date": "2026-11-28", "cos": 0.61, "text": "Хирург клиника"}]
            with patch.dict(os.environ, {"SKV_MEMORY_V2": "1", "SKV_CTX_V2": "1"}), \
                 patch.object(CL, "_STORE", td), \
                 patch.object(CL, "for_turn", return_value=(fake_a, [])):
                # Compact MCP: no facts, no ctx, no facts_note
                rep_mcp = {"facts": [], "facts_note": "not in memory", "facts_seen": ["x"], "compact": True}
                out_mcp = CL.attach(rep_mcp, "u1", message="хирург", session_id="s_mcp", compact=True, is_rest=False)
                self.assertIn("memory", out_mcp)
                self.assertNotIn("facts", out_mcp)
                self.assertNotIn("ctx", out_mcp)
                self.assertNotIn("facts_note", out_mcp)
                self.assertNotIn("facts_seen", out_mcp)

                # Non-compact REST: keeps thin facts alias (<= 3)
                rep_rest = {"facts": [], "facts_note": "not in memory"}
                out_rest = CL.attach(rep_rest, "u1", message="хирург", session_id="s_rest", compact=False, is_rest=True)
                self.assertIn("memory", out_rest)
                self.assertIn("facts", out_rest)
                self.assertEqual(len(out_rest["facts"]), 1)
                self.assertNotIn("ctx", out_rest)

    def test_expand_direct_ev_without_prior_map(self):
        with tempfile.TemporaryDirectory() as td:
            db_path = self._make_db(td)
            sids = CV2.parse_expand_ids("+ev:remember_1002")
            self.assertEqual(sids, ["ev:remember_1002"])
            # Fresh session with no saved map must still expand +ev:...
            items = CV2.expand_items("brand_new_session_no_map", sids, db_path, conn=None)
            self.assertEqual(len(items), 1)
            self.assertEqual(items[0]["event_id"], "u1::remember_1002")
            self.assertIn("while_away event 1002", items[0]["raw"])


if __name__ == "__main__":
    unittest.main()
