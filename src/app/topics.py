"""T93-TOPICS: mode/topic tags in search_as, per-event topic stamps, topic-first memory filter, learned lexicon.

Additive and fail-soft: every public function returns a neutral value instead of raising.
Flag: SKV_TOPICS_V1 (default on; 0/off/false disables parsing, stamping, filtering and the chat shortcut).

Card header: the agent puts a compact prefix at the start of search_as, for example
  "[work #skv] design memory_links"   "[chat] hi, how are you"   "[lookup #tires #rims ! ] winter tyre sizes"
Tokens: one mode (chat|work|lookup), up to 3 #topic slugs, optional '!' (important). Anything else in the
brackets (for example [project:skv]) is not a header and is left untouched.
"""
import contextvars
import json
import os
import re
import sqlite3
from datetime import datetime, timezone

MODES = ("chat", "work", "lookup")
GENERAL = "general"
MAX_TOPICS = 3
MIN_KEEP = 2
CHAT_MAX_HITS = 5      # chat mode: smaller memory cap (was 10)
CHAT_MIN_KEEP = 3     # chat mode: fewer non-work hits than this -> unfiltered fallback
PERSONAL_TOPICS = frozenset(("personal", "chat", "family"))
LEX_MIN_HITS = 2          # a lexicon token counts only after this many confirmations
LEX_MIN_TOKENS = 2        # and a topic needs this many distinct matching tokens
LEARN_MAX_TOKENS = 12     # bound lexicon writes per turn

_HEADER_RE = re.compile(r"^\s*\[([^\]\n]{1,80})\]\s*")
_SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,23}$")
_WORD_RE = re.compile(r"[a-zа-яё0-9_]{3,}", re.I)
_CYR_RE = re.compile(r"[а-яё]")
_STOP = frozenset((
    "это", "что", "как", "для", "при", "или", "его", "она", "они", "мне", "там", "тут", "так", "уже", "ещё", "еще",
    "где", "когда", "тоже", "надо", "нужно", "если", "есть", "был", "была", "было", "были", "будет", "быть", "все",
    "вот", "про", "над", "под", "без", "чем", "чтобы", "ним", "нет", "да", "ага", "ок", "окей", "привет", "спасибо",
    "the", "and", "for", "with", "that", "this", "from", "have", "has", "was", "are", "you", "not", "but", "can",
    "её", "эти", "этот", "эту", "этой", "тот", "той", "того", "они", "ему", "ней", "них", "сам", "сама",
))

_CARD = contextvars.ContextVar("skv_topics_card", default=None)
_LAST = contextvars.ContextVar("skv_topics_last", default=None)


def enabled():
    raw = (os.environ.get("SKV_TOPICS_V1", "1") or "1").strip().lower()
    return raw not in ("0", "off", "false", "no")


def _norm_topic(raw):
    s = re.sub(r"[^a-z0-9_-]+", "", str(raw or "").strip().lstrip("#").lower())
    return s if _SLUG_RE.match(s or "") else ""


def _uniq(items, limit=MAX_TOPICS):
    out = []
    for x in items:
        if x and x not in out:
            out.append(x)
        if len(out) >= limit:
            break
    return out


def _as_text(search_as):
    if isinstance(search_as, (list, tuple)):
        return " | ".join(str(x).strip() for x in search_as if str(x).strip())
    return str(search_as or "")


def _split_explicit(explicit_topics):
    if isinstance(explicit_topics, (list, tuple)):
        parts = [str(x) for x in explicit_topics]
    else:
        parts = re.split(r"[\s,;]+", str(explicit_topics or ""))
    return _uniq([_norm_topic(p) for p in parts if p])


def _parse_one(text):
    """-> (found, mode, topics, important, clean). found is False when text has no valid header."""
    m = _HEADER_RE.match(text or "")
    if not m:
        return False, "work", [], False, text or ""
    mode, topics, important = "", [], False
    for tok in m.group(1).split():
        low = tok.lower()
        if low in MODES and not mode:
            mode = low
        elif low == "!":
            important = True
        elif low.startswith("#") and _norm_topic(low):
            topics.append(_norm_topic(low))
        else:
            return False, "work", [], False, text or ""
    if not mode and not topics and not important:
        return False, "work", [], False, text or ""
    return True, (mode or "work"), _uniq(topics), important, (text or "")[m.end():].strip()


