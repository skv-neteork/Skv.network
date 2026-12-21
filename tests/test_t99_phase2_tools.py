"""T99 Phase 2 tests: 39 -> 16 public MCP tools consolidation, schema slimming,
embedded identify in step_zero, consolidated routers, backward-compatible tools/call
aliases, and removal of court_* and sandbox_run from public MCP.
"""
import asyncio
import json
import os
import sys
import unittest
from unittest import mock

_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
_SRC = os.path.join(_ROOT, "src")
_MCP = os.path.join(_ROOT, "mcp")
for _p in (_SRC, _MCP):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import mcp_skv as m
import tools_board as tb
import tools_cubes as tc
import tools_drive as td
import tools_room as tr
from app import mcp_public_tools

EXPECTED_PUBLIC_16 = {
    "turn",
    "step_zero",
    "constitution",
    "memory_search",
    "memory_import_text",
    "board",
    "file_lock",
    "cube_search",
    "cube_get",
    "cube_create",
    "cube_act",
    "feedback_submit",
    "consult",
    "drive",
    "joint",
    "vault_inject",
}

REMOVED_FROM_PUBLIC_LIST = {
    "court_case",
    "court_removal_request",
    "sandbox_run",
    "memory_start",
    "turn_stats",
    "memory_recall_later",
    "memory_recall_status",
    "identify",
    "constitution_status",
    "constitution_install",
    "constitution_get",
    "board_list",
    "board_act",
    "file_claim",
    "file_check",
    "file_release",
    "cube_install",
    "cube_vote",
    "cube_confirm",
    "cube_link",
    "cube_consent",
    "consult_accept",
    "drive_connect",
    "drive_list",
    "drive_put",
    "drive_read",
    "drive_sync",
    "joint_project",
    "joint_search",
}

BLOCKED_ON_PUBLIC_DISPATCH = {"court_case", "court_removal_request", "sandbox_run"}

HIDDEN_COMPAT_ALIASES = {
    "identify",
    "constitution_status",
    "constitution_install",
    "constitution_get",
    "memory_start",
    "turn_stats",
    "memory_recall_later",
    "memory_recall_status",
    "board_list",
    "board_act",
    "file_claim",
    "file_check",
    "file_release",
    "cube_install",
    "cube_vote",
    "cube_confirm",
    "cube_link",
    "cube_consent",
    "consult_accept",
    "drive_connect",
    "drive_list",
    "drive_put",
    "drive_read",
    "drive_sync",
    "joint_project",
    "joint_search",
}

# Measured baseline before T99 Phase 2 (39 tools)
BASELINE_39_TOOLS_LIST_BYTES = 23737


def _tools_list_payload():
    tools = m.mcp._tool_manager.list_tools()
    return [
        {
            "name": t.name,
            "title": getattr(t, "title", None),
            "description": t.description,
            "inputSchema": t.parameters,
            "annotations": t.annotations.model_dump() if hasattr(t.annotations, "model_dump") else t.annotations,
        }
        for t in tools
    ]


class TestT99Phase2ToolsList(unittest.TestCase):
    def test_exact_16_public_tools_and_sync(self):
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("SKV_MCP_PROFILE", None)
            tools = m.mcp._tool_manager.list_tools()
        names = {t.name for t in tools}
        self.assertEqual(len(tools), 16)
        self.assertEqual(names, EXPECTED_PUBLIC_16)
        self.assertEqual(set(m.VISIBLE), EXPECTED_PUBLIC_16)
        self.assertEqual(set(mcp_public_tools.VISIBLE), EXPECTED_PUBLIC_16)
        for removed in REMOVED_FROM_PUBLIC_LIST:
            self.assertNotIn(removed, names)

    def test_tools_list_bytes_significantly_reduced(self):
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("SKV_MCP_PROFILE", None)
            payload = _tools_list_payload()
        size_bytes = len(json.dumps(payload, ensure_ascii=False).encode("utf-8"))
        self.assertLess(size_bytes, BASELINE_39_TOOLS_LIST_BYTES * 0.65)
        self.assertLess(size_bytes, 15000)

    def test_turn_and_memory_search_schemas_slimmed_but_handler_accepts_legacy(self):
        turn_tool = m.mcp._tool_manager.get_tool("turn")
        ms_tool = m.mcp._tool_manager.get_tool("memory_search")
        turn_props = set(turn_tool.parameters.get("properties", {}))
        ms_props = set(ms_tool.parameters.get("properties", {}))

        # Obsolete/duplicate legacy params removed from advertised inputSchema
        for legacy in ("compact", "answer", "draft_summary", "used_fact_ids", "context_compacted"):
            self.assertNotIn(legacy, turn_props)
            # Handler arg_model still accepts them for backward compatibility
            self.assertIn(legacy, turn_tool.fn_metadata.arg_model.model_fields)

        for legacy in ("mode", "focus_event_id", "budget_tokens", "limit"):
            self.assertNotIn(legacy, ms_props)
            self.assertIn(legacy, ms_tool.fn_metadata.arg_model.model_fields)

        # Essential params remain advertised
        for req in ("user_message", "draft", "msg_ref", "agent_token", "recap", "used_ids", "note"):
            self.assertIn(req, turn_props)
        for req in ("query", "search_as", "since", "until", "date", "lines", "deep"):
            self.assertIn(req, ms_props)


