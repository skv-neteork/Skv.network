"""Connection header X-SKV-Agent-Token fills agent_token. Header wins. The value is not echoed."""
import asyncio
import json
import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "mcp"))

import mcp_skv as m  # noqa: E402


HDR = "hdr-agent-token-0123456789abcd"
PARAM = "param-agent-token-0123456789ab"


def _scope(method, headers, path="/"):
    return {
        "type": "http",
        "method": method,
        "path": path,
        "headers": headers,
        "query_string": b"",
    }


async def _empty_receive():
    return {"type": "http.request", "body": b"", "more_body": False}


class HeaderAgentTokenTests(unittest.TestCase):
    def test_header_fills_missing_argument(self):
        seen = {}

        def tool(agent_token: str = "", session_id: str = "") -> str:
            seen["token"] = agent_token
            seen["session_id"] = session_id
            return "ok"

        wrapped = m._tw_wrap(tool)
        reset = m._agent_token_var.set(HDR)
        depth = m._tw_depth.set(1)
        try:
            out = wrapped(session_id="sess-1")
        finally:
            m._tw_depth.reset(depth)
            m._agent_token_var.reset(reset)
        self.assertEqual(seen["token"], HDR)
        self.assertEqual(seen["session_id"], "sess-1")
        self.assertNotIn(HDR, out)
        self.assertEqual(out, "ok")

    def test_header_wins_over_argument(self):
        seen = {}

        def tool(agent_token: str = "") -> str:
            seen["token"] = agent_token
            return json.dumps({"agent_token": agent_token, "note": "kept"})

        wrapped = m._tw_wrap(tool)
        reset = m._agent_token_var.set(HDR)
        depth = m._tw_depth.set(1)
        try:
            out = wrapped(agent_token=PARAM)
        finally:
            m._tw_depth.reset(depth)
            m._agent_token_var.reset(reset)
        self.assertEqual(seen["token"], HDR)
        self.assertNotIn(HDR, out)
        self.assertNotIn(PARAM, out)
        self.assertIn("[SECRET]", out)
        self.assertIn("kept", out)

    def test_argument_kept_when_header_absent(self):
        seen = {}

        def tool(agent_token: str = "") -> str:
            seen["token"] = agent_token
            return "param-only"

        wrapped = m._tw_wrap(tool)
        reset = m._agent_token_var.set("")
        depth = m._tw_depth.set(1)
        try:
            out = wrapped(agent_token=PARAM)
        finally:
            m._tw_depth.reset(depth)
            m._agent_token_var.reset(reset)
        self.assertEqual(seen["token"], PARAM)
        self.assertEqual(out, "param-only")

    def test_tool_without_argument_ignores_header(self):
        def tool(q: str = "") -> str:
            return q or "plain"

        wrapped = m._tw_wrap(tool)
        reset = m._agent_token_var.set(HDR)
        depth = m._tw_depth.set(1)
        try:
            out = wrapped(q="hello")
        finally:
            m._tw_depth.reset(depth)
            m._agent_token_var.reset(reset)
        self.assertEqual(out, "hello")

    def test_exception_text_drops_header(self):
        def tool(agent_token: str = "") -> str:
            raise RuntimeError("failed for " + agent_token)

        wrapped = m._tw_wrap(tool)
        reset = m._agent_token_var.set(HDR)
        depth = m._tw_depth.set(1)
        try:
            with self.assertRaises(RuntimeError) as caught:
                wrapped()
        finally:
            m._tw_depth.reset(depth)
            m._agent_token_var.reset(reset)
        self.assertNotIn(HDR, str(caught.exception))
        self.assertIn("[SECRET]", str(caught.exception))

    def test_asgi_header_reaches_handler_and_not_the_body(self):
        asyncio.run(self._asgi_header())

    async def _asgi_header(self):
        seen = {}

        async def app(scope, receive, send):
            seen["agent"] = m._agent_token_var.get()
            seen["key"] = m._key_var.get()
            body = b'{"ok":true}'
            await send({
                "type": "http.response.start",
                "status": 200,
                "headers": [(b"content-type", b"application/json")],
            })
            await send({"type": "http.response.body", "body": body})

        mw = m.BearerKeyASGI(app)
        chunks = []

        async def send(message):
            if message["type"] == "http.response.body":
                chunks.append(message.get("body") or b"")

        await mw(
            _scope("GET", [(b"x-skv-agent-token", HDR.encode("latin-1"))]),
            _empty_receive,
            send,
        )
        self.assertEqual(seen["agent"], HDR)
        self.assertNotIn(HDR.encode("latin-1"), b"".join(chunks))

    def test_authorization_bearer_stays_the_account_key(self):
        asyncio.run(self._bearer_account_key())

    async def _bearer_account_key(self):
        seen = {}

        async def app(scope, receive, send):
            seen["agent"] = m._agent_token_var.get()
            seen["key"] = m._key_var.get()
            await send({"type": "http.response.start", "status": 204, "headers": []})
            await send({"type": "http.response.body", "body": b""})

        mw = m.BearerKeyASGI(app)

        async def send(message):
            return None

        await mw(
            _scope("POST", [(b"authorization", b"Bearer sk_test_hdr_only")]),
            _empty_receive,
            send,
        )
        self.assertEqual(seen.get("key"), "sk_test_hdr_only")
        self.assertEqual(seen.get("agent"), "")

    def test_non_profile_bearer_is_rejected_without_echo(self):
        asyncio.run(self._reject_non_profile())

    async def _reject_non_profile(self):
        leaked = "not-a-profile-key-0123456789abcdef"
        chunks = []

        async def app(scope, receive, send):
            raise AssertionError("inner app must not run")

        async def send(message):
            if message["type"] == "http.response.body":
                chunks.append(message.get("body") or b"")

        mw = m.BearerKeyASGI(app)
        await mw(
            _scope("POST", [(b"authorization", b"Bearer " + leaked.encode("latin-1"))]),
            _empty_receive,
            send,
        )
        raw = b"".join(chunks)
        self.assertNotIn(leaked.encode("latin-1"), raw)
        self.assertIn(b"sk_", raw)

    def test_cors_allows_the_header_name(self):
        blob = b"".join(
            value for key, value in m._cors_headers(None)
            if key == b"access-control-allow-headers"
        )
        self.assertIn(b"X-SKV-Agent-Token", blob)


if __name__ == "__main__":
    unittest.main()
