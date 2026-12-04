"""GB-36 C6: one duty_rules sentence per turn response.

The full MCP list used to keep the L1 ask twice (l1_overdue and the raw
summary_due object) and a diet string of the same rule next to the
duty_rules object. finish keeps the object and the summary_due field.
No network and no live database.
"""
import os
import sys
import tempfile
import unittest
from datetime import date

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

from app import turn_pack as tp


RULE = (
    "MANDATORY: profile reminded 4 times without action, do it now: "
    "write the user's lasting rule in this same turn C6."
)
ASK = "L1 OVERDUE marker C6 uncovered turns need a summary"
SECOND = "SECOND DUTY C6 confirm the row"
TODAY = date(2026, 12, 5)


def _count(resp, needle):
    found = []

    def walk(o):
        if isinstance(o, dict):
            for v in o.values():
                walk(v)
        elif isinstance(o, list):
            for v in o:
                walk(v)
        elif isinstance(o, str):
            found.append(o.count(needle))

    walk(resp)
    return sum(found)


def _finish(resp):
    fd, path = tempfile.mkstemp(suffix=".db")
    os.close(fd)
    try:
        tp.finish(resp, {
            "db": path, "user": "u", "session": "c6", "message": "status",
            "recent_ids": [], "seen_fact_ids": [], "commits": [], "today": TODAY,
        })
    finally:
        os.remove(path)
    return resp


class TestGb36DutyRulesOnce(unittest.TestCase):
    def test_rule_text_once_when_layers_repeat_it(self):
        resp = _finish({
            "verdict": "pass",
            "facts": [],
            "duties": [
                {"id": "l1_overdue", "kind": "summary", "do": ASK, "source_event_ids": "e1"},
                {"l1": ASK, "l1_pending": 33, "l1_source_event_ids": "e1"},
                RULE,
                {"id": "duty_rules", "severity": "critical", "rules": [RULE, RULE]},
            ],
        })
        self.assertEqual(_count(resp, "same turn C6"), 1)
        self.assertEqual(_count(resp, "marker C6"), 1)
        rules = [d for d in resp["duties"] if isinstance(d, dict) and d.get("id") == "duty_rules"]
        self.assertEqual(len(rules), 1)
        self.assertEqual(rules[0]["rules"], [RULE])
        self.assertEqual(resp["summary_due"]["l1"], ASK)
        self.assertFalse(any(isinstance(d, dict) and d.get("id") == "l1_overdue" for d in resp["duties"]))
        self.assertNotIn("duty_rules", {k for k in resp if k != "duties"})

    def test_no_duties_adds_no_rule_field(self):
        resp = _finish({"verdict": "pass", "facts": [], "duties": []})
        self.assertEqual(_count(resp, "same turn C6"), 0)
        self.assertEqual(_count(resp, "marker C6"), 0)
        self.assertNotIn("duty_rules", resp)
        self.assertEqual(resp.get("duties"), [])

    def test_second_duty_stays(self):
        resp = _finish({
            "verdict": "pass",
            "facts": [],
            "duties": [
                {"id": "duty_rules", "severity": "critical", "rules": [RULE]},
                {"id": "pd_second", "kind": "profile_unconfirmed", "do": SECOND},
            ],
        })
        self.assertEqual(_count(resp, "same turn C6"), 1)
        self.assertEqual(_count(resp, "SECOND DUTY C6"), 1)
        ids = [d.get("id") for d in resp["duties"] if isinstance(d, dict)]
        self.assertIn("duty_rules", ids)
        self.assertIn("pd_second", ids)

    def test_shrunk_summary_object_drops_when_field_is_set(self):
        full_ids = "e1," + ("x" * 400)
        resp = _finish({
            "verdict": "pass",
            "facts": [],
            "summary_due": {
                "l1": ASK, "l1_pending": 31,
                "l1_source_event_ids": full_ids, "l2": "L2 line",
            },
            "duties": [
                {"id": "gap_check", "do": "gap"},
                {
                    "l1": ASK, "l1_pending": 31,
                    "l1_source_event_ids": full_ids[:80] + "…(trimmed)",
                    "l2": "L2 line",
                },
                {"id": "duty_rules", "severity": "critical", "rules": [RULE]},
            ],
        })
        self.assertEqual(_count(resp, "marker C6"), 1)
        self.assertEqual(_count(resp, "same turn C6"), 1)
        self.assertEqual(resp["summary_due"]["l1_source_event_ids"], full_ids)
        self.assertFalse(any(
            isinstance(d, dict) and not d.get("id") and "l1" in d
            for d in resp["duties"]
        ))
        ids = [d.get("id") for d in resp["duties"] if isinstance(d, dict)]
        self.assertIn("gap_check", ids)
        self.assertIn("duty_rules", ids)


if __name__ == "__main__":
    unittest.main()
