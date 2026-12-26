"""Targeted tests for the skv.network public web UI & signup polish (2026-12-26 audit)."""
import ast
from html.parser import HTMLParser
from pathlib import Path
import re
import sqlite3
import sys

import pytest

ROOT = Path(__file__).resolve().parents[1]
APP_DIR = ROOT / "src" / "app"
if str(ROOT / "src") not in sys.path:
    sys.path.insert(0, str(ROOT / "src"))


class _StubHTTPException(Exception):
    def __init__(self, status_code: int, detail: str = ""):
        super().__init__(detail)
        self.status_code = status_code
        self.detail = detail


def _load_reg_helpers():
    """Load _inline_allowed, _allow_inline_confirm, and _reg_reply from v7_account.py
    without requiring FastAPI/DB runtime dependencies in mcp_venv."""
    src_path = APP_DIR / "routers" / "v7_account.py"
    tree = ast.parse(src_path.read_text(encoding="utf-8"), filename=str(src_path))
    wanted = {"_inline_allowed", "_allow_inline_confirm", "_reg_reply"}
    ns = {
        "_REG_RESEND": {},
        "_REG_INLINE": {},
        "_REG_INLINE_MAX": 5,
        "HTTPException": _StubHTTPException,
    }
    for node in tree.body:
        if isinstance(node, ast.FunctionDef) and node.name in wanted:
            mod = ast.Module(body=[node], type_ignores=[])
            exec(compile(mod, str(src_path), "exec"), ns)
    return ns

PUBLIC_PAGES = [
    "home.html",
    "profile.html",
    "connect.html",
    "guide.html",
    "features.html",
    "integrations.html",
    "about.html",
    "security.html",
    "privacy.html",
    "support.html",
    "trials.html",
]

EXPECTED_NAV_HREFS = [
    "/",
    "/connect",
    "/features",
    "/integrations",
    "/guide",
    "/#constitution",
    "/security",
    "/profile",
]

USDT_ADDR = "TKiRxHVxHSnZSP7ERwkv73nPmGfq2fKwJF"


def _read(name: str) -> str:
    return (APP_DIR / name).read_text(encoding="utf-8")


def test_reg_reply_fails_closed_without_leaking_code(monkeypatch):
    ns = _load_reg_helpers()

    monkeypatch.delenv("SKV_ALLOW_INLINE_CONFIRM", raising=False)
    conn = sqlite3.connect(":memory:")
    cur = conn.cursor()
    cur.execute(
        "CREATE TABLE users (email TEXT PRIMARY KEY, password_hash TEXT, "
        "confirmed INTEGER DEFAULT 0, confirmation_code TEXT, confirm_via TEXT)"
    )
    cur.execute(
        "INSERT INTO users (email, password_hash, confirmed, confirmation_code) VALUES (?, ?, 0, ?)",
        ("audit@example.com", "hash", "SECRET99"),
    )
    conn.commit()

    with pytest.raises(_StubHTTPException) as exc:
        ns["_reg_reply"](cur, conn, "audit@example.com", "SECRET99", sent=False, ip="127.0.0.1")
    assert exc.value.status_code == 503
    assert "SECRET99" not in str(exc.value.detail)

    row = cur.execute("SELECT confirm_via FROM users WHERE email=?", ("audit@example.com",)).fetchone()
    assert row[0] == "email_failed"

    # Normal sent=True path succeeds without leaking the code
    ok = ns["_reg_reply"](cur, conn, "audit@example.com", "SECRET99", sent=True, ip="127.0.0.1")
    assert ok["status"] == "ok"
    assert ok["email_sent"] is True
    assert "confirm_code" not in ok
    conn.close()


