"""T182: HTTP endpoints for Personal Telegram setup wizard, human confirm-before-send, revoke, and management."""
from __future__ import annotations

import hashlib
import html
import hmac
import os
import secrets
import time
from typing import Any

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse
from pydantic import BaseModel

from app import connections
from app import telegram_antifraud as antifraud
from app import telegram_guard as guard
from app import telegram_store as store
from app import telegram_worker as worker
from app import vault
from app.routers.vault_router import _chain_id, _ip, _key_kind, _need, _uid

router = APIRouter()

_NO_STORE_HEADERS = {
    "Cache-Control": "no-store",
    "Referrer-Policy": "no-referrer",
    "X-Robots-Tag": "noindex, nofollow",
    "Content-Security-Policy": "default-src 'self'; script-src 'unsafe-inline'; style-src 'unsafe-inline'",
}

# In-memory CSRF nonces rendered on GET /v/tg/confirm/{token} (blocks link-preview bots & CSRF).
_CONFIRM_NONCES: dict[str, tuple[str, float]] = {}
_CONFIRM_NONCE_TTL_S = 900


def _admin_email() -> str:
    return (os.environ.get("SKV_ADMIN_EMAIL") or "denizchavdarov@gmail.com").strip().lower()


def _th(token: str) -> str:
    return hashlib.sha256((token or "").encode()).hexdigest()


def _issue_confirm_nonce(token: str) -> str:
    now = time.time()
    for k in [k for k, (_, exp) in _CONFIRM_NONCES.items() if now > exp]:
        _CONFIRM_NONCES.pop(k, None)
    nonce = secrets.token_urlsafe(18)
    _CONFIRM_NONCES[_th(token)] = (nonce, now + _CONFIRM_NONCE_TTL_S)
    return nonce


def _verify_confirm_nonce(token: str, nonce: str) -> bool:
    entry = _CONFIRM_NONCES.get(_th(token))
    if not entry:
        return False
    expected, exp = entry
    if time.time() > exp:
        _CONFIRM_NONCES.pop(_th(token), None)
        return False
    return bool(nonce) and hmac.compare_digest(expected, str(nonce))


def verify_human_actor(request: Request) -> worker.HumanConfirmProof:
    """Unified human actor dependency (v0.1: owner profile session key; Phase 2: Telegram Mini App initData)."""
    uid = _uid(request)
    if _key_kind(request) == "session":
        return worker.HumanConfirmProof(via="owner_session", owner_id=uid, ip=_ip(request))
    raise HTTPException(403, "Auto-send is prohibited: human session required")


def _map_tg_error(exc: Exception) -> HTTPException:
    if isinstance(exc, antifraud.FrozenAccountError):
        return HTTPException(423, str(exc))
    if isinstance(exc, (guard.PeerDeniedError, guard.PeerNotWhitelistedError, antifraud.StrangerDeniedError, PermissionError)):
        return HTTPException(403, str(exc))
    if isinstance(exc, antifraud.RateLimitExceededError):
        return HTTPException(429, str(exc))
    if isinstance(exc, worker.ProxyUnavailableError):
        return HTTPException(503, str(exc))
    if isinstance(exc, worker.DraftConflictError):
        return HTTPException(409, str(exc))
    if isinstance(exc, KeyError):
        return HTTPException(404, str(exc))
    if isinstance(exc, ValueError):
        return HTTPException(400, str(exc))
    return HTTPException(500, f"Telegram operation failed: {type(exc).__name__}")


# ─── HTML Templates ─────────────────────────────────────────────────────────

_BASE_HTML = """<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<meta name="robots" content="noindex,nofollow"><meta name="referrer" content="no-referrer">
<title>__TITLE__</title>
<style>
body{font-family:system-ui,sans-serif;background:#0d1117;color:#e6edf3;max-width:620px;margin:32px auto;padding:0 16px}
.box{background:#161b22;border:1px solid #30363d;border-radius:10px;padding:22px}
button{background:#238636;color:#fff;border:0;border-radius:6px;padding:10px 16px;font-size:15px;cursor:pointer;margin-right:8px}
button.danger{background:#da3633}button.sec{background:#30363d}
input[type=text],input[type=password],input[type=tel]{width:100%;box-sizing:border-box;margin:8px 0;padding:9px;background:#0d1117;color:#e6edf3;border:1px solid #30363d;border-radius:6px}
.muted{color:#8b949e;font-size:14px}.warn{background:#2d1f00;border:1px solid #9e6a03;padding:10px;border-radius:6px;margin:12px 0;font-size:14px}
.msg{white-space:pre-wrap;background:#0d1117;border:1px solid #30363d;padding:12px;border-radius:6px;margin:12px 0}
label.chk{display:flex;gap:8px;align-items:flex-start;margin:10px 0;font-size:14px}
.chat-item{display:flex;justify-content:space-between;align-items:center;padding:6px 0;border-bottom:1px solid #21262d}
.hidden{display:none}
</style></head><body><div class="box">__BODY__</div></body></html>"""


