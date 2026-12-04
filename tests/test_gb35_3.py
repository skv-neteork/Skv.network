import unittest
import sys
import os
import contextvars

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))
sys.path.insert(0, os.environ.get("ROOT", "/app"))


class TestServerL1RecapFix(unittest.TestCase):
    def test_covered_with_recap(self):
        from app.turn_pack import covered_with_recap

        param_ids = ["e1", "acc::e2"]
        recap_ids = ["e2", "acc::e3"]
        merged = covered_with_recap(param_ids, recap_ids)
        norm_merged = {str(x).split("::")[-1] for x in merged}
        self.assertEqual(norm_merged, {"e1", "e2", "e3"})

    def test_summary_check_with_covered_ids(self):
        from app.t89_rules import summary_check

        draft = "Summary draft text covering the required elements and meeting minimum length standards."
        source_ids = ["e1", "e2"]
        covered_ids = ["acc::e1", "e2"]
        res = summary_check(1, draft, source_ids=source_ids, covered_ids=covered_ids)
        self.assertTrue(res["ok"])
        self.assertEqual(res["missing"], [])

    def test_contextvar_recap_passing(self):
        current_recap_var = contextvars.ContextVar("current_recap_var", default=[])
        token = current_recap_var.set(["rec1", "rec2"])
        self.assertEqual(current_recap_var.get(), ["rec1", "rec2"])
        current_recap_var.reset(token)
        from app.rest_turn import RECAP_EVENT_IDS, current_recap_event_ids
        tok = RECAP_EVENT_IDS.set(["user::rec1", "rec2"])
        try:
            self.assertEqual(current_recap_event_ids(), ["user::rec1", "rec2"])
        finally:
            RECAP_EVENT_IDS.reset(tok)

    def test_l1_required_excludes_current_recap(self):
        from app.turn_pack import l1_ids_without_recap, _exclude_current_recap

        kept = l1_ids_without_recap("e1,acc::e2,e3", ["e2", "acc::e3"])
        self.assertEqual(set(x for x in kept.split(",") if x), {"e1"})
        resp = {
            "facts": [],
            "summary_due": {"l1": "due", "l1_source_event_ids": "e1,e2,e3"},
            "recap_event_ids": ["acc::e2", "e3"],
            "duties": [{"id": "l1_overdue", "source_event_ids": ["e1", "user::e2"]}],
        }
        _exclude_current_recap(resp)
        self.assertEqual(resp["summary_due"]["l1_source_event_ids"], "e1")
        self.assertEqual(resp["duties"][0]["source_event_ids"], ["e1"])


if __name__ == "__main__":
    unittest.main()
