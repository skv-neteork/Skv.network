"""T93-LINKS: used_ids operators learn memory_links online; adjust_candidates boosts / hides; both SKV_MEMORY_V2 modes."""
import json
import os
import sqlite3
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "mcp"))

from app import ctx_lists as CL
from app import ctx_v2 as CV2
from app import memory_links as ML
from app import memory_merge as MM
from app import topics as TP


def _events(path, ids):
    conn = sqlite3.connect(path)
    conn.execute("CREATE TABLE IF NOT EXISTS event_metadata (event_id TEXT PRIMARY KEY, time_str TEXT, essence TEXT, raw_dialogue TEXT, "
                 "topics_json TEXT, project TEXT DEFAULT '')")
    conn.execute("CREATE TABLE IF NOT EXISTS summary_l1 (from_rowid INTEGER, to_rowid INTEGER, summary_text TEXT)")
    TP.ensure_schema(conn)
    for eid in ids:
        conn.execute("INSERT OR IGNORE INTO event_metadata (event_id, time_str, essence, raw_dialogue, topics_json, turn_mode) VALUES (?,?,?,?,?,?)",
                     (eid, "2026-12-01 10:00", "text " + eid, "text " + eid, '["agent"]', "work"))
    conn.commit()
    conn.close()


def _rows(n=4):
    return [{"event_id": "u1::a%d" % i, "date": "2026-12-01", "cos": 0.7, "text": "строка номер %d про шины" % i} for i in range(1, n + 1)]


def _order(short_map):
    return [v.split("::")[-1] for k, v in sorted(short_map.items(), key=lambda kv: int(kv[0][1:]))]