def render_telegram_setup_html(token: str, info: dict) -> HTMLResponse:
    """Render 4-step Personal Telegram setup wizard for GET /v/setup/{token}."""
    base_path = f"/v/setup/{html.escape(token)}"
    body = f"""<h2>Connect Personal Telegram (SKV Assistant)</h2>
<p class="muted">Connection: <code>{html.escape(info['conn_id'])}</code> · Protocol: MTProto · Device: <b>SKV Assistant</b></p>
<div id="step1">
  <div class="warn">
    <b>Informed Consent (v0.1):</b>
    <ol>
      <li>SKV connects as an additional device <b>SKV Assistant</b> via MTProto.</li>
      <li>Access is restricted <b>only</b> to chats/folders you explicitly select, strictly on-demand (no background sync to long-term memory).</li>
      <li>AI agents <b>cannot send messages</b> — they only create drafts requiring your manual confirmation.</li>
      <li>You can immediately revoke the session via <b>Revoke</b> in SKV or <i>Telegram → Settings → Devices</i>.</li>
    </ol>
  </div>
  <label class="chk"><input id="consent" type="checkbox"> <span>I understand and accept these 4 conditions ({store.CONSENT_VERSION}).</span></label>
  <input id="phone" type="tel" placeholder="+79991234567" autocomplete="tel">
  <button id="btnSend">Send Telegram Code</button>
</div>
<div id="step2" class="hidden">
  <p>Enter the login code sent to your Telegram app (<span id="pmask"></span>):</p>
  <input id="code" type="text" placeholder="12345" autocomplete="one-time-code">
  <button id="btnCode">Verify Code</button>
</div>
<div id="step3" class="hidden">
  <p>Your account has Cloud 2FA enabled. Hint: <b id="hint"></b></p>
  <input id="pw2fa" type="password" placeholder="2FA Password" autocomplete="current-password">
  <button id="btn2fa">Verify 2FA</button>
</div>
<div id="step4" class="hidden">
  <h3>Select Allowed Chats (Default: None)</h3>
  <p class="muted">System chats (777000, @BotFather, banks/auth bots, Saved Messages) are permanently blocked.</p>
  <div id="chatList"></div>
  <button id="btnDone">Activate Connection</button>
</div>
<div id="out" class="muted"></div>
<script>
const base = {json_escape(base_path)};
const out = document.getElementById('out');
const show = id => ['step1','step2','step3','step4'].forEach(s => document.getElementById(s).classList.toggle('hidden', s !== id));
let loadedDialogs = [];
function renderDialogs(dialogs) {{
  loadedDialogs = dialogs || [];
  const el = document.getElementById('chatList');
  el.innerHTML = '';
  loadedDialogs.forEach(d => {{
    const row = document.createElement('div');
    row.className = 'chat-item';
    const lbl = document.createElement('label');
    const cb = document.createElement('input');
    cb.type = 'checkbox'; cb.dataset.peerId = d.peer_id;
    lbl.append(cb, ' ' + (d.title || ('Peer ' + d.peer_id)) + (d.username ? ' (@' + d.username + ')' : ''));
    const sel = document.createElement('select');
    sel.dataset.modeFor = d.peer_id;
    sel.innerHTML = '<option value="rw">Read + Drafts</option><option value="ro">Read only</option>';
    row.append(lbl, sel);
    el.append(row);
  }});
}}
document.getElementById('btnSend').onclick = async () => {{
  out.textContent = '';
  const r = await fetch(base + '/tg/send-code', {{method:'POST',headers:{{'Content-Type':'application/json'}},
    body: JSON.stringify({{consent_accepted: document.getElementById('consent').checked, phone: document.getElementById('phone').value}})}});
  const d = await r.json().catch(()=>({{detail:'Failed'}}));
  if (!r.ok) {{ out.textContent = d.detail || 'Error'; return; }}
  document.getElementById('pmask').textContent = d.phone_masked || '';
  show('step2');
}};
document.getElementById('btnCode').onclick = async () => {{
  out.textContent = '';
  const r = await fetch(base + '/tg/verify-code', {{method:'POST',headers:{{'Content-Type':'application/json'}},
    body: JSON.stringify({{code: document.getElementById('code').value}})}});
  const d = await r.json().catch(()=>({{detail:'Failed'}}));
  if (!r.ok) {{ out.textContent = d.detail || 'Error'; return; }}
  if (d.step === 'awaiting_2fa') {{ document.getElementById('hint').textContent = d.hint || '(none)'; show('step3'); return; }}
  renderDialogs(d.dialogs); show('step4');
}};
document.getElementById('btn2fa').onclick = async () => {{
  out.textContent = '';
  const r = await fetch(base + '/tg/verify-2fa', {{method:'POST',headers:{{'Content-Type':'application/json'}},
    body: JSON.stringify({{password: document.getElementById('pw2fa').value}})}});
  document.getElementById('pw2fa').value = '';
  const d = await r.json().catch(()=>({{detail:'Failed'}}));
  if (!r.ok) {{ out.textContent = d.detail || 'Error'; return; }}
  renderDialogs(d.dialogs); show('step4');
}};
document.getElementById('btnDone').onclick = async () => {{
  out.textContent = '';
  const peers = [];
  document.querySelectorAll('#chatList input[type=checkbox]:checked').forEach(cb => {{
    const pid = Number(cb.dataset.peerId);
    const mode = document.querySelector('select[data-mode-for="'+pid+'"]').value;
    peers.push({{peer_id: pid, allow_read: true, allow_draft: mode === 'rw'}});
  }});
  const r = await fetch(base + '/tg/complete', {{method:'POST',headers:{{'Content-Type':'application/json'}},
    body: JSON.stringify({{allowed_peers: peers, allowed_folders: []}})}});
  const d = await r.json().catch(()=>({{detail:'Failed'}}));
  if (!r.ok) {{ out.textContent = d.detail || 'Error'; return; }}
  document.querySelector('.box').innerHTML = '<h2>Telegram Connected</h2>'
    + '<p>Device <b>SKV Assistant</b> is active with ' + d.whitelisted_count + ' whitelisted chat(s).</p>'
    + '<button class="danger" id="btnRev">Revoke Session</button><div id="revOut"></div>';
  document.getElementById('btnRev').onclick = async () => {{
    const rr = await fetch(d.revoke_url, {{method:'POST'}});
    document.getElementById('revOut').textContent = rr.ok ? 'Session revoked and wiped.' : 'Revoke failed.';
  }};
}};
</script>"""
    return HTMLResponse(
        _BASE_HTML.replace("__TITLE__", "SKV Personal Telegram Setup").replace("__BODY__", body),
        headers=_NO_STORE_HEADERS,
    )


