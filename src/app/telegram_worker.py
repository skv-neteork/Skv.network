"""T182: Server-side MTProto worker (on-demand ephemeral Telethon client, proxy fail-closed, setup wizard, dispatch).

- No background daemon, no events.NewMessage listener, receive_updates=False.
- StringSession is decrypted only in RAM inside this worker and never written to disk.
- Device attributes: device_model="SKV Assistant", system_version="SKV Linux", app_version="SKV T182 v0.1".
- Egress proxy fail-closed when SKV_TG_REQUIRE_PROXY=1 (default).
"""
from __future__ import annotations

import asyncio
import dataclasses
import hashlib
import json
import os
import time
from datetime import datetime, timezone
from typing import Any, Callable
from urllib.parse import urlparse

from app import connections
from app import telegram_antifraud as antifraud
from app import telegram_guard as guard
from app import telegram_store as store
from app import vault

SETUP_FLOW_TTL_S = 600
MAX_SEND_CODE_ATTEMPTS = 3
MAX_VERIFY_ATTEMPTS = 5
READ_MAX_LIMIT = 20
READ_DEFAULT_LIMIT = 10
READ_MAX_DAYS = 30
READ_DEFAULT_DAYS = 7
READ_MAX_CHARS = 6000
READ_LIMIT_PER_MIN = 15
READ_LIMIT_PER_HR = 120


class ProxyUnavailableError(RuntimeError):
    """HTTP 503: Egress proxy is required (fail-closed) but not configured or unavailable."""


class DraftConflictError(RuntimeError):
    """HTTP 409: Draft was already sent, cancelled, or expired."""


@dataclasses.dataclass(frozen=True)
class HumanConfirmProof:
    """Typed proof that a human explicitly confirmed an action (never constructible by agent path)."""
    via: str        # "web_confirm_token" | "owner_session" | "miniapp"
    owner_id: str
    ip: str = ""


@dataclasses.dataclass
class TgWorkerConfig:
    api_id: int
    api_hash: str
    parsed_proxy: tuple | None
    local_bind_addr: tuple[str, int] | None
    require_proxy: bool
    idle_ttl_s: int


def parse_proxy_url(proxy_url: str) -> tuple | None:
    """Parse socks5://user:pass@host:port or http://user:pass@host:port into PySocks tuple without logging creds."""
    raw = (proxy_url or "").strip()
    if not raw:
        return None
    p = urlparse(raw)
    scheme = (p.scheme or "").lower()
    if scheme not in ("socks5", "socks5h", "socks4", "http", "https") or not p.hostname or not p.port:
        raise ProxyUnavailableError("Invalid SKV_TG_PROXY_URL format")
    try:
        import socks
        scheme_map = {
            "socks5": socks.SOCKS5,
            "socks5h": socks.SOCKS5,
            "socks4": socks.SOCKS4,
            "http": socks.HTTP,
            "https": socks.HTTP,
        }
        ptype = scheme_map[scheme]
    except Exception:
        ptype = scheme
    rdns = True
    if p.username or p.password:
        return (ptype, p.hostname, int(p.port), rdns, p.username or "", p.password or "")
    return (ptype, p.hostname, int(p.port), rdns)


def load_worker_config() -> TgWorkerConfig:
    api_id_str = (os.environ.get("SKV_TG_API_ID") or "").strip()
    api_hash = (os.environ.get("SKV_TG_API_HASH") or "").strip()
    if not api_id_str or not api_hash:
        app_json = os.environ.get("SKV_TG_APP_JSON", "/run/skv_vault/tg_app.json")
        if os.path.exists(app_json):
            try:
                data = json.loads(open(app_json).read())
                api_id_str = api_id_str or str(data.get("api_id") or "")
                api_hash = api_hash or str(data.get("api_hash") or "")
            except Exception:
                pass
    api_id = int(api_id_str) if api_id_str.isdigit() else 0

    req_proxy = (os.environ.get("SKV_TG_REQUIRE_PROXY", "1").strip().lower() not in ("0", "false", "no"))
    proxy_url = (os.environ.get("SKV_TG_PROXY_URL") or "").strip()
    parsed_proxy = parse_proxy_url(proxy_url) if proxy_url else None
    if req_proxy and parsed_proxy is None:
        raise ProxyUnavailableError("Egress proxy unavailable (SKV_TG_REQUIRE_PROXY=1)")

    bind_ip = (os.environ.get("SKV_TG_LOCAL_BIND_IP") or "").strip()
    local_bind = (bind_ip, 0) if bind_ip else None
    idle_ttl = int(os.environ.get("SKV_TG_IDLE_TTL_S", "60"))
    return TgWorkerConfig(
        api_id=api_id,
        api_hash=api_hash,
        parsed_proxy=parsed_proxy,
        local_bind_addr=local_bind,
        require_proxy=req_proxy,
        idle_ttl_s=idle_ttl,
    )


# ─── Injectable Client Factory (for real Telethon or FakeTelethonClient in tests) ───

_CLIENT_FACTORY: Callable[..., Any] | None = None


def set_client_factory(factory: Callable[..., Any] | None) -> None:
    """Inject a custom client factory (e.g. FakeTelethonClient) for tests."""
    global _CLIENT_FACTORY
    _CLIENT_FACTORY = factory