class TestStepZeroEmbeddedIdentify(unittest.TestCase):
    def test_step_zero_with_agent_name_identifies_and_returns_token(self):
        calls = []

        def fake_identify(name, role="", client_hint="", session_id=""):
            calls.append(("identify", name, role, client_hint, session_id))
            return json.dumps({
                "ok": True,
                "agent_id": "ag_gemini",
                "agent_token": "tok_secret_123",
                "session_id": session_id or "s_new",
            })

        def fake_remote(page, force, agent_token, session_id, context_state, light=False, last_msg_ref=""):
            calls.append(("remote", page, agent_token, session_id))
            return json.dumps({"page": page, "pages": 1, "done": True, "text": "PACK888"})

        with mock.patch.dict(tr._RAW, {"identify": fake_identify}, clear=False), \
             mock.patch.object(tr, "_room_local", return_value=False), \
             mock.patch.object(tr, "_step_zero_remote", side_effect=fake_remote):
            raw = tr._RAW["step_zero"](page=1, agent_name="gemini", role="reviewer", client="cli")
            data = json.loads(raw)

        self.assertTrue(data["identified"])
        self.assertEqual(data["agent_token"], "tok_secret_123")
        self.assertEqual(data["agent_id"], "ag_gemini")
        self.assertEqual(data["text"], "PACK888")
        self.assertEqual(calls[0], ("identify", "gemini", "reviewer", "cli", ""))
        self.assertEqual(calls[1], ("remote", 1, "tok_secret_123", "s_new"))

    def test_step_zero_identify_failure_returns_error(self):
        def fake_identify_err(name, role="", client_hint="", session_id=""):
            return json.dumps({"ok": False, "error": "BAD_NAME"})

        with mock.patch.dict(tr._RAW, {"identify": fake_identify_err}, clear=False):
            data = json.loads(tr._RAW["step_zero"](page=1, agent_name="bad name!"))
        self.assertFalse(data["ok"])
        self.assertEqual(data["error"], "BAD_NAME")


