"""OOM_ONE_EMBEDDER: MCP must not load FastEmbed; API keeps the one local model."""
import asyncio
import json
import os
import sys
import unittest
from unittest import mock

import numpy as np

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
                S.get_model(S.active_tag())

    def test_empty_texts_returns_2d_without_network(self):
        from app import semantic as S
        with mock.patch("urllib.request.urlopen", side_effect=AssertionError("must not call HTTP on []")):
            out = S.embed([], tag=S.active_tag())
        self.assertEqual(out.ndim, 2)
        self.assertEqual(out.shape[0], 0)
        self.assertGreater(out.shape[1], 0)

    def test_embed_http_proxy_and_fail_soft(self):
        from app import semantic as S
        seen_urls = []
        seen_headers = []

        def _fake_urlopen(req, timeout=5):
            seen_urls.append(req.full_url)
            seen_headers.append(dict(req.header_items()))
            body = json.loads(req.data.decode("utf-8"))
            n = len(body["texts"])
            payload = json.dumps({"vectors": [[3.0, 4.0, 0.0, 0.0]] * n}).encode("utf-8")

            class _Resp:
                def __enter__(self):
                    return self

                def __exit__(self, *a):
                    return False

                def read(self):
                    return payload

            return _Resp()

        with mock.patch.dict(os.environ, {"SKV_API_BASE": "", "SKV_URL": "http://127.0.0.1:8000"}), \
             mock.patch("urllib.request.urlopen", side_effect=_fake_urlopen):
            out = S.embed(["t%d" % i for i in range(70)], tag=S.active_tag())

        self.assertEqual(out.shape, (70, 4))
        self.assertEqual(len(seen_urls), 2)
        self.assertTrue(all(u == "http://127.0.0.1:8000/api/v7/embed" for u in seen_urls))
        self.assertAlmostEqual(float(np.linalg.norm(out[0])), 1.0, places=5)
        joined = " ".join("%s:%s" % (k, v) for h in seen_headers for k, v in h.items())
        self.assertTrue("X-Skv-Internal-Embed" in joined or "x-skv-internal-embed" in joined.lower())

        with mock.patch("urllib.request.urlopen", side_effect=OSError("down")):
            with self.assertRaises(S.LocalEmbedderDisabled):
                S.embed(["hello"], tag=S.active_tag())

    def test_embed_endpoint_tag_whitelist_and_loopback_auth(self):
        path = os.path.join(os.path.dirname(__file__), "..", "src", "app", "routers", "v7_memory.py")
        with open(path, encoding="utf-8") as fh:
            src = fh.read()
        start = src.index("async def embed_texts")
        end = src.index("\n@router.post(\"/cache/clear\")")

        class HTTPException(Exception):
            def __init__(self, status_code=400, detail=""):
                self.status_code = status_code
                self.detail = detail
                super().__init__(detail)

        ns = {"HTTPException": HTTPException, "asyncio": asyncio, "_request_user": lambda req: None, "Request": object}
        exec(src[start:end], ns)
        fn = ns["embed_texts"]

        class _Client:
            def __init__(self, host):
                self.host = host

        class _Req:
            def __init__(self, host, headers, payload):
                self.client = _Client(host)
                self.headers = {k.lower(): v for k, v in headers.items()}
                self._payload = payload

            async def json(self):
                return self._payload

        from app import semantic as S
        fake_vecs = np.array([[1.0, 0.0]], dtype=np.float32)
        with mock.patch.object(S, "embed_local", return_value=fake_vecs):
            with self.assertRaises(HTTPException) as ctx401:
                asyncio.run(fn(_Req("127.0.0.1", {"x-forwarded-for": "1.2.3.4", "x-skv-internal-embed": "1"}, {"texts": ["hi"]})))
            self.assertEqual(ctx401.exception.status_code, 401)

            res = asyncio.run(fn(_Req("127.0.0.1", {"x-skv-internal-embed": "1"}, {"texts": ["hi"]})))
            self.assertEqual(res["status"], "ok")
            self.assertEqual(len(res["vectors"]), 1)

            with self.assertRaises(HTTPException) as ctx422:
                asyncio.run(fn(_Req("127.0.0.1", {"x-skv-internal-embed": "1"}, {"texts": ["hi"], "tag": "evil_second_model"})))
            self.assertEqual(ctx422.exception.status_code, 422)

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
        self.assertNotIn("fastembed", sys.modules)


if __name__ == "__main__":
    unittest.main()
