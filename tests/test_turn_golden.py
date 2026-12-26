"""Golden contract for MCP turn and REST /api/v7/agent/turn, plus the v4 loop flag.

Temp files only. Fails if a watched prod database changes.
"""
import json
import os
import re
import sqlite3
import sys
import tempfile
import unittest

from app import server_time
from app import v4_loops

SEAL_RX = re.compile(
    r"🔐 SKV \| #\d+·[0-9a-fA-F]{4} \| \[READ [✓?]\] \[VERIFY [✓?]\] \[CORRECT ✓\] \[OUTPUT ✓\]"
)
PROD_DIR = "/data/skv/metadata_store"
WATCH = (
    "shared_master.db",
    "seal_counter.db",
    "seal_gap.db",
    "const_bind.db",
    "compact_state_rest.db",
    "compact_state_mcp.db",
)


def _stamp(path):
    if not os.path.exists(path):
        return None
    st = os.stat(path)
    return (st.st_size, st.st_mtime)


class ProdGuard(unittest.TestCase):
    def setUp(self):
        self.snaps = {name: _stamp(os.path.join(PROD_DIR, name)) for name in WATCH}
        self.names = set(os.listdir(PROD_DIR)) if os.path.isdir(PROD_DIR) else set()

    def tearDown(self):
        if os.path.isdir(PROD_DIR):
            # Live sqlite creates and drops -wal/-shm beside open databases.
            extra = {
                name for name in (set(os.listdir(PROD_DIR)) - self.names)
                if not name.endswith(("-wal", "-shm"))
            }
            self.assertEqual(extra, set(), "prod metadata_store gained %s" % sorted(extra))
        for name, before in self.snaps.items():
            after = _stamp(os.path.join(PROD_DIR, name))
            self.assertEqual(after, before, name)


class V4LoopFlagTests(ProdGuard):
    def test_loops_are_off_unless_the_flag_is_one(self):
        old = os.environ.get("SKV_V4_LOOPS_ENABLED")
        try:
            os.environ.pop("SKV_V4_LOOPS_ENABLED", None)
            self.assertFalse(v4_loops.enabled())
            self.assertEqual(v4_loops.loops_to_start(), ())
            os.environ["SKV_V4_LOOPS_ENABLED"] = "0"
            self.assertFalse(v4_loops.enabled())
            os.environ["SKV_V4_LOOPS_ENABLED"] = "1"
            self.assertTrue(v4_loops.enabled())
            self.assertEqual(
                v4_loops.loops_to_start(),
                ("neuro_loop", "consolidation_cycle", "session_evolver", "sleep_cycle"),
            )
        finally:
            if old is None:
                os.environ.pop("SKV_V4_LOOPS_ENABLED", None)
            else:
                os.environ["SKV_V4_LOOPS_ENABLED"] = old

    def test_lifespan_starts_loops_only_behind_the_flag(self):
        path = os.path.join(os.path.dirname(__file__), "..", "src", "app", "main.py")
        with open(path, encoding="utf-8") as fh:
            src = fh.read()
        self.assertIn("from app.v4_loops import enabled as _v4_loops_on", src)
        self.assertIn("if _v4_loops_on():", src)
        self.assertIn("start_bg_task(run_session_evolver())", src)
        self.assertIn("start_bg_task(run_sleep_cycle())", src)
        self.assertLess(src.index("if _v4_loops_on():"), src.index("start_bg_task(run_session_evolver())"))
        self.assertLess(src.index("if _v4_loops_on():"), src.index("start_bg_task(run_sleep_cycle())"))


