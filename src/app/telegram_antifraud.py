"""T182: Antifraud, rate ladder, duplicate/burst/PeerFlood circuit breaker, and owner email alerts."""
from __future__ import annotations

import hashlib
import json
import os
import re
import smtplib
import time
from datetime import datetime, timezone, timedelta
from email.message import EmailMessage

from app import telegram_store as store
from app import vault


class FrozenAccountError(PermissionError):
    """HTTP 423 Locked: Telegram sending is frozen by SKV security circuit breaker."""


class StrangerDeniedError(PermissionError):
    """HTTP 403 Forbidden: Sending to non-contacts is not allowed for this trust tier."""


class RateLimitExceededError(RuntimeError):
    """HTTP 429 Too Many Requests: Daily or tempo rate limit exceeded."""


_URL_RX = re.compile(r"https?://\S+|www\.\S+", re.I)
_NON_WORD_RX = re.compile(r"[^\w\s]+", re.U)
_DIGITS_RX = re.compile(r"\d+")
_WS_RX = re.compile(r"\s+")

ALERT_DEDUP_S = 6 * 3600  # At most 1 immediate email per 6 hours per incident
MSK = timezone(timedelta(hours=3))


def normalize_text(text: str) -> str:
    """Normalize text for similarity/duplicate detection without storing plaintext."""
    s = (text or "").lower()
    s = _URL_RX.sub(" ", s)
    s = _DIGITS_RX.sub(" ", s)
    s = _NON_WORD_RX.sub(" ", s)
    s = _WS_RX.sub(" ", s).strip()
    return s


def text_norm_sha256(text: str) -> str:
    return hashlib.sha256(normalize_text(text).encode("utf-8")).hexdigest()


def shingle_signature(text: str, k: int = 3, max_hashes: int = 64) -> list[int]:
    """Compact bottom-k MinHash signature of character 3-grams (up to 64 uint32 hashes)."""
    norm = normalize_text(text)
    if not norm:
        return []
    if len(norm) < k:
        grams = {norm}
    else:
        grams = {norm[i:i + k] for i in range(len(norm) - k + 1)}
    hashes = sorted(
        int.from_bytes(hashlib.blake2b(g.encode("utf-8"), digest_size=4).digest(), "big")
        for g in grams
    )
    return hashes[:max_hashes]


def jaccard_similarity(sig_a: list[int], sig_b: list[int], max_hashes: int = 64) -> float:
    if not sig_a or not sig_b:
        return 0.0
    sa, sb = set(sig_a), set(sig_b)
    union = sa | sb
    if not union:
        return 0.0
    if len(sa) < max_hashes and len(sb) < max_hashes:
        return len(sa & sb) / len(union)
    k = min(len(sa), len(sb), max_hashes)
    top_k = set(sorted(union)[:k])
    return len(sa & sb & top_k) / k


