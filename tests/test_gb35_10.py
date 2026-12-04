import os
import unittest
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))


class TestSKVWhenWindow(unittest.TestCase):
    def setUp(self):
        self._old = os.environ.get("SKV_WHEN")
        os.environ.pop("SKV_WHEN", None)

    def tearDown(self):
        if self._old is None:
            os.environ.pop("SKV_WHEN", None)
        else:
            os.environ["SKV_WHEN"] = self._old

    def test_resolve_window_opt_out(self):
        from app.turn_pack import date_window, resolve_window

        msg = "например, слово вчера в примере"
        self.assertIsNotNone(date_window(msg))
        w, source = resolve_window(msg, "-")
        self.assertIsNone(w)
        self.assertEqual(source, "opt_out")

    def test_resolve_window_agent_explicit(self):
        from app.turn_pack import resolve_window

        w, source = resolve_window("hello", {"since": "2026-06-01", "until": "2026-06-05"})
        self.assertEqual(source, "agent")
        self.assertEqual(w["since"], "2026-06-01")
        self.assertEqual(w["until"], "2026-06-05")

    def test_resolve_window_invalid_ignored(self):
        from app.turn_pack import resolve_window

        w, source = resolve_window("вчера был день", "invalid")
        self.assertEqual(source, "guess")
        self.assertIsNotNone(w)
        self.assertTrue(resolve_window.last_warning)

    def test_flag_off_keeps_word_guess(self):
        os.environ["SKV_WHEN"] = "0"
        from app.turn_pack import date_window, window_for_turn

        guessed = date_window("вчера был день")
        self.assertIsNotNone(guessed)
        w, source = window_for_turn("вчера был день", "-")
        self.assertEqual(source, "")
        self.assertEqual(w["since"], guessed["since"])

    def test_flag_on_opt_out_overrides_guess(self):
        os.environ["SKV_WHEN"] = "1"
        from app.turn_pack import resolve_window, select_facts

        guessed, gsrc = resolve_window("вчера был день", None)
        self.assertEqual(gsrc, "guess")
        facts = [
            {"ev": "inwin", "fact": "boats and sails cross the ocean", "time": guessed["since"]},
            {"ev": "out", "fact": "boats and sails cross the ocean", "time": "2020-01-01"},
        ]
        kept = [f["ev"] for f in select_facts(facts, message="вчера был день")]
        self.assertIn("inwin", kept)
        self.assertNotIn("out", kept)
        opted = [f["ev"] for f in select_facts(facts, message="вчера был день", when="-")]
        self.assertNotIn("inwin", opted)
        self.assertNotIn("out", opted)

    def test_protocol_mentions_when(self):
        from app.skv_protocol import AGENT_PROMPT

        self.assertIn('when="-"', AGENT_PROMPT)
        self.assertIn("since,until", AGENT_PROMPT.replace(" ", ""))


if __name__ == "__main__":
    unittest.main()
