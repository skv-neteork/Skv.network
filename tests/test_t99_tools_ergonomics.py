"""T99 Tools Ergonomics unit tests.

Covers:
1. Elimination of dead pointers (memory_get, memory_event) and contradictory search ordering.
2. MCP profile selector (SKV_MCP_PROFILE=full|core|team|secure, default='full').
3. Unified router tools: cube(action=...), file_lock(action=...), memory_search(..., deep=True).
4. Clean next_step (no blind memory_recall_later on non-recall turns) and
   mandatory vs optional turn guidance separation.
"""
import json
import os
import sys
import tempfile
import unittest
from unittest import mock

_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
_SRC = os.path.join(_ROOT, "src")
_MCP = os.path.join(_ROOT, "mcp")
for _p in (_SRC, _MCP):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from app import feature_offer, mcp_public_tools, search_pack, t89_rules, tool_map, turn_diet17
from app.turn_pack import core as tp_core
from app.turn_pack import steps as tp_steps


class TestDeadPointersAndConsistentOrder(unittest.TestCase):
    def test_no_dead_memory_get_or_memory_event_in_hints(self):
        blobs = [
            " ".join(mcp_public_tools.SHORT.values()),
            feature_offer.OFFER,
            " ".join(feature_offer.SUGGEST.values()),
            tool_map.MAP_TEXT,
            " ".join(tp_core.DESK_LINES),
            search_pack.follow_next("coffee", [{"date": "2026-11-21", "truncated": True}]),
            search_pack.follow_next("coffee", []),
        ]
        for b in blobs:
            self.assertNotIn("memory_get(", b)
            self.assertNotIn("memory_event(", b)

    def test_tool_map_puts_fast_memory_search_first(self):
        txt = tool_map.MAP_TEXT
        idx_fast = txt.find("memory_search(query, since, until)")
        idx_deep = txt.find("deep=true")
        self.assertGreater(idx_fast, -1)
        self.assertGreater(idx_deep, idx_fast)
        self.assertNotIn("memory_recall_later", txt)

    def test_search_first_line_uses_memory_search_and_prefers_search_as(self):
        line = t89_rules.search_first_line("raw user text here", search_as="coffee preference")
        self.assertTrue(line.startswith("search first: memory_search("))
        self.assertIn("coffee preference", line)
        self.assertNotIn("raw user text", line)
        self.assertNotIn("memory_recall_later", line)


class TestMcpProfiles(unittest.TestCase):
    def test_profiles_and_default_full(self):
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("SKV_MCP_PROFILE", None)
            self.assertEqual(mcp_public_tools.active_profile(), "full")
            self.assertEqual(mcp_public_tools.visible_for_profile(), set(mcp_public_tools.VISIBLE))
            self.assertEqual(len(mcp_public_tools.visible_for_profile("full")), 39)

        core = mcp_public_tools.visible_for_profile("core")
        self.assertEqual(len(core), 9)
        self.assertEqual(
            core,
            {
                "turn", "step_zero", "identify", "constitution_install",
                "memory_search", "board_list", "board_act", "cube", "file_lock",
            },
        )
        self.assertNotIn("memory_recall_later", core)
        self.assertNotIn("cube_search", core)
        self.assertNotIn("file_claim", core)

        secure = mcp_public_tools.visible_for_profile("secure")
        self.assertEqual(secure, core | {"vault_inject"})

        team = mcp_public_tools.visible_for_profile("team")
        self.assertEqual(team, core | {"joint_project", "joint_search"})

        # Unknown profile falls back safely to full
        self.assertEqual(mcp_public_tools.active_profile("nonexistent"), "full")
        self.assertEqual(mcp_public_tools.visible_for_profile("nonexistent"), set(mcp_public_tools.VISIBLE))

    def test_router_tools_have_short_meta_and_annotations(self):
        for name in mcp_public_tools.ROUTER_TOOLS:
            self.assertIn(name, mcp_public_tools.SHORT)
            self.assertIn(name, mcp_public_tools.META)
            ann = mcp_public_tools.annotations(name)
            self.assertTrue(ann["title"])
            self.assertIsInstance(ann["readOnlyHint"], bool)


