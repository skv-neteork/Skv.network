"""Reminded reset, used_ids links, and context-only note/profile."""
import os
import sqlite3
import tempfile
import unittest

from app import duty_now as D


def _unsealed(saved=True):
    return {
        "saved": saved,
        "facts": [{"fact": "harbor"}],
        "duties": [{"id": "unsealed_gap", "do": "send recap or duty=unsealed_gap_nothing", "n": 1}],
    }


class RemindedResetTests(unittest.TestCase):
    def test_close_zeros_reminded_and_one_new_gap_does_not_gate(self):
        state = {"miss": {}, "turn": 0, "urgent_turn": 0}
        for _ in range(D.GATE_AT):
            out = D.apply(_unsealed(), {"state": state, "message": "continue"})
        self.assertEqual(out.get("context_gate"), "GATED")
        self.assertGreaterEqual(int(out["duty_now"]["reminded"]), D.GATE_AT)

        tok = D.set_request(duty="unsealed_gap_nothing")
        try:
            closed = D.apply(_unsealed(), {"state": state, "message": "close the gap"})
        finally:
            D.reset_request(tok)
        self.assertEqual(int(state["miss"].get("unsealed") or 0), 0)
        self.assertNotEqual(closed.get("context_gate"), "GATED")

        again = D.apply(_unsealed(), {"state": state, "message": "one new gap"})
        self.assertNotEqual(again.get("context_gate"), "GATED")
        self.assertEqual(int(again["duty_now"]["reminded"]), 1)

        state["miss"]["unsealed"] = D.GATE_AT
        tok = D.set_request(recap=[{"ref": "t1u", "user": "where", "answer": "east"}])
        try:
            recapped = D.apply(_unsealed(), {"state": state, "message": "recap"})
        finally:
            D.reset_request(tok)
        self.assertEqual(int(state["miss"].get("unsealed") or 0), 0)
        self.assertNotEqual(recapped.get("context_gate"), "GATED")
        nxt = D.apply(_unsealed(), {"state": state, "message": "again"})
        self.assertEqual(int(nxt["duty_now"]["reminded"]), 1)
        self.assertNotEqual(nxt.get("context_gate"), "GATED")


class UsedIdsTests(unittest.TestCase):
    def test_compact_used_ids_land_in_log_and_links(self):
        from app.used_ev import note_turn_usage
        tmp = tempfile.mkdtemp()
        path = os.path.join(tmp, "used_ev.db")
        old = os.environ.get("SKV_USED_EV_DB")
        os.environ["SKV_USED_EV_DB"] = path
        try:
            note_turn_usage("sess", "turn-1", "", [
                "  [m1 ev:remember_a] harbor",
                "  [m2 ev:remember_b] dock",
            ])
            note_turn_usage("sess", "turn-2", "m1", [])
            note_turn_usage("sess", "turn-3", "m2", [])
            conn = sqlite3.connect(path)
            try:
                used_rows = conn.execute("SELECT turn_ref, used FROM used_ev_log").fetchall()
                links = conn.execute("SELECT src, dst, kind FROM event_links").fetchall()
            finally:
                conn.close()
        finally:
            if old is None:
                os.environ.pop("SKV_USED_EV_DB", None)
            else:
                os.environ["SKV_USED_EV_DB"] = old
        blob = " ".join(str(u or "") for _, u in used_rows)
        self.assertIn("remember_a", blob)
        self.assertIn("remember_b", blob)
        usage = [row for row in links if row[2] == "usage"]
        joined = " ".join("%s %s" % (a, b) for a, b, _k in usage)
        self.assertIn("remember_a", joined)
        self.assertIn("remember_b", joined)


class ContextOpsTests(unittest.TestCase):
    def test_note_done_without_draft_and_profile_dismiss_without_draft(self):
        import app.board as board
        import app.profile as profile
        import app.shelves as shelves

        tmp = tempfile.mkdtemp()
        old_base, old_shared = shelves.BASE_DIR, profile.SHARED_DB
        shelves.BASE_DIR = tmp
        profile.SHARED_DB = os.path.join(tmp, "flags.db")
        try:
            added = board.act("ergo", "", "add", "harbor chart work", "task", "Harbor chart")
            item_id = added["id"]
            note = "done %s: harbor is charted" % item_id
            blocked = board.gate_note("ergo", note, saving=False, user_message="close it", session_id="s")
            self.assertIsNone(blocked)
            painted = board.paint_turn(
                {"mode": "context", "compact": True, "facts": [{"fact": "harbor"}]},
                "ergo", note=note, user_message="close it", session_id="s", draft="", answer="",
            )
            self.assertNotEqual(painted.get("verdict"), "revise")
            self.assertFalse(painted.get("board_note_blocked"))
            conn = shelves.connect("ergo")
            try:
                status = conn.execute(
                    "SELECT status FROM board_items WHERE item_id=?", (item_id,)
                ).fetchone()[0]
            finally:
                conn.close()
            self.assertEqual(status, "done")

            profile.set_flag("ergo", True)
            c = profile._db("ergo")
            try:
                c.execute(
                    "INSERT INTO profile_duties (id, kind, status, ref_ids, opened_turn) VALUES (?,?,?,?,?)",
                    ("pd_ergo", "profile_candidate", "open", "[]", 1),
                )
                c.commit()
            finally:
                c.close()
            ops = [{"op": "dismiss", "duty_id": "pd_ergo", "reason": "one-off request, not a rule"}]
            pc = profile.precheck("ergo", profile=ops, has_l2=False)
            self.assertFalse(pc.get("errors"), pc.get("errors"))
            body = profile.apply("ergo", "", "", "", ops, None, False, author="agent")
            self.assertFalse(body.get("profile_errors"), body.get("profile_errors"))
            self.assertTrue(body.get("profile_applied"))
            src = open(os.path.join(os.path.dirname(__file__), "..", "src", "app", "rest_turn.py"), encoding="utf-8").read()
            mcp = open(os.path.join(os.path.dirname(__file__), "..", "mcp", "mcp_skv.py"), encoding="utf-8").read()
            self.assertIn("_fold_context_profile", src)
            self.assertIn("_fold_context_profile", mcp)
            c = profile._db("ergo")
            try:
                duty_status = c.execute(
                    "SELECT status FROM profile_duties WHERE id='pd_ergo'"
                ).fetchone()[0]
            finally:
                c.close()
            self.assertEqual(duty_status, "resolved")
        finally:
            shelves.BASE_DIR = old_base
            profile.SHARED_DB = old_shared


if __name__ == "__main__":
    unittest.main()
