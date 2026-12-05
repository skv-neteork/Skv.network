"""GB-36 C10: one duty_rules object, plain decimals, L1 cover, ctx block, gap age, duty close.

Temp sqlite only. No /data/skv, no network, no model.
"""
import os
import sqlite3
import sys
import tempfile
import time
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "mcp"))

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


class TestGb36C10(unittest.TestCase):
    def test_rule_object_once_when_the_key_is_repeated(self):
        rule = "MANDATORY: profile reminded 4 times without action, do it now: write the row C10."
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
            self.assertIn("l1_action", resp["duty_error"]["accepted_form"])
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
            self.assertTrue(closed.get("l1_closed"))
            self.assertNotIn("[L1 ✗]", closed.get("seal") or "")
            snooze = {"summary_due": {"l1": line, "l1_pending": 20}, "duties": [{"id": "l1_overdue", "do": line}]}
            DC.settle(snooze, {"duty_status": "SNOOZE(2)"}, path, "u", "sn", 1)
            self.assertEqual(snooze.get("l1_snoozed"), 2)
            self.assertFalse(any(isinstance(d, dict) and d.get("id") == "l1_overdue" for d in snooze["duties"]))
            auto = {"summary_due": {"l1": "due", "l1_pending": 20}, "duties": [], "facts": [{"fact": "The desk note and the board item were both checked."}]}
            for n in range(1, 5):
                DC.settle(auto, {"nag_limit": 5, "draft_texts": ["The desk note and the board item were both checked in full."]}, path, "u", "auto", n)
                auto["summary_due"] = {"l1": "due", "l1_pending": 20}
            DC.settle(auto, {"nag_limit": 5, "draft_texts": ["The desk note and the board item were both checked in full."]}, path, "u", "auto", 5)
            self.assertTrue(auto.get("l1_auto"))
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


if __name__ == "__main__":
    unittest.main()