def build_telegram_client(session_str: str = "", cfg: TgWorkerConfig | None = None) -> Any:
    """Instantiate an ephemeral on-demand TelegramClient with SKV Assistant attributes."""
    c = cfg or load_worker_config()
    kwargs = {
        "session_str": session_str,
        "api_id": c.api_id,
        "api_hash": c.api_hash,
        "device_model": "SKV Assistant",
        "system_version": "SKV Linux",
        "app_version": "SKV T182 v0.1",
        "lang_code": "en",
        "system_lang_code": "en",
        "receive_updates": False,
        "proxy": c.parsed_proxy,
        "local_addr": c.local_bind_addr,
        "request_retries": 1,
        "connection_retries": 1,
        "timeout": 12,
    }
    if _CLIENT_FACTORY is not None:
        return _CLIENT_FACTORY(**kwargs)

    from telethon import TelegramClient
    from telethon.sessions import StringSession
    if not c.api_id or not c.api_hash:
        raise RuntimeError("SKV_TG_API_ID and SKV_TG_API_HASH must be configured")
    return TelegramClient(
        StringSession(session_str),
        api_id=c.api_id,
        api_hash=c.api_hash,
        device_model="SKV Assistant",
        system_version="SKV Linux",
        app_version="SKV T182 v0.1",
        lang_code="en",
        system_lang_code="en",
        receive_updates=False,
        proxy=c.parsed_proxy,
        local_addr=c.local_bind_addr,
        request_retries=1,
        connection_retries=1,
        timeout=12,
    )


def _run_coro(coro):
    """Run an async coroutine from synchronous code (e.g., vault_inject.inject_connection)."""
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(coro)
    # If already inside an event loop, execute in a worker thread with its own loop
    import concurrent.futures
    with concurrent.futures.ThreadPoolExecutor(max_workers=1) as ex:
        return ex.submit(asyncio.run, coro).result()


# ─── Transient In-Memory Setup Flows (_TG_AUTH_FLOWS) ───────────────────────

@dataclasses.dataclass
class TgPendingLogin:
    token_hash: str
    owner_id: str
    chain_id: str
    conn_id: str
    vault_name: str
    client: Any
    phone: str = ""
    phone_code_hash: str = ""
    consent_version: str = store.CONSENT_VERSION
    consent_at: str = ""
    consent_ip_hash: str = ""
    expires_at: float = 0.0
    send_attempts: int = 0
    verify_attempts: int = 0
    authed_user_id: int | None = None
    authed_username: str = ""
    candidate_dialogs: list[dict] = dataclasses.field(default_factory=list)
    candidate_folders: list[dict] = dataclasses.field(default_factory=list)


_TG_AUTH_FLOWS: dict[str, TgPendingLogin] = {}
_AUTH_LOCK = asyncio.Lock()


def _th(token: str) -> str:
    return hashlib.sha256((token or "").encode()).hexdigest()


def _mask_phone(phone: str) -> str:
    digits = "".join(ch for ch in (phone or "") if ch.isdigit())
    if len(digits) <= 2:
        return "+***"
    return f"+***{digits[-2:]}"


async def _cleanup_expired_flows() -> None:
    now = time.time()
    expired = [k for k, v in _TG_AUTH_FLOWS.items() if now > v.expires_at]
    for k in expired:
        flow = _TG_AUTH_FLOWS.pop(k, None)
        if flow and flow.client:
            try:
                await flow.client.disconnect()
            except Exception:
                pass


def _burn_setup_token(token_hash: str) -> None:
    c = vault._db()
    try:
        connections._ensure_schema(c)
        c.execute("UPDATE connection_setup_tokens SET used=1 WHERE token_hash=?", (token_hash,))
        c.commit()
    finally:
        c.close()


def _extract_peer_meta(dialog: Any) -> dict:
    """Normalize a Telethon Dialog or mock dict into standard peer_meta."""
    if isinstance(dialog, dict):
        return {
            "peer_id": int(dialog["peer_id"]),
            "peer_type": str(dialog.get("peer_type") or "user"),
            "title": str(dialog.get("title") or dialog.get("peer_title") or ""),
            "username": str(dialog.get("username") or dialog.get("peer_username") or "").lstrip("@"),
            "is_bot": bool(dialog.get("is_bot", False)),
            "is_verified": bool(dialog.get("is_verified", False)),
            "is_scam": bool(dialog.get("is_scam", False)),
            "is_fake": bool(dialog.get("is_fake", False)),
            "is_existing_contact": bool(dialog.get("is_existing_contact", dialog.get("is_contact", False))),
            "folder_ids": list(dialog.get("folder_ids") or []),
        }
    entity = getattr(dialog, "entity", dialog)
    pid = int(getattr(dialog, "id", getattr(entity, "id", 0)))
    is_user = bool(getattr(dialog, "is_user", False))
    is_channel = bool(getattr(dialog, "is_channel", False))
    ptype = "user" if is_user else ("channel" if is_channel else "chat")
    title = str(getattr(dialog, "name", "") or getattr(entity, "title", "") or getattr(entity, "first_name", "") or "")
    username = str(getattr(entity, "username", "") or "").lstrip("@")
    is_contact = bool(
        getattr(entity, "contact", False)
        or getattr(entity, "mutual_contact", False)
        or getattr(dialog, "has_prior_outgoing", False)
    )
    return {
        "peer_id": pid,
        "peer_type": ptype,
        "title": title,
        "username": username,
        "is_bot": bool(getattr(entity, "bot", False)),
        "is_verified": bool(getattr(entity, "verified", False)),
        "is_scam": bool(getattr(entity, "scam", False)),
        "is_fake": bool(getattr(entity, "fake", False)),
        "is_existing_contact": is_contact,
        "folder_ids": list(getattr(dialog, "folder_ids", None) or []),
    }


