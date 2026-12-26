"""T179: Chat-first service connections (Mode A one-time /v/setup/<token> default; Mode B opt-in only).

Stores connection metadata, one-time setup tokens, and per-user Mode B opt-in setting in the Vault DB
(strictly partitioned by owner_id and chain_id). Secrets are encrypted via app.vault and never returned.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import secrets
import time
from urllib.parse import urlparse

from app import vault

CONN_ID_RX = re.compile(r"^[a-z0-9][a-z0-9_.-]{0,63}$")
PROTOCOLS = ("rest", "mcp", "oauth", "telegram")
AUTH_TYPES = ("bearer", "api_key_header", "api_key_query", "basic", "oauth", "none", "mtproto")
SETUP_TTL_S = 600  # 10 minutes
PUBLIC_BASE = (os.environ.get("SKV_PUBLIC_URL") or "https://skv.network").rstrip("/")


def _ensure_schema(c) -> None:
    c.execute("""CREATE TABLE IF NOT EXISTS service_connections (
        owner_id TEXT NOT NULL,
        chain_id TEXT NOT NULL,
        conn_id TEXT NOT NULL,
        service TEXT NOT NULL,
        protocol TEXT NOT NULL DEFAULT 'rest',
        base_url TEXT NOT NULL,
        host TEXT NOT NULL,
        auth_type TEXT NOT NULL DEFAULT 'bearer',
        auth_field TEXT DEFAULT '',
        vault_ref TEXT DEFAULT '',
        purpose TEXT DEFAULT '',
        endpoints_json TEXT DEFAULT '[]',
        status TEXT DEFAULT 'pending_secret',
        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
        updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
        PRIMARY KEY (owner_id, chain_id, conn_id)
    )""")
    c.execute("""CREATE TABLE IF NOT EXISTS connection_setup_tokens (
        token_hash TEXT PRIMARY KEY,
        owner_id TEXT NOT NULL,
        chain_id TEXT NOT NULL,
        conn_id TEXT NOT NULL,
        vault_name TEXT NOT NULL,
        host TEXT NOT NULL,
        service TEXT NOT NULL,
        auth_type TEXT NOT NULL,
        expires_at INTEGER NOT NULL,
        used INTEGER DEFAULT 0,
        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
    )""")
    c.execute("""CREATE TABLE IF NOT EXISTS user_connection_settings (
        owner_id TEXT PRIMARY KEY,
        chat_direct_secrets_enabled INTEGER DEFAULT 0,
        updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
    )""")


def _th(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def check_conn_id(conn_id: str) -> str:
    cid = (conn_id or "").strip().lower()
    if not CONN_ID_RX.match(cid):
        raise ValueError("connection id: 1-64 chars a-z 0-9 _ . - (start with letter or digit)")
    return cid


def validate_base_url(base_url: str) -> tuple[str, str]:
    raw = (base_url or "").strip().rstrip("/")
    p = urlparse(raw)
    if p.scheme != "https" or not p.hostname:
        raise ValueError("base_url must be an https:// URL")
    if p.port not in (None, 443):
        raise ValueError("base_url must use port 443")
    if p.username or p.password:
        raise ValueError("base_url must not contain embedded credentials")
    host = p.hostname.lower().rstrip(".")
    doms = vault.normalize_domains([host])
    if not doms:
        raise ValueError("base_url host is not allowed")
    return raw, doms[0]


def get_chat_direct_enabled(owner_id: str) -> bool:
    """Mode B (chat-direct secret) is disabled by default unless owner explicitly opts in."""
    c = vault._db()
    try:
        _ensure_schema(c)
        row = c.execute(
            "SELECT chat_direct_secrets_enabled FROM user_connection_settings WHERE owner_id=?",
            (owner_id,),
        ).fetchone()
        return bool(row and row[0])
    finally:
        c.close()


def set_chat_direct_enabled(owner_id: str, enabled: bool) -> dict:
    c = vault._db()
    try:
        _ensure_schema(c)
        c.execute(
            "INSERT INTO user_connection_settings (owner_id, chat_direct_secrets_enabled, updated_at) "
            "VALUES (?, ?, CURRENT_TIMESTAMP) "
            "ON CONFLICT(owner_id) DO UPDATE SET chat_direct_secrets_enabled=excluded.chat_direct_secrets_enabled, "
            "updated_at=CURRENT_TIMESTAMP",
            (owner_id, 1 if enabled else 0),
        )
        c.commit()
    finally:
        c.close()
    return {"owner_id": owner_id, "chat_direct_secrets_enabled": bool(enabled)}


def _vault_name_for(conn_id: str) -> str:
    return vault.check_name(conn_id)


def _row_to_dict(row) -> dict:
    try:
        eps = json.loads(row[11] or "[]")
    except Exception:
        eps = []
    return {
        "conn_id": row[2],
        "chain_id": row[1],
        "service": row[3],
        "protocol": row[4],
        "base_url": row[5],
        "host": row[6],
        "auth_type": row[7],
        "auth_field": row[8] or "",
        "vault_ref": row[9] or "",
        "purpose": row[10] or "",
        "endpoints": eps,
        "status": row[12],
        "created_at": row[13],
        "updated_at": row[14],
    }


def _sync_layers(owner_id: str, chain_id: str, conn_row: dict) -> None:
    """Best-effort sync of non-secret metadata to access_registry (never raises)."""
    try:
        from app import access_registry as ar
        ar.add_entry(
            owner_id=owner_id,
            chain_id=chain_id,
            service=conn_row["service"],
            purpose=conn_row.get("purpose") or f"{conn_row['protocol']} API connection",
            locator=f"[conn:{conn_row['conn_id']}]",
            status=conn_row["status"],
        )
    except Exception:
        pass


def list_connections(owner_id: str, chain_id: str) -> list[dict]:
    c = vault._db()
    try:
        _ensure_schema(c)
        rows = c.execute(
            "SELECT owner_id, chain_id, conn_id, service, protocol, base_url, host, auth_type, "
            "auth_field, vault_ref, purpose, endpoints_json, status, created_at, updated_at "
            "FROM service_connections WHERE owner_id=? AND chain_id=? ORDER BY conn_id",
            (owner_id, chain_id or ""),
        ).fetchall()
    finally:
        c.close()
    return [_row_to_dict(r) for r in rows]


def get_connection(owner_id: str, chain_id: str, conn_id: str) -> dict | None:
    cid = check_conn_id(conn_id)
    c = vault._db()
    try:
        _ensure_schema(c)
        row = c.execute(
            "SELECT owner_id, chain_id, conn_id, service, protocol, base_url, host, auth_type, "
            "auth_field, vault_ref, purpose, endpoints_json, status, created_at, updated_at "
            "FROM service_connections WHERE owner_id=? AND chain_id=? AND conn_id=?",
            (owner_id, chain_id or "", cid),
        ).fetchone()
    finally:
        c.close()
    return _row_to_dict(row) if row else None


def disable_connection(owner_id: str, chain_id: str, conn_id: str) -> dict:
    cid = check_conn_id(conn_id)
    row = get_connection(owner_id, chain_id, cid)
    if not row:
        raise KeyError(f"Connection '{cid}' not found on this memory line")
    if row.get("protocol") == "telegram":
        from app import telegram_worker
        res = telegram_worker.revoke_telegram_connection(owner_id, chain_id or "", cid, actor="disable_connection")
        return {"ok": True, "connection": cid, "status": "disabled", "revoked": True, "logged_out": res.get("logged_out", False)}
    c = vault._db()
    try:
        _ensure_schema(c)
        n = c.execute(
            "UPDATE service_connections SET status='disabled', updated_at=CURRENT_TIMESTAMP "
            "WHERE owner_id=? AND chain_id=? AND conn_id=?",
            (owner_id, chain_id or "", cid),
        ).rowcount
        c.commit()
    finally:
        c.close()
    if not n:
        raise KeyError(f"Connection '{cid}' not found on this memory line")
    return {"ok": True, "connection": cid, "status": "disabled"}


def register_connection(
    owner_id: str,
    chain_id: str,
    *,
    conn_id: str,
    service: str,
    base_url: str,
    protocol: str = "rest",
    auth_type: str = "bearer",
    auth_field: str = "",
    purpose: str = "",
    endpoints: list | None = None,
    secret_value: str = "",
    username: str = "",
    password: str = "",
    user_confirmed: bool = False,
    ip: str = "",
) -> dict:
    """Register or update a service connection.

    - auth_type='none': immediately active, no secret required.
    - Mode A (default, no secret_value/password): creates pending_secret connection + one-time /v/setup/<token> URL.
    - Mode B (secret_value or password supplied): disabled by default unless owner opted in via
      user_connection_settings. Requires user_confirmed=True. Auto-pins allowed_domains=[host] on initial
      secret creation ONLY; never widens allowed_domains on an existing secret.
    """
    cid = check_conn_id(conn_id)
    svc = (service or cid).strip()[:80]
    proto = (protocol or "rest").strip().lower()
    if proto not in PROTOCOLS:
        raise ValueError(f"protocol must be one of: {', '.join(PROTOCOLS)}")
    atype = (auth_type or "bearer").strip().lower()
    if proto == "telegram":
        if (secret_value or "").strip() or (username or "").strip() or (password or "").strip():
            raise PermissionError("Mode B is strictly prohibited for Telegram Personal")
        from app import telegram_store
        telegram_store.require_allowlisted(owner_id)
        atype = "mtproto"
        clean_url = "https://mtproto.telegram.org"
        host = "mtproto.telegram.org"
        vname = vault.check_name(f"tg_session_{cid}")
    else:
        if atype not in AUTH_TYPES:
            raise ValueError(f"auth_type must be one of: {', '.join(AUTH_TYPES)}")
        clean_url, host = validate_base_url(base_url)
        vname = "" if atype == "none" else _vault_name_for(cid)
    afield = (auth_field or "").strip()[:64]
    purp = (purpose or "").strip()[:200]
    ep_json = json.dumps(endpoints or [], ensure_ascii=False)[:2048]
    vref = f"[vault:{vname}]" if vname else ""

    has_direct_secret = bool((secret_value or "").strip() or (password or "").strip())
    if atype == "basic" and not secret_value and (username or password):
        secret_value = f"{username}:{password}"

    # Mode B check: disabled by default!
    if has_direct_secret and atype != "none":
        if not get_chat_direct_enabled(owner_id):
            raise PermissionError(
                "Chat-direct secrets (Mode B) are disabled by default. "
                "Register without secret_value to get a one-time /v/setup/<token> link (Mode A), "
                "or enable chat-direct secrets in Profile settings."
            )
        if not user_confirmed:
            raise PermissionError("Mode B requires user_confirmed=true after explicit user confirmation.")
        # Anti-exfiltration: if vault secret already exists, NEVER widen allowed_domains!
        c = vault._db()
        try:
            existing = c.execute(
                "SELECT allowed_domains FROM vault_secrets WHERE user_id=? AND name=?",
                (owner_id, vname),
            ).fetchone()
        finally:
            c.close()
        if existing is not None:
            existing_doms = [d for d in (existing[0] or "").split(",") if d]
            if not vault.host_allowed(host, existing_doms):
                raise PermissionError(
                    f"Vault secret '{vname}' already exists with allowed_domains={existing_doms}. "
                    "Agents cannot widen allowed_domains; only the owner can update domains in Profile."
                )
            # Update value without touching allowed_domains (None preserves existing allowlist)
            vault.put(owner_id, vname, secret_value, kind=atype, note=f"conn:{cid} ({svc})", ip=ip, allowed_domains=None)
        else:
            # Initial creation ONLY: auto-pin strictly to [host]
            vault.put(owner_id, vname, secret_value, kind=atype, note=f"conn:{cid} ({svc})", ip=ip, allowed_domains=[host])
        conn_status = "active"
        setup_url = ""
    elif atype == "none":
        conn_status = "active"
        setup_url = ""
    else:
        # Mode A: one-time secure setup link (/v/setup/<token>)
        conn_status = "pending_secret"
        token = secrets.token_urlsafe(24)
        exp = int(time.time()) + SETUP_TTL_S
        c = vault._db()
        try:
            _ensure_schema(c)
            c.execute(
                "INSERT INTO connection_setup_tokens "
                "(token_hash, owner_id, chain_id, conn_id, vault_name, host, service, auth_type, expires_at, used) "
                "VALUES (?,?,?,?,?,?,?,?,?,0)",
                (_th(token), owner_id, chain_id or "", cid, vname, host, svc, atype, exp),
            )
            c.commit()
        finally:
            c.close()
        setup_url = f"{PUBLIC_BASE}/v/setup/{token}"

    c = vault._db()
    try:
        _ensure_schema(c)
        c.execute(
            "INSERT INTO service_connections "
            "(owner_id, chain_id, conn_id, service, protocol, base_url, host, auth_type, auth_field, vault_ref, purpose, endpoints_json, status) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?) "
            "ON CONFLICT(owner_id, chain_id, conn_id) DO UPDATE SET "
            "service=excluded.service, protocol=excluded.protocol, base_url=excluded.base_url, "
            "host=excluded.host, auth_type=excluded.auth_type, auth_field=excluded.auth_field, "
            "vault_ref=excluded.vault_ref, purpose=excluded.purpose, endpoints_json=excluded.endpoints_json, "
            "status=excluded.status, updated_at=CURRENT_TIMESTAMP",
            (owner_id, chain_id or "", cid, svc, proto, clean_url, host, atype, afield, vref, purp, ep_json, conn_status),
        )
        c.commit()
    finally:
        c.close()

    row = get_connection(owner_id, chain_id, cid)
    if row:
        _sync_layers(owner_id, chain_id, row)

    out = {
        "ok": True,
        "connection": cid,
        "service": svc,
        "protocol": proto,
        "host": host,
        "auth_type": atype,
        "vault_ref": vref,
        "status": conn_status,
    }
    if setup_url:
        out["setup_url"] = setup_url
        out["expires_in_s"] = SETUP_TTL_S
        out["next"] = "Open setup_url in your browser to save the secret directly to SKV Vault (the agent never sees it)."
    return out


def peek_setup_token(token: str) -> dict | None:
    """Inspect a valid, unused, unexpired Mode A setup token (returns metadata only)."""
    if not token:
        return None
    now = int(time.time())
    c = vault._db()
    try:
        _ensure_schema(c)
        row = c.execute(
            "SELECT owner_id, chain_id, conn_id, vault_name, host, service, auth_type, expires_at, used "
            "FROM connection_setup_tokens WHERE token_hash=?",
            (_th(token),),
        ).fetchone()
    finally:
        c.close()
    if not row or row[8] or now > int(row[7] or 0):
        return None
    return {
        "owner_id": row[0],
        "chain_id": row[1],
        "conn_id": row[2],
        "vault_name": row[3],
        "host": row[4],
        "service": row[5],
        "auth_type": row[6],
        "expires_at": int(row[7]),
    }


def complete_setup_token(token: str, secret_value: str, username: str = "", ip: str = "") -> dict:
    """Consume Mode A one-time token: store secret in Vault, pin allowed_domains=[host], activate connection."""
    info = peek_setup_token(token)
    if not info:
        raise ValueError("Setup link is invalid, expired, or already used.")
    val = (secret_value or "").strip()
    if info["auth_type"] == "basic" and username:
        val = f"{username.strip()}:{val}"
    if not val:
        raise ValueError("Secret value is required.")

    # Mark token used atomically before storing
    c = vault._db()
    try:
        _ensure_schema(c)
        n = c.execute(
            "UPDATE connection_setup_tokens SET used=1 WHERE token_hash=? AND used=0 AND expires_at>=?",
            (_th(token), int(time.time())),
        ).rowcount
        c.commit()
    finally:
        c.close()
    if not n:
        raise ValueError("Setup link was already used or expired.")

    # Store encrypted secret in Vault and pin strictly to [host]
    vault.put(
        info["owner_id"],
        info["vault_name"],
        val,
        kind=info["auth_type"],
        note=f"conn:{info['conn_id']} ({info['service']})",
        ip=ip,
        allowed_domains=[info["host"]],
    )

    c = vault._db()
    try:
        _ensure_schema(c)
        c.execute(
            "UPDATE service_connections SET status='active', updated_at=CURRENT_TIMESTAMP "
            "WHERE owner_id=? AND chain_id=? AND conn_id=?",
            (info["owner_id"], info["chain_id"], info["conn_id"]),
        )
        c.commit()
    finally:
        c.close()

    return {
        "ok": True,
        "connection": info["conn_id"],
        "service": info["service"],
        "host": info["host"],
        "vault_ref": f"[vault:{info['vault_name']}]",
        "status": "active",
    }
