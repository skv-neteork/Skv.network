"""One duty per turn, and a context gate from the fourth miss. No server draft."""
import json
import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

import app.duty_now as D


def _resp():
    return {
        "saved": True,
        "seal": "#001",
        "facts": [
            {"fact": "an old fact about the work", "ev": "e1"},
            {"kind": "prohibition", "fact": "never share secrets"},
        ],
        "cubes": [{"cube_id": "cube_abcdef1234", "essence": "how to ship"}],
        "duties": [{"id": "extra", "do": "something else"}],
        "summary_due": {"l2": "send the summary", "l1_source_event_ids": ["e1", "e2"]},
        "summary_build": {
            "level": 2, "ok": False, "marks": [">>> exact mark"],
            "missing": [">>> exact mark"], "source_event_ids": ["e1"],
        },
        "profile_duties": [],
        "profile_check": {"note": "stale"},
    }


class DutyNow(unittest.TestCase):
    def tearDown(self):
        D._REQ.set(None)
        D._STITCHED.set(None)

    def test_stitch_only_the_text_the_agent_sent(self):
        self.assertEqual(D.stitch_marks("hello", [">>> exact mark"]), "hello\n>>> exact mark")
        self.assertEqual(D.stitch_marks("hello\n>>> exact mark", [">>> exact mark"]), "hello\n>>> exact mark")
        tok = D.set_request(l2_edit="my own summary")
        try:
            old = D.marks_for
            D.marks_for = lambda user, ids: [">>> exact mark"]
            empty, body = D.prepare_summaries("u", "", "", ["e1"])
            self.assertEqual(empty, "")
            self.assertIn("my own summary", body)
            self.assertIn(">>> exact mark", body)
        finally:
            D.marks_for = old
            D.reset_request(tok)

    def test_gate_starts_on_the_fourth_miss_and_keeps_seal(self):
        state = {}
        for n in range(3):
            out = D.apply(_resp(), {"state": state, "message": "continue"})
            self.assertNotIn("context_gate", out, n)
            self.assertEqual(len(out["facts"]), 2)
            self.assertNotIn("duties", out)
            self.assertNotIn("summary_due", out)
            self.assertNotIn("summary_build", out)
            self.assertEqual(out["duty_now"]["kind"], "l2")
        out = D.apply(_resp(), {"state": state, "message": "continue"})
        self.assertEqual(out["context_gate"], "GATED")
        self.assertEqual(out["facts"], [{"kind": "prohibition", "fact": "never share secrets"}])
        self.assertEqual(out["cubes"], [])
        self.assertTrue(out["saved"])
        self.assertEqual(out["seal"], "#001")
        self.assertGreaterEqual(out["duty_now"]["reminded"], D.GATE_AT)

    def test_rejected_does_not_gate_and_names_the_missing_mark(self):
        state = {}
        tok = D.set_request(l2_edit="too short")
        try:
            for _ in range(4):
                out = D.apply(_resp(), {"state": state, "message": "continue"})
                self.assertEqual(out["duty_result"]["status"], "REJECTED")
                self.assertEqual(out["duty_result"]["missing"][0]["exact"], ">>> exact mark")
                self.assertNotIn("context_gate", out)
                self.assertEqual(len(out["facts"]), 2)
        finally:
            D.reset_request(tok)

    def test_same_call_accept_lifts_the_gate(self):
        state = {"miss": {"l2": 5}, "turn": 5, "urgent_turn": 0, "gate_kind": "l2"}
        body = _resp()
        body["summary_build"] = {"level": 2, "ok": True, "marks": [">>> exact mark"]}
        tok = D.set_request(l2_edit="this is my own summary and it is long enough")
        try:
            out = D.apply(body, {"state": state, "message": "continue"})
        finally:
            D.reset_request(tok)
        self.assertEqual(out["duty_result"]["status"], "ACCEPTED")
        self.assertNotIn("context_gate", out)
        self.assertEqual(len(out["facts"]), 2)
        self.assertEqual(out["duty_now"]["id"], "extra")
        self.assertNotEqual(out["duty_now"]["kind"], "l2")

    def test_urgent_once_per_ten_and_stop_passes(self):
        state = {"miss": {"l2": 4}, "turn": 4, "urgent_turn": 0, "gate_kind": "l2"}
        tok = D.set_request(urgent_context="1")
        try:
            out = D.apply(_resp(), {"state": state, "message": "need the facts"})
            self.assertEqual(out.get("urgent_context"), "used")
            self.assertNotIn("context_gate", out)
            self.assertEqual(len(out["facts"]), 2)
            out = D.apply(_resp(), {"state": state, "message": "need the facts"})
            self.assertEqual(out.get("urgent_context"), "spent")
            self.assertEqual(out["context_gate"], "GATED")
        finally:
            D.reset_request(tok)
        stopped = D.apply(_resp(), {"state": state, "message": "стоп"})
        self.assertNotIn("context_gate", stopped)
        self.assertEqual(len(stopped["facts"]), 2)

    def test_one_duty_and_vote_and_author_cube(self):
        body = _resp()
        body["profile_duties"] = [{"id": "pd_1", "do": "confirm the row", "ids": ["prof:p_1"]}]
        out = D.apply(body, {"state": {}, "message": "hi"})
        self.assertEqual(out["duty_now"]["kind"], "l2")
        self.assertGreaterEqual(out["duty_now"]["queued"], 1)
        vote = D.apply({"cube": {"cube_id": "cube_abcdef1234"}, "saved": True}, {"state": {}, "message": "hi"})
        self.assertEqual(vote["duty_now"]["kind"], "vote")
        self.assertEqual(vote["duty_now"]["draft"]["cube_id"], "cube_abcdef1234")
        cube = D.apply(
            {"duties": [{"id": "cube_harvest", "do": "publish a cube"}], "saved": True},
            {"state": {}, "message": "hi"},
        )
        self.assertEqual(cube["duty_now"]["kind"], "cube")
        self.assertTrue(str(cube["duty_now"]["draft"]["author_cube"]).startswith("cube_"))
        self.assertNotIn("l2_ok", json.dumps(cube["duty_now"]))

    def test_duty_ack_and_unsealed(self):
        tok = D.set_request(duty_ack="l2")
        try:
            out = D.apply(_resp(), {"state": {}, "message": "hi"})
            self.assertEqual(out["duty_result"]["status"], "REJECTED")
            self.assertEqual(out["duty_result"]["missing"][0]["field"], "text")
        finally:
            D.reset_request(tok)
        tok = D.set_request(unsealed_ack="all")
        try:
            out = D.apply(
                {"duties": [{"id": "missed_turns", "n": 3, "do": "send recap"}], "saved": True, "facts": [{"fact": "x"}]},
                {"state": {}, "message": "hi"},
            )
        finally:
            D.reset_request(tok)
        self.assertEqual(out["duty_result"]["status"], "ACCEPTED")
        self.assertNotIn("duty_now", out)
        tok = D.set_request(duty_ack="cube")
        try:
            denied = D.apply(
                {"duties": [{"id": "cube_harvest", "do": "publish a cube"}], "saved": True},
                {"state": {}, "message": "hi"},
            )
            self.assertEqual(denied["duty_result"]["status"], "REJECTED")
        finally:
            D.reset_request(tok)
        tok = D.set_request(duty_ack="cube", duty_reason="nothing to publish")
        try:
            ok = D.apply(
                {"duties": [{"id": "cube_harvest", "do": "publish a cube"}], "saved": True},
                {"state": {}, "message": "hi"},
            )
            self.assertEqual(ok["duty_result"]["status"], "ACCEPTED")
        finally:
            D.reset_request(tok)

    def test_verbose_keeps_the_old_blocks_and_401_is_untouched(self):
        out = D.apply(_resp(), {"state": {}, "message": "hi", "verbose": True})
        self.assertIn("duties", out)
        self.assertIn("duty_now", out)
        raw = {"status": 401, "error": "no", "duties": [{"id": "x"}]}
        self.assertEqual(D.apply(raw, {"state": {}}), raw)

    def test_l1_summary_closes_and_ok_without_text_is_rejected(self):
        body = _resp()
        body["summary_due"] = {"l1": "write the stages"}
        body["summary_build"] = {"level": 1, "ok": True, "marks": []}
        tok = D.set_request(l1_summary="stage one then stage two in my own words")
        try:
            out = D.apply(body, {"state": {}})
            self.assertEqual(out["duty_result"]["status"], "ACCEPTED")
            self.assertEqual(out["duty_result"]["id"], "l1")
        finally:
            D.reset_request(tok)
        state = {}
        tok = D.set_request(l2_ok=True)
        try:
            for _ in range(4):
                out = D.apply(_resp(), {"state": state, "message": "continue"})
                self.assertEqual(out["duty_result"]["status"], "REJECTED")
                self.assertEqual(out["duty_result"]["missing"][0]["field"], "l2_edit")
                self.assertNotIn("context_gate", out)
        finally:
            D.reset_request(tok)

    def test_gate_hides_the_memory_block(self):
        state = {"miss": {"l2": 3}, "turn": 3, "urgent_turn": 0, "gate_kind": "l2"}
        body = _resp()
        body["ctx"] = {"events": ["old day"], "note": "never leak the vault"}
        body["recall"] = ["yesterday"]
        body["cube_picks"] = [{"id": "cube_x"}]
        out = D.apply(body, {"state": state, "message": "continue"})
        self.assertEqual(out["context_gate"], "GATED")
        self.assertEqual(out["recall"], [])
        self.assertEqual(out["cube_picks"], [])
        self.assertNotIn("events", out["ctx"])
        self.assertIn("never leak the vault", out["ctx"]["note"])

    def test_empty_source_ids_use_the_frozen_set(self):
        import tempfile
        from app.turn_pack import _l1_freeze_save
        tmp = tempfile.mktemp(suffix=".db")
        _l1_freeze_save(tmp, "user-a", "s", ["ev9"])
        tok = D.set_request(l2_edit="agent text that is real")
        seen = {}
        old = D.marks_for
        try:
            def fake(user, ids):
                seen["ids"] = list(ids) if not isinstance(ids, str) else ids
                return [">>> frozen mark"]
            D.marks_for = fake
            _empty, body = D.prepare_summaries("user-a", "", "", None, session="s", db=tmp)
            self.assertIn("ev9", seen["ids"])
            self.assertIn(">>> frozen mark", body)
        finally:
            D.marks_for = old
            D.reset_request(tok)
            if os.path.exists(tmp):
                os.remove(tmp)

    def test_duplicate_blocks_shrink(self):
        fat = _resp()
        fat["profile_duties"] = [{"id": "pd_1", "kind": "profile_unconfirmed", "do": "confirm " * 40, "ids": ["prof:p_1"]}]
        fat["profile_check"] = {"note": "x" * 400}
        before = len(json.dumps(fat, ensure_ascii=False))
        out = D.apply(json.loads(json.dumps(fat)), {"state": {}, "message": "hi"})
        after = len(json.dumps(out, ensure_ascii=False))
        self.assertLess(after, before)
        self.assertIn("duty_now", out)


if __name__ == "__main__":
    unittest.main()
