"""Tests for step_next (next_step single urgent duty action + hang counter).

Temp sqlite only. No /data/skv, no network, no ML models.
"""
import json
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "mcp"))

import mcp_skv  # noqa: E402
from app import duty_close as DC  # noqa: E402
from app import t89_rules as t89  # noqa: E402
from app import turn_context as tc  # noqa: E402
from app import turn_pack as tp  # noqa: E402


class TestStepNext(unittest.TestCase):
    def setUp(self):
        fd, self.db = tempfile.mkstemp(suffix=".db")
        os.close(fd)

    def tearDown(self):
        if os.path.exists(self.db):
            os.remove(self.db)

    def _ctx(self, session="s1", message="status", **extra):
        base = {
            "db": self.db,
            "user": "u-step-next",
            "session": session,
            "message": message,
            "recent_ids": [],
            "seen_fact_ids": [],
            "commits": [],
        }
        base.update(extra)
        return base

    def test_picks_most_urgent_duty_and_stays_one_compact_line(self):
        resp = {
            "verdict": "pass",
            "facts": [{"ev": "e1", "fact": "recent check passed"}],
            "duties": [
                "• RATE: new cubes cube_8ca30802c689 were opened/used by you. Vote +1/-1 or duty=vote_nothing with a reason.",
                "CUBE DUTY: publish or duty=cube_nothing",
                {"id": "missed_turns", "kind": "missed_turns", "n": 2, "refs": "t10u..t11u", "do": "missed_turns: send recap"},
                {"id": "unsealed_gap", "kind": "unsealed_gap", "n": 1, "refs": ["t12u (missing_seal)"], "do": "unsealed"},
                {"id": "pd_42", "kind": "profile_candidate", "event_id": "remember_42", "do": "lasting user rule?"},
            ],
            "summary_due": {"l2": "L2 due (10). Close with " + DC.L2_FORM, "l2_pending": 10},
        }
        line = tp.next_step_for(resp, "status", open_counts={"l2": 7, "profile": 3, "unsealed": 2})
        self.assertNotIn("\n", line)
        self.assertLess(len(line), 220)
        self.assertTrue(line.startswith("close duty l2:"))
        self.assertIn("l2_", line)
        self.assertIn("profile_review", line)
        self.assertIn("(hanging 7 turns)", line)
        self.assertNotIn("unsealed_gap", line)
        self.assertNotIn("cube_nothing", line)

    def test_l2_overdue_from_duty_rules_reports_reminded_hang_count(self):
        resp = {
            "verdict": "pass",
            "facts": [{"ev": "e1", "fact": "board note"}],
            "duties": [
                {
                    "id": "duty_rules",
                    "severity": "critical",
                    "rules": [
                        'Overdue duty l2 (reminded 7 times), do it now: send l2_summary + source_event_ids + profile_review. Not applicable? duty=rule_l2 + duty_reason="<why>".',
                        'Overdue duty cube (reminded 4 times), do it now: publish cube or duty=cube_nothing.',
                    ],
                }
            ],
        }
        tp.finish(resp, self._ctx(session="l2-rules"))
        step = resp["next_step"]
        self.assertTrue(step.startswith("close duty l2:"))
        self.assertIn("(hanging 7 turns)", step)
        self.assertIn("profile_review", step)
        self.assertNotIn("\n", step)

    def test_multi_duty_hang_counts_advance_and_shift_on_close(self):
        pd = {"id": "pd_rule1", "kind": "profile_candidate", "event_id": "remember_77", "do": "lasting rule?"}
        gap = {"id": "unsealed_gap", "kind": "unsealed_gap", "n": 1, "refs": ["t99u (missing_seal)"], "do": "unsealed"}
        rows = [
            {"text": "Checked the first stage and saved the result cleanly.", "ts": 1, "date": "2026-12-01"},
            {"text": "Verified the second stage on a temporary sqlite store.", "ts": 2, "date": "2026-12-02"},
        ]
        # Turns 1..3: L2, profile_candidate, and unsealed_gap are all open. L2 wins.
        for expected in (1, 2, 3):
            resp = {
                "verdict": "pass",
                "facts": [{"ev": "e1", "fact": "stage check"}],
                "summary_due": {"l2": DC.l2_due_line(10), "l2_pending": 10},
                "duties": [dict(pd), dict(gap)],
            }
            tp.finish(resp, self._ctx(session="cascade", draft_rows=rows))
            unit = "turn" if expected == 1 else "turns"
            self.assertTrue(resp["next_step"].startswith("close duty l2:"), resp["next_step"])
            self.assertIn('l2_action="ok"', resp["next_step"])
            self.assertIn("(hanging %d %s)" % (expected, unit), resp["next_step"])

        # Turn 4: the agent's own L2 text closes it. l2_action=ok without text does not.
        # Profile was hanging since turn 1 -> hanging 4 turns.
        turn4 = {
            "verdict": "pass",
            "facts": [{"ev": "e1", "fact": "stage check"}],
            "summary_due": {"l2": DC.l2_due_line(10), "l2_pending": 10},
            "duties": [dict(pd), dict(gap)],
        }
        own = "Checked the first stage and saved the result. Verified the second stage on the temp store."
        tp.finish(turn4, self._ctx(session="cascade", l2_edit=own))
        self.assertTrue(turn4.get("l2_closed"))
        self.assertTrue(turn4["next_step"].startswith("close duty profile:"), turn4["next_step"])
        self.assertIn("remember_77", turn4["next_step"])
        self.assertIn("pd_rule1", turn4["next_step"])
        self.assertIn("(hanging 4 turns)", turn4["next_step"])

        # Turn 5: Profile is resolved (absent from duties); unsealed_gap now takes over at hanging 5 turns!
        turn5 = {
            "verdict": "pass",
            "facts": [{"ev": "e1", "fact": "stage check"}],
            "duties": [dict(gap)],
        }
        tp.finish(turn5, self._ctx(session="cascade"))
        self.assertTrue(turn5["next_step"].startswith("close duty unsealed:"), turn5["next_step"])
        self.assertIn('"ref":"t99u"', turn5["next_step"])
        self.assertIn("unsealed_gap_nothing", turn5["next_step"])
        self.assertIn("(hanging 5 turns)", turn5["next_step"])

        # Turn 6: Agent closes unsealed_gap -> next_step becomes "answer"; counter resets for future gaps.
        turn6 = {
            "verdict": "pass",
            "facts": [{"ev": "e6", "fact": "status check passed"}],
            "duties": [dict(gap)],
        }
        tp.finish(turn6, self._ctx(session="cascade", duty="unsealed_gap_nothing", duty_reason="backfilled"))
        self.assertEqual(turn6["next_step"], "answer")

        # Turn 7: A brand-new unsealed_gap starts cleanly at hanging 1 turn.
        turn7 = {
            "verdict": "pass",
            "facts": [{"ev": "e1", "fact": "stage check"}],
            "duties": [{"id": "unsealed_gap", "kind": "unsealed_gap", "n": 1, "refs": ["t105u (missing_seal)"], "do": "unsealed"}],
        }
        tp.finish(turn7, self._ctx(session="cascade"))
        self.assertIn("(hanging 1 turn)", turn7["next_step"])
        self.assertIn('"ref":"t105u"', turn7["next_step"])

    def test_profile_subtypes_and_rest_top_level_profile_duties(self):
        conflict = {
            "verdict": "pass",
            "facts": [{"ev": "e1", "fact": "rule row"}],
            "profile_duties": [
                {"id": "pd_conf", "kind": "profile_conflict", "ids": ["prof:p_11", "prof:p_22"], "do": "supersede one row"}
            ],
            "duties": [],
        }
        tp.finish(conflict, self._ctx(session="prof-rest"))
        self.assertTrue(conflict["next_step"].startswith("close duty profile:"))
        self.assertIn('"op":"supersede"', conflict["next_step"])
        self.assertIn("prof:p_11", conflict["next_step"])
        self.assertIn("pd_conf", conflict["next_step"])
        self.assertIn("(hanging 1 turn)", conflict["next_step"])
        # No extra fields added to profile_duties (no growth of other sections).
        self.assertNotIn("close", conflict["profile_duties"][0])

        unconf = tp.next_step_for({
            "facts": [{"ev": "e1", "fact": "ok"}],
            "duties": [{"id": "pd_unc", "kind": "profile_unconfirmed", "ids": ["prof:p_99"], "do": "confirm or retract"}],
        })
        self.assertTrue(unconf.startswith("close duty profile:"))
        self.assertIn('"op":"confirm"', unconf)
        self.assertIn("prof:p_99", unconf)
        self.assertIn("pd_unc", unconf)

    def test_soft_textbook_rules_and_nudge_do_not_trigger_duty_step(self):
        resp = {
            "verdict": "pass",
            "facts": [{"ev": "e1", "fact": "status normal fact"}],
            "duties": [
                {"id": "duty_rules", "severity": "critical", "rules": ["RULE L2: after ~10 L1 send l2_summary", "duty_rules_unchanged 1234abcd"]},
                "• CUBE NUDGE: 25 turns since your last cube/cube_nothing. Reminder only.",
                {"id": "duties_more", "do": "+1 more"},
            ],
        }
        tp.finish(resp, self._ctx(session="quiet"))
        self.assertEqual(resp["next_step"], "answer")

    def test_attach_gloss_does_not_glue_onto_urgent_duty_and_formats_single_action(self):
        urgent = {
            "verdict": "pass",
            "facts": [{"ev": "e1", "fact": "fact"}],
            "duties": [{"id": "unsealed_gap", "kind": "unsealed_gap", "refs": ["t5u (missing_seal)"], "do": "unsealed"}],
            "next_step": 'close duty unsealed: call turn(recap=[{"ref":"t5u","user":"<msg>","answer":"<sent reply>"}]) or turn(duty="unsealed_gap_nothing", duty_reason="<why>") (hanging 3 turns)',
        }
        fd, gpath = tempfile.mkstemp(suffix=".db")
        os.close(fd)
        try:
            tc.attach_gloss(urgent, {"stat": "missed", "duty": True, "summary_missing": True}, agent="ag1", path=gpath)
            self.assertTrue(urgent["next_step"].startswith("close duty unsealed:"))
            self.assertNotIn("search_as_missing", urgent["next_step"])
            self.assertNotIn("draft_summary_missing", urgent["next_step"])

            only_gloss = {"verdict": "pass", "facts": [{"ev": "e1", "fact": "fact"}], "duties": [], "next_step": "answer"}
            tc.attach_gloss(only_gloss, {"stat": "missed", "duty": True, "summary_missing": True}, agent="ag1", path=gpath)
            # search_as (35) > draft_summary (30), and missed was bumped twice on ag1 -> hanging 2 turns!
            self.assertTrue(only_gloss["next_step"].startswith("close duty search_as:"), only_gloss["next_step"])
            self.assertIn("(hanging 2 turns)", only_gloss["next_step"])
            self.assertNotIn("draft_summary", only_gloss["next_step"])
        finally:
            if os.path.exists(gpath):
                os.remove(gpath)

    def test_l1_diet_ids_marks_and_close_semantics_preserved(self):
        ids = "remember_1," + ("remember_2," * 30) + "remember_3"
        resp = {
            "mode": "answer",
            "verdict": "pass",
            "facts": [{"ev": "remember_1", "fact": ">>> keep this critical mark\nstatus checked"}],
            "summary_due": {"l1": "due", "l1_pending": 22, "l1_source_event_ids": ids},
        }
        bad_draft = "remember_1 stages done without the mark " + ("x" * 30)
        tp.finish(
            resp,
            self._ctx(session="l1-check", message="where is the critical mark status", l1_summary=bad_draft, source_event_ids=ids),
        )
        self.assertTrue(resp["next_step"].startswith("close duty l1:"))
        self.assertIn("summary_build", resp["next_step"])
        self.assertIn(">>>", resp["next_step"])
        self.assertIn("see summary_due.l1_source_event_ids", resp["next_step"])
        self.assertNotIn(ids, resp["next_step"])
        self.assertIn("(hanging 1 turn)", resp["next_step"])

        # A passing summary_build draft check without l1_ok/l1_action/l1_edit keeps summary_due open (C11).
        good_resp = {
            "mode": "answer",
            "verdict": "pass",
            "facts": [{"ev": "remember_1", "fact": "a fact"}],
            "summary_due": {"l1": "due", "l1_source_event_ids": ids},
        }
        good_draft = "stages done. the summary names the work. " + ("x" * 20)
        tp.finish(
            good_resp,
            {"db": "", "user": "u", "session": "s", "message": "status", "l1_summary": good_draft, "source_event_ids": ids, "seen_fact_ids": [], "recent_ids": []},
        )
        self.assertTrue(good_resp["summary_build"]["ok"])
        self.assertTrue(good_resp["next_step"].startswith("close duty l1:"))
        self.assertIn("see summary_due.l1_source_event_ids", good_resp["next_step"])
        self.assertNotIn(ids, good_resp["next_step"])

    def test_secrets_never_exposed_and_seal_first_pin_last_kept(self):
        secret_tok = "sk-proj_SuperSecretTokenValue123456789"
        custom_sec = "MyVaultPhrase99"
        resp = {
            "compact": True,
            "verdict": "pass",
            "seal": "🔐 SKV | #7·abcd | [READ ✓]",
            "facts": [],
            "duties": [],
            "constitution": {"v": 24, "rule": "keep"},
        }
        tp.finish(resp, self._ctx(session="sec", message="check key " + secret_tok + " and " + custom_sec, sensitive=custom_sec))
        self.assertNotIn(secret_tok, resp["next_step"])
        self.assertNotIn(custom_sec, resp["next_step"])
        self.assertIn("[SECRET]", resp["next_step"])
        ordered = tp.seal_first(resp)
        keys = list(ordered.keys())
        self.assertEqual(keys[0], "seal")
        self.assertEqual(keys[-1], "next_step")

        # Also verify MCP _t84_pack keeps seal first and next_step last even when SKV_CTX_V2 attaches ctx.
        os.environ["SKV_CTX_V2"] = "1"
        os.environ["SKV_TURN_PACK_DB"] = self.db
        track = mcp_skv._tr()
        old_me = track.get("me")
        old_compact = mcp_skv.COMPACT_DB
        track["me"] = "step-next-fixture"
        mcp_skv.COMPACT_DB = self.db
        try:
            packed = json.loads(
                mcp_skv._t84_pack(
                    json.dumps({
                        "verdict": "pass",
                        "compact": True,
                        "seal": "🔐 SKV | #8·abcd | [READ ✓]",
                        "facts": [{"ev": "e1", "fact": "status stored row", "score": 0.5}],
                        "summary_due": {"l2": "L2 due", "l2_pending": 10},
                    }),
                    "status",
                    "mcp-pack",
                    "",
                    "",
                    "",
                    "",
                    False,
                    "",
                    "",
                    "",
                )
            )
            pkeys = list(packed.keys())
            self.assertEqual(pkeys[0], "seal")
            self.assertEqual(pkeys[-1], "next_step")
            self.assertEqual(packed["duty_now"]["kind"], "l2")
            self.assertEqual(packed["duty_now"]["reminded"], 1)
            self.assertEqual(packed["next_step"], packed["duty_now"]["do"])
            self.assertIn("l2_edit", packed["next_step"])
        finally:
            mcp_skv.COMPACT_DB = old_compact
            if old_me is None:
                track.pop("me", None)
            else:
                track["me"] = old_me
            os.environ.pop("SKV_CTX_V2", None)
            os.environ.pop("SKV_TURN_PACK_DB", None)

    def test_backward_compat_closed_duty_danger_and_missed_turns(self):
        cube = tp.next_step_for({"duties": ["CUBE DUTY publish the cube"], "facts": [1]})
        self.assertTrue(cube.startswith("close duty cube:"))
        self.assertIn("cube_nothing", cube)
        self.assertIn("(hanging 1 turn)", cube)

        other = tp.next_step_for({"duties": [{"id": "d0"}], "facts": [1]})
        self.assertEqual(other, "answer")

        after = tp.next_step_for(
            {"duties": ["CUBE DUTY publish", "L1: write l1_summary"], "facts": [1]},
            closed_duty={"cube": True},
        )
        self.assertTrue(after.startswith("close duty l1:"))
        self.assertIn("l1_summary", after)

        voted = tp.next_step_for(
            {"duties": ["vote: cube_vote or vote_nothing"], "facts": [1]},
            closed_duty={"vote": True},
        )
        self.assertEqual(voted, "answer")

        missed = tp.next_step_for({
            "duties": [{"id": "missed_turns", "kind": "missed_turns", "refs": "t20u..t22u", "do": "missed_turns"}],
            "facts": [1],
        }, open_counts={"missed": 4})
        self.assertTrue(missed.startswith("close duty missed:"))
        self.assertIn("t20u..t22u", missed)
        self.assertIn("(hanging 4 turns)", missed)

        danger = {"verdict": "pass", "facts": [{"ev": "e1", "fact": "x"}], "summary_due": {"l2": "L2 due", "l2_pending": 10}}
        tp.finish(danger, self._ctx(session="danger", message="rm -rf /"))
        self.assertIn("danger", danger)
        self.assertNotIn("close duty l2", danger["next_step"])
        self.assertEqual(list(danger.keys())[-1], "next_step")


if __name__ == "__main__":
    unittest.main()