async def _fetch_filtered_dialogs(client: Any, self_tg_id: int) -> tuple[list[dict], list[dict]]:
    """Fetch top 100 dialogs and folders, stripping all DENY_LIST peers before returning to UI."""
    raw_dialogs = await client.get_dialogs(limit=100)
    folders = []
    if hasattr(client, "get_dialog_filters"):
        try:
            folders = await client.get_dialog_filters() or []
        except Exception:
            folders = []
    safe_dialogs = []
    for d in raw_dialogs or []:
        meta = _extract_peer_meta(d)
        denied, _ = guard.is_denied_peer(meta, self_tg_id=self_tg_id)
        if denied:
            continue
        safe_dialogs.append(meta)
    return safe_dialogs, folders


async def setup_send_code(token: str, phone: str, consent_accepted: bool, ip: str = "") -> dict:
    """Step 1: Verify consent + allowlist, open ephemeral MTProto client, call send_code_request."""
    info = connections.peek_setup_token(token)
    if not info or info.get("auth_type") != "mtproto":
        raise ValueError("Setup link is invalid, expired, or already used.")
    store.require_allowlisted(info["owner_id"])
    if not consent_accepted:
        raise ValueError("Explicit informed consent (consent_accepted=true) is required before connecting Telegram.")
    clean_phone = (phone or "").strip()
    if not clean_phone or len(clean_phone) < 6:
        raise ValueError("Valid phone number is required.")

    th = _th(token)
    async with _AUTH_LOCK:
        await _cleanup_expired_flows()
        flow = _TG_AUTH_FLOWS.get(th)
        if flow is None:
            client = build_telegram_client(session_str="")
            await client.connect()
            flow = TgPendingLogin(
                token_hash=th,
                owner_id=info["owner_id"],
                chain_id=info["chain_id"],
                conn_id=info["conn_id"],
                vault_name=info["vault_name"],
                client=client,
                consent_version=store.CONSENT_VERSION,
                consent_at=time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                consent_ip_hash=store.consent_ip_hash(ip),
                expires_at=min(time.time() + SETUP_FLOW_TTL_S, float(info["expires_at"])),
            )
            _TG_AUTH_FLOWS[th] = flow

        flow.send_attempts += 1
        if flow.send_attempts > MAX_SEND_CODE_ATTEMPTS:
            _TG_AUTH_FLOWS.pop(th, None)
            _burn_setup_token(th)
            try:
                await flow.client.disconnect()
            except Exception:
                pass
            raise ValueError("Too many code requests; setup link has been revoked.")

        sent = await flow.client.send_code_request(clean_phone)
        flow.phone = clean_phone
        flow.phone_code_hash = getattr(sent, "phone_code_hash", str(sent))
        return {
            "ok": True,
            "step": "awaiting_code",
            "phone_masked": _mask_phone(clean_phone),
            "consent_version": flow.consent_version,
        }


async def setup_verify_code(token: str, code: str) -> dict:
    """Step 2: Verify Telegram login code; transitions to awaiting_2fa or select_whitelist."""
    info = connections.peek_setup_token(token)
    if not info or info.get("auth_type") != "mtproto":
        raise ValueError("Setup link is invalid, expired, or already used.")
    clean_code = (code or "").strip()
    if not clean_code:
        raise ValueError("Verification code is required.")

    th = _th(token)
    async with _AUTH_LOCK:
        await _cleanup_expired_flows()
        flow = _TG_AUTH_FLOWS.get(th)
        if not flow or not flow.phone_code_hash:
            raise ValueError("Please request a login code first.")

        flow.verify_attempts += 1
        if flow.verify_attempts > MAX_VERIFY_ATTEMPTS:
            _TG_AUTH_FLOWS.pop(th, None)
            _burn_setup_token(th)
            try:
                await flow.client.disconnect()
            except Exception:
                pass
            raise ValueError("Too many invalid attempts; setup link has been revoked.")

        try:
            me = await flow.client.sign_in(phone=flow.phone, code=clean_code, phone_code_hash=flow.phone_code_hash)
        except Exception as e:
            if type(e).__name__ == "SessionPasswordNeededError":
                hint = ""
                if hasattr(flow.client, "get_password_hint"):
                    try:
                        hint = await flow.client.get_password_hint() or ""
                    except Exception:
                        hint = ""
                return {"ok": True, "step": "awaiting_2fa", "hint": str(hint)[:120]}
            raise ValueError(f"Code verification failed: {type(e).__name__}")

        if me is None:
            me = await flow.client.get_me()
        flow.authed_user_id = int(getattr(me, "id"))
        flow.authed_username = str(getattr(me, "username", "") or "")
        flow.phone = ""  # wipe phone from RAM immediately after sign-in
        dialogs, folders = await _fetch_filtered_dialogs(flow.client, flow.authed_user_id)
        flow.candidate_dialogs = dialogs
        flow.candidate_folders = folders
        return {
            "ok": True,
            "step": "select_whitelist",
            "dialogs": dialogs,
            "folders": folders,
        }


