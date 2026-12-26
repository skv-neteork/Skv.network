"""T177: Google Drive local text/code/PDF indexing + chat-agent media description indexing (zero LLM, zero ffmpeg)."""
import json
import os
import shutil
import sqlite3
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, os.path.join(ROOT, "src"))
sys.path.insert(0, os.path.join(ROOT, "mcp"))


class _MemTokenStore:
    def __init__(self):
        self.data = {}

    def put(self, user_id, value):
        self.data[user_id] = value
        return "[vault:drive_oauth]"

    def get(self, user_id):
        return self.data.get(user_id)


class TestT177DriveIndexing(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        from app import drive_files as df
        self.df = df
        self._old_base = df.META_BASE
        df.META_BASE = self.tmp
        self.mem = df.MemoryDrive()
        self.tokens = _MemTokenStore()
        df.connect_token("u@test.com", "line_a", "Line A", json.dumps({"access_token": "tok1"}), self.tokens, self.mem)

    def tearDown(self):
        self.df.META_BASE = self._old_base
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_zero_llm_and_zero_ffmpeg_in_drive_indexer(self):
        src = open(os.path.join(ROOT, "src", "app", "drive_indexer.py"), encoding="utf-8").read().lower()
        self.assertNotIn("import openai", src)
        self.assertNotIn("import anthropic", src)
        self.assertNotIn("generativeai", src)
        self.assertNotIn("subprocess", src)

    def test_local_code_and_pdf_chunk_indexing_and_search(self):
        code = "\n".join([f"def handler_{i}():\n    return 'alpha_signal_{i}'" for i in range(40)]).encode("utf-8")
        r_code = self.df.place(
            "u@test.com", "line_a", "Line A", code, "router.py", "",
            mime="text/x-python", client=self.mem, force_drive=True,
        )
        self.assertTrue(r_code["ok"])
        self.assertEqual(r_code["where"], "drive")
        self.assertEqual(r_code["media_kind"], "code")
        self.assertGreaterEqual(r_code["chunks_count"], 2)

        # Minimal PDF stream containing literal text
        pdf_bytes = b"%PDF-1.4\n1 0 obj <<>> stream\nBT (Quarterly Architecture Blueprint) Tj ET\nendstream\nendobj\n%%EOF"
        r_pdf = self.df.place(
            "u@test.com", "line_a", "Line A", pdf_bytes, "blueprint.pdf", "",
            mime="application/pdf", client=self.mem,
        )
        self.assertTrue(r_pdf["ok"])
        self.assertEqual(r_pdf["where"], "drive")
        self.assertEqual(r_pdf["media_kind"], "pdf")
        self.assertGreaterEqual(r_pdf["chunks_count"], 1)

        hits_code = self.df.search("u@test.com", "line_a", "alpha_signal_25", limit=3)
        self.assertEqual(len(hits_code), 1)
        self.assertEqual(hits_code[0]["name"], "router.py")
        self.assertTrue(hits_code[0]["locator"].startswith("L"))

        hits_pdf = self.df.search("u@test.com", "line_a", "Architecture Blueprint", limit=3)
        self.assertGreaterEqual(len(hits_pdf), 1)
        self.assertEqual(hits_pdf[0]["name"], "blueprint.pdf")
        self.assertTrue(hits_pdf[0]["locator"].startswith("p."))

    def test_chat_media_description_summary_tags_indexed_without_llm(self):
        # Small image, audio, video (< 1 MB) auto-route to Drive & index chat-agent description/summary/tags
        for name, mime, kind, desc, summ, tags in [
            ("dash.png", "image/png", "image", "Error 502 screenshot on billing page", "Nginx gateway timeout banner", "billing,502,nginx"),
            ("memo.m4a", "audio/mp4", "audio", "Voice memo about Q4 launch", "Agreed to ship Friday at 15:00 MSK", "launch,voice"),
            ("demo.mp4", "video/mp4", "video", "Screen recording of Vault setup", "Shows Mode A one-time link flow", "vault,demo"),
        ]:
            res = self.df.place(
                "u@test.com", "line_a", "Line A", b"\x00\x01\x02media", name, desc,
                mime=mime, client=self.mem, summary=summ, tags=tags,
            )
            self.assertTrue(res["ok"])
            self.assertEqual(res["where"], "drive")
            self.assertEqual(res["media_kind"], kind)
            self.assertEqual(res["index_status"], "ready")
            self.assertGreaterEqual(res["chunks_count"], 1)

        hits_img = self.df.search("u@test.com", "line_a", "Nginx gateway timeout", limit=3)
        self.assertEqual(hits_img[0]["name"], "dash.png")
        hits_aud = self.df.search("u@test.com", "line_a", "Q4 launch Friday", limit=3)
        self.assertEqual(hits_aud[0]["name"], "memo.m4a")
        hits_vid = self.df.search("u@test.com", "line_a", "Mode A one-time link", limit=3)
        self.assertEqual(hits_vid[0]["name"], "demo.mp4")

    def test_drive_hits_in_turn_compact_cap_and_chain_isolation(self):
        from app import search_text as st
        for i in range(5):
            self.df.place(
                "u@test.com", "line_a", "Line A", f"shared_keyword_zeta item {i} " * 40 .encode() if False else (f"shared_keyword_zeta item {i} " * 40).encode(),
                f"doc_{i}.txt", f"Long description about shared_keyword_zeta number {i} " * 5,
                mime="text/plain", client=self.mem, force_drive=True,
            )

        # On line_a: <=3 hits, each <=220 chars
        tok = self.df.CALL_CHAIN.set(("u@test.com", "line_a"))
        try:
            hits = st._drive_hits("u@test.com", "shared_keyword_zeta", limit=5)
        finally:
            self.df.CALL_CHAIN.reset(tok)
        self.assertLessEqual(len(hits), 3)
        self.assertGreaterEqual(len(hits), 1)
        for h in hits:
            self.assertLessEqual(len(h["summary"]), 220)
            self.assertIn("[drive:", h["summary"])

        # On line_b: strictly isolated (0 hits!)
        tok2 = self.df.CALL_CHAIN.set(("u@test.com", "line_b"))
        try:
            hits_b = st._drive_hits("u@test.com", "shared_keyword_zeta", limit=3)
        finally:
            self.df.CALL_CHAIN.reset(tok2)
        self.assertEqual(hits_b, [])

    def test_oauth_token_auto_refresh_when_expired(self):
        store = _MemTokenStore()
        expired_tok = {"access_token": "old_access", "refresh_token": "ref_secret_123", "expires_at": 1000}

        class _FakeResp:
            def read(self):
                return json.dumps({"access_token": "fresh_access_999", "expires_in": 3600}).encode()

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

        with patch.dict(os.environ, {
            "SKV_DRIVE_OAUTH_CLIENT_ID": "cid",
            "SKV_DRIVE_OAUTH_CLIENT_SECRET": "csec",
        }), patch("urllib.request.urlopen", return_value=_FakeResp()):
            fresh = self.df.refresh_access_token_if_needed("u@test.com", expired_tok, tokens_store=store, now=2000)

        self.assertEqual(fresh, "fresh_access_999")
        saved = json.loads(store.get("u@test.com"))
        self.assertEqual(saved["access_token"], "fresh_access_999")
        self.assertEqual(saved["expires_at"], 5600)


if __name__ == "__main__":
    unittest.main()
