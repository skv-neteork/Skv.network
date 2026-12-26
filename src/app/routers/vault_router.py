"""Vault endpoints. /api/v7/vault* need the owner's API key (V7AuthMiddleware puts the key's user into ?user_id).
/s/<token> is the public one-time reveal page."""
import html

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse
from pydantic import BaseModel

from app import vault

router = APIRouter()


def _uid(request: Request):
    uid = (request.query_params.get("user_id") or "").strip()
    if not uid or uid.startswith("guest_"):
        raise HTTPException(401, "API key required")
    return uid


def _ip(request: Request):
    h = request.headers
    return (h.get("x-real-ip") or (h.get("x-forwarded-for") or "").split(",")[0] or (request.client.host if request.client else "")).strip()


def _need():
    if not vault.available():
        raise HTTPException(503, "Vault is not configured on this server")


class VaultPut(BaseModel):
    name: str
    value: str
    kind: str = "secret"
    note: str = ""
    allowed_domains: object = None   # list or "a.com, *.b.org"; None keeps the current allowlist
    user_id: str = ""


class VaultDomains(BaseModel):
    domains: object = None
    user_id: str = ""


def _key_kind(request: Request):
    """Kind of the key that made this call: 'session' (profile page, the owner) or 'agent'/'legacy'."""
    h = request.headers
    key = (h.get("authorization") or "")
    key = key[7:].strip() if key.lower().startswith("bearer ") else (h.get("x-api-key") or "").strip()
    if not key:
        return ""
    try:
        import sqlite3
        from app.api_keys import hash_key
        c = sqlite3.connect(vault.MASTER_DB, timeout=10)
        try:
            row = c.execute(
                "SELECT kind FROM user_api_keys WHERE api_key=? AND is_active=1 "
                "AND (expires_at IS NULL OR expires_at > datetime('now'))",
                (hash_key(key),),
            ).fetchone()
        finally:
            c.close()
        return (row[0] or "") if row else ""
    except Exception:
        return ""


class VaultName(BaseModel):
    name: str
    purpose: str = ""
    user_id: str = ""



class VaultTransient(BaseModel):
    label: str
    value: str
    ttl_s: int = vault.REVEAL_DEFAULT_S
    require_login: bool = False
    user_id: str = ""


@router.post("/api/v7/vault/reveal/transient")
async def vault_reveal_transient(req: VaultTransient, request: Request):
    """One-time payload that is NOT stored in the vault. Ciphertext is wiped after open or expiry. Owner only."""
    _need()
    uid = _uid(request)
    try:
        r = vault.create_transient_reveal(uid, req.label, req.value, req.ttl_s, req.require_login, _ip(request))
    except ValueError as e:
        raise HTTPException(422, str(e))
    return r

class VaultReveal(BaseModel):
    name: str
    ttl_s: int = vault.REVEAL_DEFAULT_S
    require_login: bool = False
    user_id: str = ""


@router.get("/api/v7/vault")
async def vault_list(request: Request):
    """Names and metadata of your secrets. Values are never listed."""
    _need()
    uid = _uid(request)
    return {"secrets": vault.listing(uid), "how": {"inject": "POST /api/v7/vault/inject {name, purpose, method, url, body}", "reveal_link": "POST /api/v7/vault/reveal {name, ttl_s<=3600, require_login}",
            "store": "POST /api/v7/vault {name, value, kind, note, allowed_domains}", "domains": "POST /api/v7/vault/<name>/domains {domains} (owner, profile session key; inject is denied until set)", "delete": "DELETE /api/v7/vault/<name>", "log": "GET /api/v7/vault/log"},
            "rule": "Memory keeps only [vault:<name>] references. Never paste a secret value into memory, chat or cubes."}


@router.post("/api/v7/vault")
async def vault_put(req: VaultPut, request: Request):
    _need()
    uid = _uid(request)
    try:
        return vault.put(uid, req.name, req.value, req.kind, req.note, ip=_ip(request), allowed_domains=req.allowed_domains)
    except ValueError as e:
        raise HTTPException(422, str(e))


class VaultInject(BaseModel):
    name: str
    purpose: str
    method: str = "POST"
    url: str
    body: str = ""
    headers: dict = {}
    user_id: str = ""


@router.post("/api/v7/vault/{name}/domains")
async def vault_set_domains(name: str, req: VaultDomains, request: Request):
    """Owner only (profile session key): hosts this secret may be injected into. Empty list = inject denied."""
    _need()
    uid = _uid(request)
    if _key_kind(request) != "session":
        raise HTTPException(403, "Only the owner can change allowed domains: use the profile page (session key), not an agent key.")
    try:
        r = vault.set_domains(uid, name, req.domains, _ip(request))
    except ValueError as e:
        raise HTTPException(422, str(e))
    if r is None:
        raise HTTPException(404, "No such secret")
    return r


