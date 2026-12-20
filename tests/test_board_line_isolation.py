"""Board isolation per memory line (chain_id).

Temporary databases only. Never touches /data/skv.
"""
import os
import sqlite3
import tempfile
import unittest

from app import api_keys
from app import board
from app import memory_lines
from app import session_bootstrap as sb
from app import shelves


class BoardLineIsolationTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.old_shelf = shelves.BASE_DIR
        self.old_master = memory_lines.MASTER
        self.old_ak_master = api_keys.MASTER_DB

        shelves.BASE_DIR = self.tmp.name
        self.master_path = os.path.join(self.tmp.name, "shared_master.db")
        memory_lines.MASTER = self.master_path
        api_keys.MASTER_DB = self.master_path

        self.uid = "iso_owner@example.com"
        self.primary_chain = "ch_main_001"
        self.secondary_chain = "ch_tires_002"
        self.third_chain = "ch_personal_003"

        conn = sqlite3.connect(self.master_path)
        try:
            conn.executescript(
                """
                CREATE TABLE user_api_keys (
                    user_id TEXT,
                    api_key TEXT,
                    is_active INTEGER,
                    created_at TEXT,
                    key_prefix TEXT,
                    label TEXT,
                    name TEXT,
                    kind TEXT,
                    chain_id TEXT,
                    expires_at TEXT
                );
                """
            )
            conn.execute(
                "INSERT INTO user_api_keys VALUES (?, 'sk_main_key', 1, '2026-01-01', 'sk_main', 'main', 'main', 'agent', ?, NULL)",
                (self.uid, self.primary_chain),
            )
            conn.execute(
                "INSERT INTO user_api_keys VALUES (?, 'sk_tires_key', 1, '2026-01-01', 'sk_tire', 'tires', 'tires', 'agent', ?, NULL)",
                (self.uid, self.secondary_chain),
            )
            conn.execute(
                "INSERT INTO user_api_keys VALUES (?, 'sk_pers_key', 1, '2026-01-01', 'sk_pers', 'personal', 'personal', 'agent', ?, NULL)",
                (self.uid, self.third_chain),
            )
            conn.commit()
        finally:
            conn.close()

    def tearDown(self):
        shelves.BASE_DIR = self.old_shelf
        memory_lines.MASTER = self.old_master
        api_keys.MASTER_DB = self.old_ak_master
        self.tmp.cleanup()

    def _seed_legacy_and_primary(self):
        # Legacy items (chain_id='') as existed before line isolation
        t_legacy = board.act(self.uid, "T01", "add", "legacy SKV task body", "task", "Legacy SKV task", project="skv")
        r_legacy = board.act(self.uid, "R_backup", "add", "[vault:gpg_key]", "resource", "Offsite backup GPG", project="skv")
        # New item explicitly created on primary chain
        t_primary = board.act(
            self.uid, "T02", "add", "primary chain task body", "task", "Primary chain task",
            project="skv", chain_id=self.primary_chain,
        )
        return t_legacy["id"], r_legacy["id"], t_primary["id"]

    def test_idempotent_chain_id_column_migration(self):
        # Create an old-style board_items table without chain_id
        c = shelves.connect(self.uid)
        try:
            c.execute(
                "CREATE TABLE board_items (item_id TEXT PRIMARY KEY, kind TEXT, title TEXT, body TEXT, "
                "status TEXT, updated_at TEXT, removed INTEGER DEFAULT 0, important INTEGER DEFAULT 0)"
            )
            c.execute(
                "INSERT INTO board_items VALUES ('T99', 'task', 'Pre-migration task', 'old body', 'todo', datetime('now'), 0, 0)"
            )
            c.commit()
        finally:
            c.close()

        # Calling _conn twice must be idempotent and preserve the legacy row with chain_id=''
        c1 = board._conn(self.uid)
        cols = {r[1] for r in c1.execute("PRAGMA table_info(board_items)")}
        row = c1.execute("SELECT chain_id FROM board_items WHERE item_id='T99'").fetchone()
        c1.close()
        self.assertIn("chain_id", cols)
        self.assertEqual(row[0], "")

        c2 = board._conn(self.uid)
        c2.close()

        prim_ids = {i["item_id"] for i in board.items(self.uid, include_closed=True, chain_id=self.primary_chain)}
        sec_ids = {i["item_id"] for i in board.items(self.uid, include_closed=True, chain_id=self.secondary_chain)}
        self.assertIn("T99", prim_ids)
        self.assertEqual(sec_ids, set())

    def test_primary_sees_legacy_and_own_secondary_sees_empty(self):
        t_leg, r_leg, t_prim = self._seed_legacy_and_primary()

        prim_items = board.items(self.uid, include_closed=True, chain_id=self.primary_chain)
        prim_ids = {i["item_id"] for i in prim_items}
        self.assertIn(t_leg, prim_ids)
        self.assertIn(r_leg, prim_ids)
        self.assertIn(t_prim, prim_ids)
        self.assertIn("P_SKV", prim_ids)
        self.assertIn("MAP_SKV_CODE", prim_ids)

        # Secondary line must see completely empty board everywhere
        self.assertEqual(board.items(self.uid, include_closed=True, chain_id=self.secondary_chain), [])
        self.assertEqual(board.items(self.uid, include_closed=False, chain_id=self.secondary_chain), [])
        self.assertEqual(board.for_line(board.items(self.uid, include_closed=True), self.secondary_chain, uid=self.uid), [])
        rendered_sec = board.render(self.uid, 2000, chain_id=self.secondary_chain)
        for leaked in ("Legacy SKV task", "Primary chain task", "SKV Network", "Offsite backup GPG", "TASKS:", "FOLDERS:", "RESOURCES:", "MAPS:"):
            self.assertNotIn(leaked, rendered_sec)
        self.assertEqual(board.relevant(self.uid, "Legacy SKV task T01", "", 3, chain_id=self.secondary_chain)["board"], [])

        foc_sec = board.focus(self.uid, chain_id=self.secondary_chain)
        self.assertEqual(foc_sec["doing"], [])
        self.assertEqual(foc_sec["waiting"], [])
        self.assertNotIn("Legacy SKV task", foc_sec["text"])
        self.assertNotIn("SKV Network", foc_sec["text"])
        self.assertNotIn("Offsite backup GPG", foc_sec["text"])

        # Bootstrap helpers must also respect chain_id
        self.assertEqual(sb._board_count(self.uid, self.secondary_chain), 0)
        self.assertEqual(sb._board_compact(self.uid, self.secondary_chain)["open_count"], 0)
        self.assertEqual(sb._board_compact(self.uid, self.secondary_chain)["text"], "")
        self.assertEqual(sb._board(self.uid, 500, self.secondary_chain)["open_count"], 0)
        self.assertGreater(sb._board_count(self.uid, self.primary_chain), 0)

        # for_recall must not leak primary board to secondary line
        recall_sec = board.for_recall(self.uid, "s_sec", {"board_enabled": True}, force=True, chain_id=self.secondary_chain)
        self.assertNotIn("Legacy SKV task", recall_sec)
        self.assertNotIn("SKV Network", recall_sec)
        self.assertIn("Legacy SKV task", board.for_recall(self.uid, "s_prim", {"board_enabled": True}, force=True, chain_id=self.primary_chain))

    def test_secondary_lifecycle_isolated_and_cannot_mutate_primary(self):
        t_leg, r_leg, t_prim = self._seed_legacy_and_primary()

        # Secondary line creates, updates, starts, adds subtask, and completes its own task
        added = board.act(
            self.uid, "", "add", "Order 20 winter tires", "task", "Order winter tires",
            chain_id=self.secondary_chain,
        )
        sec_id = added["id"]
        self.assertEqual(added["item"]["chain_id"], self.secondary_chain)

        sub = board.act(
            self.uid, "", "add_subtask", "Check supplier stock", "task", "Supplier stock",
            parent_id=sec_id, chain_id=self.secondary_chain,
        )
        sub_id = sub["id"]
        self.assertEqual(sub["item"]["chain_id"], self.secondary_chain)

        board.act(self.uid, sec_id, "start", chain_id=self.secondary_chain)
        board.act(self.uid, sec_id, "update", title="Order 24 winter tires", chain_id=self.secondary_chain)
        board.act(self.uid, sub_id, "done", result="Stock confirmed at warehouse", chain_id=self.secondary_chain)

        # Secondary sees ONLY its own items
        sec_all = board.items(self.uid, include_closed=True, chain_id=self.secondary_chain)
        self.assertEqual({i["item_id"] for i in sec_all}, {sec_id, sub_id})
        sec_open = board.items(self.uid, include_closed=False, chain_id=self.secondary_chain)
        self.assertEqual([i["item_id"] for i in sec_open], [sec_id])
        self.assertEqual(sec_open[0]["title"], "Order 24 winter tires")
        self.assertEqual(sec_open[0]["status"], "doing")

        sec_rel = board.relevant(self.uid, "winter tires order", "", 3, chain_id=self.secondary_chain)
        self.assertEqual([x["id"] for x in sec_rel["board"]], [sec_id])

        # Primary does NOT see secondary's items anywhere
        prim_ids = {i["item_id"] for i in board.items(self.uid, include_closed=True, chain_id=self.primary_chain)}
        self.assertNotIn(sec_id, prim_ids)
        self.assertNotIn(sub_id, prim_ids)
        self.assertNotIn("winter tires", board.render(self.uid, 2000, chain_id=self.primary_chain))
        self.assertEqual(board.relevant(self.uid, "winter tires order", "", 3, chain_id=self.primary_chain)["board"], [])

        # Third line sees empty board (neither primary nor secondary)
        self.assertEqual(board.items(self.uid, include_closed=True, chain_id=self.third_chain), [])

        # Secondary line CANNOT mutate primary line's legacy or primary-tagged items
        for target_id in (t_leg, t_prim, r_leg):
            for act_kw in (
                {"action": "update", "title": "hacked"},
                {"action": "start"},
                {"action": "done", "result": "hacked completion"},
                {"action": "cancel", "result": "hacked cancel"},
                {"action": "remove"},
                {"action": "park"},
                {"action": "important"},
            ):
                with self.assertRaises(KeyError):
                    board.act(self.uid, target_id, chain_id=self.secondary_chain, **act_kw)
            with self.assertRaises(ValueError):
                board.act(
                    self.uid, "", "add_subtask", "cross-line subtask", "task", "Cross subtask",
                    parent_id=target_id, chain_id=self.secondary_chain,
                )

        # Turn note from secondary line cannot close primary task; new note is tagged with secondary_chain
        blocked = board.apply_turn(
            self.uid, user_message="close it", note=f"done {t_leg}: trying to close primary",
            draft="ok", session_id="s_sec", chain_id=self.secondary_chain,
        )
        self.assertFalse(blocked["saved"])
        self.assertTrue(blocked.get("board_note_blocked"))

        note_turn = board.apply_turn(
            self.uid, user_message="tire shop decision", note="Use Nokian supplier for winter season",
            draft="noted", session_id="s_sec", chain_id=self.secondary_chain,
        )
        self.assertTrue(note_turn["saved"])
        sec_titles = [i["title"] for i in board.items(self.uid, include_closed=True, chain_id=self.secondary_chain)]
        self.assertTrue(any("Nokian" in t for t in sec_titles))
        prim_titles = [i["title"] for i in board.items(self.uid, include_closed=True, chain_id=self.primary_chain)]
        self.assertFalse(any("Nokian" in t for t in prim_titles))

        # Primary items remain completely untouched
        prim_by_id = {i["item_id"]: i for i in board.items(self.uid, include_closed=True, chain_id=self.primary_chain)}
        self.assertEqual(prim_by_id[t_leg]["title"], "Legacy SKV task")
        self.assertEqual(prim_by_id[t_leg]["status"], "todo")
        self.assertEqual(prim_by_id[t_prim]["title"], "Primary chain task")
        self.assertEqual(prim_by_id[t_prim]["status"], "todo")

        # Primary line also cannot mutate secondary line's task
        with self.assertRaises(KeyError):
            board.act(self.uid, sec_id, "remove", chain_id=self.primary_chain)

    def test_primary_task_cap_does_not_block_secondary_line(self):
        # Fill primary line inbox to cap
        for i in range(board.BOARD_OPEN_TASK_CAP):
            board.act(self.uid, "", "add", f"primary task {i}", "task", f"Primary {i}", project="inbox", chain_id=self.primary_chain)
        # Primary hits cap
        with self.assertRaises(ValueError):
            board.act(self.uid, "", "add", "overflow", "task", "Overflow", project="inbox", chain_id=self.primary_chain)
        # Secondary line has 0 tasks and MUST succeed
        res = board.act(self.uid, "", "add", "first tire task", "task", "First tire task", project="inbox", chain_id=self.secondary_chain)
        self.assertEqual(res["item"]["chain_id"], self.secondary_chain)

    def test_active_project_recovers_from_empty_unpinned_inbox_preserving_isolation_and_pin(self):
        # Seed 'skv' folder with open tasks & notes on primary_chain; leave 'inbox' with 0 open items
        board.act(self.uid, "", "add", "SKV folder", "folder", "SKV Network", project="skv", chain_id=self.primary_chain)
        board.act(self.uid, "", "add", "Polish live turn bugs", "task", "Polish live turn", project="skv", chain_id=self.primary_chain)
        board.act(self.uid, "", "add", "Keep TTL notes fresh", "note", "TTL note", project="skv", ttl="24h", chain_id=self.primary_chain)

        # Simulate stale persisted unpinned active_project='inbox' from before primary_chain_id fix
        board._sess_save(self.uid, "s_stale", "inbox", "oldhash", 5, 1, layer_shown=1, pinned=0, layer_base=1, proj_h="p0")

        # Turn with generic message (no project trigger) on primary_chain must recover to 'skv'
        res_prim = board.apply_turn(
            self.uid,
            user_message="доброе утро, что делаем сегодня?",
            note="-",
            session_id="s_stale",
            chain_id=self.primary_chain,
        )
        self.assertEqual(res_prim["active_project"], "skv")
        self.assertIn("skv (", res_prim["project_folder"])
        self.assertIn("open:1 tasks, 1 notes", res_prim["project_folder"])

        # Isolated empty secondary chain (e.g. tire-shop) must STILL see 0 tasks and 'inbox'
        res_sec = board.apply_turn(
            self.uid,
            user_message="доброе утро, что делаем сегодня?",
            note="-",
            session_id="s_sec_empty",
            chain_id=self.secondary_chain,
        )
        self.assertEqual(res_sec["active_project"], "inbox")
        self.assertIn("open:0 tasks, 0 notes", res_sec["project_folder"])

        # Explicitly pinned 'inbox' on primary_chain must be preserved (never overridden)
        board._sess_save(self.uid, "s_pinned_inbox", "inbox", "h1", 2, 1, layer_shown=1, pinned=1, layer_base=1, proj_h="p1")
        res_pin = board.apply_turn(
            self.uid,
            user_message="доброе утро",
            note="-",
            session_id="s_pinned_inbox",
            chain_id=self.primary_chain,
        )
        self.assertEqual(res_pin["active_project"], "inbox")
        self.assertTrue(res_pin.get("pinned"))


if __name__ == "__main__":
    unittest.main()
