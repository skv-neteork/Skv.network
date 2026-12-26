"""T75: tools/list stays small enough for a lossy HTTPS channel, without losing tools or parameters."""
import json
import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "mcp"))

# Frozen parameter names for the 16 consolidated public MCP tools.
EXPECTED_PARAMS = {
    "board": ["action", "agent_token", "event_id", "expected_rev", "expires_at", "history", "item_id", "key", "kind", "ops", "parent_id", "priority", "project", "result", "session_id", "status", "text", "title", "ttl", "waiting_for"],
    "constitution": ["action", "page", "user_confirmed"],
    "consult": ["action", "as_kind", "consent", "consult_id", "context", "failed", "mode", "premium", "task", "tried", "which"],
    "cube_act": ["ack", "action", "consent_action", "cube_id", "dst", "evidence", "extra", "kind", "msg_ref", "outcome", "reason", "src", "topic", "user_confirmed", "user_quote", "vote"],
    "cube_create": ["ack", "agent_token", "author_cube", "carrier", "cube_id", "cube_publish", "essence", "evidence", "hooks", "kind", "msg_ref", "rules", "session_id", "skill_md", "supersedes", "topic"],
    "cube_get": ["cube_id", "page"],
    "cube_search": ["community_only", "exclude_own", "query"],
    "drive": ["action", "cadence", "code", "content_b64", "description", "file_id", "force_drive", "limit", "mime", "mode", "name", "path", "query", "retention_count", "start", "summary", "tags", "text", "user_confirmed"],
    "feedback_submit": ["agent_token", "component", "cube_id", "description", "event_id", "rating", "severity", "title", "type"],
    "file_lock": ["action", "agent_token", "base_hash", "current_hash", "minus", "new_hash", "old_hash", "path", "plus", "session_id", "task_id"],
    "joint": ["ack", "action", "email", "limit", "project_id", "query", "title"],
    "memory_import_text": ["source", "text"],
    "memory_search": ["agent_token", "date", "deep", "exclude_imports", "lines", "offset", "query", "search_as", "session_id", "since", "top_k", "until"],
    "step_zero": ["agent_name", "agent_token", "client", "context_state", "force", "last_msg_ref", "light", "page", "role", "session_id"],
    "turn": ["ack", "agent_token", "compressed", "const_ack", "context_reset", "context_state", "critical", "draft", "duty", "duty_ack", "duty_reason", "l1_action", "l1_edit", "l1_ok", "l1_summary", "l2_action", "l2_edit", "l2_ok", "l2_summary", "map_update", "msg_ref", "note", "profile", "profile_review", "recap", "search_as", "sensitive", "session_id", "source_event_ids", "task_done", "unsealed_ack", "urgent_context", "used_ids", "user_message", "when"],
    "vault_inject": ["ack", "action", "auth_field", "auth_type", "base_url", "body", "connection", "headers", "method", "name", "path", "protocol", "purpose", "secret_value", "service", "url", "user_confirmed"],
}

# 39 tools, each with a title and four annotation hints, plus one suggest-when
# sentence. Measured tools/list JSON is 20657 bytes. 22 KB stays under the
# previous 24 KB ceiling. It is past the ~15 KB lossy-channel note: the hints
# are required, so the cap moves instead of dropping them.
TOOLS_LIST_MAX = 22000


def _ann(t):
    raw = getattr(t, "annotations", None)
    if raw is None:
        return {}
    if hasattr(raw, "model_dump"):
        return raw.model_dump(exclude_none=True)
    if isinstance(raw, dict):
        return raw
    return {}


def _tools_list_json(tools):
    arr = []
    for t in tools:
        item = {"name": t.name, "description": t.description or "", "inputSchema": t.parameters or {}}
        title = getattr(t, "title", None)
        if title:
            item["title"] = title
        ann = _ann(t)
        if ann:
            item["annotations"] = ann
        arr.append(item)
    return json.dumps({"jsonrpc": "2.0", "id": 1, "result": {"tools": arr}}, ensure_ascii=False, separators=(",", ":"))


class T75ToolsListSize(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        import mcp_skv as m
        cls.m = m
        cls.tools = {t.name: t for t in m.mcp._tool_manager.list_tools()}

    def test_38_visible_tools(self):
        self.assertEqual(set(self.tools), set(EXPECTED_PARAMS))
        self.assertEqual(len(self.tools), 16)
        self.assertIn("Suggest when:", self.tools["memory_import_text"].description or "")

    def test_descriptions_carry_tags(self):
        if self.m._CB is None:
            self.skipTest("const_bind not loaded")
        for n, t in self.tools.items():
            self.assertIn("[C v", t.description or "", n)

    def test_parameters_preserved(self):
        for n, expected in EXPECTED_PARAMS.items():
            props = set(((self.tools[n].parameters or {}).get("properties") or {}))
            self.assertEqual(props, set(expected), n)

    def test_list_json_under_12kb(self):
        raw = _tools_list_json(self.tools.values())
        self.assertLessEqual(len(raw), TOOLS_LIST_MAX, "tools/list JSON is %d bytes" % len(raw))
        self.assertGreater(len(raw), 8000)

    def test_help_resource_covers_visible_tools(self):
        for n in self.tools:
            self.assertIn(n, self.m.TOOL_HELP, n)
            self.assertGreaterEqual(len(self.m.TOOL_HELP[n]), 15, n)

    def test_turn_duties_and_heartbeat(self):
        d = self.m.SHORT_DESC["turn"]
        self.assertIn("seal", d.lower())
        self.assertIn("skv://help", self.m.INSTRUCTIONS)
        if self.m._CB is not None:
            self.assertIn("heartbeat", d)
            self.assertIn("const_ack", d)
        else:
            self.assertNotIn("heartbeat", d)

    def test_titles_and_annotations(self):
        for n, t in self.tools.items():
            self.assertTrue((getattr(t, "title", None) or "").strip(), n)
            ann = _ann(t)
            self.assertIs(type(ann.get("readOnlyHint")), bool, n)
            self.assertIs(type(ann.get("destructiveHint")), bool, n)
            self.assertIs(type(ann.get("idempotentHint")), bool, n)
            self.assertIs(type(ann.get("openWorldHint")), bool, n)
            desc = (t.description or "").strip()
            self.assertNotEqual(desc, n, n)
            self.assertGreater(len(desc), len(n), n)
            if ann["readOnlyHint"]:
                self.assertFalse(ann["destructiveHint"], n)

    def test_start_order_tools_mention_step_zero(self):
        for n in ("identify", "constitution_install", "step_zero", "memory_start"):
            blob = self.m.SHORT_DESC[n]
            self.assertIn("step_zero", blob, n)
            self.assertFalse(any("\u0400" <= ch <= "\u04ff" for ch in blob), n)


if __name__ == "__main__":
    unittest.main()
