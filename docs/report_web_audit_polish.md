# skv.network Public Web UI & Signup Polish Report (2026-12-26)

**Implementation commit:** `f9a3dc2` (`Polish skv.network public web UI, signup email confirmation, and holiday theme`)
**Services touched:** None restarted (`skv_api` Docker and `skv-mcp-public.service` left running untouched; no `git push`).
**Public MCP tools:** Strictly 16 unchanged (verified by `tests/test_mcp_public_sync.py`).

## 1. Email Confirmation Code Leak on Signup (Root Cause & Fix)
- **What happened in the audit:** Registering `skv-audit-20261226@example.com` displayed *"Your code is filled in. Press Confirm Email."* with the secret confirmation code pre-filled directly in `#conf-code`.
- **Root cause:**
  1. `send_confirmation_email()` in `src/app/routers/v7_core.py` sends via Resend (`/data/skv/resend.key` is present). When Resend fails or rejects an address (e.g., `@example.com` or transient API/network error), it returns `False`.
  2. `_reg_reply()` in `src/app/routers/v7_account.py` had an unconditional production "stopgap" (`_inline_allowed(ip)`, up to 5/IP/hr) that returned `"confirm_mode": "inline"` and `"confirm_code": code` directly in the `/api/v7/auth/register` HTTP JSON response whenever `sent` was `False`.
  3. `src/app/profile.html` (`handleRegister()`) checked `if (reg && reg.confirm_code)`, auto-filled `#conf-code`, and prompted the user to click Confirm Email — bypassing email ownership verification whenever delivery failed.
- **Safe fix:**
  - `src/app/routers/v7_account.py`: Production now **fails closed** when `send_confirmation_email()` returns `False`, recording `confirm_via='email_failed'`, shortening retry cooldown to 10s, and raising `HTTP 503` (*"Confirmation email could not be delivered right now. Please check your email address and try again shortly."*) without ever returning `confirm_code`. Inline fallback is strictly gated behind an explicit dev-only opt-in env var `SKV_ALLOW_INLINE_CONFIRM=1` (off by default).
  - `src/app/profile.html`: Removed the `reg.confirm_code` auto-fill branch and *"Your code is filled in"* message; `#conf-code` is always cleared on signup so users must enter the code from their email.

## 2. `/profile` Blank Flash, 401 Console Error & Auth UX
- Marked `#state-register` as `class="state active"` in initial HTML so logged-out visitors see the Create Account form at first paint (0ms, no blank 1–2s flash).
- Added `_hasLikelyToken()` format check in `init()` so logged-out users never fire an unauthenticated `GET /api/v7/profile` (eliminating the 401 console error). Returning users with a stored token are checked non-blockingly.
- Wrapped orphan `type="password"` inputs (`#vaultValue` and `#del-pass`) inside proper `<form>` elements.
- Upgraded *"Already have an account? Sign in"* and *"Don't have an account? Create one"* to high-contrast, keyboard-accessible `<button type="button" class="auth-switch-btn">` controls, fixed the copy-pasted Sign In subtitle, added password guidance (`.field-hint`), and added a Privacy/Security consent note (`.consent-note`) linking to `/privacy` and `/security`.

## 3. Unified Header Navigation & Dark Theme
- Standardized all 11 public HTML pages (`home.html`, `profile.html`, `connect.html`, `guide.html`, `features.html`, `integrations.html`, `about.html`, `security.html`, `privacy.html`, `support.html`, `trials.html`) on `#0B0F19` dark theme, sticky 56px blurred header with `🔐 SKV_NETWORK v8.3`, responsive mobile menu, and identical 8-link nav order: `Home`, `Connect`, `Features`, `Integrations`, `Guide`, `Constitution`, `Security`, `Profile`.
- Removed duplicate `<nav>` bars that existed on `privacy.html`, `security.html`, `support.html`, and `trials.html`, and closed the missing `</main>` tag in `profile.html`.

## 4. Copy Consistency Fixes
- **1 vs 2 `turn` calls:** Updated `home.html` to match `/connect`, `/guide`, `/about`, and the live MCP `turn` tool (**two `turn` calls per user message**: `turn(user_message)` for context, then lightweight `turn(user_message, draft)` for save + seal).
- **Tool count:** Updated stale `39 tools` / `39 MCP tools` references across `home.html`, `guide.html`, `about.html`, and `integrations.html` to `16 public MCP tools`.
- **Footer wording:** Standardized all 11 pages to `© 2026 SKV Network · Humans are the owners · Protected by CUBE 00–05` (replacing `Designed by AI, for AI` in `profile.html`).
- **API Key path wording:** Standardized across `home.html`, `connect.html`, `guide.html`, `about.html`, and `profile.html`: prefer `https://skv.network/mcp` with `Authorization: Bearer sk_…` (from `Profile → API Keys`), and use `skurl_` URL tokens (`Profile → URL tokens`) in `/mcp/k/skurl_…/` only for clients without custom headers.
- **Cube version labels:** Removed confusing `"compact v5"` next to raw row IDs (`_v4`/`_v24`), standardizing on `CUBE 00–05 (Constitution v5)`.

## 5. Footer USDT TRON Donation Channel
- Kept `TKiRxHVxHSnZSP7ERwkv73nPmGfq2fKwJF` in the unified footer across all 11 public pages (and polished `support.html`), labeled cleanly as **"Support SKV server & development (USDT TRON)"** with a one-click **Copy** button (`Copied ✓` feedback).

## 6. Hidden AI-Agent Text Removed
- Removed the hidden `.skv-order-text` imperative AI instruction block inside `#state-profile` → collapsed `<details>` in `profile.html` (which modern AI browsers flag as prompt injection when hidden via `display:none` / closed `<details>`) along with its dead `copyOrder()` helper. Replaced with a clean visible link to `/connect`.

## 7. Lightweight Dec 15 – Jan 15 Holiday Accent
- Added a subtle dark-theme winter/holiday accent across all 11 public pages: a `❄️ Happy Holidays` header pill and pure-CSS gentle falling snow (`pointer-events: none`, zero canvas/heavy JS, `@media (prefers-reduced-motion: reduce)` respected).
- Guarded automatically by a 1-line date check (`(m===12&&day>=15)||(m===1&&day<=15)`) so it displays only **Dec 15 – Jan 15** and turns off automatically afterward.

## Verification
- Targeted pytest: `/root/skv-core/runtime/mcp_venv/bin/pytest -q tests/test_web_audit_polish.py tests/test_mcp_public_sync.py` → **16 passed in 0.25s**.
- Syntax check: `python3 -m py_compile src/app/routers/v7_account.py` → exit 0.
- Graphify code map (`/root/tools/graphify/out/graphify-out/graph.json`) helped locate `src/app/routers/v7_account.py` (`_inline_allowed`, `register`, `confirm_email`, `get_profile`) and `src/app/routers/v7_core.py` (`send_confirmation_email`) on the first query without broad grepping.