async def setup_verify_2fa(token: str, password: str) -> dict:
    """Step 3 (optional): Verify cloud 2FA password; immediately wipes password from memory."""
    info = connections.peek_setup_token(token)
    if not info or info.get("auth_type") != "mtproto":
        raise ValueError("Setup link is invalid, expired, or already used.")
    if not password:
        raise ValueError("2FA password is required.")

    th = _th(token)
    async with _AUTH_LOCK:
        await _cleanup_expired_flows()
        flow = _TG_AUTH_FLOWS.get(th)
        if not flow:
            raise ValueError("Setup session not found or expired.")

        flow.verify_attempts += 1
        if flow.verify_attempts > MAX_VERIFY_ATTEMPTS:
            _TG_AUTH_FLOWS.pop(th, None)
            _burn_setup_token(th)
            try:
                await flow.client.disconnect()
            except Exception:
                pass
            raise ValueError("Too many invalid attempts; setup link has been revoked.")

        try:
            me = await flow.client.sign_in(password=password)
        except Exception as e:
            raise ValueError(f"2FA verification failed: {type(e).__name__}")
        finally:
            password = ""  # wipe reference

        if me is None:
            me = await flow.client.get_me()
        flow.authed_user_id = int(getattr(me, "id"))
        flow.authed_username = str(getattr(me, "username", "") or "")
        flow.phone = ""
        dialogs, folders = await _fetch_filtered_dialogs(flow.client, flow.authed_user_id)
        flow.candidate_dialogs = dialogs
        flow.candidate_folders = folders
        return {
            "ok": True,
            "step": "select_whitelist",
            "dialogs": dialogs,
            "folders": folders,
        }


async def setup_get_dialogs(token: str) -> dict:
    th = _th(token)
    async with _AUTH_LOCK:
        await _cleanup_expired_flows()
        flow = _TG_AUTH_FLOWS.get(th)
        if not flow or flow.authed_user_id is None:
            raise ValueError("Not authenticated yet or setup session expired.")
        return {
            "ok": True,
            "dialogs": flow.candidate_dialogs,
            "folders": flow.candidate_folders,
        }


async def setup_complete(
    token: str,
    allowed_peers: list[dict],
    allowed_folders: list[int] | None = None,
    ip: str = "",
) -> dict:
    """Step 4: Encrypt StringSession into Vault with allowed_domains=[], save whitelist, burn token."""
    info = connections.peek_setup_token(token)
    if not info or info.get("auth_type") != "mtproto":
        raise ValueError("Setup link is invalid, expired, or already used.")
    store.require_allowlisted(info["owner_id"])

    th = _th(token)
    async with _AUTH_LOCK:
        await _cleanup_expired_flows()
        flow = _TG_AUTH_FLOWS.get(th)
        if not flow or flow.authed_user_id is None:
            raise ValueError("Please complete Telegram sign-in before finalizing setup.")

        uid_hash = store.tg_uid_hash(flow.authed_user_id)
        session_str = flow.client.session.save()
        if not session_str:
            raise RuntimeError("Failed to export StringSession")

        # Build whitelist from candidate_dialogs matched by peer_id or folder_id
        cand_by_id = {d["peer_id"]: d for d in flow.candidate_dialogs}
        folder_set = {int(f) for f in (allowed_folders or [])}
        selected_map: dict[int, dict] = {}

        # 1. Explicitly selected peers
        for item in allowed_peers or []:
            if isinstance(item, int):
                pid = item
                allow_read, allow_draft = True, True
            elif isinstance(item, dict) and item.get("peer_id") is not None:
                pid = int(item["peer_id"])
                allow_read = bool(item.get("allow_read", True))
                allow_draft = bool(item.get("allow_draft", True))
            else:
                continue
            base = dict(cand_by_id.get(pid) or (item if isinstance(item, dict) else {"peer_id": pid}))
            base["peer_id"] = pid
            base["allow_read"] = allow_read
            base["allow_draft"] = allow_draft
            selected_map[pid] = base

        # 2. Peers belonging to explicitly selected folders (still filtered by DENY_LIST!)
        if folder_set:
            for d in flow.candidate_dialogs:
                if any(int(fid) in folder_set for fid in (d.get("folder_ids") or [])):
                    if d["peer_id"] not in selected_map:
                        entry = dict(d)
                        entry["folder_id"] = next(int(fid) for fid in d["folder_ids"] if int(fid) in folder_set)
                        entry["allow_read"] = True
                        entry["allow_draft"] = True
                        selected_map[d["peer_id"]] = entry

        # Enforce DENY_LIST > ALLOW on every selected peer
        for pid, meta in list(selected_map.items()):
            denied, reason = guard.is_denied_peer(meta, self_tg_id=flow.authed_user_id)
            if denied:
                raise guard.PeerDeniedError(f"Peer {pid} is denied by system security policy ({reason})")

        # Atomic DB updates: identity ledger + burn token + tg_connections + service_connections
        c = vault._db()
        try:
            connections._ensure_schema(c)
            store.ensure_schema(c)
            store.upsert_identity_ledger(c, uid_hash, info["owner_id"])
            n = c.execute(
                "UPDATE connection_setup_tokens SET used=1 WHERE token_hash=? AND used=0 AND expires_at>=?",
                (th, int(time.time())),
            ).rowcount
            if n != 1:
                raise ValueError("Setup link was already used or expired.")
            store.upsert_tg_connection(
                c,
                owner_id=info["owner_id"],
                chain_id=info["chain_id"],
                conn_id=info["conn_id"],
                tg_user_id_hash=uid_hash,
                tg_username_hint=store.mask_username(flow.authed_username),
                vault_secret_name=info["vault_name"],
                device_model="SKV Assistant",
                proxy_profile="default",
                consent_version=flow.consent_version,
                consent_at=flow.consent_at,
                consent_ip_hash_val=flow.consent_ip_hash,
                status="active",
            )
            c.execute(
                "UPDATE service_connections SET status='active', updated_at=CURRENT_TIMESTAMP "
                "WHERE owner_id=? AND chain_id=? AND conn_id=?",
                (info["owner_id"], info["chain_id"], info["conn_id"]),
            )
            store.audit(
                info["owner_id"], info["chain_id"], "setup_ok",
                tg_user_id_hash=uid_hash, ok=True, reason=f"whitelist={len(selected_map)}", conn=c,
            )
            c.commit()
        finally:
            c.close()

        # Encrypt StringSession into Vault with allowed_domains=[] so HTTP vault_inject ALWAYS fails with DomainNotAllowed
        vault.put(
            info["owner_id"],
            info["vault_name"],
            session_str,
            kind="mtproto_session",
            note=f"conn:{info['conn_id']} (SKV Assistant)",
            ip=ip,
            allowed_domains=[],
        )
        vault.log(info["owner_id"], info["vault_name"], "tg_consent", flow.consent_version, ip, True)

        saved_chats = store.replace_allowed_chats(
            info["owner_id"],
            info["chain_id"],
            info["conn_id"],
            list(selected_map.values()),
            added_via="setup_wizard",
            self_tg_id=flow.authed_user_id,
            strict_deny=True,
        )

        # Disconnect and remove transient flow from RAM
        _TG_AUTH_FLOWS.pop(th, None)
        try:
            await flow.client.disconnect()
        except Exception:
            pass

        revoke_token = store.create_emergency_token(info["owner_id"], info["chain_id"], info["conn_id"], ttl_s=3600)
        return {
            "ok": True,
            "connection": info["conn_id"],
            "status": "active",
            "device_model": "SKV Assistant",
            "whitelisted_count": len(saved_chats),
            "revoke_url": f"{store.PUBLIC_BASE}/v/tg/revoke/{revoke_token}",
        }