@router.post("/api/v7/vault/inject")
async def vault_inject(req: VaultInject, request: Request):
    """Agent path. Server substitutes the secret and sends the request. Returns status only, never the value."""
    _need()
    uid = _uid(request)
    from app.vault_inject import inject, DomainNotAllowed
    try:
        return inject(uid, req.name, req.purpose, req.method, req.url, req.body, req.headers, _ip(request))
    except DomainNotAllowed as e:
        raise HTTPException(403, str(e))
    except ValueError as e:
        raise HTTPException(422, str(e))


@router.post("/api/v7/vault/use")
async def vault_use(req: VaultName, request: Request):
    """Closed for agents. A secret is never returned. Use inject, or a reveal link for a human."""
    _need()
    return JSONResponse({"status": "closed", "reason": "use no longer returns a secret. Call inject, or open a reveal link."}, status_code=410)


@router.post("/api/v7/vault/reveal")
async def vault_reveal(req: VaultReveal, request: Request):
    """One-time link for a human: opens once, shows the value about 10 s, then wipes it. Default 5 min, max 60 min."""
    _need()
    uid = _uid(request)
    try:
        r = vault.create_reveal(uid, req.name, req.ttl_s, req.require_login, _ip(request))
    except ValueError as e:
        raise HTTPException(422, str(e))
    if not r:
        raise HTTPException(404, "No such secret")
    return r


@router.delete("/api/v7/vault/{name}")
async def vault_delete(name: str, request: Request):
    _need()
    uid = _uid(request)
    try:
        ok = vault.delete(uid, name, _ip(request))
    except ValueError as e:
        raise HTTPException(422, str(e))
    if not ok:
        raise HTTPException(404, "No such secret")
    return {"status": "deleted", "name": name}


@router.get("/api/v7/vault/log")
async def vault_log(request: Request, limit: int = 50):
    _need()
    return {"log": vault.history(_uid(request), max(1, min(limit, 500)))}


_PAGE = """<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<meta name="robots" content="noindex,nofollow"><meta name="referrer" content="no-referrer"><title>SKV one-time secret</title>
<style>body{font-family:system-ui,sans-serif;background:#0d1117;color:#e6edf3;max-width:560px;margin:40px auto;padding:0 16px}
.box{background:#161b22;border:1px solid #30363d;border-radius:10px;padding:20px}button{background:#238636;color:#fff;border:0;border-radius:6px;padding:10px 16px;font-size:16px}
input{width:100%;box-sizing:border-box;margin:6px 0;padding:8px;background:#0d1117;color:#e6edf3;border:1px solid #30363d;border-radius:6px}
code{display:block;word-break:break-all;background:#0d1117;padding:12px;border-radius:6px;font-size:16px;margin:12px 0}.muted{color:#8b949e;font-size:14px}</style></head>
<body><div class="box"><h2>SKV one-time secret</h2>__BODY__</div></body></html>"""

_GONE = "<p>This link was already opened, has expired, or does not exist.</p><p class='muted'>Ask the owner for a new link.</p>"


@router.get("/s/{token}", include_in_schema=False)
async def reveal_page(token: str):
    st = vault.reveal_state(token)
    if not st:
        body = _GONE
    else:
        login = ("<p class='muted'>The owner asked for a login check.</p><input id='em' type='email' placeholder='email' autocomplete='username'>"
                 "<input id='pw' type='password' placeholder='password' autocomplete='current-password'>") if st["require_login"] else ""
        body = (f"<p>Secret: <b>{html.escape(st['name'])}</b></p><p class='muted'>It opens once. After you press the button it is shown for about 10 seconds and then wiped. "
                "Make sure nobody is looking at your screen.</p>" + login +
                "<button id='go'>Reveal</button><div id='out'></div>"
                "<script>const go=document.getElementById('go'),out=document.getElementById('out');"
                "go.onclick=async()=>{go.disabled=true;const em=document.getElementById('em'),pw=document.getElementById('pw');"
                "const r=await fetch(location.pathname,{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({email:em?em.value:'',password:pw?pw.value:''})});"
                "const d=await r.json().catch(()=>({status:'gone'}));"
                "if(d.status==='login'){out.innerHTML='<p>Wrong login. Try again.</p>';go.disabled=false;return}"
                "if(d.status!=='ok'){document.querySelector('.box').innerHTML=\"<h2>SKV one-time secret</h2>" + _GONE.replace('"', '\\"') + "\";return}"
                "go.remove();if(em){em.remove();pw.remove()}const c=document.createElement('code');c.textContent=d.value;d.value='';"
                "const b=document.createElement('button');b.textContent='Copy';b.onclick=()=>navigator.clipboard.writeText(c.textContent);"
                "const t=document.createElement('p');t.className='muted';out.append(c,b,t);let n=10;"
                "const tick=()=>{t.textContent='Wiped in '+n+' s';if(n--<=0){c.textContent='';out.innerHTML='<p>Wiped. This link is used up.</p>';return}setTimeout(tick,1000)};tick();"
                "document.addEventListener('visibilitychange',()=>{if(document.hidden&&c.textContent){n=0}});};</script>")
    return HTMLResponse(_PAGE.replace("__BODY__", body), headers={"Cache-Control": "no-store", "Referrer-Policy": "no-referrer", "X-Robots-Tag": "noindex, nofollow"})