def parse_card_header(search_as, note="", explicit_topics=""):
    """-> (mode, topics, clean_search_as). Default mode is work. A note starting with '!' is not parsed here (see is_important)."""
    text = _as_text(search_as)
    found, mode, topics, _imp, clean = _parse_one(text)
    topics = _uniq(topics + _split_explicit(explicit_topics))
    if found and not clean.strip() and mode == "chat":
        clean = "-"
    return mode, topics, clean


def is_important(note):
    return isinstance(note, str) and note.lstrip().startswith("!")


def split_turn(search_as, note=""):
    """Strip the header from the turn's search_as (str or list kept as it was) and remember the card for this turn.

    Returns (clean_search_as_same_type, card). card is None when the flag is off. Never raises."""
    try:
        if not enabled():
            _CARD.set(None)
            _LAST.set(None)
            return search_as, None
        first = search_as[0] if isinstance(search_as, (list, tuple)) and search_as else search_as
        found, mode, topics, imp, clean = _parse_one(_as_text(first) if not isinstance(first, str) else first)
        card = {"mode": mode, "topics": topics, "important": bool(imp or is_important(note)), "explicit": bool(found)}
        if found and not clean.strip() and mode == "chat":
            clean = "-"
        if found:
            if isinstance(search_as, (list, tuple)):
                rest = list(search_as[1:])
                search_as = ([clean] if clean else []) + rest
            else:
                search_as = clean
        _CARD.set(card)
        _LAST.set(None)
        return search_as, card
    except Exception:
        _CARD.set(None)
        return search_as, None


def current_card():
    return _CARD.get()


def last_resolved():
    """(mode, topic) resolved for this turn by search_context, for metrics. Defaults to card or ("work", "general")."""
    got = _LAST.get()
    if got:
        return got
    card = _CARD.get()
    if isinstance(card, dict):
        topics = card.get("topics") or []
        return (card.get("mode") or "work"), (topics[0] if topics else GENERAL)
    return "work", GENERAL


def strip_header(search_as):
    """Header removed from a stored search_as (str or list); anything that is not a header is returned unchanged."""
    try:
        if isinstance(search_as, (list, tuple)):
            return [strip_header(x) if i == 0 else x for i, x in enumerate(search_as)]
        found, mode, _t, _i, clean = _parse_one(str(search_as or ""))
        if not found:
            return search_as
        return clean if clean.strip() else ("-" if mode == "chat" else "")
    except Exception:
        return search_as


def tag_for_store(search_as):
    """Put the header back in front of the clean search_as so /remember (queue_turn) can stamp the event."""
    try:
        card = _CARD.get()
        if not card or not card.get("explicit") and not card.get("important"):
            return search_as
        bits = [card["mode"]] + ["#" + t for t in card.get("topics") or []] + (["!"] if card.get("important") else [])
        head = "[%s] " % " ".join(bits)
        if isinstance(search_as, (list, tuple)):
            lst = list(search_as)
            return [head + (str(lst[0]) if lst else "")] + lst[1:]
        return head + str(search_as or "")
    except Exception:
        return search_as


# ----------------------------------------------------------------------------- schema

