"""Tests for GB-63 viral-spike safeguards (daily signup quota, waitlist, 503 page, nginx snippet)."""
from __future__ import annotations

import sqlite3
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from starlette.applications import Starlette
from starlette.routing import Route
from starlette.testclient import TestClient

ROOT = Path(__file__).resolve().parent.parent
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from app import viral_safeguards as vs  # noqa: E402
from app.legacy_guard import LegacyWriteGuard  # noqa: E402


@pytest.fixture(autouse=True)
def _clean_waitlist_rl():
    with vs._WAITLIST_LOCK:
        vs._WAITLIST_RL.clear()
    yield
    with vs._WAITLIST_LOCK:
        vs._WAITLIST_RL.clear()


def _init_users_db(db_path: Path, rows: list[tuple[str, int, str]]) -> None:
    conn = sqlite3.connect(str(db_path))
    conn.execute(
        "CREATE TABLE IF NOT EXISTS users ("
        "email TEXT PRIMARY KEY, password_hash TEXT, confirmed INTEGER DEFAULT 0, "
        "confirmation_code TEXT, created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP, confirm_via TEXT)"
    )
    for email, confirmed, created_at in rows:
        conn.execute(
            "INSERT INTO users (email, password_hash, confirmed, confirmation_code, created_at) "
            "VALUES (?, 'hash', ?, 'CODE1234', ?)",
            (email, confirmed, created_at),
        )
    conn.commit()
    conn.close()


def test_daily_signup_limit_env_parsing(monkeypatch):
    monkeypatch.delenv("SKV_DAILY_SIGNUP_LIMIT", raising=False)
    assert vs.get_daily_signup_limit() == 200

    monkeypatch.setenv("SKV_DAILY_SIGNUP_LIMIT", "0")
    assert vs.get_daily_signup_limit() == 0

    monkeypatch.setenv("SKV_DAILY_SIGNUP_LIMIT", "50")
    assert vs.get_daily_signup_limit() == 50

    monkeypatch.setenv("SKV_DAILY_SIGNUP_LIMIT", "not-a-number")
    assert vs.get_daily_signup_limit() == 200

    monkeypatch.setenv("SKV_DAILY_SIGNUP_LIMIT", "-5")
    assert vs.get_daily_signup_limit() == 200


def test_quota_helper_counts_only_today_utc(tmp_path, monkeypatch):
    db_path = tmp_path / "shared.db"
    now = datetime.now(timezone.utc)
    yesterday = (now - timedelta(days=1)).strftime("%Y-%m-%d 23:59:59")
    today = now.strftime("%Y-%m-%d 00:00:01")
    _init_users_db(
        db_path,
        [
            ("old@example.com", 1, yesterday),
            ("t1@example.com", 1, today),
            ("t2@example.com", 0, today),
        ],
    )

    conn = sqlite3.connect(str(db_path))
    try:
        assert vs.count_today_signups(conn) == 2

        monkeypatch.setenv("SKV_DAILY_SIGNUP_LIMIT", "2")
        err = vs.check_daily_signup_quota(conn)
        assert err is not None
        assert err["ok"] is False
        assert err["error"] == "daily_signup_limit"
        assert err["waitlist"] == "/api/waitlist"

        monkeypatch.setenv("SKV_DAILY_SIGNUP_LIMIT", "3")
        assert vs.check_daily_signup_quota(conn) is None

        monkeypatch.setenv("SKV_DAILY_SIGNUP_LIMIT", "0")
        assert vs.check_daily_signup_quota(conn) is None
    finally:
        conn.close()