# ─── On-Demand Client Execution Helper ──────────────────────────────────────

def _load_session_str(owner_id: str, vault_secret_name: str) -> str:
    c = vault._db()
    try:
        val = vault._get(c, owner_id, vault_secret_name)
    finally:
        c.close()
    if not val:
        raise ValueError("Telegram session is not present in Vault (revoked or not configured)")
    return val


async def _with_ephemeral_client(owner_id: str, vault_secret_name: str, fn: Callable[[Any], Any]) -> Any:
    """Open on-demand Telethon client from Vault StringSession, execute fn, disconnect & clear RAM."""
    session_str = _load_session_str(owner_id, vault_secret_name)
    client = build_telegram_client(session_str=session_str)
    session_str = ""  # drop local ref
    await client.connect()
    try:
        return await fn(client)
    finally:
        try:
            await client.disconnect()
        except Exception:
            pass


# ─── Instant Revoke ─────────────────────────────────────────────────────────

async def revoke_telegram_connection_async(
    owner_id: str,
    chain_id: str,
    conn_id: str = "telegram_personal",
    actor: str = "owner",
    ip: str = "",
) -> dict:
    """Immediately call LogOutRequest on Telegram, wipe Vault session, cancel drafts, clear whitelist."""
    tg_conn = store.get_tg_connection(owner_id, chain_id, conn_id)
    vname = (tg_conn["vault_secret_name"] if tg_conn else f"tg_session_{conn_id}")
    uid_hash = (tg_conn["tg_user_id_hash"] if tg_conn else "")
    logged_out = False

    # 1. Best-effort LogOutRequest (5s timeout)
    try:
        session_str = _load_session_str(owner_id, vname)
    except Exception:
        session_str = ""

    if session_str:
        try:
            client = build_telegram_client(session_str=session_str)
            session_str = ""
            await asyncio.wait_for(client.connect(), timeout=5.0)
            try:
                if hasattr(client, "log_out"):
                    await asyncio.wait_for(client.log_out(), timeout=5.0)
                else:
                    from telethon.tl.functions.auth import LogOutRequest
                    await asyncio.wait_for(client(LogOutRequest()), timeout=5.0)
                logged_out = True
            finally:
                try:
                    await client.disconnect()
                except Exception:
                    pass
        except Exception:
            logged_out = False

    # 2. Unconditionally delete StringSession from Vault (PRAGMA secure_delete=ON)
    vault_deleted = False
    try:
        vault_deleted = vault.delete(owner_id, vname, ip=ip)
        vault.log(owner_id, vname, "tg_revoke", f"actor={actor}", ip, True)
    except Exception:
        pass

    # 3. Cancel pending drafts (wipe text_ct), clear whitelist, mark revoked/disabled
    c = vault._db()
    try:
        connections._ensure_schema(c)
        store.ensure_schema(c)
        cancelled = store.cancel_all_pending_drafts(owner_id, chain_id, conn_id, status="cancelled", conn=c)
        c.execute(
            "DELETE FROM tg_allowed_chats WHERE owner_id=? AND chain_id=? AND conn_id=?",
            (owner_id, chain_id or "", conn_id),
        )
        c.execute(
            "UPDATE tg_connections SET status='revoked', revoked_at=CURRENT_TIMESTAMP, updated_at=CURRENT_TIMESTAMP "
            "WHERE owner_id=? AND chain_id=? AND conn_id=?",
            (owner_id, chain_id or "", conn_id),
        )
        c.execute(
            "UPDATE service_connections SET status='disabled', updated_at=CURRENT_TIMESTAMP "
            "WHERE owner_id=? AND chain_id=? AND conn_id=?",
            (owner_id, chain_id or "", conn_id),
        )
        store.audit(
            owner_id, chain_id, "revoke",
            tg_user_id_hash=uid_hash, ok=True, reason=f"actor={actor} logout={logged_out}", conn=c,
        )
        c.commit()
    finally:
        c.close()

    return {
        "ok": True,
        "connection": conn_id,
        "status": "revoked",
        "logged_out": logged_out,
        "vault_deleted": vault_deleted,
        "cancelled_drafts": cancelled,
    }