class TestT93Links(unittest.TestCase):
    def setUp(self):
        self._env = {k: os.environ.get(k) for k in ("SKV_LINKS_V1", "SKV_MEMORY_V2", "SKV_CTX_V2", "SKV_CTX_METRICS_DB")}
        self.tmp = tempfile.TemporaryDirectory()
        os.environ["SKV_CTX_METRICS_DB"] = os.path.join(self.tmp.name, "m.db")
        os.environ.pop("SKV_LINKS_V1", None)
        self.db = os.path.join(self.tmp.name, "u1.db")
        _events(self.db, ["u1::a%d" % i for i in range(1, 7)])

    def tearDown(self):
        for k, v in self._env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        self.tmp.cleanup()

    def _mem(self, rows=None, topic="general"):
        _mem, short_map, _ = MM.build_memory(list_a=rows or _rows(), query="шины", links_user="u1", links_path=self.db, links_topic=topic)
        return _order(short_map)

    def _mark(self, sid, mapping, raw, topic="general", **kw):
        CV2.save_map(sid, mapping)
        return ML.apply_marks("u1", sid, topic, ML.parse_marks(raw), path=self.db, **kw)

    def _shown(self):   # id map as the previous turn showed it
        return {"m%d" % (i + 1): "u1::a%d" % (i + 1) for i in range(4)}

    # --- parsing --------------------------------------------------------------------------
    def test_parse_marks_all_operators_and_bad_tokens(self):
        p = ML.parse_marks("m1, +m2 -m3 m2~m5 m5>m2 m3x found:remember_20261201_ab +ev:u1::old garbage m99999999 ~~ >> x m1>")
        self.assertEqual(p["plus"], ["m1", "m2"])
        self.assertEqual(p["expand"], ["m2", "ev:u1::old"])
        self.assertEqual(p["minus"], ["m3"])
        self.assertEqual(p["same"], [("m2", "m5")])
        self.assertEqual(p["newer"], [("m5", "m2")])
        self.assertEqual(p["wrong"], ["m3"])
        self.assertEqual(p["found"], ["remember_20261201_ab"])
        for raw in (None, "", [], "[bad json", 5, {"a": 1}, ["m1", None, 7]):
            self.assertIsInstance(ML.parse_marks(raw), dict)
        self.assertEqual(ML.parse_marks(["m1", "+m2"])["plus"], ["m1", "m2"])
        self.assertEqual(ML.parse_marks('["m1", "m2~m3"]')["same"], [("m2", "m3")])

    # --- spec tests -----------------------------------------------------------------------
    def test_co_occurrence_activates_after_two_hits(self):
        base = self._mem()
        self.assertEqual(base, ["a1", "a2", "a3", "a4"])
        self._mark("s_co", self._shown(), "m3 m4")
        self.assertEqual(self._mem(), base)                       # one joint hit: not active yet
        self._mark("s_co", self._shown(), "m3 m4")
        self.assertEqual(self._mem()[:2], ["a3", "a4"])           # two joint hits: both climb above the unrelated rows
        conn = sqlite3.connect(self.db)
        row = conn.execute("SELECT weight, hits, kind FROM memory_links WHERE id_a='a3' AND id_b='a4'").fetchone()
        conn.close()
        self.assertEqual(row[1:], (2, "co"))
        self.assertAlmostEqual(row[0], 0.10)

    def test_newer_relation_hides_outdated_row(self):
        self._mark("s_new", self._shown(), "m3>m1")
        self.assertEqual(self._mem(), ["a2", "a3", "a4"])         # a1 is superseded by a3
        self._mark("s_new", self._shown(), "m2x")                  # newer one wrong: the old row comes back? (only if newer is wrong)
        self._mark("s_new", self._shown(), "m3x")
        self.assertEqual(self._mem(), ["a1", "a4"])                # a3 wrong -> its supersede rule no longer hides a1

    def test_wrong_and_minus_downweight_noise(self):
        self._mark("s_bad", self._shown(), "m1x")
        self.assertNotIn("a1", self._mem())
        self._mark("s_minus", self._shown(), "-m2")
        order = self._mem(_rows())
        self.assertEqual(order[-1], "a2")                         # slightly sunk behind rows it was tied with
        conn = sqlite3.connect(self.db)
        w = conn.execute("SELECT weight FROM memory_links WHERE id_a='a2' AND id_b=?", (ML.SELF,)).fetchone()[0]
        conn.close()
        self.assertAlmostEqual(w, -0.03)

    # --- more rules -----------------------------------------------------------------------
    def test_same_relation_is_immediate_and_minus_hits_pulling_link(self):
        self._mark("s_same", self._shown(), "m2~m4")
        self.assertEqual(self._mem()[:2], ["a2", "a4"])
        self._mark("s_same", self._shown(), "-m4")                # link a2~a4 loses 0.15 -> weight 0.0 -> inactive
        conn = sqlite3.connect(self.db)
        w = conn.execute("SELECT weight FROM memory_links WHERE kind='~'").fetchone()[0]
        conn.close()
        self.assertAlmostEqual(w, 0.0)
        self.assertNotEqual(self._mem()[:2], ["a2", "a4"])

    def test_weights_are_capped(self):
        for _ in range(20):
            self._mark("s_cap", self._shown(), "m1~m2")
        conn = sqlite3.connect(self.db)
        w = conn.execute("SELECT weight FROM memory_links WHERE kind='~'").fetchone()[0]
        conn.close()
        self.assertAlmostEqual(w, ML.W_CAP)

    def test_found_marks_event_and_learns_query_tokens(self):
        ML.apply_marks("u1", "s_found", "tires", {"found": ["a5"]}, query_text="замена резины шиномонтаж", search_as="шины", path=self.db, old_map={})
        conn = sqlite3.connect(self.db)
        self.assertEqual(conn.execute("SELECT weight FROM memory_links WHERE id_a='a5' AND id_b=?", (ML.SELF,)).fetchone()[0], ML.FOUND_ROW)
        learned = conn.execute("SELECT COUNT(*) FROM topic_lexicon").fetchone()[0]
        conn.close()
        self.assertGreater(learned, 0)
        rows = _rows(5)
        self.assertEqual(self._mem(rows, topic="tires")[0], "a5")  # 1 + 4 * 0.10 beats rank 1..4 gap

    def test_canonical_ids_match_full_and_short_forms(self):
        self._mark("s_can", {"m1": "ev:u1::a3", "m2": "a4"}, "m1 m2")
        self._mark("s_can", {"m1": "u1::a3", "m2": "u1::a4"}, "m1 m2")
        self.assertEqual(self._mem()[:2], ["a3", "a4"])

    def test_flag_off_disables_adjust_but_keeps_learning(self):
        self._mark("s_flag", self._shown(), "m3>m1")
        with patch.dict(os.environ, {"SKV_LINKS_V1": "0"}):
            self.assertEqual(self._mem(), ["a1", "a2", "a3", "a4"])
            self.assertEqual(ML.adjust_candidates("u1", _rows(), "general", path=self.db)[0].get("_lw"), None)
        self.assertEqual(self._mem(), ["a2", "a3", "a4"])

    def test_missing_table_or_db_leaves_candidates_untouched(self):
        rows = _rows()
        self.assertEqual(ML.adjust_candidates("u1", rows, "general", path=os.path.join(self.tmp.name, "nope.db")), rows)
        self.assertEqual(ML.adjust_candidates("u1", rows, "general", path=self.db), rows)          # no memory_links yet
        self.assertEqual(ML.adjust_candidates("u1", [], "general", path=self.db), [])
        out = ML.apply_marks("u1", "s_none", "general", ML.parse_marks("m1 m2"), path="/nonexistent_dir/x.db", old_map={"m1": "a", "m2": "b"})
        self.assertEqual(sum(out.values()), 0)

    def test_split_layout_links_db_may_differ_from_event_db(self):
        other = os.path.join(self.tmp.name, "shelf_only.db")
        CV2.save_map("s_split", self._shown())
        ML.apply_marks("u1", "s_split", "general", ML.parse_marks("m3>m1"), path=other)
        self.assertTrue(os.path.exists(other))
        out = ML.adjust_candidates("u1", _rows(), "general", path=other)
        self.assertEqual([c["event_id"] for c in out], ["u1::a2", "u1::a3", "u1::a4"])
        self.assertNotIn("_lw", _rows()[0])                        # inputs are never mutated

    def test_decay_stale(self):
        self._mark("s_dec", self._shown(), "m1~m2 m3x m3>m4")
        conn = sqlite3.connect(self.db)
        conn.execute("UPDATE memory_links SET updated_at='2026-01-01 00:00:00'")
        conn.commit()
        conn.close()
        self.assertEqual(ML.decay_stale("u1", path=self.db), 1)  # only the ~ row decays; x and > are hard rules
        conn = sqlite3.connect(self.db)
        w = conn.execute("SELECT weight FROM memory_links WHERE kind='~'").fetchone()[0]
        conn.close()
        self.assertAlmostEqual(w, 0.15 * 0.85)
        self.assertEqual(ML.decay_stale("u1", path=self.db, days=30), 1)   # still stale: decays again

    # --- attach, both SKV_MEMORY_V2 modes ---------------------------------------------------
    def _attach(self, td, sid, used="", **kw):
        return CL.attach({"compact": True}, "u1", message="шины", session_id=sid, used_ids=used, compact=True,
                         is_rest=False, turn_mode="work", topics=["tires"], **kw)

    def test_attach_roundtrip_both_modes(self):
        for v2 in ("0", "1"):
            sid = "s_att_" + v2
            with tempfile.TemporaryDirectory() as td, patch.dict(os.environ, {"SKV_MEMORY_V2": v2, "SKV_CTX_V2": "1"}), \
                 patch.object(CL, "_STORE", td), patch.object(CL, "for_turn", side_effect=lambda *a, **k: (_rows(), [])):
                _events(os.path.join(td, "u1.db"), ["u1::a%d" % i for i in range(1, 5)])
                self._attach(td, sid)
                self.assertEqual(_order(CV2.load_map(sid)), ["a1", "a2", "a3", "a4"])
                self._attach(td, sid, "m3>m1")                     # the marks act in the same turn they arrive
                self.assertEqual(_order(CV2.load_map(sid)), ["a2", "a3", "a4"], "v2=" + v2)
                with patch.dict(os.environ, {"SKV_LINKS_V1": "0"}):
                    self._attach(td, sid)
                    self.assertEqual(_order(CV2.load_map(sid)), ["a1", "a2", "a3", "a4"], "flag off v2=" + v2)

    def test_attach_old_used_ids_format_still_works(self):
        rows = _rows(3)
        for v2 in ("0", "1"):
            sid = "s_old_" + v2
            with tempfile.TemporaryDirectory() as td, patch.dict(os.environ, {"SKV_MEMORY_V2": v2, "SKV_CTX_V2": "1"}), \
                 patch.object(CL, "_STORE", td), patch.object(CL, "for_turn", return_value=(rows, [])):
                _events(os.path.join(td, "u1.db"), ["u1::a1", "u1::a2", "u1::a3"])
                self._attach(td, sid)
                out = self._attach(td, sid, "m1, +m2")
                if v2 == "1":
                    self.assertIn("expand", out["memory"])
                else:
                    self.assertIn("used_resolved", out["ctx"])
                self.assertNotIn("_lw", json.dumps(out))

    def test_attach_bad_tokens_never_raise_or_leak(self):
        for v2 in ("0", "1"):
            sid = "s_bad_" + v2
            with tempfile.TemporaryDirectory() as td, patch.dict(os.environ, {"SKV_MEMORY_V2": v2, "SKV_CTX_V2": "1"}), \
                 patch.object(CL, "_STORE", td), patch.object(CL, "for_turn", return_value=(_rows(), [])):
                _events(os.path.join(td, "u1.db"), ["u1::a1", "u1::a2", "u1::a3", "u1::a4"])
                self._attach(td, sid)
                out = self._attach(td, sid, "m99 -m x~ ~~ >> found: m1>m1 m1~m1 m9x m1>m77 [[ ,,,")
                self.assertTrue(out)
                self.assertEqual(_order(CV2.load_map(sid)), ["a1", "a2", "a3", "a4"])

    def test_found_gets_temp_mid_for_same_and_newer_in_one_turn(self):
        # Previous turn showed m1..m4 (a1..a4); agent found a5 via memory_search and marks "found:a5 m5>m1" in one turn
        self._mark("s_fnew", self._shown(), "found:a5 m5>m1", topic="tires")
        rows = _rows(5)
        order = self._mem(rows, topic="tires")
        self.assertNotIn("a1", order)
        self.assertEqual(order[0], "a5")

if __name__ == "__main__":
    unittest.main()
