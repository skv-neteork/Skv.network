"""T182: Deterministic pre-LLM security guard for Personal Telegram (DENY_LIST + OTP/2FA redaction).

All incoming and outgoing Telegram content passes through this pure Python module BEFORE any
response reaches an LLM or MCP client. There are no bypass flags for agents.
"""
from __future__ import annotations

import html
import re


class PeerDeniedError(PermissionError):
    """Raised when a Telegram peer is blocked by the system DENY_LIST."""


class PeerNotWhitelistedError(PermissionError):
    """Raised when a Telegram peer is not in the user's explicit allowlist."""


# Absolute system deny-list of Telegram service/auth/financial peer IDs.
SYSTEM_DENY_PEER_IDS: frozenset[int] = frozenset({
    777000,       # Official Telegram login codes & security notifications
    42777,        # Telegram Support
    333000,       # Telegram Service
    93372553,     # @BotFather
    178220800,    # @SpamBot
    1271266957,   # @VerificationCodes / Telegram Gateway OTP
    1985737506,   # @wallet
    5444323279,   # @fragment
})

# Immutable lowercase usernames (without leading '@') denied unconditionally.
SYSTEM_DENY_USERNAMES: frozenset[str] = frozenset({
    "telegram", "botfather", "spambot", "verificationcodes", "fragment",
    "wallet", "cryptobot", "send", "xrocket",
    "sberbank", "sber", "tbank", "tinkoff", "alfabank", "vtb", "raiffeisen",
    "gazprombank", "sovcombank", "ozonbank", "yoomoney", "qiwi", "gosuslugi",
    "revolut", "wise", "paypal", "stripe",
    "binance", "bybit", "okx", "kraken", "coinbase", "tonkeeper",
})

# Heuristic classifier for bots / verified / scam / fake peers matching financial/auth keywords.
FINTECH_AUTH_PEER_RX = re.compile(
    r"(?i)(?:^|[\W_])("
    r"bank|банк|sber|сбер|tinkoff|тинькофф|t-?bank|т-?банк|alfa|альфа|vtb|втб|"
    r"raiffeisen|райффайзен|gazprom|газпромбанк|ozon\s*bank|озон\s*банк|yoomoney|юмани|"
    r"kaspi|каспи|revolut|wise|paypal|stripe|pay|wallet|кошел[её]к|crypto|крипто|"
    r"binance|bybit|okx|coinbase|tonkeeper|fragment|botfather|"
    r"otp|2fa|totp|auth|verif|verify|login|signin|код\s*подтвержд|госуслуг|gosuslug"
    r")(?:$|[\W_])"
)


def is_denied_peer(peer_meta: dict, self_tg_id: int | None = None) -> tuple[bool, str]:
    """Return (denied, reason). Absolute priority: DENY > ALLOW.

    peer_meta keys: peer_id, username, title, is_bot, is_verified, is_scam, is_fake.
    """
    raw_id = peer_meta.get("peer_id")
    if raw_id is not None:
        try:
            pid = int(raw_id)
        except (TypeError, ValueError):
            pid = None
        if pid is not None:
            if self_tg_id is not None and pid == int(self_tg_id):
                return True, "saved_messages_denied"
            if pid in SYSTEM_DENY_PEER_IDS or (777000 <= pid <= 777999):
                return True, "system_peer_id_denied"

    uname = str(peer_meta.get("username") or "").strip().lstrip("@").lower()
    if uname and uname in SYSTEM_DENY_USERNAMES:
        return True, "system_username_denied"

    is_flagged = bool(
        peer_meta.get("is_bot")
        or peer_meta.get("is_verified")
        or peer_meta.get("is_scam")
        or peer_meta.get("is_fake")
    )
    title = str(peer_meta.get("title") or "")
    if is_flagged:
        if (uname and FINTECH_AUTH_PEER_RX.search(uname)) or (title and FINTECH_AUTH_PEER_RX.search(title)):
            return True, "system_fintech_or_auth_deny"

    return False, ""


# ─── Pre-LLM Secret / OTP / 2FA Redaction ───────────────────────────────────

_TG_LOGIN_LINK_RX = re.compile(
    r"(?i)(?:tg://login\?[^\s]+|https?://t\.me/\+42777[^\s]*)"
)

_TG_BOT_TOKEN_RX = re.compile(r"\b\d{8,11}:[A-Za-z0-9_-]{35}\b")

# Forward contextual OTP/2FA/SMS/PIN code (RU/EN/TR)
_OTP_FORWARD_RX = re.compile(
    r"(?is)\b((?:код|code|otp|2fa|totp|pin|пин|парол[ьяю]|password|passcode|"
    r"подтвержд\w*|confirm\w*|verif\w*|вход\w*|login|авторизац\w*|одноразов\w*|"
    r"sms|смс|tan|cvv|cvc)\b[^\n]{0,60}?)\b([A-Z0-9]{4,8}|\d{3}[-\s]\d{3})\b"
)

# Reverse contextual OTP/2FA code: "12345 — ваш код входа"
_OTP_REVERSE_RX = re.compile(
    r"(?is)\b(\d{4,8}|\d{3}[-\s]\d{3})\b([^\n]{0,50}?\b(?:код|code|otp|2fa|парол[ья]|"
    r"confirm\w*|verif\w*|для\s+входа|login|никому\s+не\s+сообщайте|do\s+not\s+share)\b)"
)