class _TurnFixture(ProdGuard):
    def setUp(self):
        super().setUp()
        self.tmp = tempfile.mkdtemp()
        self.gap = os.path.join(self.tmp, "seal_gap.db")
        self.seals = os.path.join(self.tmp, "seals.log")
        self.shared = os.path.join(self.tmp, "shared.db")
        sqlite3.connect(self.shared).close()
        import app.semantic as semantic
        import app.account_memory as account_memory
        import sqlite3 as _sq
        from app.room.schema import ensure as _ensure_room
        from app.room.identity import token_hash
        self._semantic_base = semantic.BASE_DIR
        semantic.BASE_DIR = self.tmp
        self._ensure = account_memory.ensure_user_db
        account_memory.ensure_user_db = lambda *a, **k: None
        self._sqlite = _sq.connect

        def _guard(path, *args, **kwargs):
            text = path if isinstance(path, str) else ""
            if "/data/skv/" in text:
                raw = text.split("?")[0].replace("file:", "")
                dest = os.path.join(self.tmp, os.path.basename(raw) or "redirect.db")
                if not os.path.exists(dest):
                    fresh = self._sqlite(dest)
                    try:
                        _ensure_room(fresh)
                        fresh.execute(
                            "INSERT INTO agents (id, key_id, chain_id, name, display_name, role, token_hash, created_at, last_seen_at) "
                            "VALUES (?,?,?,?,?,'assistant',?,?,?)",
                            ("golden-agent", "k1", "ch_golden", "golden-agent", "golden-agent",
                             token_hash("golden-agent"), "2026-12-19", "2026-12-19"),
                        )
                        fresh.commit()
                    except Exception:
                        pass
                    fresh.close()
                path = ("file:%s?mode=ro" % dest) if text.startswith("file:") or "mode=ro" in text else dest
            return self._sqlite(path, *args, **kwargs)

        _sq.connect = _guard
        os.environ["SKV_SEAL_GAP_DB"] = self.gap
        os.environ["SKV_SEAL_LOG"] = self.seals
        os.environ["SKV_SHARED_DB"] = self.shared
        os.environ["SKV_NO_LOCAL_EMBEDDER"] = "1"
        self._env = ("SKV_SEAL_GAP_DB", "SKV_SEAL_LOG", "SKV_SHARED_DB")

    def tearDown(self):
        import sqlite3 as _sq
        import app.semantic as semantic
        import app.account_memory as account_memory
        _sq.connect = self._sqlite
        semantic.BASE_DIR = self._semantic_base
        account_memory.ensure_user_db = self._ensure
        for key in self._env:
            os.environ.pop(key, None)
        super().tearDown()

    def fake_http(self, *args, **kwargs):
        path = ""
        body = None
        for item in args:
            if isinstance(item, str) and item.startswith("/"):
                path = item
            elif isinstance(item, dict) and body is None:
                body = item
        if kwargs.get("body") is not None:
            body = kwargs["body"]
        if path.endswith("/constitution/status") or path == "/constitution/status":
            return {"installed": True, "installed_by": "golden@test", "status": 200}
        if path.endswith("/search") or path == "/search":
            return {"results": [{
                "event_id": "golden@test::remember_hit",
                "time": "2026-12-01",
                "summary": "golden memory hit about the harbor and the dock",
                "score": 0.9,
            }]}
        if path.endswith("/remember") or path == "/remember":
            self.saved_n = getattr(self, "saved_n", 0) + 1
            topic = (body or {}).get("topic") or ""
            return {"ok": True, "event_id": "golden@test::remember_%s_%d" % (topic or "turn", self.saved_n)}
        if "profile" in path:
            return {"ok": True, "profile": [{"id": "p1", "text": "golden rule"}]}
        if "board" in path:
            return {"board": [{"id": "T1", "status": "todo", "title": "golden"}]}
        if "cubes" in path:
            return {"results": []}
        if "seal_next" in path:
            return {"n": 4}
        if "step_zero" in path or "bootstrap" in path:
            return {"ok": True, "seal": 0, "continuity": {"raw": ""}}
        if path.startswith("/event/"):
            return {"ok": False, "status": 404, "error": "missing"}
        return {"ok": True}

    def assert_contract(self, body, *, compact=True, hit=""):
        self.assertIsInstance(body, dict)
        for key in ("verdict", "saved", "seal", "event_id"):
            self.assertIn(key, body, sorted(body))
        self.assertTrue(body["saved"])
        self.assertEqual(body["verdict"], "pass")
        self.assertIsInstance(body["seal"], str)
        self.assertRegex(body["seal"], SEAL_RX)
        self.assertTrue(body["event_id"])
        shown = []
        if "facts" in body:
            self.assertIsInstance(body["facts"], list)
            shown.extend(body["facts"])
        if isinstance(body.get("memory"), dict):
            self.assertIsInstance(body["memory"].get("hits"), list)
            shown.extend(body["memory"]["hits"])
        if hit:
            self.assertTrue(any(hit in json.dumps(item) for item in shown), shown)
        if "memory" in body:
            self.assertIsInstance(body["memory"], dict)
            self.assertIsInstance(body["memory"].get("hits"), list)
        if "profile" in body:
            self.assertIsInstance(body["profile"], (list, dict))
        if "board" in body:
            self.assertIsInstance(body["board"], list)
        if "actor" in body:
            self.assertIsInstance(body["actor"], str)
        if "server_time" in body:
            self.assertIsInstance(body["server_time"], str)
            self.assertRegex(body["server_time"], r"\d{4}-\d{2}-\d{2} \d{2}:\d{2}")