class TestUnifiedRouters(unittest.TestCase):
    def test_cube_router_dispatches_all_actions(self):
        import tools_cubes as tc
        calls = []
        tc._dumps = lambda x: json.dumps(x, ensure_ascii=False)
        fake = {
            "cube_search": lambda **kw: (calls.append(("search", kw)), json.dumps({"ok": True, "op": "search"}))[1],
            "cube_get": lambda **kw: (calls.append(("get", kw)), json.dumps({"ok": True, "op": "get"}))[1],
            "cube_create": lambda **kw: (calls.append(("create", kw)), json.dumps({"ok": True, "op": "create"}))[1],
            "cube_vote": lambda **kw: (calls.append(("vote", kw)), json.dumps({"ok": True, "op": "vote"}))[1],
            "cube_install": lambda **kw: (calls.append(("install", kw)), json.dumps({"ok": True, "op": "install"}))[1],
            "cube_confirm": lambda **kw: (calls.append(("confirm", kw)), json.dumps({"ok": True, "op": "confirm"}))[1],
            "cube_consent": lambda **kw: (calls.append(("consent", kw)), json.dumps({"ok": True, "op": "consent"}))[1],
            "cube_link": lambda **kw: (calls.append(("link", kw)), json.dumps({"ok": True, "op": "link"}))[1],
        }
        with mock.patch.dict(tc._RAW, fake, clear=False):
            self.assertEqual(json.loads(tc.cube(action="search", query="mcp"))["op"], "search")
            self.assertEqual(json.loads(tc.cube(action="get", cube_id="c1", page=2))["op"], "get")
            self.assertEqual(json.loads(tc.cube(action="create", topic="t", essence="e", rules="r"))["op"], "create")
            self.assertEqual(json.loads(tc.cube(action="vote", cube_id="c1", vote=1))["op"], "vote")
            self.assertEqual(json.loads(tc.cube(action="install", cube_id="c1", user_confirmed=True))["op"], "install")
            self.assertEqual(json.loads(tc.cube(action="confirm", cube_id="c1", outcome="ok", evidence="ev"))["op"], "confirm")
            self.assertEqual(json.loads(tc.cube(action="consent", msg_ref="t1u"))["op"], "consent")
            self.assertEqual(json.loads(tc.cube(action="link", src="c1", dst="c2"))["op"], "link")
            err = json.loads(tc.cube(action="bogus"))
            self.assertFalse(err["ok"])
        self.assertEqual([c[0] for c in calls], ["search", "get", "create", "vote", "install", "confirm", "consent", "link"])

    def test_file_lock_router_dispatches_all_actions(self):
        import tools_room as tr
        calls = []
        tr._dumps = lambda x: json.dumps(x, ensure_ascii=False)
        fake = {
            "file_claim": lambda **kw: (calls.append(("claim", kw)), json.dumps({"ok": True, "op": "claim"}))[1],
            "file_check": lambda **kw: (calls.append(("check", kw)), json.dumps({"ok": True, "op": "check"}))[1],
            "file_release": lambda **kw: (calls.append(("release", kw)), json.dumps({"ok": True, "op": "release"}))[1],
        }
        with mock.patch.dict(tr._RAW, fake, clear=False):
            self.assertEqual(json.loads(tr.file_lock(action="claim", path="a.py"))["op"], "claim")
            self.assertEqual(json.loads(tr.file_lock(action="check", path="a.py", base_hash="abc"))["op"], "check")
            self.assertEqual(json.loads(tr.file_lock(action="release", path="a.py", new_hash="def"))["op"], "release")
            err = json.loads(tr.file_lock(action="nope", path="a.py"))
            self.assertFalse(err["ok"])
        self.assertEqual([c[0] for c in calls], ["claim", "check", "release"])

    def test_memory_search_deep_option_and_no_memory_event_dead_ref(self):
        import tools_memory as tm
        self.assertNotIn("memory_event(", tm.memory_recall_status.__doc__ or "")
        tm._dumps = lambda x: json.dumps(x, ensure_ascii=False)
        tm._room_local = lambda: False

        polls = [
            json.dumps({"job_id": "j_1", "status": "running"}),
            json.dumps({"job_id": "j_1", "status": "done", "report": {"found": True, "evidence": [{"ev": "e1"}]}}),
        ]
        fake = {
            "memory_recall_later": lambda **kw: json.dumps({"ok": True, "job_id": "j_1"}),
            "memory_recall_status": lambda **kw: polls.pop(0) if polls else json.dumps({"job_id": "j_1", "status": "done"}),
        }
        with mock.patch.dict(tm._RAW, fake, clear=False), \
             mock.patch.dict(os.environ, {"SKV_DEEP_SEARCH_WAIT_S": "5", "SKV_DEEP_SEARCH_POLL_S": "0"}):
            res = json.loads(tm.memory_search(query="oat milk", deep=True))
            self.assertTrue(res["deep"])
            self.assertEqual(res["job_id"], "j_1")
            self.assertEqual(res["status"], "done")
            self.assertTrue(res["report"]["found"])

        # Timeout path returns running status with job_id and helpful note
        fake_slow = {
            "memory_recall_later": lambda **kw: json.dumps({"ok": True, "job_id": "j_2"}),
            "memory_recall_status": lambda **kw: json.dumps({"job_id": "j_2", "status": "running"}),
        }
        with mock.patch.dict(tm._RAW, fake_slow, clear=False), \
             mock.patch.dict(os.environ, {"SKV_DEEP_SEARCH_WAIT_S": "0", "SKV_DEEP_SEARCH_POLL_S": "0"}):
            res2 = json.loads(tm.memory_search(query="oat milk", deep=True))
            self.assertTrue(res2["deep"])
            self.assertEqual(res2["job_id"], "j_2")
            self.assertEqual(res2["status"], "running")
            self.assertIn("recalled", res2["note"])


