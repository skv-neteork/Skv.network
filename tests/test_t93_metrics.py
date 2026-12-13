import json
import os
import sqlite3
import tempfile
import unittest

from app import turn_metrics as tm


class TestT93Metrics(unittest.TestCase):
    def test_record_turn_calculates_overhead_and_utilization(self):
        d = tempfile.mkdtemp()
        db = os.path.join(d, "m.db")
        req = {"search_as": "abc", "note": "-", "used_ids": "m1, +m2,m1", "duty": "dd", "profile": ["p", "q"]}
        # In compact=True, draft is not echoed in response -> out_overhead_chars equals full response length
        resp_compact = {"verdict": "ok", "saved": True, "memory": {"shown": 5, "hits": []}, "x": "y" * 50}
        draft_len = 20
        tm.record_turn("u1", "s1", "mcp", True, "work", "general", req, resp_compact, draft_len, db=db)
        exp_in = 3 + 0 + len("m1, +m2,m1") + 2 + len(json.dumps(["p", "q"]))
        exp_out_compact = len(json.dumps(resp_compact, ensure_ascii=False))
        c = sqlite3.connect(db)
        r = c.execute("SELECT in_overhead_chars,out_overhead_chars,total_overhead_chars,ctx_shown,ctx_used,via,compact FROM turn_overhead_log").fetchall()
        c.close()
        self.assertEqual(r, [(exp_in, exp_out_compact, exp_in + exp_out_compact, 5, 2, "mcp", 1)])
        # Non-compact save with echoed draft subtracts draft_len
        resp_full = {"verdict": "ok", "saved": True, "draft": "d" * 20, "facts": [1, 2, 3, 4]}
        tm.record_turn("u1", "s1", "rest", False, "work", "general", {"used_ids": "m3"}, json.dumps(resp_full), 20, db=db)
        s = tm.summary("u1", 7, db=db)
        self.assertEqual(s["n"], 2)
        self.assertAlmostEqual(s["context_utilization"], 3 / 9, places=3)
        self.assertEqual(set(s["by_via"]), {"mcp", "rest"})
        self.assertEqual(s["by_compact"]["1"]["n"], 1)
        self.assertEqual(s["by_compact"]["0"]["n"], 1)
        self.assertEqual(s["by_via"]["rest"]["mean_out"], len(json.dumps(resp_full)) - 20)
        self.assertEqual(tm.summary("nobody", 7, db=db)["n"], 0)

    def test_metrics_failure_never_breaks_turn(self):
        bad = os.path.join(tempfile.mkdtemp(), "no", "such", "dir", "m.db")
        os.environ["SKV_CTX_METRICS_DB"] = bad
        try:
            self.assertIsNone(tm.record_turn("u", "s", "mcp", False, "work", "g", {}, {"a": 1}, 0))
            self.assertEqual(tm.summary("u"), {})
            from app import rest_turn as rt
            sealed = {"verdict": "saved", "seal": "SEAL 1", "memory": {"shown": 1}}
            orig = rt._turn_main_impl
            rt._turn_main_impl = lambda *a, **k: dict(sealed)
            try:
                res = rt._turn_main("k", "hi", "draft", compact=True, used_ids="m1")
            finally:
                rt._turn_main_impl = orig
            self.assertEqual(res, sealed)
            # a metrics function that raises must not leak either
            orig_rec = tm.record_turn
            def boom(*a, **k):
                raise RuntimeError("x")
            tm.record_turn = boom
            rt._turn_main_impl = lambda *a, **k: dict(sealed)
            try:
                res2 = rt._turn_main("k", "hi", "draft")
            finally:
                tm.record_turn = orig_rec
                rt._turn_main_impl = orig
            self.assertEqual(res2, sealed)
        finally:
            os.environ.pop("SKV_CTX_METRICS_DB", None)


if __name__ == "__main__":
    unittest.main()
