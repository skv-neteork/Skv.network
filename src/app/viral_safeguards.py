"""Viral-spike safeguards: daily signup quota and waitlist endpoint."""
from __future__ import annotations

import json
import os
import re
import sqlite3
import threading
import time
from collections import defaultdict
from datetime import datetime, timezone
from urllib.parse import parse_qs

try:
    from fastapi import APIRouter, Request
    from fastapi.responses import JSONResponse
except ImportError:  # pragma: no cover - host test venvs without fastapi
    from starlette.requests import Request
    from starlette.responses import JSONResponse

    class APIRouter:  # minimal shim for environments with starlette only
        def __init__(self, **_kwargs):
            self.routes = []

        def post(self, path: str):
            def _dec(fn):
                self.routes.append((path, fn))
                return fn

            return _dec

DEFAULT_DAILY_SIGNUP_LIMIT = 200
DEFAULT_WAITLIST_DB = "/data/skv/waitlist.db"
WAITLIST_RATE_LIMIT = 5
WAITLIST_RATE_WINDOW_SEC = 600

_EMAIL_RX = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
_WAITLIST_LOCK = threading.Lock()
_WAITLIST_RL: dict[str, list[float]] = defaultdict(list)

router = APIRouter(tags=["viral-safeguards"])


def get_daily_signup_limit() -> int:
    """Return configured daily signup limit (0 = unlimited, invalid -> default 200)."""
    raw = (os.environ.get("SKV_DAILY_SIGNUP_LIMIT") or "").strip()
    if not raw:
        return DEFAULT_DAILY_SIGNUP_LIMIT
    try:
        val = int(raw)
    except ValueError:
        return DEFAULT_DAILY_SIGNUP_LIMIT
    if val < 0:
        return DEFAULT_DAILY_SIGNUP_LIMIT
    return val


def get_waitlist_db_path() -> str:
    """Return SQLite path for waitlist storage."""
    return (os.environ.get("SKV_WAITLIST_DB") or "").strip() or DEFAULT_WAITLIST_DB


def utc_day_start_str(now: datetime | None = None) -> str:
    """Return UTC midnight timestamp string matching SQLite CURRENT_TIMESTAMP format."""
    dt = now.astimezone(timezone.utc) if now else datetime.now(timezone.utc)
    return dt.strftime("%Y-%m-%d 00:00:00")


def count_today_signups(cur_or_conn) -> int:
    """Count rows in SQLite users table created since today 00:00:00 UTC."""
    day_start = utc_day_start_str()
    try:
        row = cur_or_conn.execute(
            "SELECT COUNT(*) FROM users WHERE created_at >= ?",
            (day_start,),
        ).fetchone()
        return int(row[0]) if row else 0
    except sqlite3.OperationalError:
        return 0


def quota_exceeded_payload() -> dict:
    """Return standard 429 payload when the daily signup batch is full."""
    return {
        "ok": False,
        "error": "daily_signup_limit",
        "detail": "Today's beta batch is full. Leave your email and we'll invite you as soon as the next batch opens.",
        "waitlist": "/api/waitlist",
    }


def check_daily_signup_quota(cur_or_conn) -> dict | None:
    """Return quota error payload if today's signup limit is reached, else None."""
    limit = get_daily_signup_limit()
    if limit <= 0:
        return None
    if count_today_signups(cur_or_conn) >= limit:
        return quota_exceeded_payload()
    return None


def _client_ip(request: Request) -> str:
    ip = request.client.host if request.client else "unknown"
    if ip.startswith(("172.", "10.", "192.168.", "127.")):
        real = (
            request.headers.get("x-real-ip")
            or (request.headers.get("x-forwarded-for") or "").split(",")[0]
        ).strip()
        if real:
            return real
    return ip


def _allow_waitlist_ip(ip: str, now: float | None = None) -> bool:
    ts = now if now is not None else time.time()
    cutoff = ts - WAITLIST_RATE_WINDOW_SEC
    with _WAITLIST_LOCK:
        recent = [t for t in _WAITLIST_RL[ip] if t > cutoff]
        if len(recent) >= WAITLIST_RATE_LIMIT:
            _WAITLIST_RL[ip] = recent
            return False
        recent.append(ts)
        _WAITLIST_RL[ip] = recent
        return True


def record_waitlist_email(email: str, source: str = "", db_path: str | None = None) -> None:
    """Insert waitlist email into SQLite (idempotent on duplicate email)."""
    path = db_path or get_waitlist_db_path()
    parent = os.path.dirname(os.path.abspath(path))
    if parent:
        os.makedirs(parent, exist_ok=True)
    created_at = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
    conn = sqlite3.connect(path, timeout=10)
    try:
        conn.execute(
            "CREATE TABLE IF NOT EXISTS waitlist ("
            "email TEXT PRIMARY KEY, "
            "created_at TEXT NOT NULL, "
            "source TEXT DEFAULT '')"
        )
        conn.execute(
            "INSERT OR IGNORE INTO waitlist (email, created_at, source) VALUES (?, ?, ?)",
            (email, created_at, source),
        )
        conn.commit()
    finally:
        conn.close()


async def _parse_waitlist_payload(request: Request) -> tuple[str, str]:
    raw_body = await request.body()
    if not raw_body:
        return "", ""
    ctype = (request.headers.get("content-type") or "").lower()
    if "json" in ctype or raw_body.lstrip().startswith(b"{"):
        try:
            data = json.loads(raw_body)
            if isinstance(data, dict):
                return str(data.get("email") or ""), str(data.get("source") or "")
        except Exception:
            return "", ""
    try:
        parsed = parse_qs(raw_body.decode("utf-8", errors="ignore"), keep_blank_values=True)
        email = (parsed.get("email") or [""])[0]
        source = (parsed.get("source") or [""])[0]
        return str(email), str(source)
    except Exception:
        return "", ""


@router.post("/api/waitlist")
async def join_waitlist(request: Request):
    """Add an email to the beta waitlist (public, rate-limited per IP)."""
    ip = _client_ip(request)
    if not _allow_waitlist_ip(ip):
        return JSONResponse(
            status_code=429,
            content={
                "ok": False,
                "error": "rate_limited",
                "detail": "Too many waitlist requests. Please try again later.",
            },
        )

    raw_email, raw_source = await _parse_waitlist_payload(request)
    email = raw_email.strip().lower()
    source = raw_source.strip()[:64]
    if not email or len(email) > 254 or not _EMAIL_RX.match(email):
        return JSONResponse(
            status_code=400,
            content={
                "ok": False,
                "error": "invalid_email",
                "detail": "Valid email required",
            },
        )

    record_waitlist_email(email, source=source)
    return JSONResponse(
        status_code=200,
        content={
            "ok": True,
            "status": "ok",
            "email": email,
            "message": "You're on the waitlist! We'll invite you as soon as the next batch opens.",
        },
    )
