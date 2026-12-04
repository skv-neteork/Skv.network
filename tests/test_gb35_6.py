import unittest
import tempfile
import os
import sqlite3
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))
sys.path.insert(0, os.environ.get("ROOT", "/app"))
try:
    import numpy  # noqa: F401
except ModuleNotFoundError:
    sys.path.append("/root/tools/graphify/venv/lib/python3.12/site-packages")


class TestBreadcrumbs(unittest.TestCase):
    def setUp(self):
        self.db_fd, self.db_path = tempfile.mkstemp(suffix=".db")
        os.close(self.db_fd)
        self.conn = sqlite3.connect(self.db_path)

    def tearDown(self):
        self.conn.close()
        if os.path.exists(self.db_path):
            os.remove(self.db_path)
        os.environ.pop("SKV_CA_LINKS", None)
        os.environ.pop("SKV_USED_EV_DB", None)

    def test_link_and_neighbours(self):
        from app.breadcrumbs import link, neighbours

        link(self.conn, ["ev1", "ev1", "ev2"], "cur_event", kind="usage")
        nbrs = neighbours(self.conn, ["ev1"], limit=5)
        self.assertGreaterEqual(len(nbrs), 1)
        found_ev2 = any(ev == "ev2" for ev, w in nbrs)
        self.assertTrue(found_ev2)

    def test_self_links_ignored(self):
        from app.breadcrumbs import link, neighbours

        link(self.conn, ["ev1"], "ev1", kind="usage")
        nbrs = neighbours(self.conn, ["ev1"])
        self.assertEqual(len(nbrs), 0)

    def test_never_raise(self):
        from app.breadcrumbs import link, neighbours
        try:
            link(None, ["ev1"], "cur")
            res = neighbours(None, ["ev1"])
            self.assertEqual(res, [])
        except Exception as e:
            self.fail("Raised exception into turn: %s" % e)

    def test_links_flag_default_off(self):
        from app.context_assembler import _f, _on, link_rrf_list
        from app.breadcrumbs import link

        os.environ.pop("SKV_CA_LINKS", None)
        os.environ.pop("SKV_CA_W_LINK", None)
        self.assertFalse(_on("SKV_CA_LINKS"))
        self.assertAlmostEqual(_f("SKV_CA_W_LINK"), 0.3)
        lists = [(1.0, [("ev1", 1.0)])]
        self.assertEqual(link_rrf_list(lists), lists)

        os.environ["SKV_CA_LINKS"] = "1"
        os.environ["SKV_USED_EV_DB"] = self.db_path
        link(self.conn, ["ev1", "ev2"], "cur_event", kind="usage")
        out = link_rrf_list([(1.0, [("ev1", 1.0)])])
        flat = [eid for _w, rows in out for eid, _s in rows]
        self.assertIn("ev2", flat)
        self.assertAlmostEqual(out[-1][0], 0.3)


if __name__ == "__main__":
    unittest.main()
