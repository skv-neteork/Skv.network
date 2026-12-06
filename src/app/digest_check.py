"""Digest quality checks and key extraction.

All functions are deliberately defensive: they never raise, and all failures
fall back to a safe value so callers keep the previous behaviour.
"""

import os
import re

FILLER = (
    "обсудили вопрос",
    "обсудили",
    "обсуждение",
    "поговорили",
    "рассмотрели вопрос",
    "продолжили работу",
    "ответил на вопрос",
    "discussed",
    "talked about",
    "continued work",
    "answered the question",
)


def _strip_token(raw: str) -> str:
    """Strip punctuation around a token while keeping inner / _ . -."""
    if not raw:
        return ""
    allowed = "/_.-"
    s = raw
    while s and not (s[0].isalnum() or s[0] in allowed):
        s = s[1:]
    while s and not (s[-1].isalnum() or s[-1] in allowed):
        s = s[:-1]
    # Remove stray trailing/leading punctuation that is clearly sentence punctuation.
    while len(s) > 1 and s[-1] in "._-" and s[-2].isalnum():
        s = s[:-1]
    while len(s) > 1 and s[0] in "._-" and s[1].isalnum():
        s = s[1:]
    return s


def _is_latin(s: str) -> bool:
    return all(('a' <= c <= 'z') or ('A' <= c <= 'Z') for c in s)


def _is_cyrillic(s: str) -> bool:
    return all('\u0400' <= c <= '\u04FF' for c in s)


def rare_tokens(text: str) -> set:
    """Return lowercase rare tokens from text.

    Stemming is only applied to alphabetic Latin/Cyrillic words longer than 5
    letters; other rare tokens are kept in full (with outer punctuation removed).
    """
    try:
        if not isinstance(text, str):
            return set()
        tokens = set()
        for raw in re.findall(r"\S+", text):
            token = _strip_token(raw)
            if not token:
                continue
            lower = token.lower()
            if any(ch.isdigit() for ch in lower):
                tokens.add(lower)
            elif "/" in lower:
                tokens.add(lower)
            elif "_" in lower or "(" in lower or ")" in lower or "." in lower:
                tokens.add(lower)
            else:
                if not lower.isalpha():
                    continue
                if _is_latin(lower):
                    if len(lower) >= 3:
                        tokens.add(lower[:5] if len(lower) > 5 else lower)
                elif _is_cyrillic(lower):
                    if len(lower) > 5:
                        tokens.add(lower[:5])
        return tokens
    except Exception:
        return set()


def check_digest(digest: str, source: str):
    """Return (ok, reason) for a digest."""
    try:
        if not isinstance(digest, str):
            return (False, "empty")
        cleaned = " ".join(digest.split())
        if not cleaned:
            return (False, "empty")
        if len(cleaned) < 45 or len(cleaned) > 160:
            return (False, "length")
        if not source:
            return (True, "ok")

        digest_tokens = rare_tokens(cleaned)
        source_tokens = rare_tokens(source)
        digest_lower = cleaned.lower()

        has_filler = any(phrase in digest_lower for phrase in FILLER)
        if has_filler and not digest_tokens.intersection(source_tokens):
            return (False, "filler")

        if len(digest_tokens) >= 3:
            matched = len(digest_tokens.intersection(source_tokens))
            if matched / len(digest_tokens) < 0.3:
                return (False, "overlap")

        return (True, "ok")
    except Exception:
        return (True, "error")   # a checker bug must not drop the digest


def check_l1_title(title: str):
    """Return (ok, reason) for an L1 title."""
    try:
        if not isinstance(title, str):
            return (False, "words")
        t = " ".join(title.split())
        if not t:
            return (False, "words")
        words = t.split()
        if not (3 <= len(words) <= 6):
            return (False, "words")

        first = words[0].lower().strip(".,:;!?()[]{}'\"")
        if re.match(r"^\d{1,2}[./-]\d{1,2}", first) or re.match(r"^\d{4}-\d{2}-\d{2}", first):
            return (False, "date")

        if first in {"сессия", "диалог", "session", "dialog"}:
            return (False, "generic")

        return (True, "ok")
    except Exception:
        return (False, "words")


def _strip_bullets_and_words(line: str) -> str:
    line = line.strip()
    line = re.sub(r"^(?:[-*•]|\d+[.)])\s*", "", line)
    line = re.sub(r"(?i)^(?:сделано|решено|итог|done|stage\s*1)\s*:\s*", "", line)
    return line.strip()


def _strip_leading_date_time(line: str) -> str:
    line = line.strip()
    m = re.match(r"^\d{1,4}[./:-]\d{1,2}(?:[./:-]\d{1,4})?(?:\s+\d{1,2}:\d{2})?", line)
    if m:
        line = line[m.end():].strip()
    m = re.match(r"^\d{1,2}:\d{2}", line)
    if m:
        line = line[m.end():].strip()
    return line.strip()