def test_v7_register_wired_and_quota_enforced(tmp_path, monkeypatch):
    v7_src = (ROOT / "src" / "app" / "routers" / "v7_account.py").read_text(encoding="utf-8")
    assert "check_daily_signup_quota" in v7_src

    fastapi = pytest.importorskip("fastapi")
    from fastapi.testclient import TestClient as FastAPITestClient
    from app.routers import v7_account

    shared_db = tmp_path / "shared_master.db"
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d 00:05:00")
    _init_users_db(
        shared_db,
        [
            ("unconf@example.com", 0, today),
            ("conf@example.com", 1, today),
        ],
    )

    monkeypatch.setattr(v7_account, "SHARED_DB", str(shared_db))
    monkeypatch.setattr(v7_account, "send_confirmation_email", lambda email, code: True)
    monkeypatch.setattr(
        v7_account,
        "_reg_reply",
        lambda cur, conn, email, code, sent, ip, resent=False: {
            "status": "ok",
            "email_sent": sent,
            "resent": resent,
        },
    )
    v7_account._REG_RESEND.clear()

    app = fastapi.FastAPI()
    app.include_router(v7_account.router)
    client = FastAPITestClient(app)

    monkeypatch.setenv("SKV_DAILY_SIGNUP_LIMIT", "2")
    r_blocked = client.post(
        "/api/v7/auth/register",
        json={"email": "new@example.com", "password": "password123"},
    )
    assert r_blocked.status_code == 429
    body = r_blocked.json()
    assert body["ok"] is False
    assert body["error"] == "daily_signup_limit"
    assert body["waitlist"] == "/api/waitlist"

    r_resend = client.post(
        "/api/v7/auth/register",
        json={"email": "unconf@example.com", "password": "password123"},
    )
    assert r_resend.status_code == 200
    assert r_resend.json()["resent"] is True

    monkeypatch.setenv("SKV_DAILY_SIGNUP_LIMIT", "0")
    r_ok = client.post(
        "/api/v7/auth/register",
        json={"email": "allowed@example.com", "password": "password123"},
    )
    assert r_ok.status_code == 200
    assert r_ok.json()["status"] == "ok"


def test_waitlist_submission_dedupe_validation_and_rate_limit(tmp_path, monkeypatch):
    waitlist_db = tmp_path / "waitlist.db"
    monkeypatch.setenv("SKV_WAITLIST_DB", str(waitlist_db))

    app = Starlette(routes=[Route("/api/waitlist", vs.join_waitlist, methods=["POST"])])
    app.add_middleware(LegacyWriteGuard)
    client = TestClient(app)

    # Valid JSON submission (without API key, passing LegacyWriteGuard)
    r1 = client.post(
        "/api/waitlist",
        json={"email": "  Alice@Example.COM ", "source": "profile"},
    )
    assert r1.status_code == 200
    assert r1.json()["ok"] is True
    assert r1.json()["email"] == "alice@example.com"

    # Duplicate email returns ok and does not create a second row
    r2 = client.post("/api/waitlist", json={"email": "alice@example.com"})
    assert r2.status_code == 200
    assert r2.json()["ok"] is True

    # Form-encoded submission works
    r3 = client.post(
        "/api/waitlist",
        data={"email": "bob@example.com", "source": "503"},
    )
    assert r3.status_code == 200

    # Invalid email rejected 400
    r4 = client.post("/api/waitlist", json={"email": "not-an-email"})
    assert r4.status_code == 400
    assert r4.json()["error"] == "invalid_email"

    # 5th submission succeeds, 6th from same IP is rate-limited (429)
    r5 = client.post("/api/waitlist", json={"email": "carol@example.com"})
    assert r5.status_code == 200
    r6 = client.post("/api/waitlist", json={"email": "dave@example.com"})
    assert r6.status_code == 429
    assert r6.json()["error"] == "rate_limited"

    conn = sqlite3.connect(str(waitlist_db))
    try:
        rows = conn.execute("SELECT email, source FROM waitlist ORDER BY email").fetchall()
        assert rows == [
            ("alice@example.com", "profile"),
            ("bob@example.com", "503"),
            ("carol@example.com", ""),
        ]
    finally:
        conn.close()


def test_static_503_and_nginx_files_present():
    for p in (ROOT / "deploy" / "skv_errors" / "503.html", ROOT / "deploy" / "503.html"):
        assert p.is_file(), f"Missing {p}"
        text = p.read_text(encoding="utf-8")
        assert "Traffic spike" in text
        assert "/api/waitlist" in text
        assert "@skvnetwork_ai" in text
        assert 'name="robots" content="noindex"' in text

    snippet = ROOT / "deploy" / "nginx_viral_safeguards.conf"
    assert snippet.is_file()
    stext = snippet.read_text(encoding="utf-8")
    assert "location ^~ /media/" in stext
    assert "/skv_errors/503.html" in stext
    assert "proxy_intercept_errors off" in stext

    proposed = ROOT / "deploy" / "nginx_vhost_skv.network.proposed"
    assert proposed.is_file()
    ptext = proposed.read_text(encoding="utf-8")
    assert "error_page 502 = @skv_hold;" in ptext
    assert "error_page 503 504 /skv_errors/503.html;" in ptext