def json_escape(val: str) -> str:
    import json as _json
    return _json.dumps(val)


# ─── Setup Wizard Endpoints (/v/setup/{token}/tg/*) ─────────────────────────

class TgSendCodeReq(BaseModel):
    consent_accepted: bool = False
    phone: str = ""


class TgVerifyCodeReq(BaseModel):
    code: str = ""


class TgVerify2FAReq(BaseModel):
    password: str = ""


class TgCompleteReq(BaseModel):
    allowed_peers: list[Any] = []
    allowed_folders: list[int] = []


@router.post("/v/setup/{token}/tg/send-code", include_in_schema=False)
async def tg_setup_send_code(token: str, req: TgSendCodeReq, request: Request):
    _need()
    try:
        res = await worker.setup_send_code(token, req.phone, req.consent_accepted, ip=_ip(request))
    except Exception as exc:
        raise _map_tg_error(exc)
    return JSONResponse(res, headers=_NO_STORE_HEADERS)


@router.post("/v/setup/{token}/tg/verify-code", include_in_schema=False)
async def tg_setup_verify_code(token: str, req: TgVerifyCodeReq):
    _need()
    try:
        res = await worker.setup_verify_code(token, req.code)
    except Exception as exc:
        raise _map_tg_error(exc)
    return JSONResponse(res, headers=_NO_STORE_HEADERS)


@router.post("/v/setup/{token}/tg/verify-2fa", include_in_schema=False)
async def tg_setup_verify_2fa(token: str, req: TgVerify2FAReq):
    _need()
    try:
        res = await worker.setup_verify_2fa(token, req.password)
    except Exception as exc:
        raise _map_tg_error(exc)
    return JSONResponse(res, headers=_NO_STORE_HEADERS)


@router.get("/v/setup/{token}/tg/dialogs", include_in_schema=False)
async def tg_setup_dialogs(token: str):
    _need()
    try:
        res = await worker.setup_get_dialogs(token)
    except Exception as exc:
        raise _map_tg_error(exc)
    return JSONResponse(res, headers=_NO_STORE_HEADERS)


