"""HTTP transport for the SKV API. Bodies moved unchanged from mcp_skv.py."""
from __future__ import annotations

import os
import time as _time
from typing import Any, Optional

import httpx

# mcp_skv binds these to the live objects before any call.
BASE = ""
_headers = None

_HTTP_CLIENTS: dict = {}
_REQ_RETRY_WINDOW = float(os.environ.get("SKV_REQ_RETRY_WINDOW", "15"))   # API restart window we wait out (was 60 s: longer than MCP client timeouts)
# connect timeout short + immediate retry: some egress tunnels (e.g. the sandbox box) silently drop ~1/3 of new
# TCP connects, which used to hang a call for the whole 90 s timeout (MCP -32001 on turn)
_CONNECT_TMO = float(os.environ.get("SKV_CONNECT_TIMEOUT", "2.5"))
_SLOW_PATHS = ("/consult", "/import", "/sandbox", "/bureau", "/court", "/agent/step_zero")
# idempotent reads: first try with a short read timeout, then one retry on a fresh connection. The box tunnel
# sometimes loses a response on a reused keep-alive connection (server answered in 0.02 s, client waited 20 s).
_FAST_READ = float(os.environ.get("SKV_FAST_READ_TIMEOUT", "2.5"))
# step_zero page=N is a read. Give it a long read and two retries. It is listed in _SLOW_PATHS
# so operators see it, and handled on its own so the slow flag does not turn the retries off.
_STEP_ZERO_READ = float(os.environ.get("SKV_STEP_ZERO_READ_TIMEOUT", "60"))
# POSTs safe to resend: reads, validation, get/set and the seal counter (a resend can only skip one seal number).
# /remember is resent only with a client_key: the server replays the first result instead of saving twice.
_IDEMPOTENT_POST = ("/search", "/profile/precheck", "/session/step_zero", "/account/timezone", "/agent/seal_next", "/agent/step_zero")


def _http_client(base: str) -> "httpx.Client":
    """One keep-alive client per API base: TLS handshake once (~0.7 s via proxy) instead of on every call
    (a turn makes ~10 sequential calls). Short connect/pool timeouts: a stalled connection fails fast and is retried."""
    # one client for all bases: API and SITE share the host, so they share the keep-alive pool
    c = _HTTP_CLIENTS.get("*")
    if c is None or c.is_closed:
        c = httpx.Client(timeout=httpx.Timeout(20.0, connect=_CONNECT_TMO, pool=5.0),
                         limits=httpx.Limits(max_keepalive_connections=8, keepalive_expiry=60.0))
        _HTTP_CLIENTS["*"] = c
    return c


def _req(method: str, path: str, body: Any = None, params: Optional[dict] = None, base: Optional[str] = None) -> Any:
    url = f"{(base or BASE).rstrip('/')}{path}"
    c = _http_client((base or BASE).rstrip('/'))
    step_zero_post = "/agent/step_zero" in (path or "")
    slow = any(x in path for x in _SLOW_PATHS) and not step_zero_post
    if step_zero_post:
        tmo = httpx.Timeout(_STEP_ZERO_READ, connect=_CONNECT_TMO, pool=5.0)
        tmo_fast = tmo
        read_retries = 2
    else:
        tmo = httpx.Timeout(120.0 if slow else 20.0, connect=_CONNECT_TMO, pool=5.0)
        idem = (method.upper() == "GET" or path.rstrip("/") in _IDEMPOTENT_POST
                or (isinstance(body, dict) and bool(body.get("client_key")))) and not slow
        tmo_fast = httpx.Timeout(_FAST_READ, connect=_CONNECT_TMO, pool=5.0) if idem else tmo
        read_retries = 1 if idem else 0
    if True:
        h = dict(_headers())
        if step_zero_post:
            # Plain pages stay under the HTTPS stall. Gzip pages are sized by the
            # compressed body and come back uncompressed at 30 KB or more.
            h["Accept-Encoding"] = "identity"
        try:   # per-account rate bucket: without it every MCP user shares the docker-gateway IP bucket (300/min for all)
            import hashlib as _hl
            _dc = _demo_client_var.get() if "_demo_client_var" in globals() else ""
            if _dc:
                h["X-Real-IP"] = _dc   # public demo: one bucket per guest IP, not one for all guests
            h.setdefault("X-Real-IP", "mcp-" + _hl.sha1(str(h.get("Authorization", "")).encode()).hexdigest()[:12])
        except Exception:
            pass
        # API restart window: retry only when the request surely was not processed (connect failed / pool stalled /
        # stale keep-alive dropped before a response, or the proxy's 502/503 = upstream unreachable).
        # Read timeouts: idempotent calls (GET, _IDEMPOTENT_POST, bodies with client_key) wait _FAST_READ first and are
        # resent once on a fresh try (some client networks lose a response on a reused connection); other POSTs wait
        # the full timeout and are never resent. step_zero waits _STEP_ZERO_READ and is resent twice.
        # Total wait <= _REQ_RETRY_WINDOW for connect failures.
        _w = 0.0; _rt = 0; r = None
        while True:
            try:
                r = c.request(method, url, headers=h, json=body, params=params, timeout=tmo_fast if _rt == 0 else tmo)
                if r.status_code not in (502, 503) or _w >= _REQ_RETRY_WINDOW:
                    break
            except (httpx.ConnectTimeout, httpx.PoolTimeout, httpx.RemoteProtocolError) as e:
                if _w >= _REQ_RETRY_WINDOW:
                    return {"ok": False, "status": 503, "error": "SKV API unreachable: %s" % (str(e)[:120] or type(e).__name__)}
                _w += _CONNECT_TMO; continue   # dropped connect / stale keep-alive: retry at once on a fresh connection
            except httpx.ConnectError as e:
                if _w >= _REQ_RETRY_WINDOW:
                    return {"ok": False, "status": 503, "error": "SKV API unavailable (restart?): %s" % str(e)[:120]}
            except (httpx.ReadTimeout, httpx.ReadError, httpx.WriteError, httpx.WriteTimeout) as e:
                if _rt >= read_retries:
                    return {"ok": False, "status": 504, "error": "SKV API timeout on %s: %s" % (path[:60], str(e)[:120] or type(e).__name__)}
                _rt += 1; continue
            _d = 1.0 if _w < 5 else 3.0
            _time.sleep(_d); _w += _d
        try:
            data = r.json()
        except Exception:
            data = {"raw": (r.text or "")[:4000]}
        if r.status_code >= 400:
            return {"ok": False, "status": r.status_code, "error": data}
        return data