class RevealOpen(BaseModel):
    email: str = ""
    password: str = ""


@router.post("/s/{token}", include_in_schema=False)
async def reveal_open(token: str, req: RevealOpen, request: Request):
    if not vault.available():
        return JSONResponse({"status": "gone"}, headers={"Cache-Control": "no-store"})
    st, val = vault.open_reveal(token, req.email, req.password, _ip(request))
    body = {"status": st}
    if st == "ok":
        body["value"] = val
    return JSONResponse(body, headers={"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"})


# ─── T179: Chat-first service connections & Mode A /v/setup/{token} ──────────

def _chain_id(request: Request) -> str:
    cid = (request.query_params.get("chain_id") or "").strip()
    if cid:
        return cid
    h = request.headers
    key = (h.get("authorization") or "")
    key = key[7:].strip() if key.lower().startswith("bearer ") else (h.get("x-api-key") or "").strip()
    if not key:
        return ""
    try:
        import sqlite3
        from app.api_keys import hash_key
        c = sqlite3.connect(vault.MASTER_DB, timeout=10)
        try:
            row = c.execute(
                "SELECT chain_id FROM user_api_keys WHERE api_key=? AND is_active=1",
                (hash_key(key),),
            ).fetchone()
        finally:
            c.close()
        return (row[0] or "") if row else ""
    except Exception:
        return ""


class ConnectionRegister(BaseModel):
    conn_id: str
    service: str = ""
    protocol: str = "rest"
    base_url: str = ""
    auth_type: str = "bearer"
    auth_field: str = ""
    purpose: str = ""
    endpoints: list = []
    secret_value: str = ""
    username: str = ""
    password: str = ""
    user_confirmed: bool = False
    user_id: str = ""


class ConnectionCall(BaseModel):
    conn_id: str
    purpose: str
    path: str = ""
    method: str = ""
    body: str = ""
    headers: dict = {}
    user_id: str = ""


class ConnectionSettings(BaseModel):
    chat_direct_secrets_enabled: bool = False


class SetupSubmit(BaseModel):
    secret_value: str = ""
    username: str = ""


@router.get("/api/v7/connections")
async def connections_list(request: Request):
    """Non-secret list of service connections on this memory line."""
    _need()
    from app import connections
    return {"connections": connections.list_connections(_uid(request), _chain_id(request))}


@router.post("/api/v7/connections")
async def connections_register(req: ConnectionRegister, request: Request):
    """Register or update a service connection (Mode A /v/setup link by default; Mode B opt-in only)."""
    _need()
    from app import connections
    try:
        return connections.register_connection(
            _uid(request),
            _chain_id(request),
            conn_id=req.conn_id,
            service=req.service,
            base_url=req.base_url,
            protocol=req.protocol,
            auth_type=req.auth_type,
            auth_field=req.auth_field,
            purpose=req.purpose,
            endpoints=req.endpoints,
            secret_value=req.secret_value,
            username=req.username,
            password=req.password,
            user_confirmed=req.user_confirmed,
            ip=_ip(request),
        )
    except PermissionError as e:
        raise HTTPException(403, str(e))
    except ValueError as e:
        raise HTTPException(422, str(e))


