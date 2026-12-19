"""T89 project map MVP."""
import os
import sqlite3
import tempfile
import unittest

from app import board, project_map as PM, shelves
from app import turn_layer as L


def _conn():
    c = sqlite3.connect(":memory:")
    PM.ensure(c)
    return c


class SchemaKindsCap(unittest.TestCase):
    def test_kinds_rels_cap(self):
        c = _conn()
        bad = PM.add_node(c, "skv", "widget", "x", "X")
        self.assertFalse(bad.get("ok"))
        bad_e = PM.add_edge(c, "p", "a", "likes", "b")
        self.assertFalse(bad_e.get("ok"))
        self.assertEqual(len(PM.KINDS), 6)
        self.assertEqual(len(PM.RELS), 6)
        for i in range(PM.MAX_ACTIVE):
            r = PM.add_node(c, "p", "area", "a%d" % i, "Area %d" % i)
            self.assertTrue(r.get("ok"), r)
        cap = PM.add_node(c, "p", "area", "overflow", "Overflow")
        self.assertFalse(cap.get("ok"))
        self.assertIn("cap", (cap.get("error") or "").lower())


class AliasNorm(unittest.TestCase):
    def test_yo_and_duplicate(self):
        c = _conn()
        a = PM.add_node(c, "skv", "person", "den", "Денис", aliases=["Deniz", "Ёлка"])
        self.assertTrue(a.get("ok"), a)
        dup = PM.add_node(c, "skv", "person", "den2", "денис")
        self.assertFalse(dup.get("ok"))
        self.assertIn(a["id"], dup.get("error") or "")
        dup2 = PM.add_node(c, "skv", "person", "el", "Tree", aliases=["елка"])
        self.assertFalse(dup2.get("ok"))
        self.assertEqual(PM.norm_alias("Ёлка"), "елка")


class SecretFilter(unittest.TestCase):
    def test_secret_blocks_map_note(self):
        p = board.parse_note('map +node person:x "Bob" | api_key=sk_live_secret')
        self.assertEqual(p.get("op"), "pmap")
        blocked = board.gate_note("u", 'map +node person:x "Bob" | token=abc123secret', saving=True)
        self.assertIsNotNone(blocked)
        self.assertEqual(blocked.get("verdict"), "revise")
        c = _conn()
        r = PM.add_node(c, "skv", "person", "x", "Bob", summary="Bearer xyz")
        self.assertFalse(r.get("ok"))


class ParseIntercept(unittest.TestCase):
    def test_five_commands_not_board_notes(self):
        samples = [
            'map +node person:den "Денис" [Deniz, D] | owner',
            "map +edge person:den owns area:core",
            "map ~node person:den | new summary here",
            "map merge person:den -> person:boss",
            "map archive person:den",
        ]
        ops = []
        for s in samples:
            p = board.parse_note(s)
            self.assertEqual(p.get("op"), "pmap", p)
            self.assertNotEqual(p.get("op"), "add")
            ops.append(p.get("cmd"))
        self.assertEqual(ops, ["+node", "+edge", "~node", "merge", "archive"])
        self.assertEqual(board.parse_note("map: graphify query foo")["op"], "map")
        vault = board.parse_note('map +node person:x "Bob" [b] | use [vault:name] for the token')
        self.assertEqual(vault.get("op"), "pmap")
        self.assertEqual(vault.get("aliases"), ["b"])
        self.assertIn("[vault:name]", vault.get("summary") or "")
        misplaced = board.parse_note('map +node person:y "Ann" | owner [should-not-alias]')
        self.assertEqual(misplaced.get("aliases"), [])
        self.assertIn("[should-not-alias]", misplaced.get("summary") or "")


class MergePreserve(unittest.TestCase):
    def test_merge_keeps_edges_aliases_refs(self):
        c = _conn()
        a = PM.add_node(c, "skv", "person", "a", "Alice", aliases=["A1"])
        b = PM.add_node(c, "skv", "person", "b", "Bob", aliases=["B1"])
        g = PM.add_node(c, "skv", "goal", "g", "Ship")
        c.execute("UPDATE map_nodes SET refs_json=? WHERE project=? AND id=?", ('["board:T1"]', "skv", a["id"]))
        c.commit()
        PM.add_edge(c, "skv", a["id"], "owns", g["id"])
        m = PM.merge_nodes(c, "skv", a["id"], b["id"])
        self.assertTrue(m.get("ok"), m)
        src = PM._load(c, "skv", a["id"])
        self.assertEqual(src["status"], "merged")
        self.assertEqual(src["merged_into"], b["id"])
        dst = PM._load(c, "skv", b["id"])
        self.assertTrue(any(PM.norm_alias(x) == "a1" or x == "Alice" for x in dst["aliases"]))
        self.assertTrue(any("T1" in str(x) for x in dst["refs"]))
        e = c.execute("SELECT src_id, dst_id FROM map_edges WHERE rel='owns'").fetchone()
        self.assertEqual(e[0], b["id"])
        self.assertEqual(e[1], g["id"])