def _is_email_confirmed(c, owner_id: str) -> bool:
    try:
        tables = {r[0] for r in c.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if "users" not in tables:
            return True
        row = c.execute("SELECT confirmed FROM users WHERE lower(email)=?", (owner_id.lower(),)).fetchone()
        if row is None:
            return True
        return bool(row[0])
    except Exception:
        return True


def get_trust_tier(owner_id: str, tg_user_id_hash: str, now: int | None = None) -> dict:
    """Compute trust tier ('new' <14d vs 'verified' >=14d) and active quotas."""
    ts = int(now if now is not None else time.time())
    c = vault._db()
    try:
        store.ensure_schema(c)
        row = c.execute(
            "SELECT first_seen_at, is_frozen, frozen_reason FROM tg_identity_ledger WHERE tg_user_id_hash=?",
            (tg_user_id_hash,),
        ).fetchone()
        email_ok = _is_email_confirmed(c, owner_id)
        since_24h = ts - 86400
        sent_24h = c.execute(
            "SELECT COUNT(*) FROM tg_audit_log WHERE tg_user_id_hash=? AND action='draft_send' AND ok=1 AND ts_epoch>=?",
            (tg_user_id_hash, since_24h),
        ).fetchone()[0]
        stranger_rows = c.execute(
            "SELECT peer_id FROM tg_audit_log WHERE tg_user_id_hash=? AND action='draft_send' AND ok=1 AND is_stranger=1 AND ts_epoch>=?",
            (tg_user_id_hash, since_24h),
        ).fetchall()
    finally:
        c.close()

    first_seen = int(row[0]) if row else ts
    is_frozen = bool(row[1]) if row else False
    frozen_reason = (row[2] or "") if row else ""
    age_days = max(0.0, (ts - first_seen) / 86400.0)

    is_verified = (age_days >= 14.0) and (not is_frozen) and email_ok
    if is_verified:
        daily_limit = int(os.environ.get("SKV_TG_LIMIT_VERIFIED_DAY", "40"))
        stranger_limit = int(os.environ.get("SKV_TG_LIMIT_STRANGERS_DAY", "3"))
        tier = "verified"
        min_pause_s = 5
    else:
        daily_limit = int(os.environ.get("SKV_TG_LIMIT_NEW_DAY", "8"))
        stranger_limit = 0
        tier = "new"
        min_pause_s = 10

    stranger_sent_24h = len(stranger_rows)
    stranger_peers_24h = len({r[0] for r in stranger_rows if r[0] is not None})

    return {
        "trust_tier": tier,
        "age_days": round(age_days, 2),
        "is_frozen": is_frozen,
        "frozen_reason": frozen_reason,
        "daily_limit": daily_limit,
        "sent_24h": int(sent_24h),
        "remaining_24h": max(0, daily_limit - int(sent_24h)),
        "stranger_limit": stranger_limit,
        "stranger_sent_24h": stranger_sent_24h,
        "stranger_peers_24h": stranger_peers_24h,
        "min_pause_s": min_pause_s,
    }


def _check_duplicate_broadcast(c, tg_user_id_hash: str, peer_id: int, is_stranger: bool, norm_h: str, sig: list[int], ts: int) -> str:
    """Return reason string if duplicate/similar broadcast threshold is crossed, else ''."""
    since_24h = ts - 86400
    since_6h = ts - 6 * 3600
    rows = c.execute(
        "SELECT peer_id, is_stranger, norm_sha256, shingle_sig, ts_epoch FROM tg_audit_log "
        "WHERE tg_user_id_hash=? AND action IN ('draft_create', 'draft_send') AND ok=1 AND ts_epoch>=?",
        (tg_user_id_hash, since_24h),
    ).fetchall()

    matched_peers_24h: set[int] = {int(peer_id)}
    matched_strangers_6h: set[int] = {int(peer_id)} if is_stranger else set()

    for r_peer, r_stranger, r_norm, r_sig_json, r_ts in rows:
        if r_peer is None:
            continue
        pid = int(r_peer)
        similar = bool(norm_h and r_norm == norm_h)
        if not similar and sig and r_sig_json:
            try:
                other_sig = json.loads(r_sig_json)
            except Exception:
                other_sig = []
            if jaccard_similarity(sig, other_sig) >= 0.80:
                similar = True
        if similar:
            matched_peers_24h.add(pid)
            if is_stranger and r_stranger and int(r_ts) >= since_6h:
                matched_strangers_6h.add(pid)

    if len(matched_peers_24h) >= 3:
        return "DUPLICATE_OR_SIMILAR_BROADCAST"
    if is_stranger and len(matched_strangers_6h) >= 2:
        return "DUPLICATE_STRANGER_BROADCAST"
    return ""


def _check_burst_spike(c, tg_user_id_hash: str, ts: int) -> str:
    """Return reason string if burst frequency spike is detected, else ''."""
    cnt_60s = c.execute(
        "SELECT COUNT(*) FROM tg_audit_log WHERE tg_user_id_hash=? AND action IN ('draft_create', 'draft_send') AND ts_epoch>=?",
        (tg_user_id_hash, ts - 60),
    ).fetchone()[0]
    if cnt_60s >= 5:
        return "BURST_FREQUENCY_SPIKE"

    cnt_10m = c.execute(
        "SELECT COUNT(*) FROM tg_audit_log WHERE tg_user_id_hash=? AND action IN ('draft_create', 'draft_send') AND ts_epoch>=?",
        (tg_user_id_hash, ts - 600),
    ).fetchone()[0]
    if cnt_10m >= 12:
        return "BURST_FREQUENCY_SPIKE"

    rl_15m = c.execute(
        "SELECT COUNT(*) FROM tg_audit_log WHERE tg_user_id_hash=? AND action='rate_limit_denied' AND ts_epoch>=?",
        (tg_user_id_hash, ts - 900),
    ).fetchone()[0]
    if rl_15m >= 5:
        return "BURST_FREQUENCY_SPIKE"
    return ""


def check_preflight(
    *,
    owner_id: str,
    chain_id: str,
    conn_id: str,
    tg_user_id_hash: str,
    peer_id: int,
    is_existing_contact: bool,
    text: str,
    phase: str = "draft",  # "draft" | "send"
    now: int | None = None,
) -> dict:
    """Run all antifraud checks before creating or sending a draft.

    Returns dict with norm_sha256, shingle_sig, trust_tier info.
    Raises FrozenAccountError (423), StrangerDeniedError (403), or RateLimitExceededError (429).
    """
    ts = int(now if now is not None else time.time())
    is_stranger = not bool(is_existing_contact)
    norm_h = text_norm_sha256(text)
    sig = shingle_signature(text)

    quota = get_trust_tier(owner_id, tg_user_id_hash, now=ts)
    if quota["is_frozen"]:
        raise FrozenAccountError(
            "Telegram sending is frozen by SKV security circuit breaker; manual owner review required"
        )

    c = vault._db()
    try:
        store.ensure_schema(c)
        # Check connection frozen status as well
        conn_row = c.execute(
            "SELECT status FROM tg_connections WHERE owner_id=? AND chain_id=? AND conn_id=?",
            (owner_id, chain_id or "", conn_id),
        ).fetchone()
        if conn_row and conn_row[0] == "frozen":
            raise FrozenAccountError(
                "Telegram sending is frozen by SKV security circuit breaker; manual owner review required"
            )

        # 1. Burst detector -> immediate FREEZE
        burst_reason = _check_burst_spike(c, tg_user_id_hash, ts)
        if burst_reason:
            c.close()
            trip_circuit_breaker(owner_id, chain_id, conn_id, tg_user_id_hash, burst_reason, now=ts)
            raise FrozenAccountError(
                f"Telegram sending is frozen by SKV security circuit breaker ({burst_reason}); manual owner review required"
            )

        # 2. Duplicate / similar broadcast detector -> immediate FREEZE
        dup_reason = _check_duplicate_broadcast(c, tg_user_id_hash, peer_id, is_stranger, norm_h, sig, ts)
        if dup_reason:
            c.close()
            trip_circuit_breaker(owner_id, chain_id, conn_id, tg_user_id_hash, dup_reason, now=ts)
            raise FrozenAccountError(
                f"Telegram sending is frozen by SKV security circuit breaker ({dup_reason}); manual owner review required"
            )

        # 3. Rate ladder: stranger check
        if is_stranger:
            if quota["trust_tier"] == "new" or quota["stranger_limit"] <= 0:
                store.audit(
                    owner_id, chain_id, "denied",
                    tg_user_id_hash=tg_user_id_hash, peer_id=peer_id, is_stranger=1,
                    ok=False, reason="new_account_stranger_denied", conn=c, now=ts,
                )
                c.commit()
                raise StrangerDeniedError(
                    "New Telegram accounts (<14 days in SKV) may only message existing contacts"
                )
            if quota["stranger_sent_24h"] >= quota["stranger_limit"] or (
                quota["stranger_peers_24h"] >= quota["stranger_limit"]
            ):
                store.audit(
                    owner_id, chain_id, "rate_limit_denied",
                    tg_user_id_hash=tg_user_id_hash, peer_id=peer_id, is_stranger=1,
                    ok=False, reason="stranger_daily_limit", conn=c, now=ts,
                )
                c.commit()
                raise RateLimitExceededError(
                    f"Daily non-contact limit reached ({quota['stranger_limit']}/24h)"
                )

        # 4. Daily total send limit
        if quota["sent_24h"] >= quota["daily_limit"]:
            store.audit(
                owner_id, chain_id, "rate_limit_denied",
                tg_user_id_hash=tg_user_id_hash, peer_id=peer_id, is_stranger=1 if is_stranger else 0,
                ok=False, reason="daily_limit", conn=c, now=ts,
            )
            c.commit()
            raise RateLimitExceededError(
                f"Daily Telegram send limit reached ({quota['daily_limit']}/24h for tier '{quota['trust_tier']}')"
            )

        # 5. Short-window tempo limits
        if phase == "draft" and quota["trust_tier"] == "new":
            drafts_10m = c.execute(
                "SELECT COUNT(*) FROM tg_audit_log WHERE tg_user_id_hash=? AND action='draft_create' AND ok=1 AND ts_epoch>=?",
                (tg_user_id_hash, ts - 600),
            ).fetchone()[0]
            if drafts_10m >= 3:
                store.audit(
                    owner_id, chain_id, "rate_limit_denied",
                    tg_user_id_hash=tg_user_id_hash, peer_id=peer_id, ok=False,
                    reason="new_tier_draft_10m_limit", conn=c, now=ts,
                )
                c.commit()
                raise RateLimitExceededError("New account tempo limit: max 3 drafts per 10 minutes")

        if phase == "send":
            if quota["trust_tier"] == "verified":
                sends_10m = c.execute(
                    "SELECT COUNT(*) FROM tg_audit_log WHERE tg_user_id_hash=? AND action='draft_send' AND ok=1 AND ts_epoch>=?",
                    (tg_user_id_hash, ts - 600),
                ).fetchone()[0]
                if sends_10m >= 5:
                    store.audit(
                        owner_id, chain_id, "rate_limit_denied",
                        tg_user_id_hash=tg_user_id_hash, peer_id=peer_id, ok=False,
                        reason="verified_send_10m_limit", conn=c, now=ts,
                    )
                    c.commit()
                    raise RateLimitExceededError("Tempo limit: max 5 sends per 10 minutes")
            last_send = c.execute(
                "SELECT MAX(ts_epoch) FROM tg_audit_log WHERE tg_user_id_hash=? AND action='draft_send' AND ok=1",
                (tg_user_id_hash,),
            ).fetchone()[0]
            if last_send is not None and (ts - int(last_send)) < quota["min_pause_s"]:
                raise RateLimitExceededError(
                    f"Please wait at least {quota['min_pause_s']}s between Telegram sends"
                )
    finally:
        try:
            c.close()
        except Exception:
            pass

    return {
        "norm_sha256": norm_h,
        "shingle_sig": sig,
        "quota": quota,
    }


def handle_telethon_send_error(
    owner_id: str,
    chain_id: str,
    conn_id: str,
    tg_user_id_hash: str,
    exc: Exception,
    now: int | None = None,
) -> bool:
    """Inspect Telethon send exception; trip circuit breaker if antispam signal is present.

    Returns True if the circuit breaker tripped.
    """
    ts = int(now if now is not None else time.time())
    cls_name = type(exc).__name__

    if cls_name == "PeerFloodError" or "PEER_FLOOD" in str(exc).upper():
        trip_circuit_breaker(owner_id, chain_id, conn_id, tg_user_id_hash, "TELEGRAM_PEER_FLOOD", now=ts)
        return True

    if cls_name in ("UserRestrictedError", "UserDeactivatedBanError", "AuthKeyDuplicatedError"):
        trip_circuit_breaker(
            owner_id, chain_id, conn_id, tg_user_id_hash,
            f"TELEGRAM_{cls_name.upper()}", invalidate_session=True, now=ts,
        )
        return True

    if cls_name == "FloodWaitError":
        secs = int(getattr(exc, "seconds", 0) or 0)
        c = vault._db()
        try:
            store.ensure_schema(c)
            store.audit(
                owner_id, chain_id, "flood_wait",
                tg_user_id_hash=tg_user_id_hash, ok=False,
                reason=f"FloodWaitError:{secs}s", conn=c, now=ts,
            )
            c.commit()
            fw_1h = c.execute(
                "SELECT COUNT(*) FROM tg_audit_log WHERE tg_user_id_hash=? AND action='flood_wait' AND ts_epoch>=?",
                (tg_user_id_hash, ts - 3600),
            ).fetchone()[0]
        finally:
            c.close()
        if secs >= 300 or fw_1h >= 2:
            trip_circuit_breaker(
                owner_id, chain_id, conn_id, tg_user_id_hash,
                f"TELEGRAM_FLOOD_WAIT_{secs}s", now=ts,
            )
            return True

    return False


def trip_circuit_breaker(
    owner_id: str,
    chain_id: str,
    conn_id: str,
    tg_user_id_hash: str,
    reason: str,
    *,
    invalidate_session: bool = False,
    now: int | None = None,
) -> dict:
    """Immediately freeze connection + identity ledger, cancel pending drafts, and alert owner."""
    ts = int(now if now is not None else time.time())
    should_alert = True
    vault_secret_name = f"tg_session_{conn_id}"

    c = vault._db()
    try:
        store.ensure_schema(c)
        c.execute(
            "UPDATE tg_connections SET status='frozen', frozen_reason=?, frozen_at=CURRENT_TIMESTAMP, "
            "updated_at=CURRENT_TIMESTAMP WHERE owner_id=? AND chain_id=? AND conn_id=?",
            (reason, owner_id, chain_id or "", conn_id),
        )
        led = c.execute(
            "SELECT last_alert_at, frozen_reason FROM tg_identity_ledger WHERE tg_user_id_hash=?",
            (tg_user_id_hash,),
        ).fetchone()
        if led and led[0] and (ts - int(led[0])) < ALERT_DEDUP_S and (led[1] or "") == reason:
            should_alert = False
        c.execute(
            "UPDATE tg_identity_ledger SET is_frozen=1, frozen_reason=?, frozen_at=CURRENT_TIMESTAMP, "
            "updated_at=CURRENT_TIMESTAMP WHERE tg_user_id_hash=?",
            (reason, tg_user_id_hash),
        )
        cancelled = store.cancel_all_pending_drafts(owner_id, chain_id, conn_id, status="cancelled_frozen", conn=c)
        store.audit(
            owner_id, chain_id, "freeze",
            tg_user_id_hash=tg_user_id_hash, ok=False, reason=reason, conn=c, now=ts,
        )
        sent_24h = c.execute(
            "SELECT COUNT(*) FROM tg_audit_log WHERE tg_user_id_hash=? AND action='draft_send' AND ok=1 AND ts_epoch>=?",
            (tg_user_id_hash, ts - 86400),
        ).fetchone()[0]
        if should_alert:
            c.execute(
                "UPDATE tg_identity_ledger SET last_alert_at=? WHERE tg_user_id_hash=?",
                (ts, tg_user_id_hash),
            )
        c.commit()
    finally:
        c.close()

    if invalidate_session:
        try:
            vault.delete(owner_id, vault_secret_name, ip="circuit_breaker")
        except Exception:
            pass

    alert_sent = False
    if should_alert:
        emergency_token = store.create_emergency_token(owner_id, chain_id, conn_id, ttl_s=86400)
        revoke_url = f"{store.PUBLIC_BASE}/v/tg/revoke/{emergency_token}"
        alert_sent = send_owner_security_alert(
            owner_id=owner_id,
            chain_id=chain_id,
            tg_user_id_hash=tg_user_id_hash,
            reason=reason,
            sent_24h=int(sent_24h),
            cancelled_drafts=cancelled,
            revoke_url=revoke_url,
            now=ts,
        )
    return {"frozen": True, "reason": reason, "cancelled_drafts": cancelled, "alert_sent": alert_sent}


def send_owner_security_alert(
    *,
    owner_id: str,
    chain_id: str,
    tg_user_id_hash: str,
    reason: str,
    sent_24h: int,
    cancelled_drafts: int,
    revoke_url: str,
    now: int | None = None,
) -> bool:
    """Send immediate security email to SKV owner via app.security.resend_post (with SMTP fallback).

    Contains ONLY security metadata — NEVER message contents.
    """
    ts = int(now if now is not None else time.time())
    msk_time = datetime.fromtimestamp(ts, tz=MSK).strftime("%Y-%m-%d %H:%M:%S MSK")
    to_email = os.getenv("SKV_OWNER_ALERT_EMAIL", "denizchavdarov@gmail.com").strip()
    subject = f"[SKV ALERT] Telegram Circuit Breaker FROZEN: {reason} ({owner_id})"
    body = (
        f"SKV Personal Telegram Security Alert\n"
        f"Time: {msk_time}\n"
        f"Owner: {owner_id}\n"
        f"Chain: {chain_id or '(default)'}\n"
        f"Telegram Identity Hash: {(tg_user_id_hash or '')[:12]}\n"
        f"Trigger Reason: {reason}\n"
        f"Sends in last 24h: {sent_24h}\n"
        f"Cancelled pending drafts: {cancelled_drafts}\n"
        f"Status: FROZEN (HTTP 423 Locked; manual admin unfreeze required)\n\n"
        f"One-click emergency session revoke:\n{revoke_url}\n"
    )

    # Primary: SKV production Resend contour (app.security.resend_post)
    try:
        from app import security as _sec
        if _sec.get_resend_api_key() or os.environ.get("SKV_TG_FORCE_RESEND"):
            resp = _sec.resend_post(
                {
                    "from": "SKV Network <noreply@skv.network>",
                    "to": [to_email],
                    "subject": subject,
                    "text": body,
                },
                user_agent="skv-tg-antifraud",
                timeout=15,
            )
            status = getattr(resp, "status_code", 200)
            if 200 <= int(status) < 300:
                return True
    except Exception:
        pass

    # Fallback: SMTP if configured
    smtp_host = os.getenv("SKV_SMTP_HOST", "").strip()
    if smtp_host:
        try:
            smtp_port = int(os.getenv("SKV_SMTP_PORT", "465"))
            smtp_user = os.getenv("SKV_SMTP_USER", "").strip()
            smtp_pass = os.getenv("SKV_SMTP_PASS", "").strip()
            msg = EmailMessage()
            msg["Subject"] = subject
            msg["From"] = "SKV Network <noreply@skv.network>"
            msg["To"] = to_email
            msg.set_content(body)
            if smtp_port == 465:
                with smtplib.SMTP_SSL(smtp_host, smtp_port, timeout=15) as s:
                    if smtp_user:
                        s.login(smtp_user, smtp_pass)
                    s.send_message(msg)
            else:
                with smtplib.SMTP(smtp_host, smtp_port, timeout=15) as s:
                    s.starttls()
                    if smtp_user:
                        s.login(smtp_user, smtp_pass)
                    s.send_message(msg)
            return True
        except Exception:
            pass
    return False