@router.post("/v/setup/{token}/tg/complete", include_in_schema=False)
async def tg_setup_complete(token: str, req: TgCompleteReq, request: Request):
    _need()
    try:
        res = await worker.setup_complete(
            token,
            allowed_peers=req.allowed_peers,
            allowed_folders=req.allowed_folders,
            ip=_ip(request),
        )
    except Exception as exc:
        raise _map_tg_error(exc)
    return JSONResponse(res, headers=_NO_STORE_HEADERS)


# ─── Human Draft Confirmation (/v/tg/confirm/{confirm_token}) ───────────────

class TgConfirmSubmit(BaseModel):
    action: str = "send"   # "send" | "cancel"
    confirm_nonce: str = ""


@router.get("/v/tg/confirm/{confirm_token}", include_in_schema=False)
async def tg_confirm_page(confirm_token: str):
    """Render human confirmation page. NEVER sends a message on GET (safe against link-preview bots)."""
    draft = store.peek_draft_by_confirm_token(confirm_token) if vault.available() else None
    if not draft:
        body = "<h2>Draft unavailable</h2><p class='muted'>This draft was already sent, cancelled, or expired.</p>"
        return HTMLResponse(
            _BASE_HTML.replace("__TITLE__", "SKV Telegram Draft").replace("__BODY__", body),
            status_code=404,
            headers=_NO_STORE_HEADERS,
        )
    nonce = _issue_confirm_nonce(confirm_token)
    quota = antifraud.get_trust_tier(draft["owner_id"], draft["tg_user_id_hash"])
    body = (
        f"<h2>Confirm Telegram Message</h2>"
        f"<p>Recipient: <b>{html.escape(draft['peer_title'] or str(draft['peer_id']))}</b> "
        f"(<code>{draft['peer_id']}</code>)</p>"
        f"<p class='muted'>Tier: {html.escape(quota['trust_tier'])} · Remaining today: {quota['remaining_24h']}/{quota['daily_limit']}</p>"
        f"<div class='msg'>{html.escape(draft['text'])}</div>"
        f"<input type='hidden' id='cn' value='{html.escape(nonce)}'>"
        f"<button id='btnSend'>Send Message</button>"
        f"<button id='btnCancel' class='sec'>Cancel Draft</button>"
        f"<div id='out' class='muted'></div>"
        f"<script>const cn=document.getElementById('cn').value,out=document.getElementById('out');"
        f"async function go(act){{const r=await fetch(location.pathname,{{method:'POST',headers:{{'Content-Type':'application/json'}},"
        f"body:JSON.stringify({{action:act,confirm_nonce:cn}})}});const d=await r.json().catch(()=>({{detail:'Failed'}}));"
        f"if(r.ok&&d.ok){{document.querySelector('.box').innerHTML='<h2>'+(act==='send'?'Message Sent':'Draft Cancelled')+'</h2>';return}}"
        f"out.textContent=d.detail||'Error';}}"
        f"document.getElementById('btnSend').onclick=()=>go('send');"
        f"document.getElementById('btnCancel').onclick=()=>go('cancel');</script>"
    )
    return HTMLResponse(
        _BASE_HTML.replace("__TITLE__", "Confirm Telegram Message").replace("__BODY__", body),
        headers=_NO_STORE_HEADERS,
    )


@router.post("/v/tg/confirm/{confirm_token}", include_in_schema=False)
async def tg_confirm_submit(confirm_token: str, req: TgConfirmSubmit, request: Request):
    """Execute send or cancel after verifying interactive CSRF confirm_nonce."""
    _need()
    if not _verify_confirm_nonce(confirm_token, req.confirm_nonce):
        raise HTTPException(400, "Invalid or missing confirm_nonce; open the confirmation page first.")
    draft = store.peek_draft_by_confirm_token(confirm_token)
    if not draft:
        raise HTTPException(409, "Draft was already sent, cancelled, or expired.")
    proof = worker.HumanConfirmProof(via="web_confirm_token", owner_id=draft["owner_id"], ip=_ip(request))
    try:
        res = await worker.confirm_and_send_draft_async(proof, draft["draft_id"], action=req.action)
    except Exception as exc:
        raise _map_tg_error(exc)
    _CONFIRM_NONCES.pop(_th(confirm_token), None)
    return JSONResponse(res, headers=_NO_STORE_HEADERS)


# ─── Emergency 1-Click Revoke (/v/tg/revoke/{emergency_token}) ──────────────