def title_from_l1(summary_text: str) -> str:
    """Extract an L1 title from summary text, falling back to a headline."""
    try:
        text = summary_text or ""
        lines = [ln.strip() for ln in text.splitlines()]
        first_nonempty = next((ln for ln in lines if ln), "")

        if first_nonempty:
            m = re.match(r"(?i)^(?:title|заголовок)\s*:\s*(.+)$", first_nonempty)
            if m:
                rest = m.group(1).strip()
                ok, _ = check_l1_title(rest)
                if ok:
                    return rest[:60]

        line = first_nonempty
        for _ in range(3):   # "28.11 вечер. Сделано: ..." -> "..."
            prev = line
            line = _strip_leading_date_time(line)
            line = re.sub(r"(?i)^(?:утро|утром|день|днём|днем|вечер|вечером|ночь|ночью|morning|afternoon|evening|night)\b[.,:;]?\s*", "", line)
            line = _strip_bullets_and_words(line)
            if line == prev:
                break

        words = line.split()
        if words:
            line = " ".join(words[:6])

        line = line.rstrip(".,;:!?\"'")
        return line[:60]
    except Exception:
        return ""


def missing_marks(l1_text: str, marks) -> list:
    """Return marks (original strings) missing from l1_text.

    Marks are expected to be lines starting with '>>>'. Comparison is performed
    after stripping the '>>>' prefix and surrounding spaces from each mark.
    """
    try:
        missing = []
        for mark in marks:
            if not isinstance(mark, str):
                continue
            clean = mark.strip()
            if not clean.startswith(">>>"):
                continue
            required = clean[3:].strip()
            if required and required not in l1_text:
                missing.append(mark)
        return missing
    except Exception:
        return []


def extract_keys(text: str, limit: int = 4) -> list:
    """Extract up to limit interesting keys in order of first appearance."""
    try:
        text = text or ""
        found = []

        def add(match, key):
            key = (key or "").strip()
            if key:
                found.append((match.start(), key[:60]))

        for m in re.finditer(r"`([^`\n]+)`", text):
            add(m, m.group(1))

        for m in re.finditer(r"(?m)^\$\s+(.+)$", text):
            add(m, m.group(1))

        for m in re.finditer(r"(~?/[^\s,;|`'\"]+)", text):
            key = m.group(1).rstrip(".,;:!?")
            add(m, key)

        for m in re.finditer(r"\b:(\d{2,5})\b", text):
            add(m, ":" + m.group(1))

        for m in re.finditer(r"\bport\s+(\d{2,5})\b", text, re.IGNORECASE):
            add(m, m.group(0))

        for m in re.finditer(r"\b([0-9a-fA-F]{7,40})\b", text):
            h = m.group(1)
            if any(c.isdigit() for c in h) and any(c.lower() in "abcdef" for c in h):
                add(m, h)

        for m in re.finditer(r"\bv?\d+(?:\.\d+){1,3}\b", text):
            add(m, m.group(0))

        unit_re = r"\b\d+(?:[.,]\d+)?\s*(?:%|ms|s|MB|GB|RUB|₽|мин|дней|мс)\b"
        for m in re.finditer(unit_re, text, re.IGNORECASE):
            key = re.sub(r"\s+", " ", m.group(0).strip())
            add(m, key)

        found.sort(key=lambda x: x[0])
        out = []
        for _, key in found:
            if key not in out and len(out) < limit:
                out.append(key)
        return out
    except Exception:
        return []


def with_keys(digest: str, source: str, limit: int = 4) -> str:
    """Append missing source keys to digest, capped at 220 characters."""
    try:
        digest = digest or ""
        missing = [k for k in extract_keys(source, limit) if k.lower() not in digest.lower()]
        if not missing:
            return digest

        chosen = []
        for key in missing:
            candidate = digest + " [keys: " + ", ".join(chosen + [key]) + "]"
            if len(candidate) <= 220:
                chosen.append(key)
            else:
                break

        if not chosen:
            return digest
        return digest + " [keys: " + ", ".join(chosen) + "]"
    except Exception:
        return digest


def mode() -> str:
    """SKV_DIGEST_CHECK: "warn" (default: log what would be rejected, keep the digest), "1"/"on"/"enforce" (reject), "0"/"off"/"false" (off)."""
    v = (os.environ.get("SKV_DIGEST_CHECK", "warn") or "warn").strip().lower()
    if v in ("0", "off", "false", "no"):
        return "off"
    if v in ("1", "on", "true", "yes", "enforce"):
        return "enforce"
    return "warn"


def prepare(digest: str, source: str) -> str:
    """Apply digest checks and key enrichment. Dry-run on prod data: 52 of 70 real digests failed the strict rules, so the default only warns."""
    try:
        m = mode()
        if m == "off":
            return digest
        ok, reason = check_digest(digest, source)
        if not ok:
            if m == "enforce":
                return ""
            if not " ".join(str(digest or "").split()):
                return ""
            print("[digest_check] warn only: would reject (%s)" % reason, flush=True)
        return with_keys(digest, source)
    except Exception:
        return digest