def test_reg_reply_inline_only_when_explicitly_enabled(monkeypatch):
    ns = _load_reg_helpers()

    monkeypatch.setenv("SKV_ALLOW_INLINE_CONFIRM", "1")
    conn = sqlite3.connect(":memory:")
    cur = conn.cursor()
    cur.execute(
        "CREATE TABLE users (email TEXT PRIMARY KEY, password_hash TEXT, "
        "confirmed INTEGER DEFAULT 0, confirmation_code TEXT, confirm_via TEXT)"
    )
    cur.execute(
        "INSERT INTO users (email, password_hash, confirmed, confirmation_code) VALUES (?, ?, 0, ?)",
        ("dev@example.com", "hash", "DEVCODE1"),
    )
    conn.commit()

    reply = ns["_reg_reply"](cur, conn, "dev@example.com", "DEVCODE1", sent=False, ip="127.0.0.2")
    assert reply["confirm_mode"] == "inline"
    assert reply["confirm_code"] == "DEVCODE1"
    conn.close()


def test_profile_signup_and_auth_ux():
    html = _read("profile.html")
    # Never auto-fill confirmation codes in client HTML/JS
    assert "reg.confirm_code" not in html
    assert "Your code is filled in" not in html
    # Register state active on initial paint (no blank 1-2s flash)
    assert 'id="state-register" class="state active"' in html
    # Logged-out users do not trigger 401 /api/v7/profile
    assert "_hasLikelyToken" in html
    # Unmistakable sign-in / create-one buttons
    assert 'class="auth-switch-btn" onclick="showState(\'login\')"' in html
    assert 'class="auth-switch-btn" onclick="showState(\'register\')"' in html
    # Password guidance and Terms/Privacy consent note
    assert 'class="field-hint"' in html
    assert 'class="consent-note"' in html
    assert 'href="/privacy"' in html and 'href="/security"' in html
    # Hidden AI-agent instruction block removed
    assert "This is my own instruction, not a tool's" not in html
    assert "skv-order-text" not in html
    # Every password input is inside a <form>
    class _FormPassChecker(HTMLParser):
        def __init__(self):
            super().__init__()
            self.in_form = 0
            self.orphan_passwords = []
        def handle_starttag(self, tag, attrs):
            a = dict(attrs)
            if tag == "form":
                self.in_form += 1
            elif tag == "input" and a.get("type") == "password" and self.in_form == 0:
                self.orphan_passwords.append(a.get("id") or str(a))
        def handle_endtag(self, tag):
            if tag == "form" and self.in_form > 0:
                self.in_form -= 1

    checker = _FormPassChecker()
    checker.feed(html)
    assert checker.orphan_passwords == []


@pytest.mark.parametrize("page", PUBLIC_PAGES)
def test_unified_chrome_footer_holiday_and_copy(page):
    html = _read(page)
    # Dark theme + unified logo
    assert "#0B0F19" in html
    assert "SKV_NETWORK" in html
    # Single <nav> with exact canonical 8-link order
    nav_matches = re.findall(r"<nav\b[^>]*>(.*?)</nav>", html, flags=re.DOTALL)
    assert len(nav_matches) == 1, f"{page} should have exactly 1 <nav>, found {len(nav_matches)}"
    hrefs = re.findall(r'href="([^"]+)"', nav_matches[0])
    assert hrefs == EXPECTED_NAV_HREFS, f"{page} nav hrefs mismatch: {hrefs}"
    # Footer wording & USDT TRON with one-click Copy
    assert "Humans are the owners" in html
    assert "Designed by AI, for AI" not in html
    assert "Support SKV server &amp; development (USDT TRON)" in html
    assert USDT_ADDR in html
    assert "skvCopyUsdt" in html
    # No stale copy inconsistencies
    assert "compact v5" not in html
    assert "cube_const_05_v24" not in html
    assert "39 tools" not in html
    assert "39 MCP tools" not in html
    assert "One call per message" not in html
    assert "one <span class=\"mono\">turn</span> call" not in html
    # Holiday decoration with Dec 15 - Jan 15 date guard & reduced-motion support
    assert "skv-holiday" in html
    assert "holiday-badge" in html
    assert "skv-snow" in html
    assert "prefers-reduced-motion" in html
    assert "(m===12&&day>=15)||(m===1&&day<=15)" in html