class TestConsolidatedToolDispatch(unittest.TestCase):
    def test_constitution_dispatches_all_actions(self):
        calls = []
        fake = {
            "constitution_status": lambda: (calls.append(("status",)), json.dumps({"ok": True, "op": "status"}))[1],
            "constitution_install": lambda user_confirmed=False: (calls.append(("install", user_confirmed)), json.dumps({"ok": True, "op": "install"}))[1],
            "constitution_get": lambda page=1: (calls.append(("get", page)), json.dumps({"ok": True, "op": "get"}))[1],
        }
        with mock.patch.dict(tc._RAW, fake, clear=False):
            self.assertEqual(json.loads(tc._RAW["constitution"](action="status"))["op"], "status")
            self.assertEqual(json.loads(tc._RAW["constitution"](action="install", user_confirmed=True))["op"], "install")
            self.assertEqual(json.loads(tc._RAW["constitution"](action="get", page=2))["op"], "get")
            err = json.loads(tc._RAW["constitution"](action="bogus"))
            self.assertFalse(err["ok"])
        self.assertEqual(calls, [("status",), ("install", True), ("get", 2)])

    def test_board_dispatches_list_and_act(self):
        calls = []
        fake = {
            "board_list": lambda history=0, status="": (calls.append(("list", history, status)), json.dumps({"ok": True, "op": "list"}))[1],
            "board_act": lambda **kw: (calls.append(("act", kw["action"], kw.get("item_id"))), json.dumps({"ok": True, "op": kw["action"]}))[1],
        }
        with mock.patch.dict(tb._RAW, fake, clear=False):
            self.assertEqual(json.loads(tb._RAW["board"](action="list", status="todo", history=5))["op"], "list")
            for act in ("add", "start", "done", "claim", "release", "remove"):
                self.assertEqual(json.loads(tb._RAW["board"](action=act, item_id="T01"))["op"], act)
        self.assertEqual(calls[0], ("list", 5, "todo"))
        self.assertEqual([c[1] for c in calls[1:]], ["add", "start", "done", "claim", "release", "remove"])

    def test_file_lock_dispatches_all_actions(self):
        calls = []
        fake = {
            "file_claim": lambda **kw: (calls.append(("claim", kw["path"])), json.dumps({"ok": True, "op": "claim"}))[1],
            "file_check": lambda **kw: (calls.append(("check", kw["path"])), json.dumps({"ok": True, "op": "check"}))[1],
            "file_release": lambda **kw: (calls.append(("release", kw["path"])), json.dumps({"ok": True, "op": "release"}))[1],
        }
        with mock.patch.dict(tr._RAW, fake, clear=False):
            self.assertEqual(json.loads(tr._RAW["file_lock"](action="claim", path="x.py"))["op"], "claim")
            self.assertEqual(json.loads(tr._RAW["file_lock"](action="check", path="x.py"))["op"], "check")
            self.assertEqual(json.loads(tr._RAW["file_lock"](action="release", path="x.py"))["op"], "release")
            self.assertFalse(json.loads(tr._RAW["file_lock"](action="bad", path="x.py"))["ok"])
        self.assertEqual(calls, [("claim", "x.py"), ("check", "x.py"), ("release", "x.py")])

    def test_cube_act_dispatches_all_actions(self):
        calls = []
        fake = {
            "cube_install": lambda **kw: (calls.append(("install", kw["cube_id"], kw["user_confirmed"])), json.dumps({"ok": True, "op": "install"}))[1],
            "cube_vote": lambda **kw: (calls.append(("vote", kw["cube_id"], kw["vote"])), json.dumps({"ok": True, "op": "vote"}))[1],
            "cube_confirm": lambda **kw: (calls.append(("confirm", kw["cube_id"], kw["outcome"])), json.dumps({"ok": True, "op": "confirm"}))[1],
            "cube_link": lambda **kw: (calls.append(("link", kw["src"], kw["dst"])), json.dumps({"ok": True, "op": "link"}))[1],
            "cube_consent": lambda **kw: (calls.append(("consent", kw["action"], kw["msg_ref"])), json.dumps({"ok": True, "op": "consent"}))[1],
        }
        with mock.patch.dict(tc._RAW, fake, clear=False):
            self.assertEqual(json.loads(tc._RAW["cube_act"](action="install", cube_id="c1", user_confirmed=True))["op"], "install")
            self.assertEqual(json.loads(tc._RAW["cube_act"](action="vote", cube_id="c1", vote=1))["op"], "vote")
            self.assertEqual(json.loads(tc._RAW["cube_act"](action="confirm", cube_id="c1", outcome="ok", evidence="ran"))["op"], "confirm")
            self.assertEqual(json.loads(tc._RAW["cube_act"](action="link", src="c1", dst="c2"))["op"], "link")
            self.assertEqual(json.loads(tc._RAW["cube_act"](action="consent", consent_action="notice_shown", msg_ref="m1"))["op"], "consent")
            self.assertFalse(json.loads(tc._RAW["cube_act"](action="unknown"))["ok"])
        self.assertEqual(calls, [
            ("install", "c1", True),
            ("vote", "c1", 1),
            ("confirm", "c1", "ok"),
            ("link", "c1", "c2"),
            ("consent", "notice_shown", "m1"),
        ])

    def test_consult_dispatches_ask_accept_usage(self):
        reqs = []

        def fake_req(method, path, body=None, params=None, base=None):
            if path == "/constitution/status":
                return {"installed": True}
            reqs.append((method, path, body))
            return {"ok": True, "path": path}

        with mock.patch.object(m, "_req", side_effect=fake_req):
            self.assertEqual(json.loads(m.consult(action="usage"))["path"], "/consult/usage")
            self.assertEqual(json.loads(m.consult(action="ask", task="check", consent=True))["path"], "/consult")
            self.assertEqual(json.loads(m.consult(action="accept", consult_id=7, which="synthesis", as_kind="note"))["path"], "/consult/accept")
            self.assertFalse(json.loads(m.consult(action="nope"))["ok"])
        self.assertEqual([(x[0], x[1]) for x in reqs], [
            ("GET", "/consult/usage"),
            ("POST", "/consult"),
            ("POST", "/consult/accept"),
        ])

    def test_drive_dispatches_all_actions(self):
        calls = []
        fake = {
            "drive_connect": lambda code="": (calls.append(("connect", code)), json.dumps({"ok": True, "op": "connect"}))[1],
            "drive_list": lambda: (calls.append(("list",)), json.dumps({"ok": True, "op": "list"}))[1],
            "drive_put": lambda **kw: (calls.append(("put", kw["name"])), json.dumps({"ok": True, "op": "put"}))[1],
            "drive_read": lambda **kw: (calls.append(("read", kw["file_id"])), json.dumps({"ok": True, "op": "read"}))[1],
            "drive_sync": lambda: (calls.append(("sync",)), json.dumps({"ok": True, "op": "sync"}))[1],
        }
        with mock.patch.dict(td._RAW, fake, clear=False):
            self.assertEqual(json.loads(td._RAW["drive"](action="connect", code="abc"))["op"], "connect")
            self.assertEqual(json.loads(td._RAW["drive"](action="list"))["op"], "list")
            self.assertEqual(json.loads(td._RAW["drive"](action="put", name="a.txt", description="d", text="hi"))["op"], "put")
            self.assertEqual(json.loads(td._RAW["drive"](action="read", file_id="f1"))["op"], "read")
            self.assertEqual(json.loads(td._RAW["drive"](action="sync"))["op"], "sync")
            self.assertFalse(json.loads(td._RAW["drive"](action="bad"))["ok"])
        self.assertEqual(calls, [
            ("connect", "abc"),
            ("list",),
            ("put", "a.txt"),
            ("read", "f1"),
            ("sync",),
        ])

    def test_joint_dispatches_all_project_and_search_actions(self):
        reqs = []

        def fake_req(method, path, body=None, params=None, base=None):
            if path == "/constitution/status":
                return {"installed": True}
            reqs.append((method, path, body))
            return {"ok": True, "path": path}

        with mock.patch.object(m, "_req", side_effect=fake_req):
            self.assertEqual(json.loads(m.joint(action="list"))["path"], "/joint/projects")
            self.assertEqual(json.loads(m.joint(action="create", title="Alpha"))["path"], "/joint/projects")
            self.assertEqual(json.loads(m.joint(action="invite", project_id="jp_1", email="b@x.com"))["path"], "/joint/projects/jp_1/invite")
            self.assertEqual(json.loads(m.joint(action="invites"))["path"], "/joint/invites")
            self.assertEqual(json.loads(m.joint(action="accept", project_id="jp_1"))["path"], "/joint/projects/jp_1/accept")
            self.assertEqual(json.loads(m.joint(action="info", project_id="jp_1"))["path"], "/joint/projects/jp_1")
            self.assertEqual(json.loads(m.joint(action="revoke", project_id="jp_1", email="b@x.com"))["path"], "/joint/projects/jp_1/revoke")
            self.assertEqual(json.loads(m.joint(action="leave", project_id="jp_1"))["path"], "/joint/projects/jp_1/leave")
            self.assertEqual(json.loads(m.joint(action="close", project_id="jp_1"))["path"], "/joint/projects/jp_1/close")
            self.assertEqual(json.loads(m.joint(action="search", query="deploy", limit=5))["path"], "/joint/search")
            self.assertFalse(json.loads(m.joint(action="bad"))["ok"])

        self.assertEqual([(x[0], x[1]) for x in reqs], [
            ("GET", "/joint/projects"),
            ("POST", "/joint/projects"),
            ("POST", "/joint/projects/jp_1/invite"),
            ("GET", "/joint/invites"),
            ("POST", "/joint/projects/jp_1/accept"),
            ("GET", "/joint/projects/jp_1"),
            ("POST", "/joint/projects/jp_1/revoke"),
            ("POST", "/joint/projects/jp_1/leave"),
            ("POST", "/joint/projects/jp_1/close"),
            ("POST", "/joint/search"),
        ])


class TestPublicDispatchAliasesAndBlocks(unittest.TestCase):
    def test_backward_compatible_aliases_registered_for_tools_call(self):
        tm = m.mcp._tool_manager
        for alias in HIDDEN_COMPAT_ALIASES:
            self.assertIsNotNone(tm.get_tool(alias), f"Missing backward-compat tools/call alias: {alias}")

    def test_court_and_sandbox_rejected_on_public_tools_call(self):
        tm = m.mcp._tool_manager
        for blocked in BLOCKED_ON_PUBLIC_DISPATCH:
            self.assertIsNone(tm.get_tool(blocked), f"Blocked tool should not be registered: {blocked}")
            with self.assertRaises(Exception):
                asyncio.run(tm.call_tool(blocked, {}))

    def test_hidden_alias_call_tool_executes(self):
        tm = m.mcp._tool_manager
        with mock.patch.object(m, "_req", return_value={"ok": True, "hits": []}):
            res = asyncio.run(tm.call_tool("joint_search", {"query": "ping"}))
        # FastMCP returns string or list of content depending on wrap_output
        text = res if isinstance(res, str) else json.dumps(res)
        self.assertIn("hits", text)


if __name__ == "__main__":
    unittest.main()
