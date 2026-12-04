import unittest
import tempfile
import os
import sqlite3
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))
sys.path.insert(0, os.environ.get("ROOT", "/app"))
try:
    import numpy as np
except ModuleNotFoundError:
    sys.path.append("/root/tools/graphify/venv/lib/python3.12/site-packages")
    import numpy as np


def _stub_embed():
    import app.semantic as S

    def dummy_embed(texts, **kwargs):
        return np.ones((len(texts), 384), dtype=np.float32)

    S.embed = dummy_embed
    return dummy_embed


class TestEvecAppend(unittest.TestCase):
    def setUp(self):
        self.tmp_dir = tempfile.TemporaryDirectory()
        import app.evec
        self.old_dir = app.evec.DIR
        app.evec.DIR = self.tmp_dir.name
        self._embed = _stub_embed()

        self.db_fd, self.db_path = tempfile.mkstemp(suffix=".db")
        os.close(self.db_fd)
        conn = sqlite3.connect(self.db_path)
        conn.execute("CREATE TABLE event_metadata (event_id TEXT, raw_dialogue TEXT)")
        conn.commit()
        conn.close()

    def tearDown(self):
        self.tmp_dir.cleanup()
        if os.path.exists(self.db_path):
            os.remove(self.db_path)
        import app.evec
        app.evec.DIR = self.old_dir
        app.evec._cache.clear()

    def test_append_new_success(self):
        import app.evec
        conn = sqlite3.connect(self.db_path)
        conn.execute("INSERT INTO event_metadata VALUES ('e1', 'Q: user query 1\nA: agent answer 1')")
        conn.commit()
        conn.close()

        def dummy_embed(texts, **kwargs):
            return np.ones((len(texts), 384), dtype=np.float32)

        app.evec.build("test_acct", self.db_path, pause=0, out_path=app.evec.path("test_acct"))

        e = app.evec._load_path(app.evec.path("test_acct"))
        self.assertEqual(e["ids"], ["e1"])

        conn = sqlite3.connect(self.db_path)
        conn.execute("INSERT INTO event_metadata VALUES ('e2', 'Q: user query 2\nA: agent answer 2')")
        conn.commit()
        conn.close()

        app.evec.append_new("test_acct", self.db_path, embed=dummy_embed)

        e_updated = app.evec._load_path(app.evec.path("test_acct"))
        self.assertEqual(e_updated["ids"], ["e1", "e2"])
        self.assertEqual(int(e_updated["own"][-1]), 1)

    def test_append_new_missing_file(self):
        import app.evec
        app.evec.append_new("nonexistent", self.db_path)
        self.assertFalse(os.path.exists(app.evec.path("nonexistent")))

    def test_append_new_no_new_events(self):
        import app.evec
        conn = sqlite3.connect(self.db_path)
        conn.execute("INSERT INTO event_metadata VALUES ('e1', 'Q: q1\nA: a1')")
        conn.commit()
        conn.close()
        app.evec.build("test_acct", self.db_path, pause=0)
        mtime_before = os.path.getmtime(app.evec.path("test_acct"))

        app.evec.append_new("test_acct", self.db_path)
        mtime_after = os.path.getmtime(app.evec.path("test_acct"))
        self.assertEqual(mtime_before, mtime_after)

    def test_embed_error_keeps_file(self):
        import app.evec
        conn = sqlite3.connect(self.db_path)
        conn.execute("INSERT INTO event_metadata VALUES ('e1', 'Q: q1\nA: a1 that is long enough here')")
        conn.commit()
        conn.close()
        app.evec.build("test_acct", self.db_path, pause=0)
        before = os.path.getmtime(app.evec.path("test_acct"))
        conn = sqlite3.connect(self.db_path)
        conn.execute("INSERT INTO event_metadata VALUES ('e2', 'Q: q2\nA: a2 that is long enough here')")
        conn.commit()
        conn.close()

        def boom(texts, **kwargs):
            raise RuntimeError("embed failed")

        app.evec.append_new("test_acct", self.db_path, embed=boom)
        self.assertEqual(before, os.path.getmtime(app.evec.path("test_acct")))
        self.assertEqual(app.evec._load_path(app.evec.path("test_acct"))["ids"], ["e1"])


if __name__ == "__main__":
    unittest.main()
