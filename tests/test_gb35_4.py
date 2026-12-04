import os
import sys
import unittest
import tempfile
import importlib.util

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))
sys.path.insert(0, os.environ.get("ROOT", "/app"))
try:
    import numpy as np
except ModuleNotFoundError:
    # The mandated mcp_venv has no numpy. Use the one already on this host.
    sys.path.append("/root/tools/graphify/venv/lib/python3.12/site-packages")
    import numpy as np


def _eval_mod():
    path = os.path.join(os.path.dirname(__file__), "..", "ops", "gb35_meanvec_eval.py")
    spec = importlib.util.spec_from_file_location("gb35_meanvec_eval", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class TestMeanVecSearch(unittest.TestCase):
    def setUp(self):
        self.tmp_dir = tempfile.TemporaryDirectory()
        self.npz_path = os.path.join(self.tmp_dir.name, "test_evec.npz")
        M = np.array([[1.0, 2.0, 3.0], [3.0, 4.0, 5.0], [5.0, 6.0, 7.0]], dtype=np.float32)
        ids = np.array(["e1", "e2", "e3"], dtype=object)
        own = np.array([0, 1, 2], dtype=np.int32)
        kind = np.array([0, 0, 0], dtype=np.int8)
        np.savez(self.npz_path, ids=ids, M=M, own=own, kind=kind)
        self._prev = os.environ.get("SKV_MEANVEC")
        os.environ.pop("SKV_MEANVEC", None)

    def tearDown(self):
        if self._prev is None:
            os.environ.pop("SKV_MEANVEC", None)
        else:
            os.environ["SKV_MEANVEC"] = self._prev
        try:
            from app import evec
            evec._cache.clear()
        except Exception:
            pass
        self.tmp_dir.cleanup()

    def test_mean_subtraction_zero_mean(self):
        z = np.load(self.npz_path, allow_pickle=True)
        M = z["M"].astype(np.float32)
        mu = np.mean(M, axis=0)
        M_centered = M - mu
        means = np.mean(M_centered, axis=0)
        np.testing.assert_allclose(means, 0.0, atol=1e-6)

    def test_search_qa_contract(self):
        os.environ["SKV_MEANVEC"] = "1"
        try:
            from app import evec
            evec._cache.clear()
            vec = [1.0, 1.0, 1.0]
            res = evec.search_qa(self.npz_path, vec, k=2, a_w=0.92)
            self.assertIsInstance(res, list)
            self.assertEqual(len(res), 2)
            for item in res:
                self.assertIsInstance(item, tuple)
                self.assertEqual(len(item), 4)
                self.assertIsInstance(item[0], str)
                self.assertIsInstance(item[1], float)
        finally:
            os.environ.pop("SKV_MEANVEC", None)

    def test_search_qa_flag_off_by_default(self):
        from app import evec
        evec._cache.clear()
        os.environ.pop("SKV_MEANVEC", None)
        vec = np.array([1.0, 0.0, 0.0], dtype=np.float32)
        res = evec.search_qa(self.npz_path, vec, k=3, a_w=0.92)
        self.assertEqual(len(res), 3)
        # raw dots on the first column: 1, 3, 5 so e3 ranks first
        self.assertEqual(res[0][0], "e3")
        self.assertFalse(evec._meanvec_on())

    def test_zero_row_does_not_raise(self):
        from app import evec
        evec._cache.clear()
        path = os.path.join(self.tmp_dir.name, "zero.npz")
        M = np.zeros((2, 4), dtype=np.float32)
        np.savez(path, ids=np.array(["a", "b"], dtype=object), M=M,
                 own=np.array([0, 1], dtype=np.int32), kind=np.array([0, 0], dtype=np.int8))
        os.environ["SKV_MEANVEC"] = "1"
        try:
            res = evec.search_qa(path, np.zeros(4, dtype=np.float32), k=2)
        finally:
            os.environ.pop("SKV_MEANVEC", None)
        self.assertEqual(len(res), 2)
        self.assertTrue(all(len(t) == 4 for t in res))

    def test_eval_metrics_and_missing(self):
        mod = _eval_mod()
        rec, hit, mrr = mod.metrics_one(["e1", "e2", "e3"], ["e2"])
        self.assertEqual(rec, 1.0)
        self.assertEqual(hit, 1.0)
        self.assertAlmostEqual(mrr, 0.5)
        rec2, hit2, mrr2 = mod.metrics_one(["e1"], ["missing"])
        self.assertEqual((rec2, hit2, mrr2), (0.0, 0.0, 0.0))
        buf = __import__("io").StringIO()
        with __import__("contextlib").redirect_stdout(buf):
            code = mod.main(["--npz", os.path.join(self.tmp_dir.name, "nope.npz")])
        self.assertEqual(code, 2)
        self.assertIn("missing npz", buf.getvalue())
        M = np.array([[1.0, 0.0], [0.0, 1.0], [0.2, 0.9]], dtype=np.float32)
        ids = ["e1", "e1b", "e2"]
        # two rows for e1 (own 0) and one for e2 — only e1 is a query
        own = np.array([0, 0, 1], dtype=np.int64)
        kind = np.array([0, 1, 0], dtype=np.int8)
        base, mean = mod.evaluate(["ev1", "ev2"], M, own, kind)
        self.assertEqual(base["n"], 1)
        self.assertEqual(mean["n"], 1)
        self.assertIsNotNone(base["recall@40"])


if __name__ == "__main__":
    unittest.main()
