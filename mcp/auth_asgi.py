"""ASGI bearer and demo auth. Bodies moved unchanged from mcp_skv.py."""
from __future__ import annotations

import contextvars

# mcp_skv binds these to the live objects before any request.
ENV_KEY = ""
JSONResponse = None
AGENT_TOKEN_HEADER = "x-skv-agent-token"
_agent_token_var = None

_key_var: contextvars.ContextVar[str] = contextvars.ContextVar("skv_api_key", default="")

# ─── HTTP multi-tenant auth + CORS (ASGI — keeps contextvars across await) ─

PUBLIC_PATHS_NO_AUTH = {"/health"}


# 2026-10-24: key in URL path (/k/<sk_key>/...) for clients without custom headers (free Claude.ai).
import re as _re_k, time as _time_k, logging as _logging_k, urllib.request as _ureq_k
import key_ok_cache as _key_ok_cache
_PATH_KEY_RE = _re_k.compile(r"^/k/((?:sk|skint|skurl)_[A-Za-z0-9_\-]{8,128})(/.*)?$")
_KEY_OK_CACHE = _key_ok_cache.KEY_OK_CACHE  # positive hits only; a 401 is never stored
_MASK_RE = _re_k.compile(r"((?:sk|skint|skurl)_[A-Za-z0-9]{4})[A-Za-z0-9_\-]+")


def path_key(path):
    """(token, rest) from /k/<token>/.... sk_, skint_, and skurl_ are accepted. demo is not."""
    m = _PATH_KEY_RE.match(path or "")
    if not m:
        return None
    return m.group(1), m.group(2) or "/"


def mask_key(text):
    return _MASK_RE.sub(r"\1***", str(text))


class _MaskFilter(_logging_k.Filter):
    def filter(self, record):
        try:
            if record.args:
                record.args = tuple(mask_key(a) if isinstance(a, str) else a for a in record.args)
            record.msg = mask_key(record.msg)
        except Exception:
            pass
        return True


def _install_mask_filters():
    for _ln in ("uvicorn.access", "uvicorn.error", "uvicorn", "mcp", ""):
        _logging_k.getLogger(_ln).addFilter(_MaskFilter())


def _path_key_valid(key):
    # A 401 is not cached. API down (restart) = unknown: let the call through
    # (tool calls retry the API and the API itself rejects a bad key).
    def _probe():
        try:
            req = _ureq_k.Request(API_BASE_FOR_KEYCHECK + "/api/v7/memory/start",
                                  headers={"Authorization": "Bearer " + key, "User-Agent": "skv-mcp-keycheck"})
            with _ureq_k.urlopen(req, timeout=10) as r:
                return r.status == 200
        except _ureq_k.HTTPError as e:
            if e.code in (401, 403):
                return False
            return None
        except Exception:
            return None

    return _key_ok_cache.check_key(key, _probe)


API_BASE_FOR_KEYCHECK = "http://127.0.0.1:8000"

# 2026-10-31: public demo sandbox. /mcp/k/demo/ uses the shared demo account; its key stays on the server.
# Keyless clients may handshake (initialize, tools/list, ...) so directories and agents can inspect the server;
# tools/call without a key gets a JSON-RPC error that explains how to get a key or use the demo URL.
import contextvars as _cv_demo, hashlib as _hl_demo, json as _json_demo
DEMO_KEY_FILE = "/data/skv/.demo_key"
_demo_client_var = _cv_demo.ContextVar("skv_demo_client", default="")
KEYLESS_BLOCKED_METHODS = {"tools/call", "resources/read", "prompts/get"}
DEMO_URL = "https://skv.network/mcp/k/demo/"
# demo sandbox: memory + agent loop only (the API enforces its own allowlist too)
DEMO_ALLOWED_TOOLS = {"memory_start", "memory_search", "memory_recall_later", "turn", "step_zero",
                      "constitution_get", "constitution_install", "constitution_status", "cube_get", "cube_search",
                      "feedback_submit", "board_list", "board_act"}


def _demo_key():
    try:
        with open(DEMO_KEY_FILE) as f:
            return f.read().strip()
    except OSError:
        return ""


def _client_ip(headers, scope):
    peer = (scope.get("client") or ("unknown", 0))[0]
    # trust proxy headers only from nginx/local peers; a direct hit on :8765 cannot spoof its rate-limit bucket
    if not peer.startswith(("127.", "172.", "10.", "192.168.")):
        return peer
    ip = (headers.get("x-real-ip") or (headers.get("x-forwarded-for") or "").split(",")[0]).strip()
    return ip or peer


async def _read_body(receive):
    body = b""
    while True:
        m = await receive()
        if m["type"] == "http.disconnect":
            return None
        body += m.get("body", b"")
        if not m.get("more_body", False):
            return body


def _keyless_error(msg_id):
    return {"jsonrpc": "2.0", "id": msg_id, "error": {"code": -32001, "message": (
        "SKV needs an API key for tool calls. Get a free key at https://skv.network/profile and use "
        "https://skv.network/mcp/k/<your_sk_key>/ (or header Authorization: Bearer sk_...). "
        "To just try it: public demo sandbox " + DEMO_URL + " (shared with other guests, wiped daily, "
        "do not store anything private).")}}


