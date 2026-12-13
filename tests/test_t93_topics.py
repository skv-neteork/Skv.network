"""T93-TOPICS: card header, per-event stamp, topic-first filter with fallback, lexicon, backfill script."""
import argparse
import json
import os
import sqlite3
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "ops"))
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "mcp"))

from app import account_memory as AM
from app import ctx_lists as CL
from app import memory_merge as MM
from app import topics as TP
import backfill_topics as BF


def _db(path, rows):
    conn = sqlite3.connect(path)
    conn.execute("CREATE TABLE event_metadata (event_id TEXT PRIMARY KEY, time_str TEXT, essence TEXT, raw_dialogue TEXT, "
                 "topics_json TEXT, project TEXT DEFAULT '')")
    conn.execute("CREATE TABLE summary_l1 (from_rowid INTEGER, to_rowid INTEGER, summary_text TEXT)")
    TP.ensure_schema(conn)
    for eid, text, tmode, topics in rows:
        conn.execute("INSERT INTO event_metadata (event_id, time_str, essence, raw_dialogue, topics_json, turn_mode) VALUES (?,?,?,?,?,?)",
                     (eid, "2026-12-01 10:00", text, text, json.dumps(topics) if topics is not None else '["agent"]', tmode))
    conn.commit()
    conn.close()


def _row(eid, text, cos=0.7):
    return {"event_id": eid, "date": "2026-12-01", "cos": cos, "text": text}