def ensure_schema(conn):
    """Idempotent: PRAGMA-checked ALTERs on event_metadata plus topic_lexicon. Never raises."""
    try:
        cols = {r[1] for r in conn.execute("PRAGMA table_info(event_metadata)")}
        if not cols:
            return False
        for col, ddl in (("turn_mode", "TEXT"), ("gist", "TEXT DEFAULT ''"), ("important", "INTEGER DEFAULT 0")):
            if col not in cols:
                try:
                    conn.execute("ALTER TABLE event_metadata ADD COLUMN %s %s" % (col, ddl))
                except sqlite3.OperationalError:
                    pass
        if "project" not in cols:
            try:
                conn.execute("ALTER TABLE event_metadata ADD COLUMN project TEXT DEFAULT ''")
            except sqlite3.OperationalError:
                pass
        conn.execute("CREATE INDEX IF NOT EXISTS ix_ev_meta_project ON event_metadata(project)")
        conn.execute(
            "CREATE TABLE IF NOT EXISTS topic_lexicon (token TEXT NOT NULL, topic TEXT NOT NULL, "
            "hits INTEGER NOT NULL DEFAULT 1, updated_at TEXT NOT NULL DEFAULT '', PRIMARY KEY (token, topic))"
        )
        conn.execute("CREATE INDEX IF NOT EXISTS ix_topic_lexicon_tok ON topic_lexicon(token)")
        return True
    except Exception:
        return False


def _now():
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


def _shelf(uid):
    from app import shelves
    return shelves.connect(uid)


# ----------------------------------------------------------------------------- lexicon

def stem(token):
    t = str(token or "").lower().replace("ё", "е")
    if _CYR_RE.search(t):
        return t[: min(8, max(4, len(t) - 2))]
    return t[:12]


def tokens_of(text, limit=64):
    out = []
    for w in _WORD_RE.findall(str(text or "").lower()):
        if w in _STOP or w.isdigit() or w.startswith("_"):
            continue
        s = stem(w)
        if s and s not in out:
            out.append(s)
        if len(out) >= limit:
            break
    return out


def learn_topics(uid, text, topics, conn=None):
    """Bump (token, topic) counters for an explicit agent tag. general is never learned."""
    want = [t for t in _uniq(topics) if t != GENERAL]
    if not want or not enabled():
        return 0
    own = conn is None
    try:
        c = conn if conn is not None else _shelf(uid)
    except Exception:
        return 0
    n = 0
    try:
        if own:
            ensure_schema(c)
        toks = tokens_of(text, LEARN_MAX_TOKENS)
        for tok in toks:
            for t in want:
                c.execute(
                    "INSERT INTO topic_lexicon (token, topic, hits, updated_at) VALUES (?,?,1,?) "
                    "ON CONFLICT(token, topic) DO UPDATE SET hits = hits + 1, updated_at = excluded.updated_at",
                    (tok, t, _now()),
                )
                n += 1
        if own:
            c.commit()
    except Exception:
        n = 0
    finally:
        if own:
            try:
                c.close()
            except Exception:
                pass
    return n


def infer_topics(uid, text, active_project="", conn=None):
    """No explicit tag: the active project (not inbox), else lexicon (>= 2 tokens with hits >= 2), else [general]."""
    ap = _norm_topic(active_project)
    if ap and ap != "inbox":
        return [ap]
    toks = tokens_of(text)
    if not toks:
        return [GENERAL]
    own = conn is None
    try:
        c = conn if conn is not None else _shelf(uid)
    except Exception:
        return [GENERAL]
    try:
        marks = ",".join("?" for _ in toks)
        rows = c.execute(
            "SELECT topic, COUNT(DISTINCT token) FROM topic_lexicon WHERE token IN (%s) AND hits >= ? GROUP BY topic" % marks,
            tuple(toks) + (LEX_MIN_HITS,),
        ).fetchall()
    except Exception:
        return [GENERAL]
    finally:
        if own:
            try:
                c.close()
            except Exception:
                pass
    best = sorted(((n, t) for t, n in rows if t and t != GENERAL and n >= LEX_MIN_TOKENS), reverse=True)
    if not best:
        return [GENERAL]
    if len(best) > 1 and best[0][0] == best[1][0]:
        return [GENERAL]
    return [best[0][1]]


def resolve(uid, card, text, active_project="", conn=None):
    """-> (mode, topics) for this turn. Explicit tags win; else infer."""
    if not card:
        return "work", []
    mode = card.get("mode") or "work"
    topics = list(card.get("topics") or [])
    if not topics and mode != "chat":
        topics = infer_topics(uid, text, active_project, conn=conn)
    return mode, topics or [GENERAL]


