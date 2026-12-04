"""GB-33: per-event vectors (evec), short/pointer trigger, flags default off."""
import os, sys, tempfile, unittest
import numpy as np
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))


class EvecTest(unittest.TestCase):
    def test_maxpool_and_merge(self):
        from app import evec
        d = tempfile.mkdtemp()
        evec.DIR = d
        M = np.array([[1, 0, 0], [0, 1, 0], [0, 0, 1], [0.6, 0.8, 0]], dtype=np.float16)
        np.savez(os.path.join(d, "acct.npz"), ids=np.array(["u::a", "u::b"], dtype=object), M=M, own=np.array([0, 0, 1, 1], dtype=np.int32))
        hits = evec.search("acct", np.array([0, 1, 0], dtype=np.float32), k=2)
        self.assertEqual(hits[0][0], "u::a")            # a's 2nd vector is an exact match (max-pool)
        self.assertAlmostEqual(hits[0][1], 1.0, places=2)
        self.assertAlmostEqual(hits[1][1], 0.8, places=2)
        m = evec.merge(hits, [("u::a", 0.1), ("u::new", 0.9)], "acct", 5)
        self.assertEqual([e for e, _ in m], ["u::a", "u::new", "u::b"])   # hnsw only adds events the matrix lacks

    def test_parts(self):
        from app import evec
        p = evec.parts("Q: вопрос пользователя\nA: " + "ответ " * 300)
        self.assertEqual(p[0], "вопрос пользователя")
        self.assertEqual(len(p), 4)
        self.assertEqual(evec.parts("просто текст"), ["просто текст"])

    def test_flag_off_by_default(self):
        from app import evec
        os.environ.pop("SKV_EVEC", None)
        self.assertFalse(evec.enabled())


class AssemblerTest(unittest.TestCase):
    def test_trigger(self):
        from app.context_assembler import is_short_pointer
        self.assertTrue(is_short_pointer("ну что там?"))
        self.assertTrue(is_short_pointer("не хватает лимита"))
        self.assertTrue(is_short_pointer("а почему его не находило в поиске по памяти?"))
        self.assertFalse(is_short_pointer("какая модель у Gemini CLI на сервере сейчас стоит"))

    def test_switch_default_old(self):
        from app import context_assembler as CA
        os.environ.pop("SKV_ASSEMBLER", None)
        self.assertEqual(CA.mode(), "old")
        self.assertEqual(CA.sa_nudge("ну что там?", ""), "")       # old -> no nudge
        os.environ["SKV_ASSEMBLER"] = "new"
        try:
            self.assertIn("search_as", CA.sa_nudge("ну что там?", ""))
            self.assertEqual(CA.sa_nudge("ну что там?", "статус GB-33"), "")
        finally:
            os.environ.pop("SKV_ASSEMBLER", None)

    def test_rrf_weights(self):
        from app.context_assembler import rrf
        out = rrf([(1.2, [("w", 1)]), (1.0, [("v", 1)])])
        self.assertEqual(out[0][0], "w")                            # words 1.2 above vectors 1.0 at equal rank
        self.assertAlmostEqual(out[0][1], 1.2 / 61)


if __name__ == "__main__":
    unittest.main()