class BearerKeyASGI:
    """Extract Bearer/X-API-Key and X-SKV-Agent-Token into contextvars for the whole ASGI call.

    Pure ASGI (not BaseHTTPMiddleware) so contextvars survive tool handlers
    on long-lived SSE / streamable sessions. The agent token is never logged.
    """

    def __init__(self, app):
        self.app = app

    async def _forward(self, scope, receive, send, headers):
        # Header wins later, inside the tool wrapper. Empty header keeps the argument.
        reset = _agent_token_var.set((headers.get(AGENT_TOKEN_HEADER) or "").strip())
        try:
            await self.app(scope, receive, send)
        finally:
            _agent_token_var.reset(reset)

    async def __call__(self, scope, receive, send):
        if scope["type"] not in ("http", "websocket"):
            await self.app(scope, receive, send)
            return

        headers = {
            k.decode("latin-1").lower(): v.decode("latin-1")
            for k, v in scope.get("headers") or []
        }
        path = scope.get("path") or ""
        method = (scope.get("method") or "GET").upper()

        # CORS preflight — never demand a key
        if method == "OPTIONS":
            await self._forward(scope, receive, send, headers)
            return

        if path == "/k/demo" or path.startswith("/k/demo/"):
            dkey = _demo_key()
            if not dkey:
                await JSONResponse({"error": "public demo is disabled right now; get a free key at https://skv.network/profile"},
                                   status_code=503)(scope, receive, send)
                return
            rest = path[len("/k/demo"):] or "/"
            if method == "POST":
                body = await _read_body(receive)
                if body is None:
                    return
                try:
                    msg = _json_demo.loads(body) if body else None
                except Exception:
                    msg = None
                msgs = msg if isinstance(msg, list) else [msg]
                bad = [x for x in msgs if isinstance(x, dict) and x.get("method") == "tools/call"
                       and (x.get("params") or {}).get("name") not in DEMO_ALLOWED_TOOLS]
                if bad:
                    errs = [{"jsonrpc": "2.0", "id": x.get("id"), "error": {"code": -32002, "message":
                             "Not available in the public demo sandbox (memory + agent loop only). "
                             "Get your own free key at https://skv.network/profile"}} for x in bad]
                    await JSONResponse(errs if isinstance(msg, list) else errs[0], status_code=200)(scope, receive, send)
                    return
                _sent_d = False

                async def _replay_d(_b=body, _r=receive):
                    nonlocal _sent_d
                    if not _sent_d:
                        _sent_d = True
                        return {"type": "http.request", "body": _b, "more_body": False}
                    return await _r()
                receive = _replay_d
            scope = dict(scope)
            scope["path"] = rest
            scope["raw_path"] = rest.encode("latin-1")
            scope["root_path"] = ""
            reset = _key_var.set(dkey)
            reset2 = _demo_client_var.set("demo-" + _hl_demo.sha1(_client_ip(headers, scope).encode()).hexdigest()[:12])
            try:
                await self._forward(scope, receive, send, headers)
            finally:
                _demo_client_var.reset(reset2)
                _key_var.reset(reset)
            return

        found = path_key(path)
        if found:
            pkey, rest = found
            if not _path_key_valid(pkey):
                await JSONResponse({"error": "invalid or revoked key in URL (/mcp/k/<sk_key>/)"},
                                   status_code=401)(scope, receive, send)
                return
            scope = dict(scope)
            scope["path"] = rest
            scope["raw_path"] = rest.encode("latin-1")
            scope["root_path"] = ""
            reset = _key_var.set(pkey)
            try:
                await self._forward(scope, receive, send, headers)
            finally:
                _key_var.reset(reset)
            return

        auth = headers.get("authorization") or ""
        xkey = headers.get("x-api-key") or ""
        token = ""
        if auth.lower().startswith("bearer "):
            token = auth[7:].strip()
        elif xkey.strip():
            token = xkey.strip()

        if token:
            if not (token.startswith("sk_") or token.startswith("skint_")):
                await JSONResponse(
                    {"error": "Bearer must be sk_ or skint_ profile key"},
                    status_code=401,
                )(scope, receive, send)
                return
            reset = _key_var.set(token)
            try:
                await self._forward(scope, receive, send, headers)
            finally:
                _key_var.reset(reset)
            return

        if ENV_KEY:
            await self._forward(scope, receive, send, headers)
            return

        if path in PUBLIC_PATHS_NO_AUTH:
            await self._forward(scope, receive, send, headers)
            return

        if method != "POST":   # GET (SSE stream) / DELETE (end session): nothing to call without a key
            await self._forward(scope, receive, send, headers)
            return
        body = await _read_body(receive)
        if body is None:
            return
        try:
            msg = _json_demo.loads(body) if body else None
        except Exception:
            msg = None
        msgs = msg if isinstance(msg, list) else [msg]
        blocked = [x for x in msgs if isinstance(x, dict) and x.get("method") in KEYLESS_BLOCKED_METHODS]
        if blocked:
            errs = [_keyless_error(x.get("id")) for x in blocked if "id" in x]
            out = errs if isinstance(msg, list) else (errs[0] if errs else None)
            if out is None:
                await send({"type": "http.response.start", "status": 202, "headers": [(b"content-length", b"0")]})
                await send({"type": "http.response.body", "body": b""})
                return
            await JSONResponse(out, status_code=200)(scope, receive, send)
            return
        sent = False

        async def replay():
            nonlocal sent
            if not sent:
                sent = True
                return {"type": "http.request", "body": body, "more_body": False}
            return await receive()

        await self._forward(scope, replay, send, headers)