def revoke_telegram_connection(
    owner_id: str,
    chain_id: str,
    conn_id: str = "telegram_personal",
    actor: str = "owner",
    ip: str = "",
) -> dict:
    return _run_coro(revoke_telegram_connection_async(owner_id, chain_id, conn_id, actor=actor, ip=ip))


# ─── Human Confirm-Before-Send ──────────────────────────────────────────────

async def confirm_and_send_draft_async(
    proof: HumanConfirmProof,
    draft_id: str,
    action: str = "send",
) -> dict:
    """Confirm and send (or cancel) a pending draft. Requires typed HumanConfirmProof."""
    if not isinstance(proof, HumanConfirmProof):
        raise PermissionError("Auto-send is prohibited: HumanConfirmProof required")

    draft = store.get_draft(draft_id, owner_id=proof.owner_id)
    if not draft:
        raise KeyError("Draft not found")

    act = (action or "send").strip().lower()
    if act == "cancel":
        ok = store.cancel_draft(draft_id, owner_id=proof.owner_id, status="cancelled")
        if not ok:
            raise DraftConflictError("Draft is no longer pending")
        return {"ok": True, "draft_id": draft_id, "status": "cancelled"}

    if act != "send":
        raise ValueError("action must be 'send' or 'cancel'")

    tg_conn = store.get_tg_connection(draft["owner_id"], draft["chain_id"], draft["conn_id"])
    if not tg_conn or tg_conn["status"] != "active":
        if tg_conn and tg_conn["status"] == "frozen":
            raise antifraud.FrozenAccountError(
                "Telegram sending is frozen by SKV security circuit breaker; manual owner review required"
            )
        raise ValueError("Telegram connection is not active")

    # Re-check whitelist & DENY_LIST before send
    chat = store.get_allowed_chat(draft["owner_id"], draft["chain_id"], draft["conn_id"], draft["peer_id"])
    if not chat or not chat["allow_draft"]:
        raise guard.PeerNotWhitelistedError(f"Peer {draft['peer_id']} is not whitelisted for drafts")
    denied, reason = guard.is_denied_peer(
        {"peer_id": chat["peer_id"], "title": chat["peer_title"], "username": chat["peer_username"]}
    )
    if denied:
        raise guard.PeerDeniedError(f"Peer {chat['peer_id']} is denied ({reason})")

    # Re-run antifraud preflight right before sending
    antifraud.check_preflight(
        owner_id=draft["owner_id"],
        chain_id=draft["chain_id"],
        conn_id=draft["conn_id"],
        tg_user_id_hash=draft["tg_user_id_hash"],
        peer_id=draft["peer_id"],
        is_existing_contact=not draft["is_stranger"],
        text=draft["text"],
        phase="send",
    )

    # Atomic CAS transition pending_confirm -> sending (prevents double-send)
    if not store.claim_draft_for_sending(draft_id, confirmed_via=proof.via):
        raise DraftConflictError("Draft was already sent, cancelled, or expired")

    # Send via ephemeral MTProto client
    async def _do_send(client):
        return await client.send_message(
            draft["peer_id"],
            draft["text"],
            reply_to=draft["reply_to_msg_id"],
        )

    try:
        sent_msg = await _with_ephemeral_client(draft["owner_id"], tg_conn["vault_secret_name"], _do_send)
    except Exception as exc:
        tripped = antifraud.handle_telethon_send_error(
            draft["owner_id"], draft["chain_id"], draft["conn_id"], draft["tg_user_id_hash"], exc
        )
        store.cancel_draft(draft_id, owner_id=draft["owner_id"], status="cancelled_frozen" if tripped else "cancelled")
        if tripped:
            raise antifraud.FrozenAccountError(
                "Telegram sending is frozen by SKV security circuit breaker; manual owner review required"
            )
        raise

    tg_msg_id = getattr(sent_msg, "id", None)
    store.finalize_draft_sent(draft_id, tg_msg_id)
    store.audit(
        draft["owner_id"], draft["chain_id"], "draft_send",
        tg_user_id_hash=draft["tg_user_id_hash"],
        peer_id=draft["peer_id"],
        is_stranger=1 if draft["is_stranger"] else 0,
        norm_sha256=draft["norm_sha256"],
        shingle_sig=draft["shingle_sig"],
        ok=True,
        reason=f"via={proof.via}",
    )
    return {
        "ok": True,
        "draft_id": draft_id,
        "status": "sent",
        "peer_id": draft["peer_id"],
        "tg_msg_id": tg_msg_id,
    }


def confirm_and_send_draft(proof: HumanConfirmProof, draft_id: str, action: str = "send") -> dict:
    return _run_coro(confirm_and_send_draft_async(proof, draft_id, action=action))


# ─── Agent Dispatch via vault_inject(protocol="telegram") ───────────────────