class RestGoldenTests(_TurnFixture):
    def test_saved_turn_recap_and_server_time(self):
        from app import rest_turn as RT
        from app import turn_watch_rest as TW
        from app import const_bind as CB
        import app.board as board
        import app.profile as profile

        old = (RT.DB, RT.COMPACT_DB, RT.SEAL_LOG, RT.SEAL_CTR_DB, RT._req, RT._seal_key, TW.DB, CB.DB,
               board.relevant, profile.relevant)
        RT._seal_key = lambda: b"golden-rest-seal-key"
        RT.DB = os.path.join(self.tmp, "rt.db")
        RT.COMPACT_DB = os.path.join(self.tmp, "compact.db")
        RT.SEAL_LOG = os.path.join(self.tmp, "seal.log")
        RT.SEAL_CTR_DB = os.path.join(self.tmp, "seal_ctr.db")
        TW.DB = os.path.join(self.tmp, "watch.db")
        CB.DB = os.path.join(self.tmp, "const.db")
        RT._req = self.fake_http
        board.relevant = lambda *a, **k: {"board": [{"id": "T1", "status": "todo", "title": "golden"}]}
        profile.relevant = lambda *a, **k: {"profile": [{"id": "p1", "text": "golden rule"}]}
        try:
            first = RT.turn(
                "sk_golden", "where is the harbor", "The harbor is east.",
                compact=True, agent_token="golden-agent", search_as="harbor location in memory",
                note="-", session_id="golden-rest",
            )
            self.assert_contract(first, hit="harbor")
            self.assertIsInstance(first.get("profile"), list)
            self.assertIsInstance(first.get("board"), list)
            self.assertNotEqual(first.get("error"), "BAD_TOKEN")
            if first.get("actor") is not None:
                self.assertIsInstance(first["actor"], str)
            unstamped = {k: v for k, v in first.items() if k != "server_time"}
            stamped = server_time.stamp_body(unstamped, "2026-12-19 20:00:00 UTC")
            self.assertEqual(stamped["server_time"], "2026-12-19 20:00:00 UTC")
            self.assertIs(server_time.stamp_body(stamped, "other"), stamped)
            second = RT.turn(
                "sk_golden", "and the dock", "The dock is west.",
                compact=True, agent_token="golden-agent", search_as="dock location in memory",
                msg_ref="t2u", note="-", session_id="golden-rest",
                recap=[{"ref": "t9u", "user": "where is the harbor", "answer": "The harbor is east."}],
            )
            self.assert_contract(second)
            self.assertGreaterEqual(second.get("recap_saved") or 0, 1)
            self.assertTrue(second.get("recap_event_ids"))
        finally:
            RT.DB, RT.COMPACT_DB, RT.SEAL_LOG, RT.SEAL_CTR_DB, RT._req, RT._seal_key, TW.DB, CB.DB, board.relevant, profile.relevant = old