class TestT93Topics(unittest.TestCase):
    def setUp(self):
        self._env = {k: os.environ.get(k) for k in ("SKV_TOPICS_V1", "SKV_MEMORY_V2", "SKV_CTX_V2", "SKV_CTX_METRICS_DB")}
        self.tmp = tempfile.TemporaryDirectory()
        os.environ["SKV_CTX_METRICS_DB"] = os.path.join(self.tmp.name, "m.db")
        os.environ.pop("SKV_TOPICS_V1", None)
        TP._CARD.set(None)
        TP._LAST.set(None)

    def tearDown(self):
        for k, v in self._env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        TP._CARD.set(None)
        TP._LAST.set(None)
        self.tmp.cleanup()

    # --- parsing -------------------------------------------------------------------------
    def test_parse_card_header_and_chat_mode_skips_search(self):
        self.assertEqual(TP.parse_card_header("[work #tires] замена резины"), ("work", ["tires"], "замена резины"))
        self.assertEqual(TP.parse_card_header("[work #skv #rims] краткий смысл"), ("work", ["skv", "rims"], "краткий смысл"))
        self.assertEqual(TP.parse_card_header("[chat] привет"), ("chat", [], "привет"))
        self.assertEqual(TP.parse_card_header("[chat]"), ("chat", [], "-"))
        self.assertEqual(TP.parse_card_header("plain text"), ("work", [], "plain text"))
        self.assertEqual(TP.parse_card_header("[project:skv] x")[2], "[project:skv] x")      # board tag is not a header
        self.assertEqual(TP.parse_card_header("[work #Bad Topic!] x")[2], "[work #Bad Topic!] x")
        self.assertEqual(TP.parse_card_header("plain", explicit_topics="skv, #rims"), ("work", ["skv", "rims"], "plain"))
        self.assertEqual(TP.parse_card_header(["[lookup #surgery] a", "b"]), ("lookup", ["surgery"], "a | b"))
        self.assertTrue(TP.is_important("! decision"))
        self.assertFalse(TP.is_important("decision"))

    def test_chat_mode_keeps_memory_search_in_attach(self):
        rows = [_row("u1::p1", "день рождения мамы", 0.8), _row("u1::p2", "семья поездка", 0.7), _row("u1::p3", "разговор о выходных", 0.6)]
        for v2 in ("0", "1"):
            with tempfile.TemporaryDirectory() as td, patch.dict(os.environ, {"SKV_MEMORY_V2": v2, "SKV_CTX_V2": "1"}), \
                 patch.object(CL, "_STORE", td), patch.object(CL, "for_turn", return_value=(rows, [])) as ft:
                self._filter_db(td)
                out = CL.attach({"compact": True}, "u1", message="привет", search_as="день рождения", session_id="s_chat_" + v2,
                                compact=True, is_rest=False, turn_mode="chat", topics=["general"])
                ft.assert_called()                                   # memory search still runs in chat mode
                if v2 == "1":
                    self.assertEqual(out["memory"]["shown"], 3)
                    self.assertNotIn("mode", out["memory"])
                else:
                    self.assertIn("ctx", out)
                    self.assertTrue(out["ctx"].get("lines"))

    def test_chat_mode_caps_hits_and_prefers_personal_with_fallback(self):
        rows = [_row("u1::k1", "skv память", 0.95), _row("u1::k2", "skv хуки", 0.9), _row("u1::p1", "день рождения", 0.8),
                _row("u1::old", "старое без темы", 0.7), _row("u1::gen", "общее", 0.6), _row("u1::p2", "семья", 0.5),
                _row("u1::p3", "выходные", 0.4)]
        ids, mem = self._hits(["general"], "1", rows, chat=True)
        self.assertLessEqual(len(ids), 5)                            # smaller cap
        self.assertEqual(ids[:4], ["p1", "old", "gen", "p2"])        # personal/unstamped/general first
        self.assertNotIn("k1", ids)                                  # work-stamped pushed below the cap, not banned
        # fewer than 3 non-work hits -> fallback to the unfiltered order
        few = [_row("u1::k1", "skv память", 0.95), _row("u1::k2", "skv хуки", 0.9), _row("u1::p1", "день рождения", 0.8)]
        ids, _ = self._hits(["general"], "1", few, chat=True)
        self.assertEqual(ids, ["k1", "k2", "p1"])
        ranked = TP.chat_rank([{"_tp": ["skv"]}, {"_tp": ["personal"]}, {}, {"_tp": []}, {"_tp": ["skv", "personal"]}])
        self.assertEqual([h.get("_tp") for h in ranked], [["personal"], None, [], ["skv", "personal"], ["skv"]])

    def test_chat_mode_v1_used_ids_still_resolved(self):
        rows = [_row("u1::p1", "день рождения мамы", 0.8)]
        with tempfile.TemporaryDirectory() as td, patch.dict(os.environ, {"SKV_MEMORY_V2": "0", "SKV_CTX_V2": "1"}), \
             patch.object(CL, "_STORE", td), patch.object(CL, "for_turn", return_value=(rows, [])):
            self._filter_db(td)
            CL.attach({}, "u1", message="привет", session_id="s_used_v1", compact=True, is_rest=False, turn_mode="chat")
            out = CL.attach({"compact": True}, "u1", message="дальше", session_id="s_used_v1", used_ids="m1", compact=True,
                            is_rest=False, turn_mode="chat")
            self.assertIn("used_resolved", out["ctx"])
            self.assertIn("p1", json.dumps(out["ctx"]["used_resolved"]))

    def test_chat_mode_v2_used_ids_still_resolved(self):
        rows = [_row("u1::p1", "день рождения мамы", 0.8)]
        with tempfile.TemporaryDirectory() as td, patch.dict(os.environ, {"SKV_MEMORY_V2": "1", "SKV_CTX_V2": "1"}), \
             patch.object(CL, "_STORE", td), patch.object(CL, "for_turn", return_value=(rows, [])):
            self._filter_db(td)
            CL.attach({}, "u1", message="привет", session_id="s_used_v2", compact=True, is_rest=False, turn_mode="chat")
            out = CL.attach({"compact": True}, "u1", message="дальше", session_id="s_used_v2", used_ids="+ev:u1::old", compact=True,
                            is_rest=False, turn_mode="chat")
            self.assertIn("expand", out["memory"])

    def test_chat_mode_strips_only_work_load(self):
        payload = {"verdict": "ok", "saved": True, "seal": "s", "memory": {"hits": ["x"]}, "board": ["b"], "board_version": "v",
                   "project_folder": "p", "duties": ["d"], "agents_alert": "a", "cubes": ["c"], "profile_new": "n", "next_step": "go"}
        TP.split_turn("[work #skv] x")
        self.assertEqual(TP.strip_work_load(dict(payload)), payload)          # work mode untouched
        TP.split_turn("[chat] привет")
        out = TP.strip_work_load(dict(payload))
        for k in ("board", "board_version", "project_folder", "duties", "agents_alert", "cubes", "profile_new"):
            self.assertNotIn(k, out)
        for k in ("verdict", "saved", "seal", "memory", "next_step"):
            self.assertIn(k, out)
        self.assertEqual(out["turn_mode"], "chat")
        s_out = TP.strip_work_load(json.dumps(payload))
        self.assertIsInstance(s_out, str)
        self.assertNotIn("board", json.loads(s_out))
        os.environ["SKV_TOPICS_V1"] = "0"
        self.assertEqual(TP.strip_work_load(dict(payload)), payload)

    def test_split_turn_flag_and_types(self):
        clean, card = TP.split_turn("[work #skv] design links", "! big decision")
        self.assertEqual((clean, card["mode"], card["topics"], card["important"], card["explicit"]), ("design links", "work", ["skv"], True, True))
        self.assertEqual(TP.tag_for_store("design links"), "[work #skv !] design links")
        clean, card = TP.split_turn(["[chat] hi", "x"])
        self.assertEqual((clean, card["mode"]), (["hi", "x"], "chat"))
        clean, card = TP.split_turn("no header")
        self.assertEqual((clean, card["explicit"], TP.tag_for_store(clean)), ("no header", False, "no header"))
        os.environ["SKV_TOPICS_V1"] = "0"
        clean, card = TP.split_turn("[chat] hi")
        self.assertEqual((clean, card, TP.current_card()), ("[chat] hi", None, None))
        mode, topic = TP.last_resolved()
        self.assertEqual((mode, topic), ("work", "general"))
        os.environ.pop("SKV_TOPICS_V1")
        self.assertEqual(TP.strip_header("[work #skv] a"), "a")
        self.assertEqual(TP.strip_header("[project:skv] a"), "[project:skv] a")

    # --- filter ---------------------------------------------------------------------------
    def _filter_db(self, td):
        _db(os.path.join(td, "u1.db"), [
            ("u1::s1", "хирургия пациент", "work", ["surgery"]),
            ("u1::s2", "хирургия отделение", "work", ["surgery"]),
            ("u1::k1", "skv память", "work", ["skv"]),
            ("u1::k2", "skv хуки", "work", ["skv"]),
            ("u1::old", "старое без темы", None, None),
            ("u1::gen", "общее", "work", ["general"]),
        ])

    def _hits(self, topics, v2, rows=None, chat=False):
        rows = rows or [_row("u1::k1", "skv память", 0.9), _row("u1::s1", "хирургия пациент", 0.8), _row("u1::k2", "skv хуки", 0.7),
                        _row("u1::s2", "хирургия отделение", 0.6), _row("u1::old", "старое без темы", 0.5), _row("u1::gen", "общее", 0.4)]
        with tempfile.TemporaryDirectory() as td, patch.dict(os.environ, {"SKV_MEMORY_V2": v2, "SKV_CTX_V2": "1"}), \
             patch.object(CL, "_STORE", td), patch.object(CL, "for_turn", return_value=(rows, [])):
            self._filter_db(td)
            rep = {"compact": True}
            out = CL.attach(rep, "u1", message="q", session_id="s_f_%s_%s" % (v2, "-".join(topics)), compact=True,
                            is_rest=False, turn_mode="chat" if chat else "work", topics=topics)
            if v2 == "1":
                return [h.split("ev:")[1].split(" ")[0].split("]")[0] for h in out["memory"]["hits"]], out["memory"]
            return out, None

    def test_topic_filter_prioritizes_same_topic_with_fallback(self):
        ids, mem = self._hits(["surgery"], "1")
        self.assertEqual(ids[:2], ["s1", "s2"])                    # same-topic first
        self.assertNotIn("k1", ids)                                 # >= 2 match: other-topic noise dropped
        self.assertNotIn("k2", ids)
        self.assertIn("old", ids)                                   # unstamped memory stays
        self.assertIn("gen", ids)
        ids, _ = self._hits(["tires"], "1")                         # nothing stamped tires: full fallback
        self.assertEqual(set(ids), {"k1", "s1", "k2", "s2", "old", "gen"})
        one = [_row("u1::s1", "хирургия пациент", 0.8), _row("u1::k1", "skv память", 0.9), _row("u1::k2", "skv хуки", 0.7)]
        ids, _ = self._hits(["surgery"], "1", one)                  # thin (1 < min_keep): fallback to all, match first
        self.assertEqual(ids[0], "s1")
        self.assertEqual(set(ids), {"s1", "k1", "k2"})
        ids, _ = self._hits(["general"], "1")                       # general never filters
        self.assertEqual(len(ids), 6)

    def test_topic_filter_v1_numbered_block(self):
        called = {}

        def fake_maybe_attach(reply, **kw):
            called["a"] = [r["event_id"] for r in kw.get("list_a", [])]
            called["tp"] = any("_tp" in r for r in kw.get("list_a", []))
            return reply
        with patch("app.ctx_v2.maybe_attach", fake_maybe_attach):
            out, _ = self._hits(["surgery"], "0")
        self.assertEqual(called["a"][:2], ["u1::s1", "u1::s2"])
        self.assertNotIn("u1::k1", called["a"])
        self.assertFalse(called["tp"])                              # annotations never leak into the output rows

    def test_flag_off_and_no_topics_change_nothing(self):
        a, _ = self._hits(["general"], "1")
        with tempfile.TemporaryDirectory() as td, patch.dict(os.environ, {"SKV_MEMORY_V2": "1", "SKV_CTX_V2": "1"}), \
             patch.object(CL, "_STORE", td), patch.object(CL, "for_turn", return_value=([_row("u1::k1", "skv память")], [])):
            self._filter_db(td)
            out = CL.attach({"compact": True}, "u1", message="q", session_id="s_old", compact=True, is_rest=False)
            self.assertEqual(out["memory"]["shown"], 1)

    # --- lexicon / stamp ------------------------------------------------------------------
    def test_lexicon_learns_and_infers_without_explicit_tag(self):
        p = os.path.join(self.tmp.name, "lex.db")
        _db(p, [("u1::e1", "диски покраска порошок", None, None), ("u1::e2", "диски покраска", None, None)])
        conn = sqlite3.connect(p)
        TP.stamp_turn(conn, "u1", "u1::e1", "[work #rims] покраска дисков порошковая", "диски заказ")
        self.assertEqual(TP.infer_topics("u1", "покраска дисков", conn=conn), ["general"])   # hits == 1: not enough yet
        TP.stamp_turn(conn, "u1", "u1::e2", "[work #rims] покраска дисков камера", "диски")
        self.assertEqual(TP.infer_topics("u1", "нужна покраска дисков срочно", conn=conn), ["rims"])
        self.assertEqual(TP.infer_topics("u1", "что-то про surgery", conn=conn), ["general"])
        self.assertEqual(TP.infer_topics("u1", "random", active_project="skv", conn=conn), ["skv"])
        self.assertEqual(TP.infer_topics("u1", "покраска дисков", active_project="inbox", conn=conn), ["rims"])
        row = conn.execute("SELECT turn_mode, topics_json, project, gist, important FROM event_metadata WHERE event_id='u1::e1'").fetchone()
        self.assertEqual(row[0], "work")
        self.assertEqual(json.loads(row[1]), ["rims"])
        self.assertEqual((row[2], row[3], row[4]), ("rims", "покраска дисков порошковая", 0))
        # a tagged-chat turn is stamped but never learned or inferred
        TP.stamp_turn(conn, "u1", "u1::e1", "[chat !] привет", "")
        self.assertEqual(conn.execute("SELECT turn_mode, important FROM event_metadata WHERE event_id='u1::e1'").fetchone(), ("chat", 1))
        conn.close()

    def test_schema_is_idempotent_and_legacy_rows_stay_untagged(self):
        p = os.path.join(self.tmp.name, "s.db")
        conn = sqlite3.connect(p)
        conn.execute("CREATE TABLE event_metadata (event_id TEXT PRIMARY KEY, topics_json TEXT)")
        conn.execute("INSERT INTO event_metadata VALUES ('a', '[\"agent\"]')")
        self.assertTrue(TP.ensure_schema(conn))
        self.assertTrue(TP.ensure_schema(conn))
        cols = {r[1] for r in conn.execute("PRAGMA table_info(event_metadata)")}
        self.assertTrue({"turn_mode", "gist", "important", "project"} <= cols)
        self.assertEqual(TP.event_topics(conn, ["a"]), {})          # legacy source list is not a topic
        self.assertTrue(TP.stamp_event(conn, "a", "work", ["skv"], "g", True))
        self.assertEqual(TP.event_topics(conn, ["a"]), {"a": {"skv"}})
        conn.close()

    def test_queue_turn_stamps_event_and_strips_header(self):
        with tempfile.TemporaryDirectory() as td, patch("app.semantic.add_event_now", lambda *a, **k: None), \
             patch.object(AM, "_ensure_batch_thread", lambda *a, **k: None):
            r = AM.queue_turn(td, "u9", "u9::remember_1", "что с дисками", "ответ", source="agent", topic="t",
                              search_as="[work #rims] покраска дисков")
            self.assertEqual(r["status"], "queued")
            conn = sqlite3.connect(os.path.join(td, r["account"] + ".db"))
            row = conn.execute("SELECT turn_mode, topics_json, project, gist FROM event_metadata WHERE event_id='u9::remember_1'").fetchone()
            conn.close()
            self.assertEqual((row[0], json.loads(row[1]), row[2], row[3]), ("work", ["rims"], "rims", "покраска дисков"))
            r = AM.queue_turn(td, "u9", "u9::remember_2", "q", "a", source="agent", topic="t", search_as="plain words")
            conn = sqlite3.connect(os.path.join(td, r["account"] + ".db"))
            row = conn.execute("SELECT turn_mode, topics_json FROM event_metadata WHERE event_id='u9::remember_2'").fetchone()
            conn.close()
            self.assertEqual(row[0], None)                          # no header and nothing inferred: stays unstamped
            self.assertEqual(json.loads(row[1]), ["agent"])

    # --- bytes ----------------------------------------------------------------------------
    def test_budget_no_extra_bytes_on_work_turn(self):
        base = MM.build_memory(list_a=[_row("u1::k1", "skv память")], query="q")[0]
        withtp = MM.build_memory(list_a=[dict(_row("u1::k1", "skv память"), _tp=[])], query="q", topics=["skv"], turn_mode="work")[0]
        self.assertEqual(json.dumps(base, ensure_ascii=False), json.dumps(withtp, ensure_ascii=False))
        chat = MM.build_memory(list_a=[_row("u1::k%d" % i, "t%d" % i) for i in range(8)], turn_mode="chat")[0]
        self.assertEqual(chat["shown"], 5)                           # chat cap

    # --- mcp glue -------------------------------------------------------------------------
    def test_mcp_helpers(self):
        import mcp_skv as M
        clean, card = M._topics_split("[chat] привет", "-")
        self.assertEqual((clean, card["mode"]), ("привет", "chat"))
        self.assertTrue(M._topics_chat())
        self.assertEqual(M._topics_tag("привет"), "[chat] привет")
        M._topics_split("[work #skv] x")
        self.assertFalse(M._topics_chat())
        self.assertIn("[work #skv]", M.PARAM_DESC["turn"]["search_as"])

    # --- backfill -------------------------------------------------------------------------
    def _bf_db(self, td):
        p = os.path.join(td, "copy.db")
        _db(p, [("u1::t1", "шиномонтаж диски шин резина tire rim", None, None),
                ("u1::r1", "что-то про /root/skv-core и mcp_skv", None, None),
                ("u1::x1", "ничего особенного", None, None),
                ("u1::done", "уже размечено", "work", ["skv"]),
                ("u1::cube_const_1", "cube", None, None)])
        conn = sqlite3.connect(p)
        conn.execute("CREATE TABLE board_items (item_id TEXT PRIMARY KEY, kind TEXT, title TEXT, body TEXT, project TEXT, removed INTEGER DEFAULT 0)")
        conn.execute("INSERT INTO board_items VALUES ('P_SKV','folder','skv','triggers: /root/skv-core, mcp_skv','skv',0)")
        conn.commit()
        conn.close()
        return p

    def _args(self, db, **kw):
        base = dict(db=db, apply=False, limit=0, llm_api="", confirm_send=False, key_env="", model="", batch=20, max_llm=2000,
                    learn_lexicon=False, allow_prod=False, report="")
        base.update(kw)
        return argparse.Namespace(**base)

    def test_backfill_dry_run_then_apply_and_llm_guard(self):
        with tempfile.TemporaryDirectory() as td:
            p = self._bf_db(td)
            calls = []

            def fake(provider, key, prompt, model=""):
                calls.append(prompt)
                return '{"1": "personal"}'
            rep = BF.run(self._args(p), fake)
            self.assertEqual((rep["untagged"], rep["rules"]), (3, 1))   # t1 has 4 tire triggers but no tires folder: only skv rule hits
            conn = sqlite3.connect(p)
            self.assertEqual(conn.execute("SELECT count(*) FROM event_metadata WHERE turn_mode IS NOT NULL").fetchone()[0], 1)   # dry run writes nothing
            conn.close()
            rep = BF.run(self._args(p, llm_api="deepseek"), fake)       # no --confirm-send: nothing sent
            self.assertEqual((calls, rep["llm_sent"]), ([], False))
            with patch.dict(os.environ, {"FAKE_KEY": "k"}):
                rep = BF.run(self._args(p, apply=True, llm_api="deepseek", confirm_send=True, key_env="FAKE_KEY"), fake)
            self.assertTrue(rep["llm_sent"])
            self.assertEqual(len(calls), 1)
            self.assertNotIn("k\n", calls[0])
            conn = sqlite3.connect(p)
            got = dict(conn.execute("SELECT event_id, project FROM event_metadata WHERE turn_mode IS NOT NULL"))
            conn.close()
            self.assertEqual(got.get("u1::r1"), "skv")
            self.assertIn("u1::done", got)                              # already stamped: untouched, still counted as tagged
            self.assertNotIn("u1::cube_const_1", got)
            self.assertEqual(rep["stamped"], rep["rules"] + rep["links"] + rep["llm"])

    def test_backfill_refuses_prod_path_and_redacts(self):
        rep = BF.run(self._args("/data/skv/metadata_store/x.db"))
        self.assertEqual(rep, {"error": "prod_refused"})
        s = BF.redact("mail me a.b@c.io token sk_abcdefghijklmnop at https://x.y/z call +7 (999) 123-45-67")
        self.assertNotIn("a.b@c.io", s)
        self.assertNotIn("sk_abcdefghijklmnop", s)
        self.assertNotIn("999", s)
        self.assertEqual(BF.parse_labels('x {"1": "skv", "2": "bogus", "3": "general"} y', [("a", ""), ("b", ""), ("c", "")], {"skv"}), {"a": "skv"})


if __name__ == "__main__":
    unittest.main()