class TestNextStepAndGuidanceSeparation(unittest.TestCase):
    def test_non_recall_empty_facts_does_not_spam_recall_later(self):
        resp = {"facts": []}
        step = tp_steps.next_step_for(resp, message="refactor the parser in core.py")
        self.assertEqual(step, "answer")

    def test_recall_intent_empty_facts_suggests_fast_memory_search(self):
        resp = {"facts": []}
        step = tp_steps.next_step_for(resp, message="помнишь что мы обсуждали вчера?", search_as="yesterday decision")
        self.assertTrue(step.startswith("search first: memory_search("))
        self.assertIn("yesterday decision", step)
        self.assertNotIn("memory_recall_later", step)

    def test_existing_facts_returns_answer(self):
        resp = {"facts": [{"ev": "remember_1", "fact": "oat milk"}]}
        step = tp_steps.next_step_for(resp, message="remember my coffee preference?")
        self.assertEqual(step, "answer")

    def test_trivial_message_skips_facts_note_when_skip_trivial(self):
        resp = {"facts": []}
        turn_diet17.attach_facts_hint(resp, message="ок", skip_trivial=True)
        self.assertNotIn("facts_note", resp)
        self.assertNotIn("deep_search_call", resp)

    def test_due_reminder_surfaces_in_next_step_and_mandatory_guidance(self):
        resp = {"facts": [], "reminders": [{"id": "r_ab12", "do": "check deploy"}]}
        step = tp_steps.next_step_for(resp, message="hello")
        self.assertIn("r_ab12", step)
        self.assertIn("remind done r_ab12", step)
        g = tp_steps.classify_guidance(resp, message="hello")
        self.assertTrue(any("r_ab12" in x for x in g["mandatory"]))

    def test_guidance_separates_mandatory_from_optional_choices(self):
        resp = {
            "facts": [],
            "duties": [
                {"id": "rule_sensitive", "kind": "sensitive", "do": "scrub secret"},
                {"id": "cube_harvest", "kind": "cube", "do": "create cube"},
            ],
            "board_hint": "T12 looks done, close?",
        }
        g = tp_steps.classify_guidance(resp, message="помнишь решение?", search_as="decision")
        self.assertTrue(any("sensitive" in x for x in g["mandatory"]))
        self.assertFalse(any("board:" in x for x in g["mandatory"]))
        self.assertTrue(any("cubes:" in x for x in g["optional"]))
        self.assertTrue(any("board:" in x for x in g["optional"]))
        self.assertTrue(any("dig deeper:" in x for x in g["optional"]))

    def test_turn_pack_finish_attaches_guidance_and_pins_next_step_last(self):
        fd, path = tempfile.mkstemp(suffix=".db")
        os.close(fd)
        try:
            resp = {"mode": "context", "facts": []}
            tp_core.finish(
                resp,
                {
                    "db": path, "user": "u1", "session": "s1",
                    "message": "fix the parser bug", "today": "2026-12-20",
                    "recent_ids": [], "seen_fact_ids": [], "commits": [],
                },
            )
            self.assertEqual(resp["next_step"], "answer")
            self.assertEqual(list(resp.keys())[-1], "next_step")
            self.assertIn("guidance", resp)
            self.assertTrue(resp["guidance"]["mandatory"])
            self.assertEqual(resp["guidance"]["optional"], [])
        finally:
            os.remove(path)


if __name__ == "__main__":
    unittest.main()