def search_context(uid, search_as, message, session_id=""):
    """For ctx_lists.attach: (turn_mode, topics) or (None, None) when the flag is off. Sets last_resolved."""
    try:
        card = _CARD.get()
        if not enabled() or card is None:
            return None, None
        ap = ""
        if not card.get("topics") and card.get("mode") != "chat":
            try:
                from app import board
                ap = board.session_project(uid, session_id)
            except Exception:
                ap = ""
        mode, topics = resolve(uid, card, "%s %s" % (_as_text(search_as), message or ""), ap)
        _LAST.set((mode, topics[0] if topics else GENERAL))
        return mode, topics
    except Exception:
        return None, None


# ----------------------------------------------------------------------------- store

def stamp_event(conn, event_id, mode, topics, gist="", important=False):
    """Write turn_mode/topics_json/project/gist/important on one event. Only real topics replace topics_json."""
    try:
        if not event_id:
            return False
        topics = _uniq(topics)
        real = [t for t in topics if t != GENERAL]
        sets = ["turn_mode=?", "gist=?", "important=?"]
        args = [mode if mode in MODES else "work", (gist or "")[:200], 1 if important else 0]
        if topics:
            sets.append("topics_json=?")
            args.append(json.dumps(topics, ensure_ascii=False))
        if real:
            sets.append("project=?")
            args.append(real[0])
        args.append(event_id)
        cur = conn.execute("UPDATE event_metadata SET %s WHERE event_id=?" % ", ".join(sets), tuple(args))
        return cur.rowcount > 0
    except Exception:
        return False


def stamp_turn(conn, uid, event_id, search_as_raw, query=""):
    """Called by queue_turn on the connection that wrote the event.

    Returns the clean search_as (header removed). Stamps only for a header, or when the lexicon infers a topic."""
    text = _as_text(search_as_raw)
    clean = text
    try:
        if not enabled():
            return clean
        found, mode, topics, imp, clean = _parse_one(text)
        if found and not clean.strip() and mode == "chat":
            clean = ""
        if not found and not text.strip():
            return clean
        ensure_schema(conn)
        if not topics and mode != "chat":
            topics = infer_topics(uid, "%s %s" % (clean, (query or "")[:300]), conn=conn)
            if topics == [GENERAL] and not found:
                return clean
        gist = clean if clean.strip() not in ("", "-") else ""
        stamp_event(conn, event_id, mode, topics, gist, imp)
        if found and topics and topics != [GENERAL]:
            learn_topics(uid, "%s %s" % (clean, (query or "")[:300]), topics, conn=conn)
    except Exception:
        pass
    return clean


# ----------------------------------------------------------------------------- search filter

def event_topics(conn, ids):
    """{event_id: set(topics)} for events stamped by this block (turn_mode not null); general counts as no topic."""
    out = {}
    ids = [i for i in dict.fromkeys(ids) if i]
    try:
        cols = {r[1] for r in conn.execute("PRAGMA table_info(event_metadata)")}
        if "turn_mode" not in cols:
            return out
        for i in range(0, len(ids), 400):
            chunk = ids[i:i + 400]
            marks = ",".join("?" for _ in chunk)
            for eid, raw in conn.execute(
                "SELECT event_id, topics_json FROM event_metadata WHERE turn_mode IS NOT NULL AND event_id IN (%s)" % marks,
                tuple(chunk),
            ):
                try:
                    vals = json.loads(raw or "[]")
                except Exception:
                    vals = []
                out[eid] = {str(v) for v in vals if isinstance(v, str) and v and v != GENERAL}
    except Exception:
        return out
    return out


