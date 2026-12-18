"""OOM_ONE_EMBEDDER: MCP must not load FastEmbed; API keeps the one local model."""
import json
import os
import sys
import unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "mcp"))


class TestNoLocalEmbedder(unittest.TestCase):
    def setUp(self):
        self._old = os.environ.get("SKV_NO_LOCAL_EMBEDDER")
        os.environ["SKV_NO_LOCAL_EMBEDDER"] = "1"

    def tearDown(self):
        if self._old is None:
            os.environ.pop("SKV_NO_LOCAL_EMBEDDER", None)
        else:
            os.environ["SKV_NO_LOCAL_EMBEDDER"] = self._old

    def test_get_model_raises_without_fastembed(self):
        from app import semantic as S
        S._models.clear()
        with mock.patch.dict(sys.modules, {"fastembed": None}):
            with self.assertRaises(S.LocalEmbedderDisabled):
                S.get_model("mml12")

    def test_embed_http_proxy_and_fail_soft(self):
        from app import semantic as S
        vec = [[0.1] * 4]
        payload = json.dumps({"vectors": vec}).encode()

        class _Resp:
            def __enter__(self):
                return self
            def __exit__(self, *a):
                return False
            def read(self):
                return payload

        with mock.patch("urllib.request.urlopen", return_value=_Resp()):
            out = S.embed(["hello"], tag="mml12")
        self.assertEqual(out.shape[0], 1)

        with mock.patch("urllib.request.urlopen", side_effect=OSError("down")):
            with self.assertRaises(S.LocalEmbedderDisabled):
                S.embed(["hello"], tag="mml12")

    def test_mcp_sets_guard_and_skips_fastembed_import(self):
        os.environ.pop("SKV_NO_LOCAL_EMBEDDER", None)
        import importlib
        if "mcp_skv" in sys.modules:
            del sys.modules["mcp_skv"]
        import mcp_skv
        importlib.reload(mcp_skv)
        self.assertEqual(os.environ.get("SKV_NO_LOCAL_EMBEDDER"), "1")
        with open(mcp_skv.__file__, encoding="utf-8") as fh:
            src = fh.read()
        self.assertNotIn("from fastembed", src)
        self.assertNotIn("TextEmbedding", src)
        self.assertNotIn("from app.semantic", src)
        self.assertIn("SKV_NO_LOCAL_EMBEDDER", src)


if __name__ == "__main__":
    unittest.main()