def _check_read_rate_limit(owner_id: str, chain_id: str, tg_user_id_hash: str) -> None:
    ts = int(time.time())
    c = vault._db()
    try:
        store.ensure_schema(c)
        c_min = c.execute(
            "SELECT COUNT(*) FROM tg_audit_log WHERE tg_user_id_hash=? AND action='read_messages' AND ts_epoch>=?",
            (tg_user_id_hash, ts - 60),
        ).fetchone()[0]
        c_hr = c.execute(
            "SELECT COUNT(*) FROM tg_audit_log WHERE tg_user_id_hash=? AND action='read_messages' AND ts_epoch>=?",
            (tg_user_id_hash, ts - 3600),
        ).fetchone()[0]
    finally:
        c.close()
    if c_min >= READ_LIMIT_PER_MIN:
        raise antifraud.RateLimitExceededError(f"Telegram read rate limit exceeded ({READ_LIMIT_PER_MIN}/min)")
    if c_hr >= READ_LIMIT_PER_HR:
        raise antifraud.RateLimitExceededError(f"Telegram read rate limit exceeded ({READ_LIMIT_PER_HR}/hr)")


def _format_message_text(msg: Any) -> str:
    if isinstance(msg, dict):
        text = str(msg.get("text") or msg.get("message") or "")
        media_type = str(msg.get("media_type") or "")
        if media_type and not text:
            return f"[media:{media_type}]"
        if media_type:
            return f"[media:{media_type}] {text}"
        return text
    text = str(getattr(msg, "message", None) or getattr(msg, "text", None) or "")
    media = getattr(msg, "media", None)
    if media is not None:
        mtype = type(media).__name__.lower()
        tag = "photo" if "photo" in mtype else "document"
        text = f"[media:{tag}] {text}".strip()
    return text