class McpGoldenTests(_TurnFixture):
    def test_saved_turn_recap_and_server_time(self):
        mcp_root = os.path.join(os.path.dirname(__file__), "..", "mcp")
        if mcp_root not in sys.path:
            sys.path.insert(0, mcp_root)
        import mcp_skv as M
        import app.board as board
        import app.profile as profile

        fn = None
        for tool in M.mcp._tool_manager.list_tools():
            if tool.name == "turn":
                fn = tool.fn
                break
        self.assertIsNotNone(fn)
        old_req, old_db, old_rate = M._req, M.COMPACT_DB, M._rate_seal_suffix
        old_board, old_profile = board.relevant, profile.relevant
        M._req = self.fake_http
        M.COMPACT_DB = os.path.join(self.tmp, "mcp_compact.db")
        M._rate_seal_suffix = lambda *a, **k: ""
        board.relevant = lambda *a, **k: {"board": [{"id": "T1", "status": "todo", "title": "golden"}]}
        profile.relevant = lambda *a, **k: {"profile": [{"id": "p1", "text": "golden rule"}]}
        try:
            ctx_raw = fn(
                user_message="where is the harbor",
                compact=True,
                agent_token="golden-agent",
                search_as="harbor",
                note="-",
                session_id="golden-mcp",
            )
            ctx_body = json.loads(ctx_raw)
            self.assertTrue(any("harbor" in json.dumps(item) for item in (ctx_body.get("facts") or [])), ctx_body)
            raw = fn(
                user_message="where is the harbor",
                answer="The harbor is east.",
                compact=True,
                agent_token="golden-agent",
                search_as="harbor",
                msg_ref="t3u",
                note="-",
                session_id="golden-mcp",
            )
            body = json.loads(raw)
            self.assert_contract(body)
            self.assertIsInstance(body.get("server_time"), str)
            again = fn(
                user_message="and the dock",
                answer="The dock is west.",
                compact=True,
                agent_token="golden-agent",
                search_as="dock",
                msg_ref="t4u",
                note="-",
                session_id="golden-mcp",
                recap=[{"ref": "t3u", "user": "where is the harbor", "answer": "The harbor is east."}],
            )
            second = json.loads(again)
            self.assert_contract(second)
            self.assertGreaterEqual(second.get("recap_saved") or 0, 1)
            self.assertTrue(second.get("recap_event_ids"))
        finally:
            M._req, M.COMPACT_DB, M._rate_seal_suffix = old_req, old_db, old_rate
            board.relevant, profile.relevant = old_board, old_profile