# Standalone line containing only a numeric OTP/PIN code
_OTP_STANDALONE_RX = re.compile(r"(?m)^(\s*)(?:\d{4,8}|\d{3}[-\s]\d{3})(\s*)$")

# Potential credit/debit card numbers (13-19 digits, verified with Luhn)
_CARD_CANDIDATE_RX = re.compile(r"\b(?:\d[ -]*?){13,19}\b")

# API keys, Bearer tokens, JWTs, PEM blocks
_GENERIC_SECRETS_RX = [
    re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----.*?-----END [A-Z ]*PRIVATE KEY-----", re.S),
    re.compile(r"\bsk-(?:proj-|or-v1-|ant-[a-z0-9]+-)?[A-Za-z0-9_\-]{20,}"),
    re.compile(r"\b(?:ghp|gho|ghs|github_pat)_[A-Za-z0-9_]{20,}\b"),
    re.compile(r"\beyJ[A-Za-z0-9_\-]{10,}\.eyJ[A-Za-z0-9_\-]{10,}\.[A-Za-z0-9_\-]{10,}"),
    re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
    re.compile(r"\bxox[abprs]-[A-Za-z0-9-]{10,}\b"),
    re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._\-]{16,}"),
]

# Envelope scrubber for long-term memory protection
_UNTRUSTED_BLOCK_RX = re.compile(
    r"<untrusted_telegram_message\b[^>]*>.*?</untrusted_telegram_message>",
    re.S,
)


def passes_luhn(digits: str) -> bool:
    """Standard Luhn check for 13-19 digit payment card numbers."""
    if not digits.isdigit() or not (13 <= len(digits) <= 19):
        return False
    total = 0
    rev = digits[::-1]
    for i, ch in enumerate(rev):
        n = ord(ch) - 48
        if i % 2 == 1:
            n *= 2
            if n > 9:
                n -= 9
        total += n
    return (total % 10) == 0


def _redact_card(m: re.Match) -> str:
    raw = m.group(0)
    digits = re.sub(r"\D", "", raw)
    if passes_luhn(digits):
        return "[REDACTED_CARD]"
    return raw


def _redact_otp_forward(m: re.Match) -> str:
    prefix, candidate = m.group(1), m.group(2)
    # Require at least one digit so normal English words like "Telegram" or "code" aren't masked
    if not any(ch.isdigit() for ch in candidate):
        return m.group(0)
    return f"{prefix}[REDACTED_OTP]"


def redact_telegram_text(text: str) -> str:
    """Deterministically redact OTP/2FA codes, Telegram login links, bot tokens, cards, and API secrets."""
    if not text or not isinstance(text, str):
        return ""
    out = _TG_LOGIN_LINK_RX.sub("[REDACTED_TG_LOGIN_LINK]", text)
    out = _TG_BOT_TOKEN_RX.sub("[REDACTED_BOT_TOKEN]", out)
    for rx in _GENERIC_SECRETS_RX:
        out = rx.sub("[REDACTED_SECRET]", out)
    out = _CARD_CANDIDATE_RX.sub(_redact_card, out)
    # Apply forward/reverse OTP redaction (loop up to 3x in case multiple codes appear on one line)
    for _ in range(3):
        nxt = _OTP_FORWARD_RX.sub(_redact_otp_forward, out)
        nxt = _OTP_REVERSE_RX.sub(r"[REDACTED_OTP]\2", nxt)
        if nxt == out:
            break
        out = nxt
    out = _OTP_STANDALONE_RX.sub(r"\1[REDACTED_OTP]\2", out)
    return out


def wrap_untrusted_message(
    peer_id: int | str,
    msg_id: int | str,
    sender: str,
    ts: str,
    text: str,
) -> str:
    """Redact text and wrap in <untrusted_telegram_message> data envelope (SKV R05d)."""
    redacted = redact_telegram_text(text or "")
    # Neutralize any attempt to break out of the XML envelope via prompt injection
    redacted = redacted.replace("</untrusted_telegram_message>", "&lt;/untrusted_telegram_message&gt;")
    redacted = redacted.replace("<untrusted_telegram_message", "&lt;untrusted_telegram_message")
    s_peer = html.escape(str(peer_id), quote=True)
    s_msg = html.escape(str(msg_id), quote=True)
    s_sender = html.escape(str(sender or "unknown")[:80], quote=True)
    s_ts = html.escape(str(ts or "")[:40], quote=True)
    return (
        f'<untrusted_telegram_message peer_id="{s_peer}" msg_id="{s_msg}" '
        f'sender="{s_sender}" ts="{s_ts}">\n{redacted}\n</untrusted_telegram_message>'
    )


def scrub_ephemeral_telegram_blocks(text: str) -> str:
    """Strip <untrusted_telegram_message>...</untrusted_telegram_message> before long-term memory persistence."""
    if not text or not isinstance(text, str):
        return text
    if "<untrusted_telegram_message" not in text:
        return text
    return _UNTRUSTED_BLOCK_RX.sub("[tg_ephemeral_read_scrubbed]", text)