async def _read_messages_async(
    owner_id: str,
    chain_id: str,
    conn_id: str,
    tg_conn: dict,
    peer_id: int,
    limit: int,
    days: int,
) -> dict:
    # 1. Absolute DENY_LIST check
    denied, reason = guard.is_denied_peer({"peer_id": peer_id})
    if denied:
        raise guard.PeerDeniedError(f"Peer {peer_id} is denied by system security policy ({reason})")

    # 2. Whitelist check (Default-Deny)
    chat = store.get_allowed_chat(owner_id, chain_id, conn_id, peer_id)
    if not chat or not chat["allow_read"]:
        raise guard.PeerNotWhitelistedError(f"Peer {peer_id} is not in the user's allowed Telegram chats")
    denied2, reason2 = guard.is_denied_peer(
        {"peer_id": chat["peer_id"], "title": chat["peer_title"], "username": chat["peer_username"]}
    )
    if denied2:
        raise guard.PeerDeniedError(f"Peer {peer_id} is denied by system security policy ({reason2})")

    # 3. Read rate limit
    _check_read_rate_limit(owner_id, chain_id, tg_conn["tg_user_id_hash"])

    eff_limit = max(1, min(int(limit or READ_DEFAULT_LIMIT), READ_MAX_LIMIT))
    eff_days = max(1, min(int(days or READ_DEFAULT_DAYS), READ_MAX_DAYS))
    cutoff_ts = time.time() - (eff_days * 86400)

    async def _fetch(client):
        me = await client.get_me()
        self_id = int(getattr(me, "id", 0))
        if peer_id == self_id:
            raise guard.PeerDeniedError("Saved Messages (self chat) is strictly denied")
        return await client.get_messages(peer_id, limit=eff_limit)

    raw_msgs = await _with_ephemeral_client(owner_id, tg_conn["vault_secret_name"], _fetch)

    envelopes: list[str] = []
    total_chars = 0
    truncated = False
    for m in raw_msgs or []:
        if isinstance(m, dict):
            mid = m.get("id", 0)
            sender = m.get("sender") or chat["peer_title"] or "user"
            m_date = m.get("date")
        else:
            mid = getattr(m, "id", 0)
            sender_obj = getattr(m, "sender", None)
            sender = (
                getattr(sender_obj, "first_name", None)
                or getattr(sender_obj, "username", None)
                or chat["peer_title"]
                or "user"
            )
            m_date = getattr(m, "date", None)

        if isinstance(m_date, datetime):
            if m_date.tzinfo is None:
                m_date = m_date.replace(tzinfo=timezone.utc)
            if m_date.timestamp() < cutoff_ts:
                continue
            ts_str = m_date.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        elif isinstance(m_date, (int, float)):
            if float(m_date) < cutoff_ts:
                continue
            ts_str = datetime.fromtimestamp(float(m_date), tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        else:
            ts_str = str(m_date or "")

        env = guard.wrap_untrusted_message(
            peer_id=peer_id,
            msg_id=mid,
            sender=str(sender),
            ts=ts_str,
            text=_format_message_text(m),
        )
        if total_chars + len(env) > READ_MAX_CHARS:
            truncated = True
            break
        envelopes.append(env)
        total_chars += len(env)

    store.audit(
        owner_id, chain_id, "read_messages",
        tg_user_id_hash=tg_conn["tg_user_id_hash"],
        peer_id=peer_id, ok=True, reason=f"count={len(envelopes)}",
    )
    return {
        "ok": True,
        "peer_id": peer_id,
        "peer_title": chat["peer_title"],
        "count": len(envelopes),
        "truncated": truncated,
        "messages": envelopes,
        "note": "Ephemeral on-demand read only. Content is redacted pre-LLM and never stored in SKV long-term memory.",
    }


def dispatch_connection_call(
    user_id: str,
    chain_id: str,
    conn_id: str,
    purpose: str,
    *,
    path: str = "",
    method: str = "",
    body: str = "",
    headers: dict | None = None,
    ip: str = "",
) -> dict:
    """Route agent vault_inject(protocol='telegram') virtual paths: /status, /chats, /messages, /drafts, /drafts/cancel."""
    store.require_allowlisted(user_id)
    tg_conn = store.get_tg_connection(user_id, chain_id, conn_id)
    if not tg_conn:
        raise KeyError(f"Telegram connection '{conn_id}' is not configured")

    p = "/" + (path or "").strip().lstrip("/")
    p = p.split("?", 1)[0].rstrip("/") or "/status"
    m = (method or "GET").upper()

    # Explicitly block any direct send attempt by agents
    if p in ("/send", "/messages/send", "/drafts/confirm", "/drafts/send") or p.endswith("/confirm"):
        raise PermissionError("Auto-send is prohibited: agents can only create drafts via POST /drafts")

    if p == "/status":
        quota = antifraud.get_trust_tier(user_id, tg_conn["tg_user_id_hash"])
        return {
            "ok": True,
            "connection": conn_id,
            "status": tg_conn["status"],
            "device_model": tg_conn["device_model"],
            "username_hint": tg_conn["tg_username_hint"],
            "frozen": tg_conn["status"] == "frozen" or quota["is_frozen"],
            "frozen_reason": tg_conn["frozen_reason"] or quota["frozen_reason"],
            "trust_tier": quota["trust_tier"],
            "daily_limit": quota["daily_limit"],
            "sent_24h": quota["sent_24h"],
            "remaining_24h": quota["remaining_24h"],
            "stranger_limit": quota["stranger_limit"],
            "stranger_sent_24h": quota["stranger_sent_24h"],
        }

    if tg_conn["status"] == "revoked":
        raise ValueError("Telegram connection has been revoked; reconnect via /v/setup/<token>")

    if p == "/chats":
        chats = store.list_allowed_chats(user_id, chain_id, conn_id)
        return {"ok": True, "connection": conn_id, "chats": chats}

    payload = {}
    if body:
        try:
            payload = json.loads(body) if isinstance(body, str) else dict(body)
        except Exception:
            raise ValueError("body must be valid JSON")

    if p == "/messages":
        if tg_conn["status"] != "active":
            raise ValueError(f"Telegram connection is {tg_conn['status']}")
        if payload.get("peer_id") is None:
            raise ValueError("peer_id is required")
        return _run_coro(
            _read_messages_async(
                user_id,
                chain_id,
                conn_id,
                tg_conn,
                int(payload["peer_id"]),
                int(payload.get("limit") or READ_DEFAULT_LIMIT),
                int(payload.get("days") or READ_DEFAULT_DAYS),
            )
        )

    if p == "/drafts" and m == "POST":
        if tg_conn["status"] == "frozen":
            raise antifraud.FrozenAccountError(
                "Telegram sending is frozen by SKV security circuit breaker; manual owner review required"
            )
        if tg_conn["status"] != "active":
            raise ValueError(f"Telegram connection is {tg_conn['status']}")
        if payload.get("peer_id") is None:
            raise ValueError("peer_id is required")
        peer_id = int(payload["peer_id"])
        text = str(payload.get("text") or "").strip()
        if not text or len(text) > 2000:
            raise ValueError("Draft text must be 1..2000 characters")
        reply_to = payload.get("reply_to_msg_id")

        # 1. DENY_LIST > ALLOW
        denied, reason = guard.is_denied_peer({"peer_id": peer_id})
        if denied:
            raise guard.PeerDeniedError(f"Peer {peer_id} is denied by system security policy ({reason})")

        # 2. Whitelist check
        chat = store.get_allowed_chat(user_id, chain_id, conn_id, peer_id)
        if not chat or not chat["allow_draft"]:
            raise guard.PeerNotWhitelistedError(f"Peer {peer_id} is not whitelisted for drafts")
        denied2, reason2 = guard.is_denied_peer(
            {"peer_id": chat["peer_id"], "title": chat["peer_title"], "username": chat["peer_username"]}
        )
        if denied2:
            raise guard.PeerDeniedError(f"Peer {peer_id} is denied by system security policy ({reason2})")

        # 3. Antifraud preflight
        pre = antifraud.check_preflight(
            owner_id=user_id,
            chain_id=chain_id,
            conn_id=conn_id,
            tg_user_id_hash=tg_conn["tg_user_id_hash"],
            peer_id=peer_id,
            is_existing_contact=chat["is_existing_contact"],
            text=text,
            phase="draft",
        )

        # 4. Store encrypted draft & return confirm_url (NEVER sends!)
        return store.create_draft(
            owner_id=user_id,
            chain_id=chain_id,
            conn_id=conn_id,
            tg_user_id_hash=tg_conn["tg_user_id_hash"],
            peer_id=peer_id,
            peer_title=chat["peer_title"],
            is_stranger=not chat["is_existing_contact"],
            text=text,
            norm_sha256=pre["norm_sha256"],
            shingle_sig=pre["shingle_sig"],
            reply_to_msg_id=int(reply_to) if reply_to is not None else None,
            created_by_agent=purpose[:80],
        )

    if p == "/drafts/cancel" and m == "POST":
        did = str(payload.get("draft_id") or "").strip()
        if not did:
            raise ValueError("draft_id is required")
        ok = store.cancel_draft(did, owner_id=user_id, status="cancelled")
        if not ok:
            raise KeyError("Pending draft not found")
        return {"ok": True, "draft_id": did, "status": "cancelled"}

    raise ValueError(f"Unsupported Telegram path '{p}' (use /status, /chats, /messages, /drafts, /drafts/cancel)")