def annotate(path, user, rows):
    """Set row['_tp'] (list of topics, [] = stamped general) on rows whose event was stamped. Others stay neutral."""
    try:
        rows = [r for r in rows if isinstance(r, dict)]
        if not rows or not os.path.isfile(path):
            return 0
        cand = {}
        for r in rows:
            eid = str(r.get("event_id") or r.get("ev") or "")
            if not eid:
                continue
            keys = [eid] if "::" in eid else [eid, "%s::%s" % (user, eid)]
            cand[id(r)] = keys
        conn = sqlite3.connect("file:%s?mode=ro" % path, uri=True, timeout=3)
        try:
            got = event_topics(conn, [k for ks in cand.values() for k in ks])
        finally:
            conn.close()
        n = 0
        for r in rows:
            for k in cand.get(id(r), ()):
                if k in got:
                    r["_tp"] = sorted(got[k])
                    n += 1
                    break
        return n
    except Exception:
        return 0


def strip_annotations(*lists):
    for lst in lists:
        for r in lst or ():
            if isinstance(r, dict):
                r.pop("_tp", None)


def filter_by_topic(hits, topics, min_keep=MIN_KEEP):
    """Same-topic hits first. When at least min_keep hits match, hits stamped with only other topics are dropped;
    unstamped and general hits stay (old memory is neutral). Fewer matches: fallback to all hits, matches first."""
    want = {t for t in (topics or []) if t and t != GENERAL}
    hits = list(hits or [])
    if not want or not hits:
        return hits
    match, neutral, other = [], [], []
    for h in hits:
        if not isinstance(h, dict):
            neutral.append(h)
            continue
        tp = h.get("_tp") if "_tp" in h else h.get("topics")
        if not tp:
            neutral.append(h)
        elif set(tp) & want:
            match.append(h)
        else:
            other.append(h)
    if len(match) >= min_keep:
        return match + neutral
    return match + neutral + other


# ----------------------------------------------------------------------------- chat mode (revised 13.12)
# Chat mode keeps a reduced memory search: personal / chat / unstamped (general) events first, work-stamped
# events pushed down but never banned; fewer than CHAT_MIN_KEEP non-work hits -> unfiltered order.

def _chat_tier(h):
    """0 = explicit personal/chat/family, 1 = unstamped/general, 2 = work-stamped."""
    if not isinstance(h, dict):
        return 1
    tp = h.get("_tp") if "_tp" in h else h.get("topics")
    if not tp:
        return 1
    if set(tp) & PERSONAL_TOPICS:
        return 0
    return 2


def chat_rank(hits, min_keep=CHAT_MIN_KEEP):
    """Personal-first order: explicit personal/family (0) -> unstamped/general (1) -> work-stamped (2).
    Fewer than min_keep non-work hits: original order (fallback)."""
    hits = list(hits or [])
    nonwork = [h for h in hits if _chat_tier(h) < 2]
    if len(nonwork) < min_keep:
        return hits
    personal = [h for h in hits if _chat_tier(h) == 0]
    neutral = [h for h in hits if _chat_tier(h) == 1]
    work = [h for h in hits if _chat_tier(h) == 2]
    return personal + neutral + work


# Response keys that are purely work load and are dropped from a chat-mode turn reply.
CHAT_DROP_KEYS = (
    "board", "board_version", "project_folder", "active_project", "board_unchanged", "board_error",
    "board_note", "board_tasks", "board_relevant", "board_hint",
    "workdesk", "helpers", "agents_alert", "desk", "delta",
    "duties", "duty", "duty_now", "duty_hint", "duties_more", "reminders", "reminder",
    "cube_reminder", "cube_reminders", "summary_due", "cubes", "cubes_version", "cubes_unchanged",
    "profile_new", "profile_duties", "profile_candidates",
)


def strip_work_load(payload):
    """Chat mode: remove work-only keys from the final turn reply (dict or JSON string, same type back).
    Never raises; on any problem the payload is returned unchanged."""
    try:
        if not enabled():
            return payload
        card = _CARD.get()
        if not card or card.get("mode") != "chat":
            return payload
        as_str = isinstance(payload, str)
        obj = json.loads(payload) if as_str else payload
        if not isinstance(obj, dict):
            return payload
        for k in CHAT_DROP_KEYS:
            obj.pop(k, None)
        obj["turn_mode"] = "chat"
        if as_str:
            return json.dumps(obj, ensure_ascii=False, separators=(",", ":"))
        return obj
    except Exception:
        return payload