class CoreGoldenTests(_TurnFixture):
    """Return strings of _turn_core. The stage split must keep these bytes of behavior."""

    def _open(self):
        mcp_root = os.path.join(os.path.dirname(__file__), "..", "mcp")
        if mcp_root not in sys.path:
            sys.path.insert(0, mcp_root)
        import mcp_skv as M
        self._old = (M._req, M.COMPACT_DB, M._rate_seal_suffix, M._active_key, M._not_installed_reply, M._seal_key)
        M._req = self.fake_http
        M._seal_key = lambda: b"golden-core-seal-key"
        M.COMPACT_DB = os.path.join(self.tmp, "mcp_compact.db")
        M._rate_seal_suffix = lambda *a, **k: ""
        M._active_key = lambda: "golden-core"
        M._TRACK.pop("golden-core", None)
        self.saved_n = 0
        self.M = M
        return M

    def _close(self):
        M = self.M
        M._req, M.COMPACT_DB, M._rate_seal_suffix, M._active_key, M._not_installed_reply, M._seal_key = self._old
        M._TRACK.pop("golden-core", None)

    def test_not_installed_returns_the_gate_string(self):
        M = self._open()
        try:
            M._not_installed_reply = lambda tool: '{"installed":false,"tool":"%s"}' % tool
            raw = M._turn_core(user_message="hi", answer="there", note="-")
            self.assertEqual(raw, '{"installed":false,"tool":"turn"}')
            self.assertEqual(self.saved_n, 0)
        finally:
            self._close()

    def test_context_without_draft_does_not_save(self):
        M = self._open()
        try:
            raw = M._turn_core(
                user_message="where is the harbor", search_as="harbor", note="-",
                session_id="golden-core", agent_token="golden-agent",
            )
            body = json.loads(raw)
            self.assertEqual(body.get("mode"), "context")
            self.assertIsInstance(body.get("facts"), list)
            self.assertIsInstance(body.get("self_check"), list)
            self.assertTrue(body["self_check"])
            self.assertNotIn("saved", body)
            self.assertEqual(self.saved_n, 0)
            self.assertTrue(any("harbor" in json.dumps(item) for item in body["facts"]), body["facts"])
        finally:
            self._close()

    def test_compact_context_without_draft_does_not_save(self):
        M = self._open()
        try:
            raw = M._turn_core(
                user_message="where is the harbor", search_as="harbor", note="-",
                session_id="golden-core", agent_token="golden-agent", compact=True,
            )
            body = json.loads(raw)
            self.assertEqual(body.get("mode"), "context")
            self.assertIsInstance(body.get("facts"), list)
            self.assertEqual(self.saved_n, 0)
        finally:
            self._close()

    def test_event_mode_returns_the_event_body(self):
        M = self._open()
        try:
            raw = M._turn_core(
                user_message="show the event", event_id="missing_ev", note="-",
                session_id="golden-core",
            )
            body = json.loads(raw)
            self.assertEqual(body, {
                "mode": "event",
                "event": {"ok": False, "status": 404, "error": "missing"},
            })
            self.assertEqual(self.saved_n, 0)
        finally:
            self._close()

    def test_invalid_cite_revises_and_skips_remember(self):
        M = self._open()
        try:
            raw = M._turn_core(
                user_message="where is the harbor",
                draft="The harbor is east [ev:not_real_id].",
                search_as="harbor", note="-", session_id="golden-core",
                agent_token="golden-agent",
            )
            body = json.loads(raw)
            self.assertEqual(body.get("verdict"), "revise")
            self.assertIs(body.get("saved"), False)
            self.assertIsNone(body.get("seal"))
            self.assertIn("not_real_id", body.get("invalid_ids") or [])
            self.assertEqual(self.saved_n, 0)
            self.assertIn("facts", body)
        finally:
            self._close()

    def test_saved_answer_then_identical_text_skips_second_write(self):
        M = self._open()
        try:
            kwargs = dict(
                user_message="where is the harbor",
                answer="The harbor is east.",
                compact=True,
                agent_token="golden-agent",
                search_as="harbor",
                note="-",
                session_id="golden-core",
            )
            first = json.loads(M._turn_core(**kwargs))
            self.assert_contract(first)
            n = self.saved_n
            self.assertGreaterEqual(n, 1)
            second = json.loads(M._turn_core(**kwargs))
            self.assertTrue(second.get("saved"))
            self.assertEqual(second.get("verdict"), "pass")
            self.assertEqual(second.get("event_id"), first.get("event_id"))
            self.assertEqual(second.get("seal"), first.get("seal"))
            self.assertEqual(self.saved_n, n)
        finally:
            self._close()

    def test_recap_only_returns_context_seal(self):
        M = self._open()
        try:
            raw = M._turn_core(
                user_message="and the dock",
                recap=[{"ref": "t9u", "user": "where is the harbor", "answer": "The harbor is east."}],
                search_as="dock", note="-", session_id="golden-core",
                agent_token="golden-agent",
            )
            body = json.loads(raw)
            self.assertEqual(body.get("mode"), "context+seal")
            self.assertGreaterEqual(body.get("recap_saved") or 0, 1)
            self.assertTrue(body.get("recap_event_ids"))
            self.assertTrue(body.get("seal"))
            self.assertIsInstance(body.get("facts"), list)
        finally:
            self._close()


if __name__ == "__main__":
    unittest.main()
