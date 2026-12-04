import os, sys, sqlite3, tempfile, unittest
import numpy as np
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))


class CoreSearchTest(unittest.TestCase):
    def test_signals(self):
        from app import search_v2 as V2, semantic as S
        d = tempfile.mkdtemp(); db = os.path.join(d, "a.db")
        c = sqlite3.connect(db)
        c.execute("CREATE TABLE event_metadata(event_id TEXT, raw_dialogue TEXT)")
        c.executemany("INSERT INTO event_metadata VALUES (?,?)", [("u::e1", "Q: графify карта кода\\nA: поставлен"), ("u::e2", "Q: другое\\nA: карта сервера")])
        c.commit(); c.close()
        V2.build_fts_qa(db)
        np.savez(os.path.join(d, "v.npz"), ids=np.array(["u::e1", "u::e2"], dtype=object),
                 M=np.array([[1, 0], [0, 1], [0.6, 0.8]], np.float16), own=np.array([0, 0, 1], np.int32), kind=np.array([0, 1, 0], np.int8))
        r = V2.core_search({"db_path": db, "evec_path": os.path.join(d, "v.npz"), "uid": "u"}, "карта", k=5, vec=np.array([1.0, 0.0], np.float32))
        self.assertEqual(set(r["ids"]), {"u::e1", "u::e2"})
        s1 = r["signals"]["u::e1"]
        for key in ("bm25_q", "bm25_a", "s_q", "s_a", "fts_rank", "vec_rank", "rrf"):
            self.assertIn(key, s1)
        self.assertAlmostEqual(s1["s_q"], 1.0, places=2); self.assertAlmostEqual(s1["s_a"], 0.0, places=2)
        rr = [r["signals"][e]["rrf"] for e in r["ids"]]
        self.assertEqual(rr, sorted(rr, reverse=True))   # ids ordered by rrf
        self.assertEqual(s1["vec_rank"], 1)


if __name__ == "__main__":
    unittest.main()
