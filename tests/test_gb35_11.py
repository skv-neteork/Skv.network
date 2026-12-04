"""GB-35 item 11. Embeddings are stubbed. No /data/skv access."""
import importlib.util
import os
import sqlite3
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))
sys.path.insert(0, os.environ.get("ROOT", "/app"))
try:
    import numpy as np
except ModuleNotFoundError:
    sys.path.append("/root/tools/graphify/venv/lib/python3.12/site-packages")
    import numpy as np

from app import stable_facts as SF
from app import vocab_fallback as VF
from app.turn_pack import select_facts


_FLAGS = (
    "SKV_STABLE_FACTS", "SKV_VOCAB_FALLBACK", "SKV_STABLE_MIN_COS",
    "SKV_STABLE_VEC_DIR", "SKV_VOCAB_DIR", "SKV_VOCAB_MIN_Q0",
    "SKV_VOCAB_MIN_STEM", "SKV_VOCAB_WEAK_COS",
)


def _eval_mod():
    path = os.path.join(os.path.dirname(__file__), "..", "ops", "gb35_parabola_eval.py")
    spec = importlib.util.spec_from_file_location("gb35_parabola_eval", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class TestItem11(unittest.TestCase):
    def setUp(self):
        self._env = {k: os.environ.get(k) for k in _FLAGS}
        for k in _FLAGS:
            os.environ.pop(k, None)

    def tearDown(self):
        for k, v in self._env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v

    def test_flags_default_off(self):
        self.assertFalse(SF.enabled())
        self.assertFalse(VF.enabled())
        boom = {"n": 0}

        def embed(texts, **_k):
            boom["n"] += 1
            raise AssertionError("embed")

        out = SF.attach_facts(
            [{"ev": "a", "fact": "x"}], "query", "search", "denizchavdarov@gmail.com", embed=embed,
        )
        self.assertEqual(boom["n"], 0)
        self.assertEqual(out[0]["ev"], "a")
        fused = [("e1", 0.2)]
        got, info = VF.augment_fused("denizchavdarov@gmail.com", "query", "", fused, {})
        self.assertEqual(got, fused)
        self.assertEqual(info, {})
        root = os.path.join(os.path.dirname(__file__), "..", "src", "app")
        with open(os.path.join(root, "context_assembler.py"), encoding="utf-8") as fh:
            rank = fh.read()
        with open(os.path.join(root, "turn_pack.py"), encoding="utf-8") as fh:
            pack = fh.read()
        self.assertIn("SKV_VOCAB_FALLBACK", rank)
        self.assertIn("augment_fused", rank)
        self.assertIn("SKV_STABLE_FACTS", pack)
        self.assertIn("attach_facts", pack)
        self.assertIn("SKV_PARABOLA", rank)
        from app import parabola as PB
        self.assertFalse(PB.enabled())

    def test_load_rows_and_no_new_table(self):
        conn = sqlite3.connect(":memory:")
        self.assertEqual(SF.load_fact_rows(conn), [])
        self.assertEqual(conn.execute("SELECT name FROM sqlite_master").fetchall(), [])
        conn.execute(
            "CREATE TABLE profile_rows (id TEXT, kind TEXT, text TEXT, status TEXT)"
        )
        conn.execute(
            "CREATE TABLE portfolio_rows (id TEXT, field TEXT, text TEXT, status TEXT)"
        )
        conn.executemany(
            "INSERT INTO profile_rows VALUES (?,?,?,?)",
            [
                ("p1", "rule", "Active profile fact.", "active"),
                ("p2", "rule", "Old profile fact.", "retracted"),
                ("p3", "rule", "   ", "active"),
            ],
        )
        conn.execute(
            "INSERT INTO portfolio_rows VALUES (?,?,?,?)",
            ("pf1", "business", "Active portfolio fact.", "active"),
        )
        conn.commit()
        rows = SF.load_fact_rows(conn)
        ids = [r["id"] for r in rows]
        self.assertEqual(ids, ["p1", "pf1"])
        self.assertEqual(rows[0]["source"], "profile")
        self.assertEqual(rows[1]["source"], "portfolio")
        names = [r[0] for r in conn.execute("SELECT name FROM sqlite_master")]
        self.assertNotIn("profile_facts", names)

    def test_cache_is_lazy_and_skips_missing_dir(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        path = os.path.join(tmp.name, "acct.stable.npz")
        calls = {"n": 0}

        def embed(texts, **_k):
            calls["n"] += 1
            return np.ones((len(texts), 4), dtype=np.float32)

        rows = [{"id": "a", "text": "one"}, {"id": "b", "text": "two"}]
        _vecs, n_new = SF.sync_vectors(rows, embed, path)
        self.assertEqual(n_new, 2)
        self.assertEqual(calls["n"], 1)
        self.assertTrue(os.path.isfile(path))
        _vecs, n_new = SF.sync_vectors(rows, embed, path)
        self.assertEqual(n_new, 0)
        self.assertEqual(calls["n"], 1)
        rows[0] = {"id": "a", "text": "changed"}
        _vecs, n_new = SF.sync_vectors(rows, embed, path)
        self.assertEqual(n_new, 1)
        self.assertEqual(calls["n"], 2)
        missing = os.path.join(tmp.name, "nope", "a.stable.npz")
        _vecs, n_new = SF.sync_vectors([{"id": "c", "text": "three"}], embed, missing)
        self.assertEqual(n_new, 1)
        self.assertFalse(os.path.isdir(os.path.dirname(missing)))

    def test_scan_threshold_and_place(self):
        q = np.array([1, 0, 0], dtype=np.float32)
        high = np.array([1, 0, 0], dtype=np.float32)
        mid = np.array([0.8, 0.6, 0], dtype=np.float32)
        low = np.array([0, 1, 0], dtype=np.float32)
        rows = [
            {"id": "low", "text": "low", "kind": "k", "source": "profile"},
            {"id": "high", "text": "high", "kind": "k", "source": "profile"},
            {"id": "mid", "text": "mid", "kind": "k", "source": "profile"},
        ]
        hits = SF.scan(q, rows, [low, high, mid], min_cos=0.66, limit=2)
        self.assertEqual([h["ev"] for h in hits], ["high", "mid"])
        self.assertTrue(all(h["stable"] and h["slot"] == "stable" for h in hits))
        self.assertEqual(SF.scan(q, rows, [low, low, low], min_cos=0.66), [])
        direct = [{"ev": "d0", "fact": "direct", "score": 0.4}]
        placed = SF.place_stable(direct, hits, limit=2)
        self.assertEqual(placed[0]["ev"], "d0")
        self.assertEqual([h["ev"] for h in placed[1:]], ["high", "mid"])
        self.assertLess(placed[1]["score"], placed[0]["score"])

    def test_attach_uses_stub_and_survives_embed_failure(self):
        os.environ["SKV_STABLE_FACTS"] = "1"
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        conn = sqlite3.connect(":memory:")
        conn.execute("CREATE TABLE profile_rows (id TEXT, kind TEXT, text TEXT, status TEXT)")
        conn.execute(
            "INSERT INTO profile_rows VALUES (?,?,?,?)",
            ("surg", "person", "surgeon person fact", "active"),
        )
        conn.execute(
            "INSERT INTO profile_rows VALUES (?,?,?,?)",
            ("biz", "rule", "quarterly budget review", "active"),
        )
        conn.commit()

        def embed(texts, **_k):
            out = []
            for t in texts:
                if "surgeon" in t or "гинеколог" in t:
                    out.append([1.0, 0.0, 0.0])
                else:
                    out.append([0.0, 1.0, 0.0])
            return np.asarray(out, dtype=np.float32)

        direct = [{"ev": "e1", "fact": "zebra habitat is wide open country", "score": 0.5}]
        out = SF.attach_facts(
            direct, "гинеколог", "", "user",
            embed=embed, conn=conn, cache_path=os.path.join(tmp.name, "a.stable.npz"),
        )
        self.assertEqual(out[0]["ev"], "e1")
        self.assertEqual([h["ev"] for h in out if h.get("stable")], ["surg"])
        self.assertNotIn("profile_facts", [r[0] for r in conn.execute("SELECT name FROM sqlite_master")])

        def boom(texts, **_k):
            raise RuntimeError("embed down")

        same = SF.attach_facts(direct, "гинеколог", "", "user", embed=boom, conn=conn, cache_path=os.path.join(tmp.name, "b.stable.npz"))
        self.assertEqual([h["ev"] for h in same], ["e1"])

    def test_select_facts_keeps_stable_slot(self):
        long = "zebra habitat is wide open country"
        facts = [
            {"ev": "e1", "fact": long},
            {"ev": "e2", "fact": "boats and sails cross the ocean"},
            {"ev": "seen_plain", "fact": long + " north"},
            {"ev": "stable_seen", "fact": "surgeon person fact stays", "stable": True},
            {"ev": "stable_b", "fact": "second stable business fact", "stable": True},
            {"ev": "stable_c", "fact": "third stable fact is extra", "stable": True},
            {"ev": "junk", "fact": "https://example.com/only", "stable": True},
        ]
        kept = select_facts(
            facts,
            message="tell me about zebra habitat please",
            recent_ids=["stable_seen"],
            seen_fact_ids=["stable_seen", "seen_plain"],
        )
        ids = [f["ev"] for f in kept]
        self.assertNotIn("e2", ids)
        self.assertNotIn("seen_plain", ids)
        self.assertNotIn("stable_c", ids)
        self.assertNotIn("junk", ids)
        self.assertIn("e1", ids)
        self.assertEqual(ids[-2:], ["stable_seen", "stable_b"])
        self.assertTrue(all(f.get("stable") for f in kept[-2:]))
        self.assertLess(ids.index("e1"), ids.index("stable_seen"))

    def test_neighbours_and_rare_stems(self):
        stems = VF.rare_stems("alpha beta")
        self.assertIn("alpha", stems)
        self.assertIn("beta", stems)
        self.assertEqual(VF.rare_stems("и в во"), [])
        self.assertTrue(VF.rare_stems("гинеколог"))
        q = np.array([1.0, 0.0], dtype=np.float32)
        names = ["alpha", "beta", "gamma", "delta", "epsilon"]
        M = np.vstack([
            q,
            q,
            np.array([0.0, 1.0], dtype=np.float32),
            q,
            q,
        ])
        got = VF.top_neighbours([("alpha", q)], names, M, k=3, min_cos=0.55)
        self.assertEqual([g[0] for g in got], ["beta", "delta", "epsilon"])
        self.assertNotIn("alpha", [g[0] for g in got])
        self.assertNotIn("gamma", [g[0] for g in got])
        far = VF.top_neighbours(
            [("alpha", q)],
            ["alpha", "gamma"],
            np.vstack([q, np.array([0.0, 1.0], dtype=np.float32)]),
            k=3, min_cos=0.55,
        )
        self.assertEqual(far, [])

    def test_expand_rules(self):
        q0 = np.array([1.0, 0.0, 0.0, 0.0], dtype=np.float32)
        event = np.array([0.8, 0.6, 0.0, 0.0], dtype=np.float32)
        q1 = np.array([0.625, 0.0, 0.0, 0.78062475], dtype=np.float32)
        direct = [
            {"ev": "top", "score": 0.20},
            {"ev": "second", "score": 0.10},
            {"ev": "third", "score": 0.05},
            {"ev": "fourth", "score": 0.04},
            {"ev": "fifth", "score": 0.03},
            {"ev": "sixth", "score": 0.02},
        ]
        strong = [{"ev": "top", "score": 0.90}, {"ev": "second", "score": 0.80}]
        called = {"n": 0}

        def fetch(_stems):
            called["n"] += 1
            return {}

        same, meta = VF.expand(
            strong, "alpha", q0, [], None, None, {},
            resolve_events=fetch, weak_cos=0.50,
        )
        self.assertFalse(meta["triggered"])
        self.assertEqual(called["n"], 0)
        self.assertEqual([h["ev"] for h in same], ["top", "second"])

        placed, meta = VF.expand(
            direct, "alpha", q0, [], None,
            {"beta": ["gen", "low"], "gamma": ["g2"]},
            {"gen": event, "low": np.array([0.0, 1.0, 0.0, 0.0], dtype=np.float32), "g2": event},
            neighbours=[("beta", 0.9, q1), ("gamma", 0.8, q1)],
            weak_cos=0.50, min_q0=0.40,
        )
        ids = [h["ev"] for h in placed]
        self.assertEqual(ids[0], "top")
        self.assertEqual(len(meta["added"]), 2)
        self.assertAlmostEqual(meta["added"][0]["sim_q0"], 0.8, places=5)
        self.assertAlmostEqual(meta["added"][0]["anchored"], meta["added"][0]["sim_q0"], places=5)
        self.assertAlmostEqual(meta["added"][0]["level_score"], 0.71, places=5)
        self.assertNotAlmostEqual(meta["added"][0]["anchored"], meta["added"][0]["level_score"], places=2)
        self.assertEqual(meta["added"][0]["via"]["level"], 1)
        self.assertEqual(meta["added"][0]["via"]["source_ids"][0], "top")
        self.assertEqual(meta["added"][0]["via"]["source"], "vocab")
        self.assertTrue(meta["added"][0]["via"]["fts"])
        self.assertGreater(ids.index("gen"), 0)
        ordered = sorted(placed, key=lambda h: -float(h["score"]))
        self.assertEqual([h["ev"] for h in ordered], ids)
        self.assertNotIn("low", ids)

        none, meta = VF.expand(
            direct, "alpha", q0, [], None, {"beta": ["low"]},
            {"low": np.array([0.0, 1.0, 0.0, 0.0], dtype=np.float32)},
            neighbours=[("beta", 0.9, q1)], weak_cos=0.50, min_q0=0.40,
        )
        self.assertTrue(meta["triggered"])
        self.assertEqual(meta["added"], [])
        self.assertEqual([h["ev"] for h in none], [h["ev"] for h in direct])

        only, meta = VF.expand(
            [], "alpha", q0, [], None, {"beta": ["gen"]}, {"gen": event},
            neighbours=[("beta", 0.9, q1)], min_q0=0.40,
        )
        self.assertEqual([h["ev"] for h in only], ["gen"])
        self.assertTrue(meta["triggered"])
        self.assertEqual(meta["added"][0]["via"]["source_ids"], [])

        # Higher neighbour blend must not outrank a closer cosine to q0.
        closer = np.array([0.8, 0.6, 0.0, 0.0], dtype=np.float32)
        blend_wins = np.array([0.5, 0.0, 0.0, 0.8660254], dtype=np.float32)
        q_side = np.array([0.0, 0.0, 0.0, 1.0], dtype=np.float32)
        placed, meta = VF.expand(
            [{"ev": "top", "score": 0.1}], "alpha", q0, [], None,
            {"beta": ["closer", "blend"]},
            {"closer": closer, "blend": blend_wins},
            neighbours=[("beta", 0.9, q_side)],
            weak_cos=0.50, min_q0=0.40,
        )
        added = [h["ev"] for h in meta["added"]]
        self.assertEqual(added, ["closer", "blend"])
        self.assertGreater(meta["added"][1]["level_score"], meta["added"][0]["level_score"])
        self.assertGreater(meta["added"][0]["sim_q0"], meta["added"][1]["sim_q0"])
        self.assertEqual(placed[0]["ev"], "top")

    def test_level1_parabola(self):
        from app import parabola as PB
        q0 = np.array([1.0, 0.0], dtype=np.float32)
        same = np.array([1.0, 0.0], dtype=np.float32)
        side = np.array([0.0, 1.0], dtype=np.float32)
        q1 = PB.rocchio_q1(q0, [same, side], min_sim=0.9, k=5)
        self.assertIsNotNone(q1)
        self.assertAlmostEqual(float(np.dot(q1, q0)), 1.0, places=5)
        self.assertIsNone(PB.rocchio_q1(q0, [side], min_sim=0.9))
        both = PB.rocchio_q1(q0, [same, side], alpha=0.55, beta=0.45, min_sim=0.0, k=5)
        expect = np.array([0.775, 0.225], dtype=np.float32)
        expect = expect / np.linalg.norm(expect)
        self.assertTrue(np.allclose(both, expect, atol=1e-5))

        self.assertFalse(PB.gate_open(0.9, 0))
        self.assertFalse(PB.gate_open(0.2, 5))
        self.assertTrue(PB.gate_open(0.2, 1))
        self.assertAlmostEqual(PB.descent_score(0.8, 0.4, 1.0), 0.72, places=5)
        self.assertEqual(PB.stop_reason(q0, q0, 10, 100, max_density=0.03), "density")
        self.assertEqual(PB.stop_reason(q0, side, 1, 1000, min_q1=0.70), "q1_far")

        direct = [{"ev": "top", "score": 0.2}, {"ev": "second", "score": 0.1}]
        close = np.array([0.8, 0.6], dtype=np.float32)
        weak = np.array([0.5, 0.0], dtype=np.float32)
        # 2d q1 from docs that stay near q0 so the stop does not fire.
        placed, meta = PB.apply_level1(
            direct, q0, [same],
            [
                {"ev": "near", "vec": close, "fts": 0.0, "kind": "event", "text": "ordinary note"},
                {"ev": "clinic", "vec": close, "fts": 0.0, "kind": "event", "text": "врач?"},
                {"ev": "person", "vec": close, "fts": 0.0, "kind": "profile", "text": "врач?"},
                {"ev": "low", "vec": side, "fts": 1.0, "kind": "event", "text": "other"},
            ],
            n_events=1000, rare_fts=0, top1_cos=0.2, mode="blend", min_q0=0.40, min_q1=0.70,
        )
        self.assertEqual(placed[0]["ev"], "top")
        self.assertTrue(meta["triggered"])
        self.assertLessEqual(len(meta["added"]), 2)
        self.assertNotIn("low", [h["ev"] for h in meta["added"]])
        self.assertEqual(meta["added"][0]["via"]["level"], 1)
        self.assertEqual(meta["added"][0]["via"]["source_ids"][0], "top")
        # Same cosine, profile fact stays ahead of the clinical question.
        self.assertLess(
            meta["modes"]["blend"].index("person"),
            meta["modes"]["blend"].index("clinic"),
        )
        stopped, meta = PB.apply_level1(
            direct, q0, [same],
            [{"ev": "x", "vec": close}],
            n_events=10, rare_fts=0, top1_cos=0.2,
        )
        self.assertEqual(meta["stop"], "density")
        self.assertEqual([h["ev"] for h in stopped], ["top", "second"])
        closed, meta = PB.apply_level1(
            direct, q0, [same], [{"ev": "x", "vec": close}],
            n_events=1000, rare_fts=0, top1_cos=0.9,
        )
        self.assertFalse(meta["triggered"])
        self.assertEqual(closed[0]["ev"], "top")

    def test_fts_on_temp_db(self):
        conn = sqlite3.connect(":memory:")
        conn.execute("CREATE VIRTUAL TABLE events_fts_stem USING fts5(event_id UNINDEXED, body)")
        conn.execute("INSERT INTO events_fts_stem (event_id, body) VALUES (?, ?)", ("e9", "alpha"))
        conn.commit()
        got = VF.fts_events(conn, ["alpha", "missing"])
        self.assertEqual(got["alpha"], ["e9"])
        self.assertEqual(got["missing"], [])
        empty = sqlite3.connect(":memory:")
        self.assertEqual(VF.fts_events(empty, ["alpha"]), {"alpha": []})

    def test_eval_fixture_and_metrics(self):
        ev = _eval_mod()
        self.assertGreaterEqual(len(ev.FIXTURE), 20)
        self.assertLessEqual(len(ev.FIXTURE), 30)
        self.assertTrue(all(len(t) < 200 for t in ev.FIXTURE))
        self.assertGreaterEqual(len(ev.BASKET_A), 30)
        names = [row["name"] for row in ev.BASKET_B]
        self.assertGreaterEqual(len(ev.BASKET_B), 15)
        self.assertLessEqual(len(ev.BASKET_B), 20)
        self.assertEqual(names[:3], [
            "gynecologist->surgeon",
            "tire-fitting->seasonal-change",
            "limits-ran-out->grok-build",
        ])
        self.assertIn("remember_1795817013319297098", ev.BASKET_B[0]["targets"])
        for row in ev.BASKET_B[1:]:
            self.assertEqual(row["targets"], [])
        report = ev.summarize({
            "events": 3,
            "dialogue": 2,
            "profile_rows": 1,
            "basket_b": [{
                "targets": ["s1"],
                "a_top": ["other"],
                "b_top": ["s1"],
                "a_triggered": False,
                "b_triggered": True,
            }],
            "basket_a": [{
                "top": ["g", "n1"],
                "gold": ["g"],
                "triggered": False,
            }],
            "gold8": {"baseline": {"hit": 0.5, "mrr": 0.4}, "new": {"hit": 0.5, "mrr": 0.4}},
            "t95": {"baseline": {"hit": 0.2, "mrr": 0.1}, "new": {"hit": 0.1, "mrr": 0.1}},
        })
        self.assertEqual(len(report["queries"]), 0)
        self.assertEqual(report["modes"], [])
        pair = ev.query_noise([{
            "query": "гинеколог",
            "top_rules": ["ok", "ok", "bad", "ok", "ok"],
            "top_raw": ["bad", "bad", "ok", "bad", "bad"],
            "ok_ids": ["ok"],
        }])
        self.assertAlmostEqual(pair[0]["noise_rules"], 0.2)
        self.assertAlmostEqual(pair[0]["noise_raw"], 0.8)
        self.assertEqual(report["Hit@5_Assoc_A"], 0.0)
        self.assertEqual(report["Hit@5_Assoc_AB"], 1.0)
        self.assertAlmostEqual(report["Noise@5"], 0.5)
        self.assertEqual(report["8-gold"], True)
        self.assertEqual(report["T95"], False)
        self.assertEqual(report["events"], 3)
        tmp = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
        tmp.close()
        self.addCleanup(os.remove, tmp.name)
        conn = sqlite3.connect(tmp.name)
        conn.execute("CREATE TABLE event_metadata (event_id TEXT, raw_dialogue TEXT)")
        conn.execute("INSERT INTO event_metadata VALUES (?, ?)", ("e", "hello"))
        conn.execute("INSERT INTO event_metadata VALUES (?, ?)", ("f", ""))
        conn.execute("CREATE TABLE profile_rows (id TEXT, status TEXT)")
        conn.execute("INSERT INTO profile_rows VALUES (?, ?)", ("p", "active"))
        conn.commit()
        conn.close()
        counts = ev.event_counts(tmp.name)
        self.assertEqual(counts["events"], 2)
        self.assertEqual(counts["dialogue"], 1)
        self.assertEqual(counts["profile_rows"], 1)


if __name__ == "__main__":
    unittest.main()
