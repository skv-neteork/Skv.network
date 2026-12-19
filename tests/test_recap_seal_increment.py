"""Single-call recap: a stale seal on the answer must not freeze the seal number. Temp DBs, fake server.

PYTHONPATH=src:mcp:. /root/skv-core/runtime/mcp_venv/bin/python -m unittest tests.test_recap_seal_increment
"""
import os
import re
import sys
import tempfile
import unittest

_TMP = tempfile.mkdtemp(prefix="rsi-")
os.environ["SKV_SEAL_GAP_DB"] = os.path.join(_TMP, "gap.db")
os.environ["SKV_SEAL_LOG"] = os.path.join(_TMP, "seals.log")

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "mcp"))
import mcp_skv as M  # noqa: E402
from app import seal_gap as sg  # noqa: E402


class RecapSealIncrement(unittest.TestCase):
    def setUp(self):
        self.saved = []
        self.counter = [100]
        self._orig = {k: getattr(M, k) for k in ("COMPACT_DB", "_req", "_caller_id", "_seal_key", "_tw_key", "_tw_turn", "_tw_cover", "_RECAP_REM_ON")}
        M.COMPACT_DB = os.path.join(tempfile.mkdtemp(dir=_TMP), "compact.db")
        M._caller_id = lambda: "rsi-user"
        M._seal_key = lambda: b"k" * 32
        M._tw_key = lambda: "rsi-key"
        M._tw_turn = lambda *a, **k: None
        M._tw_cover = lambda *a, **k: None
        M._RECAP_REM_ON = False
        sg._sync_key = None
        M._req = self._fake_req

    def tearDown(self):
        for k, v in self._orig.items():
            setattr(M, k, v)

    def _fake_req(self, method, path, body=None, params=None, base=None):
        if path == "/agent/seal_next":
            self.counter[0] += 1
            return {"n": self.counter[0]}
        if path == "/remember":
            self.saved.append(body)
            return {"ok": True, "event_id": "remember_%d" % (len(self.saved))}
        return {}

    def _recap(self, ref, answer):
        return M._seal_recaps([{"ref": ref, "user": "q " + ref, "answer": answer}], "s", "", "tok")

    @staticmethod
    def _num(out):
        return re.search(r"#(\d+)·([0-9a-f]{4})", out["seal"]).group(0)

    def test_new_ref_with_stale_seal_ticks_forward(self):
        o1 = self._recap("t1u", "answer zero")
        a = self._num(o1)
        o2 = self._recap("t2u", "answer one\n" + o1["seal"])
        self.assertEqual(o2["recap_saved"], 1)
        b = self._num(o2)
        self.assertNotEqual(a, b)
        o3 = self._recap("t3u", "answer two\n" + o2["seal"])
        self.assertEqual(o3["recap_saved"], 1)
        c = self._num(o3)
        self.assertNotIn(c, (a, b))
        self.assertEqual(len(self.saved), 3)
        for body in self.saved:   # old seal is stripped from the saved text
            self.assertEqual(len(re.findall(r"SKV \| #", body["response"])), 1)

    def test_same_ref_is_idempotent(self):
        o1 = self._recap("t1u", "answer zero")
        o2 = self._recap("t2u", "answer one\n" + o1["seal"])
        n = len(self.saved)
        again = self._recap("t2u", "answer one\n" + o1["seal"])
        self.assertEqual(again["recap_saved"], 0)
        self.assertEqual(again["recap_already_sealed"], ["t2u"])
        self.assertEqual(again["seal"], o2["seal"])
        self.assertEqual(len(self.saved), n)


if __name__ == "__main__":
    unittest.main()
