import unittest

from app import board


class TestT86bReviewFixes(unittest.TestCase):
    def test_note_tokens_does_not_raise(self):
        toks = board._note_tokens("надо сделать проект skv board заметка the and")
        self.assertIn("проект", toks)
        self.assertNotIn("the", toks)
        self.assertNotIn("надо", toks)

    def test_empty_note_is_noop_for_any_source(self):
        for src in ("", "external_widget", "hook", "ext"):
            self.assertEqual(board.coerce_note("", src), "-")
            self.assertEqual(board.coerce_note("   ", src), "-")
            self.assertEqual(board.coerce_note(None, src), "-")
            self.assertEqual(board.parse_note(board.coerce_note("", src))["op"], "noop")
        self.assertEqual(board.parse_note("ok")["op"], "boiler")
        self.assertEqual(board.parse_note("x")["op"], "short")

    def test_compact_signatures(self):
        import inspect
        self.assertIn("compact", inspect.signature(board.folder_view).parameters)
        self.assertIn("compact", inspect.signature(board.slice_for).parameters)
        self.assertIn("compact", inspect.signature(board.paint_turn).parameters)


if __name__ == "__main__":
    unittest.main()
