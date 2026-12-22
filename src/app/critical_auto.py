"""Cheap non-AI auto-capture of critical facts (names, dates, links, phones, emails, addresses).

Runs on every saved turn (account_memory.queue_turn), after vault scrubbing, so secrets never land here.
Facts go to table critical_auto (deduped by kind+normalized value) and are shown in the Critical
layer after the agent's own >>> marks, inside the same critical budget (memory_config budgets.critical).
Toggle: memory_config.json "critical_auto": false.
"""
import re
import sqlite3

_URL = re.compile(r"\bhttps?://[^\s<>\"')\]]+|\bwww\.[^\s<>\"')\]]+", re.I)
_EMAIL = re.compile(r"\b[\w.+-]+@[\w-]+(?:\.[\w-]+)+\b")
_PHONE = re.compile(r"(?<![\w.])\+?\d[\d\s().-]{8,16}\d(?![\w.])")
_MON = (r"(?:январ[яь]|феврал[яь]|марта?|апрел[яь]|ма[яй]|июн[яь]|июл[яь]|августа?|сентябр[яь]|октябр[яь]|ноябр[яь]|декабр[яь]|"
        r"jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|june?|july?|aug(?:ust)?|sep(?:tember)?|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?)")
_DATE = re.compile(r"\b(?:\d{1,2}[./]\d{1,2}[./]\d{2,4}|\d{4}-\d{2}-\d{2}|\d{1,2}\s+" + _MON + r"(?:\s+\d{4})?|" + _MON + r"\s+\d{1,2}(?:,?\s+\d{4})?)\b", re.I)
_ADDR = re.compile(r"(?:\b(?:ул\.|улица|пр-т|проспект|пер\.|переулок|шоссе|бульвар|наб\.|набережная)\s+[А-ЯЁA-Z][\w.-]*(?:\s+[А-ЯЁA-Z][\w.-]*)?,?\s*(?:д\.?\s*)?\d+[\w/]*"
                   r"|\b\d{1,5}\s+[A-Z][a-z]+(?:\s+[A-Z][a-z]+)?\s+(?:Street|St\.?|Avenue|Ave\.?|Road|Rd\.?|Boulevard|Blvd\.?|Lane|Ln\.?|Drive|Dr\.?)\b)")
_NAME = re.compile(r"(?i:меня зовут|зовут|его зовут|её зовут|ее зовут|по имени|my name is|named|called|i am|i'm)\s+([А-ЯЁA-Z][а-яёa-z]+(?:\s+[А-ЯЁA-Z][а-яёa-z]+)?)")
_STOP_NAMES = {"I", "The", "A", "Ok", "Okay"}
_JUNK_EMAIL_HOST = {"example.com", "example.org", "example.net", "test.com", "localhost"}
_JUNK_URL = re.compile(r"example\.com|localhost|nssurge|surge", re.I)
_JUNK_PHONE = re.compile(r"ticket|тикет|firstvds|координат|широт|долгот|\bgps\b|\blat\b|\blon\b|\blng\b", re.I)


def _is_valid_phone(value, context=""):
    raw = (value or "").strip()
    if not raw:
        return False
    if raw.count("(") != raw.count(")"):
        return False
    if "." in raw:
        # Decimal fractions (GPS coords like 51.325461, versions, metrics) are not phone numbers.
        # Only dot-separated phone formats like 800.555.1234 (2+ dots, 2-4 digits per group) are allowed.
        if raw.count(".") < 2 or re.search(r"\d+\.\d{5,}", raw):
            return False
        if not re.fullmatch(r"\+?\d{1,4}(?:\.\d{2,4}){2,3}", raw):
            return False
    if _JUNK_PHONE.search(context or ""):
        return False
    return True


def is_junk(kind, value, context=""):
    """Placeholder mail, ticket phones, GPS coords, and example or surge links are not critical facts."""
    kind = (kind or "").strip().lower()
    value = value or ""
    if kind == "email":
        local, _, host = value.lower().partition("@")
        host = host.strip(".")
        if local == "test" or host in _JUNK_EMAIL_HOST:
            return True
    if kind == "phone" and not _is_valid_phone(value, context):
        return True
    if kind == "link" and _JUNK_URL.search(value):
        return True
    return False


def _ctx(text, m, width=40):
    n = len(text)
    a, b = max(0, m.start() - width), min(n, m.end() + width)
    if a > 0 and not text[a - 1].isspace():
        sp = text.find(" ", a, m.start())
        if sp != -1:
            a = sp + 1
    if b < n and not text[b].isspace():
        sp = text.rfind(" ", m.end(), b)
        if sp != -1:
            b = sp
    return re.sub(r"\s+", " ", text[a:b]).strip()