class TurnLineSkeleton(unittest.TestCase):
    def test_indicator_and_cap(self):
        c = _conn()
        self.assertEqual(PM.turn_indicator(c, "skv"), "")
        PM.add_node(c, "skv", "area", "core", "Core")
        PM.add_node(c, "skv", "goal", "ship", "Ship")
        line = PM.turn_indicator(c, "skv")
        self.assertTrue(line.startswith("map: 2 nodes"))
        self.assertIn("map_query", line)
        sk = PM.skeleton(c, "skv")
        self.assertLessEqual(len(sk), PM.SKELETON_CHAR_CAP)
        self.assertLessEqual(len(sk) / 4.0, 220)
        resp = L.apply_payload({"facts": [], "seal": "x", "verdict": "pass", "active_project": "skv"}, {"step_one": True, "user": ""})
        self.assertTrue(resp.get("step_one"))


class PerProjectIds(unittest.TestCase):
    def test_same_id_two_projects(self):
        c = _conn()
        a = PM.add_node(c, "skv", "person", "den", "Denis SKV")
        b = PM.add_node(c, "inbox", "person", "den", "Denis inbox")
        self.assertTrue(a.get("ok") and b.get("ok"), (a, b))
        self.assertEqual(a["id"], b["id"])
        self.assertEqual(PM._load(c, "skv", a["id"])["title"], "Denis SKV")
        self.assertEqual(PM._load(c, "inbox", a["id"])["title"], "Denis inbox")
        g1 = PM.add_node(c, "skv", "goal", "g", "G1")
        g2 = PM.add_node(c, "inbox", "goal", "g", "G2")
        PM.add_edge(c, "skv", a["id"], "owns", g1["id"])
        PM.add_edge(c, "inbox", b["id"], "owns", g2["id"])
        q1 = PM.query(c, "skv", q=a["id"], depth=1)
        q2 = PM.query(c, "inbox", q=b["id"], depth=1)
        self.assertTrue(any(n["title"] == "G1" for n in q1["nodes"]))
        self.assertFalse(any(n["title"] == "G2" for n in q1["nodes"]))
        self.assertTrue(any(n["title"] == "G2" for n in q2["nodes"]))
        self.assertTrue(all(n.get("project") == "skv" for n in q1["nodes"]))
        m = PM.merge_nodes(c, "skv", a["id"], "person:other")
        self.assertFalse(m.get("ok"))
        other = PM.add_node(c, "skv", "person", "boss", "Boss")
        m2 = PM.merge_nodes(c, "skv", a["id"], other["id"])
        self.assertTrue(m2.get("ok"), m2)
        self.assertEqual(PM._load(c, "inbox", b["id"])["status"], "active")


class QueryHops(unittest.TestCase):
    def test_query_id_ru_depth_archive(self):
        c = _conn()
        p = PM.add_node(c, "skv", "person", "den", "Денис", aliases=["ёлка-алиас"])
        a = PM.add_node(c, "skv", "area", "core", "Core")
        g = PM.add_node(c, "skv", "goal", "ship", "Ship")
        PM.add_edge(c, "skv", p["id"], "owns", a["id"])
        PM.add_edge(c, "skv", a["id"], "part_of", g["id"])
        by_id = PM.query(c, "skv", q=p["id"], depth=1)
        ids = {n["id"] for n in by_id["nodes"]}
        self.assertIn(p["id"], ids)
        self.assertIn(a["id"], ids)
        self.assertNotIn(g["id"], ids)
        ru = PM.query(c, "skv", q="елка-алиас", depth=1)
        self.assertGreaterEqual(ru["n"], 1)
        d2 = PM.query(c, "skv", q=p["id"], depth=2)
        ids2 = {n["id"] for n in d2["nodes"]}
        self.assertIn(g["id"], ids2)
        PM.archive_node(c, "skv", g["id"])
        hid = PM.query(c, "skv", q="Ship", include_archived=False)
        self.assertEqual(hid["n"], 0)
        shown = PM.query(c, "skv", q="Ship", include_archived=True)
        self.assertGreaterEqual(shown["n"], 1)


class NoteCommitNoBoard(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self._old = shelves.BASE_DIR
        shelves.BASE_DIR = self.tmp.name
        shelves._ready.clear()

    def tearDown(self):
        shelves.BASE_DIR = self._old
        shelves._ready.clear()
        self.tmp.cleanup()

    def test_commit_does_not_add_note(self):
        uid = "t89u"
        board._conn(uid).close()
        out = board.apply_turn(
            uid,
            user_message="map work",
            search_as="skv",
            note='map +node person:den "Денис" | owner',
            draft="saved answer text here",
            session_id="s1",
        )
        self.assertEqual(out.get("verdict"), "pass")
        c = board._conn(uid)
        leak = c.execute(
            "SELECT item_id, title, body FROM board_items WHERE kind='note' AND removed=0 "
            "AND (title LIKE '%Денис%' OR body LIKE '%+node%' OR body LIKE '%map +node%')"
        ).fetchall()
        self.assertEqual(leak, [])
        nmap = c.execute("SELECT COUNT(*) FROM map_nodes WHERE id=?", ("person:den",)).fetchone()[0]
        self.assertEqual(nmap, 1)
        self.assertTrue(out.get("project_map") or (out.get("note_result") or {}).get("id"))


if __name__ == "__main__":
    unittest.main()