@router.post("/v/tg/revoke/{emergency_token}", include_in_schema=False)
async def tg_emergency_revoke(emergency_token: str, request: Request):
    _need()
    tok = store.consume_emergency_token(emergency_token)
    if not tok:
        raise HTTPException(404, "Emergency revoke token is invalid, expired, or already used.")
    try:
        res = await worker.revoke_telegram_connection_async(
            tok["owner_id"], tok["chain_id"], tok["conn_id"], actor="emergency_link", ip=_ip(request)
        )
    except Exception as exc:
        raise _map_tg_error(exc)
    return JSONResponse(res, headers=_NO_STORE_HEADERS)


# ─── Authenticated Management API (/api/v7/telegram/*) ──────────────────────

@router.get("/api/v7/telegram/status")
async def tg_api_status(request: Request, conn_id: str = "telegram_personal"):
    _need()
    uid = _uid(request)
    cid = _chain_id(request)
    try:
        return worker.dispatch_connection_call(uid, cid, conn_id, "status", path="/status", method="GET", ip=_ip(request))
    except Exception as exc:
        raise _map_tg_error(exc)


@router.get("/api/v7/telegram/whitelist")
async def tg_api_whitelist_get(request: Request, conn_id: str = "telegram_personal"):
    _need()
    proof = verify_human_actor(request)
    store.require_allowlisted(proof.owner_id)
    return {"ok": True, "chats": store.list_allowed_chats(proof.owner_id, _chain_id(request), conn_id)}


class WhitelistUpdateReq(BaseModel):
    conn_id: str = "telegram_personal"
    chats: list[dict] = []


@router.put("/api/v7/telegram/whitelist")
async def tg_api_whitelist_put(req: WhitelistUpdateReq, request: Request):
    """Owner session key ONLY — agents receive HTTP 403."""
    _need()
    proof = verify_human_actor(request)
    try:
        store.require_allowlisted(proof.owner_id)
        saved = store.replace_allowed_chats(
            proof.owner_id,
            _chain_id(request),
            req.conn_id,
            req.chats,
            added_via=proof.via,
            strict_deny=True,
        )
    except Exception as exc:
        raise _map_tg_error(exc)
    return {"ok": True, "chats": saved}


@router.get("/api/v7/telegram/drafts")
async def tg_api_drafts_list(request: Request):
    _need()
    proof = verify_human_actor(request)
    return {"ok": True, "drafts": store.list_pending_drafts(proof.owner_id, _chain_id(request), include_text=True)}


class DraftConfirmReq(BaseModel):
    action: str = "send"   # "send" | "cancel"


@router.post("/api/v7/telegram/drafts/{draft_id}/confirm")
async def tg_api_draft_confirm(draft_id: str, req: DraftConfirmReq, request: Request):
    """Owner session key ONLY (403 for agents)."""
    _need()
    proof = verify_human_actor(request)
    try:
        return await worker.confirm_and_send_draft_async(proof, draft_id, action=req.action)
    except Exception as exc:
        raise _map_tg_error(exc)


class RevokeReq(BaseModel):
    conn_id: str = "telegram_personal"


@router.post("/api/v7/telegram/revoke")
async def tg_api_revoke(req: RevokeReq, request: Request):
    _need()
    proof = verify_human_actor(request)
    try:
        return await worker.revoke_telegram_connection_async(
            proof.owner_id, _chain_id(request), req.conn_id, actor=proof.via, ip=_ip(request)
        )
    except Exception as exc:
        raise _map_tg_error(exc)


# ─── Admin Endpoints (SKV Founder Only) ─────────────────────────────────────

class AdminAllowlistReq(BaseModel):
    owner_id: str
    enabled: bool = True
    note: str = ""


class AdminUnfreezeReq(BaseModel):
    owner_id: str
    chain_id: str = ""
    conn_id: str = "telegram_personal"


def _require_founder(request: Request) -> str:
    proof = verify_human_actor(request)
    if proof.owner_id.lower() != _admin_email():
        raise HTTPException(403, "Admin privileges required")
    return proof.owner_id


@router.post("/api/v7/telegram/admin/allowlist")
async def tg_admin_allowlist(req: AdminAllowlistReq, request: Request):
    _need()
    admin = _require_founder(request)
    try:
        return store.set_allowlist(req.owner_id, enabled=req.enabled, added_by=admin, note=req.note)
    except Exception as exc:
        raise _map_tg_error(exc)


@router.post("/api/v7/telegram/admin/unfreeze")
async def tg_admin_unfreeze(req: AdminUnfreezeReq, request: Request):
    _need()
    _require_founder(request)
    return store.unfreeze_account(req.owner_id, chain_id=req.chain_id, conn_id=req.conn_id)
