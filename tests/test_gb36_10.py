"""GB-36 C10: one duty_rules object, plain decimals, L1 cover, ctx block, gap age, duty close.

Temp sqlite only. No /data/skv, no network, no model.
"""
import json
import os
import sqlite3
import sys
import tempfile
import time
import unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "mcp"))
# Pin the worktree copies. test_t89 inserts /root/skv-core later, and a
# combined run would otherwise mask scores with the prod scrub.
import mcp_skv  # noqa: E402
import secret_scrub  # noqa: E402

from app import ctx_v2 as C
from app import duty_close as DC
from app import seal_gap as sg
from app import turn_pack as tp


def _meta():
    fd, path = tempfile.mkstemp(suffix=".db")
    os.close(fd)
    c = sqlite3.connect(path)
    c.execute("CREATE TABLE event_metadata (event_id TEXT)")
    c.execute("CREATE TABLE summary_l1 (session_id TEXT PRIMARY KEY, from_rowid INT, to_rowid INT, summary_text TEXT)")
    c.execute("INSERT INTO summary_l1 VALUES('s', 0, 0, '')")
    return path, c


@mock.patch.dict(os.environ, {"SKV_MEMORY_V2": "0"})  # legacy ctx path
class TestGb36C10(unittest.TestCase):
    def test_rule_object_once_when_the_key_is_repeated(self):
        rule = "Overdue duty profile (reminded 4 times), do it now: write the row C10."
        resp = {
            "duties": [
                {"id": "duty_rules", "rules": [rule]},
                {"id": "duty_rules", "rules": [rule]},
                rule,
            ],
            "duty_rules": {"id": "duty_rules", "rules": [rule]},
        }
        tp.collapse_rule_echoes(resp)
        rules = [d for d in resp["duties"] if isinstance(d, dict) and d.get("id") == "duty_rules"]
        self.assertEqual(len(rules), 1)
        self.assertEqual(rules[0]["rules"], [rule])
        self.assertNotIn("duty_rules", resp)

    def test_long_fraction_stays_and_a_card_is_masked(self):
        import mcp_skv
        import secret_scrub
        fraction = "0.1234567890123456"
        text = "the score is " + fraction
        masked = mcp_skv._mask_text(text)
        self.assertIn(fraction, masked)
        self.assertNotIn("0.[SECRET]", masked)
        self.assertNotIn("[SECRET]", masked)
        card = mcp_skv._mask_text("card 4111111111111111")
        self.assertIn("[SECRET]", card)
        self.assertNotIn("4111111111111111", card)
        self.assertIn("[SECRET]", secret_scrub.scrub("password is hunter2"))
        self.assertEqual(secret_scrub.scrub(fraction), fraction)
        walked = mcp_skv._post("memory_search", '{"score": %s, "note": "%s"}' % (fraction, fraction))
        self.assertIn(fraction, walked)
        self.assertNotIn("0.[SECRET]", walked)

    def test_cover_uses_frozen_ids_and_then_the_window(self):
        path, c = _meta()
        try:
            c.execute("INSERT INTO event_metadata(event_id) VALUES('u::e1')")
            c.execute("INSERT INTO event_metadata(event_id) VALUES('u::e2')")
            c.execute("INSERT INTO event_metadata(event_id) VALUES('u::e3')")
            c.execute("UPDATE summary_l1 SET to_rowid=1")
            self.assertEqual(tp.l1_cover_rowids(c, ["missing"], "u", ["e2"]), [])
            self.assertEqual(tp.l1_cover_rowids(c, [], "u", ["e2"]), [2])
            window = tp.l1_cover_rowids(c, [], "u", [])
            self.assertEqual(window, [2, 3])
            text = "Stages: the desk item was checked and the board row was closed today."
            decision = tp.apply_l1_cover(c, text, window, [], "s")
            self.assertTrue(decision["ok"])
            self.assertEqual(decision["to_rowid"], 3)
            self.assertEqual(tp.load_frozen_ids("", "u", "s"), [])
        finally:
            c.close()
            os.remove(path)

    def test_ctx_block_from_retrieved_hits_downranks_summaries(self):
        facts = []
        for i in range(6):
            facts.append({"ev": "q%d" % i, "fact": "question %d about the desk" % i, "score": 0.2})
        facts.append({"ev": "s1", "fact": "[l1] old summary dominates", "score": 0.99, "kind": "l1"})
        facts.append({"ev": "q6", "fact": "question 6 about the board", "score": 0.3})
        facts.append({"ev": "s2", "fact": "[l2] older map", "score": 0.98})
        os.environ["SKV_CTX_V2"] = "1"
        try:
            reply = {"facts": facts, "verdict": "pass"}
            C.maybe_attach(reply, message="desk", facts=facts, session_id="c10")
            self.assertEqual(reply["ctx"]["source"], "turn_facts")
            ids = list(reply["ctx"]["map"].values())
            self.assertLess(ids.index("q0"), ids.index("s1"))
            self.assertIn("s1", ids)
            self.assertGreaterEqual(len(ids), 9)
            self.assertLessEqual(len(ids), 15)
            self.assertTrue(reply["ctx"]["lines"][0].startswith("m1 "))
            off = {"verdict": "pass"}
            os.environ["SKV_CTX_V2"] = "0"
            C.maybe_attach(off, facts=facts)
            self.assertNotIn("ctx", off)
        finally:
            os.environ.pop("SKV_CTX_V2", None)

    def test_old_gap_closes_and_a_new_gap_stays(self):
        tmp = tempfile.mkdtemp()
        os.environ["SKV_SEAL_GAP_DB"] = os.path.join(tmp, "gap.db")
        os.environ["SKV_SEAL_LOG"] = os.path.join(tmp, "seals.log")
        sg._sync_key = None
        self.assertNotIn("/data/skv", sg.db_path())
        old = sg.observe("c10-age", "tok", [{"text": "ancient answer", "ref": "t2136u"}])
        self.assertEqual(old["unsealed_gaps"], 1)
        before = old["unsealed_gaps_total"]
        c = sqlite3.connect(sg.db_path())
        c.execute("UPDATE unsealed_gap SET t=? WHERE ref='t2136u'", (int(time.time()) - 49 * 3600,))
        c.commit()
        c.close()
        fresh = sg.observe("c10-age", "tok", [{"text": "new answer body", "ref": "t9u"}])
        refs = " ".join((fresh.get("duty") or {}).get("refs") or [])
        self.assertNotIn("t2136u", refs)
        self.assertIn("t9u", refs)
        self.assertGreaterEqual(fresh["unsealed_gaps_total"], before)
        self.assertEqual(fresh["unsealed_gaps"], 1)

    def test_one_pending_line_and_explicit_reject(self):
        duties = DC.present_one([
            {"id": "duty_rules", "rules": ["RULE stays"]},
            {"id": "pd_second", "do": "SECOND DUTY C6 confirm the row"},
        ])
        ids = [d.get("id") for d in duties if isinstance(d, dict)]
        self.assertIn("duty_rules", ids)
        self.assertIn("pd_second", ids)
        many = DC.present_one([
            {"id": "duty_rules", "rules": ["RULE stays"]},
            {"id": "l1_overdue", "do": "L1 long text"},
            {"id": "missed_turns", "do": "recap"},
            {"id": "cube", "do": "publish"},
        ])
        self.assertTrue(any(isinstance(d, dict) and d.get("id") == "duties_more" for d in many))
        self.assertIn("+2 more", " ".join(d.get("do", "") if isinstance(d, dict) else str(d) for d in many))
        fd, path = tempfile.mkstemp(suffix=".db")
        os.close(fd)
        try:
            resp = {"summary_due": {"l1": "due", "l1_pending": 20}, "duties": [{"id": "l1_overdue", "do": "write it"}], "seal": "🔐 SKV | #1·abcd | [READ ✓]"}
            DC.settle(resp, {"duty_status": "DONE"}, path, "u", "s", 1)
            self.assertIn("accepted_form", str(resp.get("duty_error")))
            self.assertIn("l1_summary", resp["duty_error"]["accepted_form"])
            short = {"summary_due": {"l1": "due", "l1_pending": 20}, "duties": []}
            DC.settle(short, {"l1_edit": "too short"}, path, "u", "s2", 1)
            self.assertIn("accepted_form", str(short.get("l1_error")))
            self.assertNotIn("l1_closed", short)
        finally:
            os.remove(path)

    def test_action_ok_snooze_and_auto_write(self):
        fd, path = tempfile.mkstemp(suffix=".db")
        os.close(fd)
        rows = [
            {"text": "Checked the desk item and closed the board row.", "ts": 1, "date": "2026-12-01"},
            {"text": "ok", "ts": 2},
            {"text": "Checked the desk item and closed the board row.", "ts": 3, "date": "2026-12-01"},
            {"text": "Moved the seal check to a temp database and left the live store alone.", "ts": 1 + 7 * 3600, "date": "2026-12-02"},
        ]
        draft = DC.deterministic_draft(rows, 1)
        self.assertIn("Stage 1:", draft)
        self.assertIn("Stage 2:", draft)
        self.assertNotIn(" ok", " " + draft)
        l2 = DC.deterministic_draft(rows, 2)
        self.assertIn("[2026-12-01]", l2)
        try:
            line = DC.l1_due_line(20, overdue=True)
            resp = {
                "summary_due": {"l1": line, "l1_pending": 20},
                "duties": [],
                "seal": "🔐 SKV | #2·abcd | [READ ✓]",
            }
            DC.settle(resp, {"draft_rows": rows}, path, "u", "friction", 1)
            self.assertTrue(resp["summary_due"]["l1"].startswith("[INFO]"))
            self.assertNotIn("[L1 ✗]", resp["seal"])
            DC.settle(resp, {"draft_rows": rows}, path, "u", "friction", 2)
            self.assertTrue(resp["summary_due"]["l1"].startswith("[WARNING]"))
            DC.settle(resp, {"draft_rows": rows}, path, "u", "friction", 3)
            self.assertIn("ERROR: PENDING_L1_CONFIRMATION", resp["summary_due"]["l1"])
            self.assertIn("[L1 ✗]", resp["seal"])
            ask = "L1 OVERDUE marker C6 uncovered turns need a summary"
            held = {"summary_due": {"l1": ask, "l1_pending": 31}, "duties": [{"id": "duty_rules", "rules": ["r"]}]}
            DC.settle(held, {}, path, "u", "keep", 1)
            self.assertEqual(held["summary_due"]["l1"], ask)
            closed = {"summary_due": {"l1": line, "l1_pending": 20}, "duties": [{"id": "l1_overdue", "do": line}], "seal": "🔐 SKV | #3·abcd"}
            DC.settle(closed, {"l1_action": "ok"}, path, "u", "friction", 4)
            self.assertFalse(closed.get("l1_closed"))
            self.assertIn("does not accept a server draft", str(closed.get("l1_error")))
            self.assertIn("l1_summary", str(closed.get("l1_error")))
            snooze = {"summary_due": {"l1": line, "l1_pending": 20}, "duties": [{"id": "l1_overdue", "do": line}]}
            DC.settle(snooze, {"duty_status": "SNOOZE(2)"}, path, "u", "sn", 1)
            self.assertEqual(snooze.get("l1_snoozed"), 2)
            self.assertFalse(any(isinstance(d, dict) and d.get("id") == "l1_overdue" for d in snooze["duties"]))
            auto = {"summary_due": {"l1": "due", "l1_pending": 20}, "duties": [], "facts": [{"fact": "The desk note and the board item were both checked."}]}
            for n in range(1, 5):
                DC.settle(auto, {"nag_limit": 5, "draft_texts": ["The desk note and the board item were both checked in full."]}, path, "u", "auto", n)
                auto["summary_due"] = {"l1": "due", "l1_pending": 20}
            DC.settle(auto, {"nag_limit": 5, "draft_texts": ["The desk note and the board item were both checked in full."]}, path, "u", "auto", 5)
            self.assertFalse(auto.get("l1_auto"))
            self.assertFalse(auto.get("l1_closed"))
        finally:
            os.remove(path)

    def test_profile_offer_is_the_user_line_only(self):
        hit = DC.profile_fact_offer("I always keep the board as the task list")
        self.assertIn("profile_fact:", hit["do"])
        self.assertIsNone(DC.profile_fact_offer("status of the desk"))
        self.assertIsNone(DC.profile_fact_offer(""))

    def test_replay_close_rate_is_a_fixture(self):
        rate = DC.replay_close_rate()
        self.assertEqual(rate["source"], "duty_close.replay_close_rate fixture")
        self.assertGreater(rate["after"], rate["before"])
        self.assertEqual(rate["n"], 4)

    def test_stored_lines_and_recap_build_the_draft(self):
        fd, path = tempfile.mkstemp(suffix=".db")
        os.close(fd)
        try:
            DC.note_line(path, "u", "drafts", "e1", "draft", "Checked the desk item and closed the board row.", ts=1, date="2026-12-01")
            DC.note_line(path, "u", "drafts", "e2", "draft", "Moved the seal check to a temp database and left the live store alone.", ts=1 + 7 * 3600, date="2026-12-02")
            resp = {"summary_due": {"l1": DC.l1_due_line(2), "l1_pending": 2}, "duties": []}
            DC.settle(resp, {"source_event_ids": "e1,e2"}, path, "u", "drafts", 1)
            self.assertIn("desk item", resp["l1_draft"])
            self.assertIn("seal check", resp["l1_draft"])
            self.assertIn("Stage 2:", resp["l1_draft"])
            recap = {"summary_due": {"l1": DC.l1_due_line(1), "l1_pending": 1}, "duties": []}
            DC.settle(recap, {"recap": [{"answer": "The recap says the board row was closed cleanly."}]}, path, "u", "rec", 1)
            self.assertIn("board row was closed", recap["l1_draft"])
            long_line = "Checked the desk item and wrote the outcome in the log. " * 30
            trimmed = DC.deterministic_draft([{"text": long_line, "ts": 1}], 1, raw_chars=1000)
            self.assertLessEqual(len(trimmed), 60)
            self.assertGreaterEqual(len(trimmed), 40)
        finally:
            os.remove(path)

    def test_l2_auto_write_stops_and_keeps_facts(self):
        fd, path = tempfile.mkstemp(suffix=".db")
        os.close(fd)
        rows = [
            {"text": "Checked the desk item and closed the board row.", "ts": 1, "date": "2026-12-01"},
            {"text": "Moved the seal check to a temp database and left the live store alone.", "ts": 2, "date": "2026-12-02"},
        ]
        fact = "The desk note stays on the turn."
        try:
            both = {
                "summary_due": {"l1": DC.l1_due_line(3), "l2": DC.l2_due_line(3), "l1_pending": 3},
                "duties": [],
            }
            original_l2 = both["summary_due"]["l2"]
            DC.settle(both, {"draft_rows": rows}, path, "u", "both", 1)
            self.assertTrue(both["summary_due"]["l1"].startswith("[INFO]"))
            self.assertEqual(both["summary_due"]["l2"], original_l2)
            self.assertEqual(DC._load(path, "u", "both", "l2")["ignored"], 0)
            self.assertTrue(DC._load(path, "u", "both", "l2")["draft"])
            line = DC.l2_due_line(4)
            resp = {
                "summary_due": {"l2": line, "l2_pending": 4},
                "duties": [],
                "facts": [{"fact": fact}],
                "seal": "🔐 SKV | #4·abcd | [READ ✓]",
            }
            for n in range(1, 5):
                DC.settle(resp, {"nag_limit": 5, "draft_rows": rows}, path, "u", "l2only", n)
                if n == 3:
                    self.assertIn("[L1 ✗]", resp["seal"])
                    self.assertIn("ERROR: PENDING_L1_CONFIRMATION", resp["summary_due"]["l2"])
                resp["summary_due"] = {"l2": line, "l2_pending": 4}
                resp["seal"] = "🔐 SKV | #4·abcd | [READ ✓]"
            DC.settle(resp, {"nag_limit": 5, "draft_rows": rows}, path, "u", "l2only", 5)
            self.assertFalse(resp.get("l2_auto"))
            self.assertFalse(resp.get("l2_closed"))
            self.assertNotIn("[L1 ✗]", resp.get("seal") or "")
            self.assertEqual(resp["facts"][0]["fact"], fact)
            self.assertNotIn("l2", resp.get("summary_due") or {})
            later = {"summary_due": {"l2": line}, "duties": [], "facts": [{"fact": fact}], "seal": "🔐 SKV | #4·abcd"}
            DC.settle(later, {}, path, "u", "l2only", 6)
            self.assertFalse(later.get("l2_auto"))
            self.assertFalse(later.get("l2_closed"))
            self.assertIn("l2_edit=", (later.get("summary_due") or {}).get("l2") or "")
            self.assertEqual(later["facts"][0]["fact"], fact)
            self.assertIn("[2026-12-01]", resp.get("l2_draft") or "")
        finally:
            os.remove(path)

    def test_profile_fact_form_and_fixture_precision(self):
        self.assertIn('profile_fact: "yes"|"no"|"<text>"', DC.PROFILE_FORM)
        self.assertIsNone(DC.profile_fact_offer("always check the log"))
        fd, path = tempfile.mkstemp(suffix=".db")
        os.close(fd)
        try:
            offered = {"duties": []}
            DC.settle(offered, {"message": "I always keep the board as the task list"}, path, "u", "pf", 1)
            blob = " ".join(d.get("do", "") if isinstance(d, dict) else str(d) for d in offered["duties"])
            self.assertIn('profile_fact: "yes"|"no"|"<text>"', blob)
            closed = {"duties": [{"id": "profile_fact", "do": DC.PROFILE_FORM}]}
            DC.settle(closed, {"profile_fact": "no", "message": "I always keep the board as the task list"}, path, "u", "pf2", 1)
            self.assertEqual(closed.get("profile_fact_result"), "no")
            self.assertNotIn("profile_applied", closed)
            self.assertFalse(any(isinstance(d, dict) and d.get("id") == "profile_fact" for d in closed["duties"]))
            bad = {"duties": []}
            DC.settle(bad, {"profile_fact": "maybe"}, path, "u", "pf3", 1)
            self.assertIn("accepted_form", str(bad.get("profile_fact_error")))
            self.assertEqual(bad["profile_fact_error"]["accepted_form"], DC.PROFILE_FORM)
        finally:
            os.remove(path)
        lines = ["always check item %d" % i for i in range(39)]
        lines.append("I always keep the board as the task list")
        score = DC.profile_precision(lines, [39])
        self.assertEqual(score["loose"], 40)
        self.assertEqual(score["kept"], 1)
        self.assertEqual(score["precision"], 1.0)
        self.assertAlmostEqual(score["loose_precision"], 1 / 40)
        self.assertEqual(score["source"], "profile_precision fixture")

    def test_summary_post_keeps_facts_and_extract_stays_off(self):
        body = {"mode": "context", "facts": [{"ev": "e1", "fact": "The desk note stays."}]}
        saved = {"l1_error": {"error": "short"}, "summary_due": {"l1": "due"}, "facts": []}
        out = DC.keep_context(body, saved)
        self.assertEqual(out["facts"], body["facts"])
        self.assertEqual(out["l1_error"]["error"], "short")
        self.assertEqual(out["summary_due"]["l1"], "due")
        held = {"facts": [{"ev": "e1"}], "summary_due": {"l1": "keep"}}
        merged = DC.keep_context(held, {"summary_due": {"l1": "new"}})
        self.assertEqual(merged["summary_due"]["l1"], "keep")
        try:
            from app import fact_extract
        except ImportError:
            return
        flag = (os.environ.get("SKV_FACT_EXTRACT") or "").strip().lower()
        self.assertNotIn(flag, ("1", "on", "true", "yes"))
        self.assertFalse(fact_extract.enabled())

    def test_ctx_keeps_a_block_when_the_self_diet_drops_facts(self):
        # The caller's own room rows are dropped from facts. The numbered block
        # still lists the hits the turn already retrieved. No cosine floor.
        facts = []
        for i, text in enumerate((
            "deploy of C10 is on the server and the seal was saved",
            "C11 draft check is not an L1 close and the id list stays",
            "the next step after the rollout is the memory search",
        )):
            facts.append({
                "ev": "e%d" % i,
                "fact": text,
                "score": 1.0 - i * 0.1,
                "cos": 0.2,
                "is_self": True,
                "pack_soft": True,
            })
        os.environ["SKV_CTX_V2"] = "1"
        tmp = tempfile.mkdtemp()
        os.environ["SKV_TURN_PACK_DB"] = os.path.join(tmp, "pack.db")
        track = mcp_skv._tr()
        old_me = track.get("me")
        track["me"] = "c12-fixture"
        try:
            raw = mcp_skv._t84_pack(
                json.dumps({"mode": "context", "compact": True, "facts": facts}),
                "статус после выката C10 C11 на прод; что дальше SKV",
                "mcp", "", "", "", "", False, "", "", "",
            )
            out = json.loads(raw)
        finally:
            if old_me is None:
                track.pop("me", None)
            else:
                track["me"] = old_me
            os.environ.pop("SKV_CTX_V2", None)
            os.environ.pop("SKV_TURN_PACK_DB", None)
        self.assertEqual(out.get("facts"), [])
        self.assertEqual(out["ctx"]["n_a"], 3)
        self.assertEqual(out["ctx"]["n"], 3)
        self.assertEqual(out["ctx"]["n_b"], 0)
        self.assertEqual(len(out["ctx"]["lines"]), 3)

    def test_two_lists_keep_a_low_score_and_drop_b_under_the_floor(self):
        from app.ctx_lists import for_turn, set_search
        message = "raw user line about the rollout"
        search_as = "context search after the diet fix"
        seen = []

        def search(text):
            seen.append(text)
            if text == message:
                return [{"event_id": "a%d" % i, "text": "baseline row %d" % i, "cos": 0.1} for i in range(8)]
            rows = [{"event_id": "low", "text": "below the floor", "cos": 0.2}]
            rows += [{"event_id": "b%d" % i, "text": "extended row %d" % i, "cos": 0.7} for i in range(7)]
            return rows

        set_search(search)
        try:
            list_a, list_b = for_turn("c13-fixture", message, search_as=search_as, associations="memory line")
        finally:
            set_search(None)
        self.assertEqual([row["event_id"] for row in list_a], ["a%d" % i for i in range(8)])
        self.assertEqual([row["event_id"] for row in list_b], ["b%d" % i for i in range(7)])
        self.assertTrue(any(search_as in text and "memory line" in text for text in seen))
        self.assertTrue(any(len(text) > len(search_as) + len("memory line") for text in seen))
        empty_a, empty_b = for_turn("c13-fixture", message, search_as="-", search_fn=search)
        self.assertEqual(len(empty_a), 8)
        self.assertEqual(empty_b, [])

        def boom(_text):
            raise RuntimeError("search failed")

        self.assertEqual(for_turn("c13-fixture", message, search_as=search_as, search_fn=boom), ([], []))

    def test_missing_index_does_not_load_a_model(self):
        from app import ctx_lists
        ctx_lists.set_search(None)
        sys.modules.pop("app.semantic", None)
        list_a, list_b = ctx_lists.for_turn(
            "c13-no-such-user", "a question about memory", search_as="context search on this account",
        )
        self.assertEqual(list_a, [])
        self.assertEqual(list_b, [])
        self.assertNotIn("app.semantic", sys.modules)

    def test_turn_builds_ctx_from_the_two_lists(self):
        # Real turn() through the diet and the ctx attach. Room, HTTP, and the
        # vector index are stubs, so this does not open the account shelf.
        from app.ctx_lists import set_search
        message = "Скажи есть смысл провести тестирование на моей памяти"
        search_as = "тестирование контекстного поиска на памяти после правки списков"
        associations = "контекст память"
        os.environ["SKV_CTX_V2"] = "1"
        os.environ["SKV_BASE_LANG"] = "0"
        os.environ["SKV_RECALL_COMPONENT"] = "0"
        tmp = tempfile.mkdtemp()
        os.environ["SKV_TURN_PACK_DB"] = os.path.join(tmp, "pack.db")
        track = mcp_skv._tr()
        old_me = track.get("me")
        track["me"] = "c13-fixture"
        old_room = mcp_skv._ROOM_LOCAL
        old_due = mcp_skv._sz_auto_due
        old_core = mcp_skv._turn_core
        mcp_skv._ROOM_LOCAL = False
        mcp_skv._sz_auto_due = lambda: False

        def fake_core(*_a, **_k):
            return json.dumps({"mode": "context", "compact": True, "facts": []})

        mcp_skv._turn_core = fake_core
        seen = []

        def search(text):
            seen.append(text)
            if text == message:
                return [{"event_id": "a%d" % i, "text": "baseline row %d stays" % i, "cos": 0.1} for i in range(8)]
            rows = [{"event_id": "low", "text": "below the floor", "cos": 0.2}]
            rows += [{"event_id": "b%d" % i, "text": "extended row %d stays" % i, "cos": 0.7} for i in range(7)]
            return rows

        set_search(search)
        try:
            raw = mcp_skv.turn(
                message, session_id="c13-test", compact=True,
                search_as=search_as, associations=associations,
            )
            out = json.loads(raw)
        finally:
            set_search(None)
            mcp_skv._turn_core = old_core
            mcp_skv._sz_auto_due = old_due
            mcp_skv._ROOM_LOCAL = old_room
            if old_me is None:
                track.pop("me", None)
            else:
                track["me"] = old_me
            os.environ.pop("SKV_CTX_V2", None)
            os.environ.pop("SKV_BASE_LANG", None)
            os.environ.pop("SKV_RECALL_COMPONENT", None)
            os.environ.pop("SKV_TURN_PACK_DB", None)
        ctx = out.get("ctx") or {}
        self.assertEqual(ctx.get("n_a"), 8)
        self.assertEqual(ctx.get("n_b"), 7)
        self.assertNotEqual(ctx.get("source"), "turn_facts")
        self.assertIn("b0", ctx.get("map", {}).values())
        self.assertNotIn("low", ctx.get("map", {}).values())
        self.assertTrue(any(search_as in text for text in seen))

    def test_turn_uses_the_line_user_for_a_string_and_a_list(self):
        # Real turn(). The constitution caller is not the memory line. A list
        # search_as is joined, and both lists still come back.
        from app import ctx_lists
        message = "Скажи есть смысл провести тестирование на моей памяти"
        associations = "контекст память"
        os.environ["SKV_CTX_V2"] = "1"
        os.environ["SKV_BASE_LANG"] = "0"
        os.environ["SKV_RECALL_COMPONENT"] = "0"
        tmp = tempfile.mkdtemp()
        os.environ["SKV_TURN_PACK_DB"] = os.path.join(tmp, "pack.db")
        track = mcp_skv._tr()
        old_me = track.get("me")
        old_info = track.get("room_info")
        track["me"] = "installed-by-not-the-line"
        old_room = mcp_skv._ROOM_LOCAL
        old_due = mcp_skv._sz_auto_due
        old_core = mcp_skv._turn_core
        mcp_skv._ROOM_LOCAL = False
        mcp_skv._sz_auto_due = lambda: False

        def fake_core(*_a, **_k):
            return json.dumps({"mode": "context", "compact": True, "facts": []})

        mcp_skv._turn_core = fake_core
        seen = []

        def search(text):
            seen.append(text)
            if text == message:
                return [{"event_id": "a%d" % i, "text": "baseline row %d stays" % i, "cos": 0.1} for i in range(8)]
            rows = [{"event_id": "low", "text": "below the floor", "cos": 0.2}]
            rows += [{"event_id": "b%d" % i, "text": "extended row %d stays" % i, "cos": 0.7} for i in range(7)]
            return rows

        def line_user(_token):
            return "line-owner"

        ctx_lists.set_memory_user(line_user)
        ctx_lists.set_search(search)
        try:
            track["room_info"] = {"user_id": "line-owner", "chain_id": "", "key_name": "main"}
            raw = mcp_skv.turn(
                message, session_id="c14-test", compact=True,
                search_as="тестирование контекстного поиска на памяти после правки списков",
                associations=associations,
            )
            out = json.loads(raw)
            ctx = out.get("ctx") or {}
            self.assertGreater(ctx.get("n_a") or 0, 0)
            self.assertGreater(ctx.get("n_b") or 0, 0)
            self.assertNotEqual(ctx.get("source"), "turn_facts")
            self.assertEqual(ctx_lists.seen_user(), "line-owner")

            seen.clear()
            track["room_info"] = {}
            listed = ["тестирование контекстного поиска", "на памяти после правки списков"]
            raw = mcp_skv.turn(
                message, session_id="c14-test", compact=True,
                search_as=listed, associations=associations,
            )
            out = json.loads(raw)
            ctx = out.get("ctx") or {}
            self.assertGreater(ctx.get("n_a") or 0, 0)
            self.assertGreater(ctx.get("n_b") or 0, 0)
            self.assertNotEqual(ctx.get("source"), "turn_facts")
            self.assertEqual(ctx_lists.seen_user(), "line-owner")
            self.assertNotEqual(ctx_lists.seen_user(), "installed-by-not-the-line")
            self.assertTrue(any("тестирование контекстного поиска" in text for text in seen))
            self.assertFalse(any("[" in text for text in seen))
        finally:
            ctx_lists.set_search(None)
            ctx_lists.set_memory_user(None)
            mcp_skv._turn_core = old_core
            mcp_skv._sz_auto_due = old_due
            mcp_skv._ROOM_LOCAL = old_room
            if old_me is None:
                track.pop("me", None)
            else:
                track["me"] = old_me
            if old_info is None:
                track.pop("room_info", None)
            else:
                track["room_info"] = old_info
            os.environ.pop("SKV_CTX_V2", None)
            os.environ.pop("SKV_BASE_LANG", None)
            os.environ.pop("SKV_RECALL_COMPONENT", None)
            os.environ.pop("SKV_TURN_PACK_DB", None)


if __name__ == "__main__":
    unittest.main()