def extract(text):
    """-> [(kind, value, context)]; pure regex, no model."""
    text = text or ""
    out, taken = [], []
    def add(kind, m, val=None):
        span = m.span(1) if val is not None else m.span()
        if any(s <= span[0] < e for s, e in taken):
            return
        taken.append(span)
        out.append((kind, (val or m.group(0)).strip().rstrip(".,;:"), _ctx(text, m)))
    for m in _URL.finditer(text):
        if is_junk("link", m.group(0), _ctx(text, m)):
            continue
        add("link", m)
    for m in _EMAIL.finditer(text):
        if is_junk("email", m.group(0), _ctx(text, m)):
            continue
        add("email", m)
    for m in _DATE.finditer(text):   # dates alone are not facts: only block phone false-positives
        taken.append(m.span())
    for m in _PHONE.finditer(text):
        raw = m.group(0); digits = re.sub(r"\D", "", raw)
        if not (10 <= len(digits) <= 15): continue
        if not (raw.startswith("+") or re.search(r"[\s()-]", raw)): continue          # bare digit runs (timestamps, ids) are not phones
        if re.search(r"(?:19|20)\d{2}[01]\d[0-3]\d", digits): continue                # contains a yyyymmdd date
        if is_junk("phone", raw, _ctx(text, m)): continue
        add("phone", m)
    for m in _ADDR.finditer(text): add("address", m)
    for m in _NAME.finditer(text):
        if m.group(1) not in _STOP_NAMES: add("name", m, m.group(1))
    return out


def _norm(kind, value):
    v = value.lower()
    if kind == "phone":
        v = re.sub(r"\D", "", v)
    return kind + ":" + re.sub(r"\s+", " ", v)


def ensure(conn):
    conn.execute("""CREATE TABLE IF NOT EXISTS critical_auto (
        key TEXT PRIMARY KEY, kind TEXT, value TEXT, context TEXT, event_id TEXT, time_str TEXT, hits INTEGER DEFAULT 1)""")
    try:
        conn.execute("ALTER TABLE critical_auto ADD COLUMN source TEXT DEFAULT 'server_fallback'")
    except sqlite3.OperationalError:
        pass
    try:
        conn.execute("ALTER TABLE critical_auto ADD COLUMN demoted INTEGER DEFAULT 0")
    except sqlite3.OperationalError:
        pass
    try:
        conn.execute("ALTER TABLE critical_auto ADD COLUMN chain_id TEXT DEFAULT ''")
    except sqlite3.OperationalError:
        pass


def capture(conn, event_id, time_str, text, max_per_turn=8, chain_id=""):
    """Server FALLBACK only: skipped when the agent marked critical facts itself (>>> in the turn)."""
    if ">>>" in (text or ""):
        return 0
    facts = extract(text)[:max_per_turn]
    if not facts:
        return 0
    ensure(conn)
    ch = (chain_id or "").strip()
    if ch == "session":
        ch = ""
    for kind, value, ctx in facts:
        base_key = _norm(kind, value)
        row_key = f"{ch}::{base_key}" if ch else base_key
        conn.execute("""INSERT INTO critical_auto (key, kind, value, context, event_id, time_str, chain_id) VALUES (?,?,?,?,?,?,?)
                        ON CONFLICT(key) DO UPDATE SET hits = hits + 1, time_str = excluded.time_str,
                        chain_id = CASE WHEN COALESCE(critical_auto.chain_id,'')='' THEN excluded.chain_id ELSE critical_auto.chain_id END""",
                     (row_key, kind, value[:200], ctx[:160], event_id, time_str, ch))
    try:
        from app import source_links as _sl; _sl.link_all(conn)
    except Exception as _e:
        print(f"[source_links] {_e}", flush=True)
    return len(facts)


def lines(conn, limit=200, chain_id=None):
    ch = (chain_id or "").strip()
    if ch == "session":
        ch = ""
    try:
        try:
            if ch:
                rows = conn.execute(
                    "SELECT kind, value, context, time_str FROM critical_auto "
                    "WHERE coalesce(demoted,0)=0 AND coalesce(chain_id,'')=? ORDER BY time_str DESC, rowid DESC LIMIT ?",
                    (ch, limit),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT kind, value, context, time_str FROM critical_auto WHERE coalesce(demoted,0)=0 ORDER BY time_str DESC, rowid DESC LIMIT ?",
                    (limit,),
                ).fetchall()
        except sqlite3.OperationalError:
            rows = conn.execute(
                "SELECT kind, value, context, time_str FROM critical_auto ORDER BY time_str DESC, rowid DESC LIMIT ?",
                (limit,),
            ).fetchall()
    except sqlite3.OperationalError:
        return []
    return [r for r in rows if not is_junk(r[0], r[1], r[2])]


def junk_rows(conn):
    """Keys of live junk rows. Dry-run only: nothing is written."""
    ensure(conn)
    out = []
    try:
        rows = conn.execute(
            "SELECT key, kind, value, context FROM critical_auto WHERE coalesce(demoted,0)=0"
        ).fetchall()
    except sqlite3.OperationalError:
        return out
    for key, kind, value, ctx in rows:
        if is_junk(kind, value, ctx):
            out.append((key, kind))
    return out


def demote_junk(conn):
    """Mark junk rows demoted=1. Does not delete them."""
    n = 0
    for key, _kind in junk_rows(conn):
        conn.execute("UPDATE critical_auto SET demoted=1 WHERE key=?", (key,))
        n += 1
    return n