@router.post("/api/v7/connections/call")
async def connections_call(req: ConnectionCall, request: Request):
    """Call a registered service connection with server-side auth injection."""
    _need()
    from app.vault_inject import inject_connection, DomainNotAllowed
    try:
        return inject_connection(
            _uid(request),
            _chain_id(request),
            req.conn_id,
            req.purpose,
            path=req.path,
            method=req.method,
            body=req.body,
            headers=req.headers,
            ip=_ip(request),
        )
    except KeyError as e:
        raise HTTPException(404, str(e))
    except DomainNotAllowed as e:
        raise HTTPException(403, str(e))
    except ValueError as e:
        raise HTTPException(422, str(e))
    except Exception as e:
        from app.routers.telegram_router import _map_tg_error
        if isinstance(e, PermissionError) or type(e).__name__ in (
            "FrozenAccountError", "RateLimitExceededError", "ProxyUnavailableError", "DraftConflictError"
        ):
            raise _map_tg_error(e)
        raise


@router.delete("/api/v7/connections/{conn_id}")
async def connections_disable(conn_id: str, request: Request):
    """Disable a service connection (non-destructive; Vault secret deletion stays on Profile)."""
    _need()
    from app import connections
    try:
        return connections.disable_connection(_uid(request), _chain_id(request), conn_id)
    except KeyError as e:
        raise HTTPException(404, str(e))
    except ValueError as e:
        raise HTTPException(422, str(e))


@router.get("/api/v7/connections/settings")
async def connections_settings_get(request: Request):
    _need()
    from app import connections
    uid = _uid(request)
    return {"owner_id": uid, "chat_direct_secrets_enabled": connections.get_chat_direct_enabled(uid)}


@router.post("/api/v7/connections/settings")
async def connections_settings_set(req: ConnectionSettings, request: Request):
    """Owner-only (profile session key): enable or disable Mode B chat-direct secrets."""
    _need()
    if _key_kind(request) != "session":
        raise HTTPException(403, "Only the owner (profile session key) can change chat-direct secret settings.")
    from app import connections
    return connections.set_chat_direct_enabled(_uid(request), req.chat_direct_secrets_enabled)


@router.get("/v/setup/{token}", include_in_schema=False)
async def connection_setup_page(token: str):
    """Mode A one-time secure form for saving a service secret directly into SKV Vault."""
    from app import connections
    info = connections.peek_setup_token(token) if vault.available() else None
    if info and info.get("auth_type") == "mtproto":
        from app.routers.telegram_router import render_telegram_setup_html
        return render_telegram_setup_html(token, info)
    if not info:
        body = _GONE
    else:
        user_field = (
            "<input id='un' type='text' placeholder='Username' autocomplete='username'>"
            if info["auth_type"] == "basic" else ""
        )
        body = (
            f"<p>Connect <b>{html.escape(info['service'])}</b> (<code>{html.escape(info['conn_id'])}</code>)</p>"
            f"<p class='muted'>Pinned host: <b>{html.escape(info['host'])}</b> · Auth: {html.escape(info['auth_type'])}</p>"
            "<p class='muted'>Your secret is encrypted directly into SKV Vault and pinned to this host only. The chat agent never sees it.</p>"
            + user_field
            + "<input id='sv' type='password' placeholder='API key or password' autocomplete='new-password'>"
            "<button id='save'>Save to Vault</button><div id='out'></div>"
            "<script>const btn=document.getElementById('save'),out=document.getElementById('out');"
            "btn.onclick=async()=>{btn.disabled=true;const sv=document.getElementById('sv'),un=document.getElementById('un');"
            "const r=await fetch(location.pathname,{method:'POST',headers:{'Content-Type':'application/json'},"
            "body:JSON.stringify({secret_value:sv?sv.value:'',username:un?un.value:''})});"
            "const d=await r.json().catch(()=>({ok:false,detail:'Request failed'}));"
            "if(r.ok&&d.ok){document.querySelector('.box').innerHTML='<h2>Connection active</h2>"
            "<p>Secret saved to SKV Vault and pinned to <b>'+d.host+'</b>. You can close this tab and return to chat.</p>';return}"
            "out.innerHTML='<p>'+(d.detail||'Could not save secret')+'</p>';btn.disabled=false;};</script>"
        )
    return HTMLResponse(
        _PAGE.replace("SKV one-time secret", "SKV Vault Connection Setup").replace("__BODY__", body),
        headers={"Cache-Control": "no-store", "Referrer-Policy": "no-referrer", "X-Robots-Tag": "noindex, nofollow"},
    )


@router.post("/v/setup/{token}", include_in_schema=False)
async def connection_setup_submit(token: str, req: SetupSubmit, request: Request):
    """Consume Mode A setup token and store encrypted secret in Vault."""
    _need()
    from app import connections
    try:
        res = connections.complete_setup_token(token, req.secret_value, username=req.username, ip=_ip(request))
    except ValueError as e:
        raise HTTPException(400, str(e))
    return JSONResponse(res, headers={"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"})
