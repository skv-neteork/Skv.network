"""T84 turn pack: fact diet, date window, duty close-lines, desk, next_step.

Pure helpers plus a small sidecar (ids and hashes only). finish() never raises.
The live constitution and the live profile are not written here.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
from datetime import date, datetime, timedelta

try:
    from zoneinfo import ZoneInfo
    _MSK = ZoneInfo("Europe/Moscow")
except Exception:  # pragma: no cover
    _MSK = None

_DEFAULT_DB = "/data/skv/metadata_store/turn_pack.db"
_SESSION_TAIL = 50
_WINDOW_CAP = 5
_SEEN_CAP = 80
# Novelty: a fact shown on turn N is held back until turn N + _SEEN_TTL, then may return.
_SEEN_TTL = 18
_SEEN_KEEP = 240
# Soft topic filter for normal compact rows (GB-29).
SOFT_COS = 0.45      # mml12 cosine to the query or search_as that counts as on topic (calibrated 28.11: hit cos p10 0.49, min 0.41)
SOFT_FACTOR = 0.3    # score multiplier for a row that fails every topic test
SOFT_FILL = 3        # off-topic rows only fill up to this many facts

_EMAIL = re.compile(r"[\w.+-]+@[\w.-]+\.[A-Za-z]{2,}")
_URL = re.compile(r"https?://\S+|www\.\S+", re.I)
_GH = re.compile(r"github\.com/\S+", re.I)
_SURGE = re.compile(r"nssurge|surge\.sh", re.I)
_MASKED = re.compile(r"https?://\S*(?:\*{3,}|\[secret\]|sk-\*{2,})", re.I)
_REF = re.compile(r"\bt(\d{1,7})u\b", re.I)
_CORE = "AUTHOR CUBE CORE ("
_CUBE_ID = re.compile(r"cube_[0-9a-f]{8,}")
_ISO = re.compile(r"\b(20\d{2})-(\d{2})-(\d{2})\b")
_DMY = re.compile(r"\b(\d{1,2})[./](\d{1,2})(?:[./](\d{2,4}))?\b")
_UNIT_AFTER = re.compile(
    r"(?i)^\s*(?:(?:кб|мб|гб|тб|kb|mb|gb|tb|kib|mib|gib|тыс|млн|байт|bytes?|руб|usd|eur|ms|мс|сек|мин|ram|vram|cpu|ядр\w*|ghz|mhz|ггц|мгц|раз)\b|[%₽$€×x](?!\w))")
# "~1.12", "≈1.5", "x1.5", "v1.12", "1.12.3": a size or version, not a date.
_NUM_BEFORE = re.compile(r"(?i)(?:[~≈×x]|\bv|\d[.,]|\+|-)\s*$")
_MON = {
    "january": 1, "jan": 1, "february": 2, "feb": 2, "march": 3, "mar": 3,
    "april": 4, "apr": 4, "may": 5, "june": 6, "jun": 6, "july": 7, "jul": 7,
    "august": 8, "aug": 8, "september": 9, "sep": 9, "sept": 9, "october": 10,
    "oct": 10, "november": 11, "nov": 11, "december": 12, "dec": 12,
    "января": 1, "февраля": 2, "марта": 3, "апреля": 4, "мая": 5, "июня": 6,
    "июля": 7, "августа": 8, "сентября": 9, "октября": 10, "ноября": 11, "декабря": 12,
}
_NAMED = re.compile(
    r"\b(\d{1,2})\s+([A-Za-zА-Яа-яё]{3,})\s+(20\d{2})\b",
    re.I,
)
_TIME_PHRASE = re.compile(
    r"(?i)\b("
    r"yesterday|today|tomorrow|day before yesterday|the day before|a week ago|last week|"
    r"вчера|сегодня|завтра|позавчера|неделю назад|на прошлой неделе"
    r")\b"
)
_BOILER = re.compile(r"(?i)^(ok|test|n/?a|none|todo|tbd|see above|as discussed|note)\.?$")

# One line each: when to use + a minimal example. Keep this aligned with B/C/I.
DESK_LINES = (
    "memory_search: search the event, not the question. Yesterday (MSK) is since=until=that day. memory_search(query=\"gift\", since=\"YYYY-MM-DD\", until=\"YYYY-MM-DD\").",
    "memory_recall_later: when facts are weak, deep search in the same window, then memory_recall_status(job_id). memory_recall_later(query=\"...\", since=\"A\", until=\"B\").",
    "board: board_act(action=\"start\"|\"done\"|\"park\", item_id=\"...\"). A \"looks done, close?\" line is a choice, not a close.",
    "critical: turn(critical=\"lasting fact\"). A critical that belongs to an L1/L2 is a line inside that record: CRITICAL: title [ev:id].",
    "L1/L2: turn(l1_summary=\"stages\", source_event_ids=\"ev,ev\") and l2_summary with those source ids. Critical lines sit inside the record.",
    "cubes: cube_search(query) / cube_get(id) / cube_install only after a yes / cube_vote. Nothing new: duty=cube_nothing + reason.",
    "profile: lasting rules via turn(profile=[{\"op\":\"add\",\"kind\":\"rule\",\"text\":\"...\"}]).",
    "vault: secrets only. turn(sensitive=\"exact\") or vault_inject. Never paste a secret into chat, cubes, or profile.",
    "drive: drive_list / drive_read / drive_put / drive_sync on this memory line.",
)


def _hash(obj):
    raw = json.dumps(obj, ensure_ascii=False, sort_keys=True, default=str)
    return hashlib.sha1(raw.encode("utf-8", "replace")).hexdigest()[:12]


def _user_key(user):
    return hashlib.sha256((user or "").strip().lower().encode("utf-8", "replace")).hexdigest()[:16]


def tok(obj):
    """Same token estimate as turn_diet._tok: json length // 4, at least 1."""
    raw = obj if isinstance(obj, str) else json.dumps(obj, ensure_ascii=False, default=str)
    return max(1, len(raw) // 4)


def msk_today(now=None):
    if isinstance(now, date) and not isinstance(now, datetime):
        return now
    if now is None:
        if _MSK is not None:
            return datetime.now(_MSK).date()
        return datetime.utcnow().date()
    if isinstance(now, datetime):
        if now.tzinfo is None and _MSK is not None:
            return now.replace(tzinfo=_MSK).date()
        if now.tzinfo is not None and _MSK is not None:
            return now.astimezone(_MSK).date()
        return now.date()
    return now


def _iso(d):
    return d.isoformat()


def _parse_explicit(text, today):
    m = _ISO.search(text or "")
    if m:
        try:
            return date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
        except ValueError:
            pass
    m = _NAMED.search(text or "")
    if m:
        mon = _MON.get(m.group(2).lower())
        if mon:
            try:
                return date(int(m.group(3)), mon, int(m.group(1)))
            except ValueError:
                pass
    # A bare decimal (1.5, 3.5) or a size (1.5 KB, 5 КБ) is not a calendar day.
    # A real short date has a 2-digit month (14.11, 3.05, 19.10) or an explicit year.
    for m in _DMY.finditer(text or ""):
        dd_s, mm_s, yy = m.group(1), m.group(2), m.group(3)
        if _UNIT_AFTER.match((text or "")[m.end():]):
            continue
        if _NUM_BEFORE.search((text or "")[max(0, m.start() - 3):m.start()]):
            continue
        if re.match(r"[.,]\d", (text or "")[m.end():]):
            continue
        if not yy and len(mm_s) != 2:
            continue
        dd, mm = int(dd_s), int(mm_s)
        if yy:
            year = int(yy)
            if year < 100:
                year += 2000
        else:
            year = today.year
        try:
            if 1 <= mm <= 12 and 1 <= dd <= 31:
                return date(year, mm, dd)
        except ValueError:
            continue
    return None


def date_window(message, today=None):
    """MSK window for a time phrase. None when the message has no time reference.

    yesterday / позавчера: that calendar day (since=until).
    a week ago / неделю назад: today-7 ± 3 days.
    An explicit date: that day ± 1, rank false (14.11 decision).
    """
    today = msk_today(today)
    text = message or ""
    low = text.lower()
    explicit = _parse_explicit(text, today)
    if re.search(r"\byesterday\b|\bвчера\b", low) and explicit is None:
        day = today - timedelta(days=1)
        return {"label": "yesterday", "since": _iso(day), "until": _iso(day), "rank": False}
    if re.search(r"позавчера|day before", low) and explicit is None:
        day = today - timedelta(days=2)
        return {"label": "day_before", "since": _iso(day), "until": _iso(day), "rank": False}
    if re.search(r"a week ago|неделю назад|last week|на прошлой неделе", low) and explicit is None:
        center = today - timedelta(days=7)
        return {
            "label": "week_ago",
            "since": _iso(center - timedelta(days=3)),
            "until": _iso(center + timedelta(days=3)),
            "rank": True,
        }
    if explicit is not None:
        return {
            "label": "date",
            "since": _iso(explicit - timedelta(days=1)),
            "until": _iso(explicit + timedelta(days=1)),
            "rank": False,
        }
    return None


def _when_on():
    return (os.environ.get("SKV_WHEN") or "").strip().lower() in ("1", "on", "true", "yes")


def resolve_window(message, when, today=None):
    """(window or None, source). source is opt_out, agent, guess, or none.

    when=\"-\" opts out of the word guess. A dict {since, until} is validated
    with search_window.parse. A bad explicit when is ignored (last_warning)
    and the word guess is used. This does not read SKV_WHEN.
    """
    resolve_window.last_warning = ""
    try:
        if isinstance(when, str):
            text = when.strip()
            if text == "-":
                return None, "opt_out"
            if text.startswith("{"):
                try:
                    when = json.loads(text)
                except Exception:
                    resolve_window.last_warning = "when ignored: invalid json"
                    when = "invalid"
            elif text:
                resolve_window.last_warning = "when ignored: unrecognized"
                when = "invalid"
            else:
                when = None
        if isinstance(when, dict):
            if not any(str(when.get(k) or "").strip() for k in ("since", "until", "date")):
                when = None
            else:
                try:
                    from app.search_window import parse
                    parsed = parse(date=when.get("date"), since=when.get("since"), until=when.get("until"))
                except Exception as exc:
                    resolve_window.last_warning = "when ignored: %s" % type(exc).__name__
                    parsed = None
                if isinstance(parsed, dict) and parsed.get("window_set") and (parsed.get("since") or parsed.get("until")):
                    return {
                        "since": parsed.get("since"),
                        "until": parsed.get("until"),
                        "label": "agent",
                        "rank": True,
                    }, "agent"
                if not resolve_window.last_warning:
                    resolve_window.last_warning = "when ignored: empty window"
        elif when not in (None, "", "invalid"):
            resolve_window.last_warning = "when ignored: unrecognized"
        window = date_window(message, today=today)
        if window:
            return window, "guess"
        return None, "none"
    except Exception:
        try:
            window = date_window(message, today=today)
        except Exception:
            return None, "none"
        if window:
            return window, "guess"
        return None, "none"


def window_for_turn(message, when=None, today=None):
    """SKV_WHEN off keeps the word guess and ignores when. On uses resolve_window."""
    try:
        if _when_on():
            return resolve_window(message, when, today=today)
    except Exception:
        pass
    return date_window(message, today=today), ""


_WHEN_HINT = 'If the user refers to time, pass when={since,until} ISO dates, or when="-" when the words are only an example.'


def strip_time_phrases(text):
    t = _TIME_PHRASE.sub(" ", text or "")
    t = _ISO.sub(" ", t)
    t = _NAMED.sub(" ", t)
    t = _DMY.sub(" ", t)
    return re.sub(r"\s+", " ", t).strip()


def is_junk_fragment(text):
    """Email lines, bare links, github/nssurge links, masked-key URLs. Not a fact."""
    t = re.sub(r"\s+", " ", text or "").strip()
    t = re.sub(r"(?i)^\[critical\]\s*", "", t)
    t = re.sub(r"(?i)^CRITICAL:\s*", "", t).strip()
    if not t:
        return True
    if _SURGE.search(t) or _MASKED.search(t):
        return True
    if _GH.search(t) and len(t) < 240:
        return True
    bare = t.strip(" .,<>\"'")
    if _URL.fullmatch(bare):
        return True
    em = _EMAIL.search(t)
    if em:
        rest = (t[:em.start()] + " " + t[em.end():])
        rest = re.sub(r"(?i)\b(email|e-mail|mail|почта|address)\b", " ", rest)
        rest = re.sub(r"[\s:;,|\-]+", " ", rest).strip()
        if len(rest) < 24:
            return True
    return False


def is_boilerplate_critical(text):
    s = re.sub(r"(?i)^(?:\[critical\]\s*|CRITICAL:\s*)", "", text or "").strip()
    if len(s) < 8:
        return True
    return bool(_BOILER.fullmatch(s))


def _fact_time(fact):
    return str((fact or {}).get("time") or "")


def _newer(a, b):
    """True when fact a is newer than fact b. Missing time loses to a real time; else later in the list wins via the caller."""
    ta, tb = _fact_time(a), _fact_time(b)
    if ta and tb and ta != tb:
        return ta > tb
    if ta and not tb:
        return True
    if tb and not ta:
        return False
    return False


def dedupe_facts(facts):
    """One row per ev. Keep the newest time. Stable order of first appearance."""
    best = {}
    order = []
    for i, f in enumerate(facts or []):
        if not isinstance(f, dict):
            continue
        ev = str(f.get("ev") or "")
        key = ev or ("#%d" % i)
        prev = best.get(key)
        if prev is None:
            best[key] = (i, f)
            order.append(key)
            continue
        if _newer(f, prev[1]) or (not _newer(prev[1], f) and _fact_time(f) == _fact_time(prev[1])):
            # equal time: the later copy is the newest version
            if _newer(f, prev[1]) or _fact_time(f) == _fact_time(prev[1]):
                best[key] = (i, f)
    out = []
    seen = set()
    for key in order:
        if key in seen:
            continue
        seen.add(key)
        out.append(best[key][1])
    return out


def _day_of(time_s):
    m = re.search(r"(20\d{2}-\d{2}-\d{2})", str(time_s or ""))
    return m.group(1) if m else ""


def _in_window(fact, window):
    """A full timestamp uses the MSK span of since/until. A date-only stamp stays on the calendar day."""
    if not window:
        return False
    ts = _fact_time(fact).strip()
    if not ts:
        return False
    since = str(window.get("since") or "")
    until = str(window.get("until") or "")
    if len(ts) <= 10:
        day = _day_of(ts)
        if not day:
            return False
        return (not since or since[:10] <= day) and (not until or day <= until[:10])
    try:
        from app.search_window import msk_bounds
        start = msk_bounds(since[:10])[0] if len(since) >= 10 else None
        end = msk_bounds(until[:10])[1] if len(until) >= 10 else None
    except Exception:
        start = end = None
    stamp = ts[:16]
    if start or end:
        if start and stamp < start:
            return False
        if end and stamp >= end:
            return False
        return True
    day = _day_of(ts)
    if not day:
        return False
    return (not since or since[:10] <= day) and (not until or day <= until[:10])


def _is_critical_fact(fact):
    layer = str(fact.get("layer") or "").lower()
    text = str(fact.get("fact") or "")
    return layer == "critical" or text.lower().startswith("[critical]") or text.startswith("CRITICAL:")


def _signal_on():
    return (os.environ.get("SKV_SIGNAL_LOG") or "").strip().lower() in ("1", "on", "true", "yes")


def _signal_drop(ev, reason, on):
    if not on or not ev:
        return
    try:
        from app.signal_log import note_drop
        note_drop(ev, reason)
    except Exception:
        return


def _signal_removed(before, after, reason, on):
    if not on:
        return
    try:
        from app.signal_log import note_removed
        note_removed(before, after, reason)
    except Exception:
        return


def select_facts(facts, message="", recent_ids=None, seen_fact_ids=None, compressed=False, compressed_at="", today=None, window_cap=_WINDOW_CAP, topic_query="", search_as="", seen_out=None, when=None):
    """Dedupe, drop junk, apply the session cutoff and the novelty filter.

    Default (no compressed flag): drop ids in recent_ids (the last ~50 of this session).
    compressed=true: the agent lost that window, so those ids may return.
    compressed_at: drop facts whose time is at or after that stamp.
    A time-only question keeps facts inside the date window (capped) instead of
    requiring the word "yesterday" to match the fact.
    The date window always comes from the user message. On a short message the
    topic match uses topic_query, which is the query that was actually searched.
    search_as is an extra lexical topic: a hit may match it when the message does not.
    A fact with stable=True skips seen, recent, and topic filters and is appended
    after the direct hits, at most two.
    """
    stable_in, plain_in = [], []
    for f in list(facts or []):
        if isinstance(f, dict) and f.get("stable"):
            stable_in.append(f)
        else:
            plain_in.append(f)
    rows = dedupe_facts(plain_in)
    stable_kept = []
    seen_stable = set()
    for f in stable_in:
        if is_junk_fragment(f.get("fact") or ""):
            continue
        ev = str(f.get("ev") or "")
        if ev and ev in seen_stable:
            continue
        if ev:
            seen_stable.add(ev)
        item = dict(f)
        item["stable"] = True
        item["slot"] = "stable"
        stable_kept.append(item)
        if len(stable_kept) >= 2:
            break
    kept = []
    log = _signal_on()
    for f in rows:
        if is_junk_fragment(f.get("fact") or ""):
            continue
        if _is_critical_fact(f) and is_boilerplate_critical(f.get("fact") or ""):
            continue
        kept.append(f)
    recent = {str(x).split("::")[-1] for x in (recent_ids or []) if x}
    recent |= {str(x) for x in (recent_ids or []) if x}
    if not compressed and not (compressed_at or "").strip():
        nxt = []
        for f in kept:
            ev = str(f.get("ev") or "")
            if ev in recent or ev.split("::")[-1] in recent:
                _signal_drop(ev, "recent", log)
            else:
                nxt.append(f)
        kept = nxt
    if (compressed_at or "").strip():
        stamp = str(compressed_at).strip()
        def _after(f):
            ts = _fact_time(f)
            return bool(ts) and ts >= stamp[:19]
        kept = [f for f in kept if not _after(f)]
    if not compressed and not (compressed_at or "").strip():
        seen = {str(x).split("::")[-1] for x in (seen_fact_ids or []) if x}
        seen |= {str(x) for x in (seen_fact_ids or []) if x}
        was = kept
        nxt = []
        for f in was:
            ev = str(f.get("ev") or "")
            if ev in seen or ev.split("::")[-1] in seen:
                _signal_drop(ev, "seen", log)
            else:
                nxt.append(f)
        kept = nxt
        if seen_out is not None:
            ids = {id(f) for f in kept}
            seen_out.extend(str(f.get("ev") or "") for f in was if id(f) not in ids and not f.get("reserve") and f.get("ev"))
    window, _wsrc = window_for_turn(message, when, today=today)
    topic_src = message or ""
    extra = ""
    try:
        from app.turn_context import content_words, is_short, on_topic, forms
        asked = str(topic_query or "").strip()
        if asked and is_short(message or ""):
            topic_src = asked
        topic = strip_time_phrases(topic_src)
        words = content_words(topic)
        extra = " ".join(forms(search_as)) if search_as else ""
    except Exception:
        topic = strip_time_phrases(message or "")
        words, on_topic = [], None

    def _self(f):
        return bool(f.get("is_self"))

    def _keep(f):
        # The wide 2400 pack and the active-state slice already chose this row.
        if f.get("pack2400") or f.get("active_slice"):
            return True
        if _self(f):
            return False
        if window and _in_window(f, window):
            return True
        if words and on_topic is not None:
            return bool(on_topic(topic, f.get("fact") or "", extra))
        return False

    soft = []
    if words and on_topic is not None:
        inside, outside = [], []
        for f in kept:
            if not _keep(f):
                if f.get("pack_soft") and not _self(f):
                    if soft_pass(f):
                        outside.append(f)
                    else:
                        soft.append(f)
                else:
                    _signal_drop(f.get("ev"), "off_topic", log)
                continue
            if window and _in_window(f, window):
                inside.append(f)
            else:
                outside.append(f)
        for f in inside[window_cap:]:
            _signal_drop(f.get("ev"), "budget", log)
        kept = inside[:window_cap] + outside
    elif window:
        nxt = []
        for f in kept:
            if _keep(f) or f.get("pack_soft"):
                nxt.append(f)
            else:
                _signal_drop(f.get("ev"), "off_topic", log)
        for f in nxt[window_cap:]:
            _signal_drop(f.get("ev"), "budget", log)
        kept = nxt[:window_cap]
    if any(isinstance(f, dict) and f.get("reserve") for f in list(kept) + soft):
        # Reserve rows only stand in for facts the novelty or topic filter removed: same count, same budget.
        before_cap = list(kept)
        kept = _cap_normal(kept)
        if log:
            kept_ids = {id(f) for f in kept}
            for f in before_cap:
                if id(f) not in kept_ids:
                    _signal_drop(f.get("ev"), "budget", log)
        soft = [f for f in soft if not f.get("reserve")] + [f for f in soft if f.get("reserve")]
    if soft and len(kept) < SOFT_FILL:
        take = soft[:SOFT_FILL - len(kept)]
        left = soft[len(take):]
        for f in take:
            try:
                f["score"] = round(float(f.get("score") or 0) * SOFT_FACTOR, 6)
            except (TypeError, ValueError):
                f["score"] = 0.0
            f["off_topic"] = True
            kept.append(f)
    else:
        left = soft
    for f in left:
        _signal_drop(f.get("ev"), "off_topic", log)
    for f in kept:
        if isinstance(f, dict):
            f.pop("pack2400", None)
            f.pop("pack_soft", None)
            f.pop("active_slice", None)
            f.pop("cos", None)
            f.pop("rare", None)
            f.pop("reserve", None)
    have = set()
    for f in kept:
        if isinstance(f, dict) and f.get("ev"):
            ev = str(f.get("ev"))
            have.add(ev)
            have.add(ev.split("::")[-1])
    for f in stable_kept:
        ev = str(f.get("ev") or "")
        tail = ev.split("::")[-1] if ev else ""
        if ev and (ev in have or (tail and tail in have)):
            continue
        kept.append(f)
        if ev:
            have.add(ev)
            if tail:
                have.add(tail)
    return kept


def _cap_normal(rows, chars_only=False, n=SOFT_FILL, budget=1500):
    """At most n normal rows within the normal character budget (1500). Wide rows are not touched."""
    out, used = [], 0
    for f in rows:
        if not isinstance(f, dict):
            continue
        if not chars_only and len(out) >= n:
            break
        size = len(str(f.get("fact") or ""))
        if out and used + size > budget + 120:
            break
        out.append(f)
        used += size
    return out


def soft_pass(f, cos_floor=None):
    """Semantic or exact-token evidence that a normal compact row is on topic.

    cos is the best mml12 cosine of the event to the query or a search_as form (from /search).
    rare is a keyword hit on a rare or latin query term (FTS rare mode).
    """
    floor = SOFT_COS if cos_floor is None else float(cos_floor)
    if f.get("rare"):
        return True
    try:
        return float(f.get("cos") or 0) >= floor
    except (TypeError, ValueError):
        return False


def system_skip_refs(recap):
    """Client refs marked skip=system are not chat messages (voice-call end and the like)."""
    nums = []
    items = []
    if isinstance(recap, dict):
        items = [recap]
    elif isinstance(recap, list):
        items = [x for x in recap if isinstance(x, dict)]
    elif isinstance(recap, str) and recap.strip().startswith(("{", "[")):
        try:
            parsed = json.loads(recap)
        except Exception:
            parsed = None
        if isinstance(parsed, dict):
            items = [parsed]
        elif isinstance(parsed, list):
            items = [x for x in parsed if isinstance(x, dict)]
    for x in items:
        if str(x.get("skip") or "").strip().lower() != "system":
            continue
        ref = str(x.get("ref") or "")
        m = _REF.search(ref) or re.fullmatch(r"\s*(\d{1,7})\s*", ref)
        if m:
            nums.append(int(m.group(1)))
    return nums


def nest_critical(records, criticals, rows=None):
    """Put critical marks inside L1/L2 via memory_pack888._attach_critical.

    Returns (records, placed short ev ids). When rows do not map, a critical is
    attached only if the L1/L2 text cites its ev. The line format is the helper's.
    """
    from app.memory_pack888 import _attach_critical
    rows = dict(rows or {})
    cited = not rows
    n = 1
    for name in ("l2", "l1", "raw"):
        block = records.setdefault(name, {"included": []})
        for rec in block.get("included") or []:
            if "row_lo" not in rec or "row_hi" not in rec:
                rec["row_lo"] = rec["row_hi"] = n
            n += 1
            if not cited:
                continue
            text = "%s %s" % (rec.get("body") or "", rec.get("text") or "")
            for c in criticals or []:
                ev = str(c.get("event_id") or "")
                short = ev.split("::")[-1]
                if short and short in text:
                    rows[ev] = rec["row_lo"]
    _attach_critical(records, list(criticals or []), rows)
    placed = set()
    for name in ("l2", "l1", "raw"):
        for rec in records.get(name, {}).get("included") or []:
            for line in rec.get("critical_lines") or []:
                m = re.search(r"\[ev:([^\]]+)\]", str(line))
                if m:
                    placed.add(m.group(1))
    return records, placed


def _blob(duty):
    if isinstance(duty, str):
        return duty
    if isinstance(duty, dict):
        return " ".join(str(duty.get(k) or "") for k in ("id", "kind", "do", "note", "close", "text", "rules"))
    return str(duty or "")


def _is_summary_copy(duty, summary_due):
    if summary_due in (None, "", [], {}):
        return False
    if duty == summary_due:
        return True
    if isinstance(duty, dict) and duty.get("id") in ("summary_due", "l1_overdue"):
        return True
    if isinstance(duty, str) and isinstance(summary_due, str) and duty.strip() == summary_due.strip():
        return True
    if isinstance(duty, str) and isinstance(summary_due, dict):
        ask = str(summary_due.get("l1") or "")
        if ask and ask[:80] in duty:
            return True
    return False


def _is_raw_summary(duty):
    """A summary_due object parked in duties (no id). The field is the one copy."""
    if not isinstance(duty, dict) or duty.get("id") or duty.get("kind"):
        return False
    keys = set(duty)
    marks = {"l1", "l2", "l1_pending", "l1_source_event_ids"}
    if not (keys & marks):
        return False
    return keys <= marks | {"source_event_ids"}


def _hoist_raw_summary(resp):
    """One summary_due field. A raw object in duties is the same ask, even if shrunk."""
    if not isinstance(resp, dict):
        return
    found = None
    rest = []
    for d in resp.get("duties") or []:
        if _is_raw_summary(d):
            if found is None:
                found = d
            continue
        rest.append(d)
    if found is None:
        return
    if not resp.get("summary_due"):
        resp["summary_due"] = found
    resp["duties"] = rest


_CLOSE_HEAD = re.compile(
    r"^(?:куб:|vote:|L1:|L2:|missed:|закрой это действие|previous answer sent without seal:)"
)


def _echoes_rule(text, rules):
    s = (text or "").strip()
    if not s or not rules:
        return False
    for rule in rules:
        r = (rule or "").strip()
        if not r:
            continue
        if s == r or s.startswith("duty_rules_unchanged"):
            return True
        try:
            from app.duty_rules import diet_line
            if s == diet_line(r):
                return True
        except Exception:
            pass
        if "\n" in s:
            head, tail = s.split("\n", 1)
            if tail.strip() == r and _CLOSE_HEAD.match(head.strip()):
                return True
    return False


def collapse_rule_echoes(resp):
    """Keep one duty_rules object. Drop later copies and string echoes of its rules."""
    if not isinstance(resp, dict):
        return
    flat = []
    for d in resp.get("duties") or []:
        if isinstance(d, list):
            flat.extend(d)
        else:
            flat.append(d)
    seen = set()
    rules = []
    merged = None
    for d in flat:
        if not (isinstance(d, dict) and d.get("id") == "duty_rules"):
            continue
        if merged is None:
            merged = dict(d)
            merged["rules"] = []
        for r in d.get("rules") or []:
            if not isinstance(r, str):
                merged["rules"].append(r)
                continue
            s = r.strip()
            if not s or s in seen:
                continue
            seen.add(s)
            rules.append(s)
            merged["rules"].append(r)
    out = []
    placed = False
    for d in flat:
        if isinstance(d, dict) and d.get("id") == "duty_rules":
            if not placed and merged and merged.get("rules"):
                out.append(merged)
                placed = True
            continue
        if isinstance(d, str) and _echoes_rule(d, rules):
            continue
        out.append(d)
    resp["duties"] = out
    if placed and "duty_rules" in resp:
        resp.pop("duty_rules", None)


def dedupe_summary_due(resp):
    """Keep the summary_due field. Drop the same ask from duties."""
    sd = resp.get("summary_due")
    if not sd:
        return
    duties = []
    if isinstance(sd, dict):
        sd = dict(sd)
    for d in resp.get("duties") or []:
        if not _is_summary_copy(d, sd):
            duties.append(d)
            continue
        if isinstance(d, dict) and isinstance(sd, dict):
            for k in ("l1", "l1_pending", "l1_source_event_ids", "l2"):
                if d.get(k) and not sd.get(k):
                    sd[k] = d.get(k)
            if d.get("do") and not sd.get("l1"):
                sd["l1"] = d.get("do")
    resp["duties"] = duties
    resp["summary_due"] = sd


def _duty_kind(duty):
    if isinstance(duty, dict) and str(duty.get("id") or "").strip().lower() in ("duty_rules", "duties_more"):
        return "other"
    b = _blob(duty).lower()
    if "cube nudge:" in b:
        return "other"
    if "unsealed_gap" in b:
        return "unsealed"
    if "cube" in b:
        return "cube"
    if "vote" in b:
        return "vote"
    if "l2" in b:
        return "l2"
    if "l1" in b or "summary" in b:
        return "l1"
    if "missed" in b:
        return "missed"
    return "other"


def _is_vote_reminder(duty):
    b = _blob(duty).lower()
    return "vote" in b and any(x in b for x in ("vote_nothing", "rule vote", "cube_vote", "проголосуй"))


def _is_l2_due(duty):
    b = _blob(duty).lower()
    return "l2" in b and any(x in b for x in ("due", "summary", "rule l2", "l2_summary"))


def _is_textbook(duty):
    b = _blob(duty).strip()
    return b.startswith("RULE ")


def _is_cube_duty(duty):
    b = _blob(duty).lower()
    return any(x in b for x in ("cube_harvest", "cube duty", "rule experience cube", "author cube core", "task cube", "cube_nothing"))


def _close_line(duty, n):
    kind = _duty_kind(duty)
    if kind == "cube":
        return "куб: опубликуй или cube_nothing, висит %d хода" % n
    if kind == "vote":
        return "vote: cube_vote или vote_nothing, висит %d хода" % n
    if kind == "l1":
        from app.duty_close import L1_FORM
        return "L1: close with " + L1_FORM
    if kind == "l2":
        from app.duty_close import L2_FORM
        return "L2: close with " + L2_FORM
    if kind == "missed":
        return "missed: пришли recap по каждому ref, висит %d хода" % n
    if kind == "unsealed":
        return "previous answer sent without seal: send recap"
    return "закрой это действие, висит %d хода" % n


def _shrink_core(text, core_sent):
    """CORE textbook once per session, then one line plus the cube id."""
    if _CORE not in (text or ""):
        return text, core_sent
    if not core_sent:
        return text, True
    m = _CUBE_ID.search(text)
    cid = m.group(0) if m else "cube"
    head = text.split(_CORE)[0].rstrip()
    line = "cube %s" % cid
    return (head + "\n" + line).strip() if head else line, True


def _nothing_open(resp, duties):
    if resp.get("summary_due"):
        return False
    for d in duties:
        b = _blob(d).lower()
        if any(k in b for k in ("missed_turns", "cube_harvest", "task cube", "profile_", "l1_overdue", "mandatory", "author cube core")):
            return False
    return True


def shape_duties(duties, summary_due=None, cube_applied=False, l1_just_saved=False, closed=None, trigger_id="", open_counts=None, core_sent=False):
    """Drop untriggered reminders. First line of what remains is the close action and the open counter."""
    closed = closed or {}
    counts = dict(open_counts or {})
    resp_like = {"summary_due": summary_due, "duties": list(duties or [])}
    _hoist_raw_summary(resp_like)
    dedupe_summary_due(resp_like)
    raw = list(resp_like["duties"])
    quiet = _nothing_open(resp_like, raw)
    out = []
    sent = bool(core_sent)
    trig = str(trigger_id or "")
    for d in raw:
        blob = _blob(d)
        if _is_vote_reminder(d) and not cube_applied:
            continue
        if l1_just_saved and _is_l2_due(d):
            continue
        if quiet and _is_textbook(d):
            continue
        kind = _duty_kind(d)
        if kind == "other":
            out.append(d)
            continue
        if kind == "cube" and _is_cube_duty(d):
            if trig and closed.get((trig, "cube")):
                continue
            if any(closed.get((ev, "cube")) and ev in blob for ev in _evs(blob)):
                continue
        if kind == "vote" and trig and closed.get((trig, "vote")):
            continue
        counts[kind] = int(counts.get(kind) or 0) + 1
        n = counts[kind]
        action = _close_line(d, n)
        if isinstance(d, str):
            body, sent = _shrink_core(d, sent)
            out.append(action + "\n" + body if body else action)
        elif isinstance(d, dict):
            item = dict(d)
            for fld in ("do", "note", "text"):
                if isinstance(item.get(fld), str):
                    item[fld], sent = _shrink_core(item[fld], sent)
            item["close"] = action
            out.append(item)
        else:
            out.append(action)
    return out, counts, sent, resp_like.get("summary_due")


def _evs(text):
    return re.findall(r"remember_\d+|grokexp_[0-9a-f]+", text or "")


def note_closed(db, user, trigger_id, kind):
    """Record cube_nothing / vote_nothing for one trigger (an L1 ev id). Ids only."""
    if not db or not trigger_id or kind not in ("cube", "vote"):
        return
    try:
        c = _db(db)
        try:
            c.execute(
                "insert or replace into tp_closed(user_key, trigger_id, kind, t) values(?,?,?,?)",
                (_user_key(user), str(trigger_id)[:80], kind, _now()),
            )
            c.commit()
        finally:
            c.close()
    except Exception:
        return


def closed_map(db, user):
    out = {}
    if not db:
        return out
    try:
        c = _db(db)
        try:
            for trig, kind in c.execute("select trigger_id, kind from tp_closed where user_key=?", (_user_key(user),)):
                out[(trig, kind)] = True
        finally:
            c.close()
    except Exception:
        return {}
    return out


def judge_keep_direct(evidence, query, missing=""):
    """A direct overlap in the top 5 stays selected even if the model says there is no event."""
    try:
        from app.turn_context import on_topic
    except Exception:
        return evidence, missing
    changed = False
    for item in list(evidence or [])[:5]:
        if not isinstance(item, dict) or item.get("selected"):
            continue
        if on_topic(query or "", item.get("text") or ""):
            item["selected"] = True
            item["why"] = "direct match"
            changed = True
    if changed and re.search(r"нет события|no event", str(missing or ""), re.I):
        missing = ""
    return evidence, missing


def looks_done_hint(board, commits):
    """Optional. Match a todo item id, or a title slice such as 'T73 v2', to local commit subjects.

    Does not close anything. Empty when nothing matches.
    """
    hits = []
    for item in board or []:
        if not isinstance(item, dict):
            continue
        status = str(item.get("status") or "todo").strip().lower()
        if status not in ("todo", ""):
            continue
        iid = str(item.get("id") or "").strip()
        title = str(item.get("title") or "")
        created = _epoch(item.get("created_at"))
        if created is None:
            continue
        hashes = []
        for c in commits or []:
            sub = str(c.get("subject") or "")
            h = str(c.get("hash") or "")
            ts = _epoch(c.get("ts") if c.get("ts") is not None else c.get("time"))
            if not h or not sub or ts is None or not (created < ts):
                continue
            if iid and iid in sub:
                hashes.append(h)
                continue
            if _title_hit(title, sub):
                hashes.append(h)
        if hashes:
            label = iid or title[:24]
            hits.append("%s (%s)" % (label, ", ".join(hashes[:3])))
    if not hits:
        return ""
    return "looks done, close? " + "; ".join(hits[:3])


def _epoch(v):
    """Unix seconds. Missing or unreadable is None, and that commit or item does not hint."""
    if v is None or isinstance(v, bool):
        return None
    if isinstance(v, (int, float)):
        return float(v)
    s = str(v).strip()
    if not s:
        return None
    if re.fullmatch(r"\d+", s):
        return float(s)
    try:
        from datetime import datetime, timezone
        dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.timestamp()
    except Exception:
        return None


def _title_hit(title, subject):
    sub = subject.lower()
    for m in re.finditer(r"T\d+\s*v\d+", title or "", re.I):
        if m.group(0).lower() in sub:
            return True
    for m in re.finditer(r"\bT\d+\b", title or ""):
        if re.search(r"\b%s\b" % re.escape(m.group(0)), subject):
            return True
    return False


_COMMITS = None


def local_commits(root="/root/skv-core", limit=40):
    """Read git log only when .git exists. Cached. Never raises. Does not invent hashes."""
    global _COMMITS
    if _COMMITS is not None:
        return _COMMITS
    _COMMITS = []
    try:
        if not os.path.isdir(os.path.join(root, ".git")):
            return _COMMITS
        import subprocess
        p = subprocess.run(
            ["git", "-C", root, "log", "-n", str(int(limit)), "--pretty=%h%x09%ct%x09%s"],
            capture_output=True, text=True, timeout=3,
        )
        if p.returncode != 0:
            return _COMMITS
        for line in (p.stdout or "").splitlines():
            h, ts, sub = (line.split("\t", 2) + ["", ""])[:3]
            if re.fullmatch(r"[0-9a-f]{7,40}", h or "") and re.fullmatch(r"\d+", ts or ""):
                _COMMITS.append({"hash": h, "subject": sub, "ts": int(ts)})
    except Exception:
        return _COMMITS
    return _COMMITS


_STEP_URGENCY = {
    "sensitive": 110,
    "l1": 100,
    "l2": 90,
    "profile": 80,
    "unsealed": 75,
    "profile_fact": 72,
    "missed": 70,
    "critical": 65,
    "cube": 60,
    "vote": 50,
    "search_as": 35,
    "draft_summary": 30,
}
_OVERDUE_RULE_RE = re.compile(
    r"(?i)^overdue\s+duty\s+(l1|l2|profile|cube|vote|sensitive|critical)\b(?:\s*\(reminded\s+(\d+)\s+times\))?"
)
_HANG_PATTERNS = (
    re.compile(r"(?i)\breminded\s+(\d+)\s+times\b"),
    re.compile(r"(?i)\bturns\s+hanging:\s*(\d+)\b"),
    re.compile(r"(?i)\bhanging\s+(\d+)\s+turns?\b"),
    re.compile(r"(?i)(\d+)\s+rate\s+reminders\s+were\s+ignored\b"),
    re.compile(r"(?i)висит\s+(\d+)\s+ход"),
)


def _step_duty_kind(duty):
    if isinstance(duty, dict):
        did = str(duty.get("id") or "").strip().lower()
        dkind = str(duty.get("kind") or "").strip().lower()
        if did in ("duty_rules", "duties_more"):
            return "other"
        if did == "unsealed_gap" or dkind == "unsealed_gap":
            return "unsealed"
        if did in ("l1_overdue", "summary_due"):
            return "l1"
        if did == "l2_overdue":
            return "l2"
        if did == "profile_fact":
            return "profile_fact"
        if dkind.startswith("profile_") or did.startswith("pd_"):
            return "profile"
        if str(duty.get("source") or "").strip().lower() == "rate":
            return "vote"
        if did == "missed_turns" or dkind == "missed_turns":
            return "missed"
        if did == "cube_harvest" or dkind == "cube_harvest" or "cube_harvest" in duty:
            return "cube"
        text = " ".join(str(duty.get(k) or "") for k in ("id", "kind", "do", "note", "close", "text"))
    elif isinstance(duty, str):
        text = duty
    else:
        return "other"
    s = text.strip()
    if not s:
        return "other"
    m = _OVERDUE_RULE_RE.match(s)
    if m:
        return m.group(1).lower()
    low = s.lower()
    if low.startswith("rule ") or low.startswith("duty_rules_unchanged") or "cube nudge:" in low:
        return "other"
    if "unsealed_gap" in low or "without seal: send recap" in low or low.startswith("unsealed:"):
        return "unsealed"
    if "search_as_missing" in low:
        return "search_as"
    if "draft_summary_missing" in low:
        return "draft_summary"
    if any(x in low for x in ("vote_nothing", "cube_vote", "rate reminders", "проголосуй")) or low.startswith("vote:"):
        return "vote"
    if any(x in low for x in ("cube_harvest", "cube duty", "task cube", "cube_nothing", "author cube core")) or low.startswith(("куб:", "cube:")):
        return "cube"
    if any(x in low for x in ("profile_candidate", "profile_conflict", "profile_unconfirmed", "open profile duties")) or low.startswith("profile:"):
        return "profile"
    if "profile_fact" in low:
        return "profile_fact"
    if "l2" in low and any(x in low for x in ("l2_summary", "l2_action", "l2_ok", "l2 due", "l2 is due", "l2 overdue", "l2:")):
        return "l2"
    if "l1" in low or "summary" in low:
        return "l1"
    if "missed" in low:
        return "missed"
    return "other"


def _canon_kind(raw_kind):
    return "profile" if raw_kind == "profile_fact" else raw_kind


def _rule_overdue_counts(resp):
    counts = {}
    for d in (resp.get("duties") or []) if isinstance(resp, dict) else []:
        items = (d.get("rules") or []) if (isinstance(d, dict) and d.get("id") == "duty_rules") else ([d] if isinstance(d, str) else [])
        for r in items:
            if not isinstance(r, str):
                continue
            m = _OVERDUE_RULE_RE.match(r.strip())
            if m and m.group(2):
                k = m.group(1).lower()
                counts[k] = max(int(counts.get(k) or 0), int(m.group(2)))
    return counts


def _hang_turns(kind, item, open_counts=None, nag_counts=None, rule_counts=None):
    vals = [1]
    for mapping in (open_counts, nag_counts, rule_counts):
        if isinstance(mapping, dict) and mapping.get(kind):
            try:
                vals.append(int(mapping[kind]))
            except (TypeError, ValueError):
                pass
    if isinstance(item, dict):
        for fld in ("turns_hanging", "hanging", "age", "ignored"):
            if item.get(fld) is not None:
                try:
                    vals.append(int(item[fld]))
                except (TypeError, ValueError):
                    pass
        if kind == "vote" and str(item.get("source") or "").lower() == "rate" and item.get("n"):
            try:
                vals.append(int(item["n"]))
            except (TypeError, ValueError):
                pass
        text = " ".join(str(item.get(k) or "") for k in ("do", "close", "note", "text", "overdue"))
    elif isinstance(item, str):
        text = item
    else:
        text = ""
    if text:
        for pat in _HANG_PATTERNS:
            for m in pat.finditer(text):
                try:
                    vals.append(int(m.group(1)))
                except (TypeError, ValueError):
                    pass
    return max(1, max(vals))


def _is_overdue_item(kind, raw_kind, item, hang, resp, rule_counts):
    if rule_counts.get(kind):
        return True
    if isinstance(item, dict):
        if item.get("overdue") or item.get("id") in ("l1_overdue", "l2_overdue"):
            return True
        blob = " ".join(str(item.get(k) or "") for k in ("do", "close", "text")).lower()
    else:
        blob = str(item or "").lower()
    if "overdue" in blob or "error: pending_" in blob:
        return True
    if kind == "l1":
        sd = resp.get("summary_due") if isinstance(resp, dict) else None
        try:
            if isinstance(sd, dict) and int(sd.get("l1_pending") or 0) >= 20:
                return True
        except (TypeError, ValueError):
            pass
    return raw_kind != "profile_fact" and hang >= 3


def _collect_step_duties(resp, closed_duty=None):
    closed = dict(closed_duty or {})
    if not isinstance(resp, dict):
        return []
    if resp.get("l1_closed") or resp.get("l1_auto") or resp.get("l1_snoozed"):
        closed["l1"] = True
    if resp.get("l2_closed") or resp.get("l2_auto") or resp.get("l2_snoozed"):
        closed["l2"] = True
    flat = []
    for d in resp.get("duties") or []:
        if isinstance(d, list):
            flat.extend(d)
        else:
            flat.append(d)
    candidates = []
    seen_pd = set()
    for d in flat:
        if isinstance(d, dict) and d.get("id") == "duty_rules":
            for r in d.get("rules") or []:
                if isinstance(r, str) and _OVERDUE_RULE_RE.match(r.strip()):
                    rk = _step_duty_kind(r)
                    ck = _canon_kind(rk)
                    if rk != "other" and not closed.get(ck):
                        candidates.append((ck, rk, r))
            continue
        rk = _step_duty_kind(d)
        if rk == "other":
            continue
        ck = _canon_kind(rk)
        if closed.get(ck):
            continue
        if isinstance(d, dict) and d.get("id"):
            seen_pd.add(str(d.get("id")))
        candidates.append((ck, rk, d))
    for pd in resp.get("profile_duties") or []:
        if not isinstance(pd, dict):
            continue
        did = str(pd.get("id") or "")
        if did and did in seen_pd:
            continue
        if not closed.get("profile"):
            candidates.append(("profile", "profile", pd))
    sd = resp.get("summary_due")
    if isinstance(sd, dict):
        if (sd.get("l1") or sd.get("l1_pending")) and not closed.get("l1"):
            candidates.append(("l1", "l1", sd))
        if (sd.get("l2") or sd.get("l2_pending")) and not closed.get("l2"):
            candidates.append(("l2", "l2", sd))
    built = resp.get("summary_build")
    if isinstance(built, dict) and not built.get("ok"):
        lvl = 2 if int(built.get("level") or 1) == 2 else 1
        bk = "l2" if lvl == 2 else "l1"
        if not closed.get(bk):
            candidates.append((bk, bk, built))
    return candidates


def _step_close_action(kind, raw_kind, item, hang, resp):
    from app.t89_rules import summary_ready_call
    tag = "(hanging %d %s)" % (hang, "turn" if hang == 1 else "turns")
    sd = resp.get("summary_due") if isinstance(resp, dict) else None
    built = resp.get("summary_build") if isinstance(resp, dict) else None
    if kind == "l1":
        if isinstance(built, dict) and int(built.get("level") or 1) == 1 and built.get("ready_call"):
            ready = built["ready_call"]
        else:
            ids = ""
            where = "summary_build.source_event_ids"
            if isinstance(sd, dict) and (sd.get("l1_source_event_ids") or sd.get("source_event_ids")):
                ids = sd.get("l1_source_event_ids") or sd.get("source_event_ids") or ""
                if sd.get("l1_source_event_ids"):
                    where = "summary_due.l1_source_event_ids"
            elif isinstance(item, dict) and item.get("source_event_ids"):
                ids = item.get("source_event_ids") or ""
            ready = summary_ready_call(1, ids, where=where)
        return "close duty l1: %s %s" % (ready, tag)
    if kind == "l2":
        manual_failed2 = (
            isinstance(built, dict)
            and int(built.get("level") or 1) == 2
            and not built.get("ok")
            and "draft" not in (built.get("missing") or [])
        )
        if manual_failed2 and built.get("ready_call"):
            return 'close duty l2: %s with profile_review={"ops":[...]} %s' % (built["ready_call"], tag)
        if isinstance(resp, dict) and resp.get("l2_draft"):
            return (
                'close duty l2: call turn(l2_edit="<your headlines>", '
                'profile_review={"no_changes":true,"reason":"<>=20 chars>"}) %s' % tag
            )
        src_ref = "see summary_due.l1_source_event_ids" if (isinstance(sd, dict) and sd.get("l1_source_event_ids")) else "<ev ids>"
        return (
            'close duty l2: call turn(l2_summary="<headlines + open items>", source_event_ids=%s, '
            'profile_review={"ops":[...]}) %s' % (src_ref, tag)
        )
    if kind == "profile":
        if isinstance(item, dict):
            pkind = str(item.get("kind") or "").strip().lower()
            did = str(item.get("id") or "").strip()
            ev = str(item.get("event_id") or "this").strip() or "this"
            pids = item.get("ids") or []
            pid0 = str(pids[0]) if (isinstance(pids, list) and pids) else "prof:<id>"
            if raw_kind == "profile_fact" or did == "profile_fact":
                return (
                    'close duty profile: call turn(profile=[{"op":"add","kind":"rule","text":"<rule>",'
                    '"scope":"global","ev":["this"]}]) or profile_fact="no" %s' % tag
                )
            if pkind == "profile_conflict":
                extra = ',"duty_id":"%s"' % did if did else ""
                return (
                    'close duty profile: call turn(profile=[{"op":"supersede","id":"%s","kind":"rule",'
                    '"text":"<rule>","scope":"global","ev":["this"]%s}]) %s' % (pid0, extra, tag)
                )
            if pkind == "profile_unconfirmed":
                extra = ',"duty_id":"%s"' % did if did else ""
                return (
                    'close duty profile: call turn(profile=[{"op":"confirm","id":"%s"%s}]) '
                    'or profile=[{"op":"retract","id":"%s","reason":">=5 chars"%s}] %s'
                    % (pid0, extra, pid0, extra, tag)
                )
            if pkind == "profile_candidate" or did.startswith("pd_"):
                return (
                    'close duty profile: call turn(profile=[{"op":"add","kind":"rule","text":"<rule>",'
                    '"scope":"global","ev":["%s"]}]) or op="dismiss" with duty_id="%s" %s'
                    % (ev, did or "<duty_id>", tag)
                )
        return (
            'close duty profile: call turn(profile=[{"op":"add","kind":"rule","text":"<rule>","scope":"global",'
            '"ev":["this"]}]) or turn(duty="rule_profile", duty_reason="<why>") %s' % tag
        )
    if kind == "unsealed":
        ref = "<ref>"
        if isinstance(item, dict) and item.get("refs"):
            r0 = item["refs"][0] if isinstance(item["refs"], list) else item["refs"]
            ref = str(r0).split(" (", 1)[0].strip()[:32] or "<ref>"
        return (
            'close duty unsealed: call turn(recap=[{"ref":"%s","user":"<msg>","answer":"<sent reply>"}]) '
            'or turn(duty="unsealed_gap_nothing", duty_reason="<why>") %s' % (ref, tag)
        )
    if kind == "missed":
        ref = "<ref>"
        if isinstance(item, dict) and item.get("refs"):
            ref = str(item.get("refs")).split(",")[0].strip()[:32] or "<ref>"
        return 'close duty missed: call turn(recap=[{"ref":"%s","user":"<msg>","answer":"<reply>"}], msg_ref="tNNNu") %s' % (
            ref, tag
        )
    if kind == "sensitive":
        return 'close duty sensitive: call turn(sensitive="<exact secret>|...") or turn(duty="rule_sensitive", duty_reason="<why>") %s' % tag
    if kind == "critical":
        return 'close duty critical: call turn(critical="<lasting fact>") or turn(duty="rule_critical", duty_reason="<why>") %s' % tag
    if kind == "cube":
        b = _blob(item).lower()
        if "cube_harvest" in b or (isinstance(item, dict) and "cube_harvest" in item):
            return 'close duty cube: call cube_create(...) or turn(duty="cube_harvest", duty_reason="nothing: <why>") or duty="cube_nothing" %s' % tag
        return 'close duty cube: call cube_create(...) or turn(duty="cube_nothing", duty_reason="<why>") %s' % tag
    if kind == "vote":
        m = _CUBE_ID.search(_blob(item))
        cid = m.group(0) if m else "<cube_id>"
        return 'close duty vote: call cube_vote(cube_id="%s", vote=1) or turn(duty="vote_nothing", duty_reason="<why>") %s' % (
            cid, tag
        )
    if kind == "search_as":
        return 'close duty search_as: call turn(search_as="<3-8 word meaning>") or turn(search_as="-") %s' % tag
    if kind == "draft_summary":
        return 'close duty draft_summary: call turn(draft_summary="<5-8 words: action and outcome>") %s' % tag
    return "close duty %s: %s %s" % (kind, _close_line(item, hang), tag)


def _clean_step_line(line, sensitive=None):
    out = " ".join(str(line or "").splitlines()).strip()
    try:
        from app.secret_scrub import scrub
        sens = sensitive if isinstance(sensitive, (list, tuple)) else ([x.strip() for x in str(sensitive or "").split("|") if x.strip()])
        out = scrub(out, sens)
    except Exception:
        pass
    return out


def next_step_for(resp, message="", closed_duty=None, open_counts=None, nag_counts=None, sensitive=None):
    """Name the single most urgent open duty's concrete close action and hang count.

    kind=other and soft textbook rules never drive the line. Closed duties on
    this turn are skipped. Always one compact line, scrubbed of secrets.
    """
    from app.t89_rules import search_first_line
    candidates = _collect_step_duties(resp, closed_duty=closed_duty)
    if candidates:
        rule_counts = _rule_overdue_counts(resp)
        best = None
        for idx, (ck, rk, item) in enumerate(candidates):
            hang = _hang_turns(ck, item, open_counts=open_counts, nag_counts=nag_counts, rule_counts=rule_counts)
            base = _STEP_URGENCY.get(rk, _STEP_URGENCY.get(ck, 10))
            overdue = 5 if _is_overdue_item(ck, rk, item, hang, resp, rule_counts) else 0
            is_dict = 1 if isinstance(item, dict) else 0
            key = (base + overdue, hang, is_dict, -idx)
            if best is None or key > best[0]:
                best = (key, ck, rk, item, hang)
        _key, ck, rk, item, hang = best
        return _clean_step_line(_step_close_action(ck, rk, item, hang, resp), sensitive=sensitive)
    window = (resp.get("window") if isinstance(resp, dict) else None) or {}
    weak = not (resp.get("facts") if isinstance(resp, dict) else None)
    if window and weak:
        return _clean_step_line("search first with since=%s until=%s" % (window.get("since"), window.get("until")), sensitive=sensitive)
    if weak:
        return _clean_step_line(search_first_line(message), sensitive=sensitive)
    return "answer"


def _asks_past(message):
    return bool(re.search(r"(?i)\b(remember|recall|вчера|yesterday|неделю назад|a week ago|what did we)\b", message or ""))


def window_map(facts, window):
    rows = []
    if not window:
        return rows
    for f in facts or []:
        if not isinstance(f, dict) or not _in_window(f, window):
            continue
        text = str(f.get("fact") or "")
        layer = str(f.get("layer") or "")
        if text.startswith("[l1]") or layer == "l1":
            name = "l1"
        elif text.startswith("[l2]") or layer == "l2":
            name = "l2"
        else:
            continue
        rows.append({"layer": name, "ev": f.get("ev") or "", "time": f.get("time") or "", "text": text[:180]})
    return rows


def _now():
    return datetime.utcnow().timestamp()


def _db(path):
    c = sqlite3.connect(path, timeout=10)
    c.execute(
        "create table if not exists tp_sess("
        "user_key text, session text, desk_h text, dig_h text, lang_h text, prof_h text,"
        "core_sent int, seen_json text, duty_json text, primary key(user_key, session))"
    )
    c.execute(
        "create table if not exists tp_used("
        "user_key text, chain text, turn_key text, fact_id text, t real)"
    )
    c.execute(
        "create table if not exists tp_closed("
        "user_key text, trigger_id text, kind text, t real, primary key(user_key, trigger_id, kind))"
    )
    return c


def _load_sess(db, user, session):
    empty = {"desk_h": "", "dig_h": "", "lang_h": "", "prof_h": "", "core_sent": 0, "seen": [], "duty": {}, "layer_shown": None, "last_at": 0, "empty_recap_step": 0}
    if not db:
        return empty, False
    try:
        c = _db(db)
        try:
            row = c.execute(
                "select desk_h, dig_h, lang_h, prof_h, core_sent, seen_json, duty_json from tp_sess where user_key=? and session=?",
                (_user_key(user), (session or "s")[:80]),
            ).fetchone()
        finally:
            c.close()
    except Exception:
        return empty, False
    if not row:
        return empty, False
    try:
        raw_seen = json.loads(row[5] or "[]")
    except Exception:
        raw_seen = []
    st_res = seen_state(raw_seen)
    if isinstance(st_res, (list, tuple)) and len(st_res) >= 2:
        turn_no, seen_seq = st_res[0], st_res[1]
    else:
        turn_no, seen_seq = 0, []
    seen_ids = [ev for ev, _s in (seen_seq or [])]
    layer_shown = None
    if isinstance(raw_seen, dict) and raw_seen.get("layer_shown") is not None:
        try:
            layer_shown = int(raw_seen.get("layer_shown"))
        except (TypeError, ValueError):
            layer_shown = None
    try:
        duty = json.loads(row[6] or "{}")
    except Exception:
        duty = {}
    return {
        "desk_h": row[0] or "",
        "dig_h": row[1] or "",
        "lang_h": row[2] or "",
        "prof_h": row[3] or "",
        "core_sent": int(row[4] or 0),
        "seen": seen_ids if isinstance(seen_ids, list) else [],
        "seen_seq": seen_seq if isinstance(seen_seq, list) else [],
        "turn": int(turn_no or 0),
        "duty": duty if isinstance(duty, dict) else {},
        "layer_shown": layer_shown,
        "last_at": float((raw_seen or {}).get("last_at") or 0) if isinstance(raw_seen, dict) else 0,
        "empty_recap_step": int((raw_seen or {}).get("empty_recap_step") or 0) if isinstance(raw_seen, dict) else 0,
    }, True


def seen_state(blob):
    """(turn, [(ev, turn_seen)]) from the stored seen_json.

    v2 is {"v": 2, "turn": N, "ids": [[ev, n], ...]}. A legacy flat list keeps only its last
    _SEEN_CAP ids, stamped turn 0, so they expire after _SEEN_TTL turns.
    """
    if isinstance(blob, dict):
        try:
            turn_no = int(blob.get("turn") or 0)
        except (TypeError, ValueError):
            turn_no = 0
        pairs = []
        for item in blob.get("ids") or []:
            if isinstance(item, (list, tuple)) and len(item) >= 2 and item[0]:
                try:
                    pairs.append((str(item[0]), int(item[1])))
                except (TypeError, ValueError):
                    continue
        return turn_no, pairs
    if isinstance(blob, list):
        return 0, [(str(x), 0) for x in blob[-_SEEN_CAP:] if x]
    return 0, []


def seen_active(seen_seq, turn_no, ttl=None):
    """Ids still held back on turn turn_no."""
    ttl = _SEEN_TTL if ttl is None else int(ttl)
    return [ev for ev, n in (seen_seq or []) if int(turn_no) - int(n) < ttl]


def seen_update(seen_seq, sent_ids, turn_no, ttl=None):
    """Drop expired pairs, stamp the ids sent now with turn_no. Newest last, capped."""
    ttl = _SEEN_TTL if ttl is None else int(ttl)
    keep = {}
    for ev, n in seen_seq or []:
        if int(turn_no) - int(n) < ttl:
            keep[ev] = max(int(n), keep.get(ev, -10 ** 9))
    for ev in sent_ids or []:
        if ev:
            keep.pop(str(ev), None)
            keep[str(ev)] = int(turn_no)
    pairs = sorted(keep.items(), key=lambda kv: kv[1])
    return pairs[-_SEEN_KEEP:]


def _seen_blob(st):
    if "seen_seq" in st:
        blob = {"v": 2, "turn": int(st.get("turn") or 0),
                "ids": [[ev, n] for ev, n in (st.get("seen_seq") or [])][-_SEEN_KEEP:]}
        if st.get("layer_shown") is not None:
            blob["layer_shown"] = int(st.get("layer_shown") or 0)
        if st.get("last_at"):
            blob["last_at"] = float(st.get("last_at") or 0)
        if st.get("empty_recap_step"):
            blob["empty_recap_step"] = 1
        return blob
    return list(st.get("seen") or [])[-_SEEN_CAP:]


def _save_sess(db, user, session, st):
    if not db:
        return
    try:
        c = _db(db)
        try:
            c.execute(
                "insert or replace into tp_sess values(?,?,?,?,?,?,?,?,?)",
                (
                    _user_key(user), (session or "s")[:80],
                    st.get("desk_h") or "", st.get("dig_h") or "", st.get("lang_h") or "", st.get("prof_h") or "",
                    1 if st.get("core_sent") else 0,
                    json.dumps(_seen_blob(st)),
                    json.dumps(st.get("duty") or {}),
                ),
            )
            c.commit()
        finally:
            c.close()
    except Exception:
        return


def store_used_facts(db, user, chain, turn_key, fact_ids):
    """Ids only. No message text."""
    if not db or not fact_ids:
        return
    try:
        c = _db(db)
        try:
            now = _now()
            uk = _user_key(user)
            for fid in fact_ids:
                fid = str(fid).split("::")[-1][:80]
                if not fid:
                    continue
                c.execute(
                    "insert into tp_used(user_key, chain, turn_key, fact_id, t) values(?,?,?,?,?)",
                    (uk, (chain or "")[:40], (turn_key or "")[:80], fid, now),
                )
            c.commit()
        finally:
            c.close()
    except Exception:
        return


def bare_ids(raw):
    """Ids from a string or a list. A string is split on commas, not into characters."""
    return [str(x).split("::")[-1] for x in _parse_ids(raw)]


def _parse_ids(raw):
    if raw is None or raw == "":
        return []
    if isinstance(raw, (list, tuple)):
        return [str(x).strip() for x in raw if str(x).strip()]
    s = str(raw).strip()
    if s.startswith("["):
        try:
            parsed = json.loads(s)
            if isinstance(parsed, list):
                return [str(x).strip() for x in parsed if str(x).strip()]
        except Exception:
            pass
    return [x.strip() for x in re.split(r"[,|\s]+", s) if x.strip()]


def _norm_eid(x):
    s = str(x or "").strip()
    return s.split("::")[-1] if s else ""


def _uniq_ids(raw):
    """Bare ids, prefixes stripped, duplicates collapsed. Never raises."""
    out, seen = [], set()
    try:
        for x in bare_ids(raw):
            if x and x not in seen:
                seen.add(x)
                out.append(x)
    except Exception:
        return []
    return out


def _lookup_event(eid, path):
    """True, False, or None when the file cannot answer. Read-only. Never creates a db."""
    if not eid or not path or not os.path.isfile(path):
        return None
    try:
        c = sqlite3.connect("file:%s?mode=ro" % os.path.abspath(path), uri=True)
        try:
            row = c.execute(
                "SELECT 1 FROM event_metadata WHERE event_id=? OR event_id LIKE ? LIMIT 1",
                (eid, "%::" + eid),
            ).fetchone()
        finally:
            c.close()
        return bool(row)
    except sqlite3.Error:
        return None


def _events_db_for(user, ctx):
    path = str((ctx or {}).get("events_db") or "")
    if path:
        return path
    if not user:
        return ""
    try:
        from app import shelves
        cand = os.path.join(shelves.BASE_DIR, shelves._name(user) + ".db")
        if os.path.isfile(cand):
            return cand
    except Exception:
        return ""
    return ""


def _l1_freeze_load(db, user, session):
    """Event ids frozen when the L1 reminder was sent. Empty if none."""
    if not db:
        return []
    try:
        c = _db(db)
        try:
            c.execute(
                "CREATE TABLE IF NOT EXISTS tp_l1_frozen("
                "user_key TEXT, session TEXT, ids_json TEXT, PRIMARY KEY(user_key, session))"
            )
            row = c.execute(
                "SELECT ids_json FROM tp_l1_frozen WHERE user_key=? AND session=?",
                (_user_key(user), (session or "s")[:80]),
            ).fetchone()
        finally:
            c.close()
    except Exception:
        return []
    if not row or not row[0]:
        return []
    try:
        return _uniq_ids(json.loads(row[0]))
    except Exception:
        return _uniq_ids(row[0])


def _l1_freeze_save(db, user, session, ids):
    if not db:
        return
    try:
        c = _db(db)
        try:
            c.execute(
                "CREATE TABLE IF NOT EXISTS tp_l1_frozen("
                "user_key TEXT, session TEXT, ids_json TEXT, PRIMARY KEY(user_key, session))"
            )
            c.execute(
                "INSERT OR REPLACE INTO tp_l1_frozen VALUES(?,?,?)",
                (_user_key(user), (session or "s")[:80], json.dumps(_uniq_ids(ids))),
            )
            c.commit()
        finally:
            c.close()
    except Exception:
        return


def resolve_l1_ids(agent_raw, shown_raw, stored_raw, auto_raw, events_path=""):
    """Ids for one L1 check.

    agent_raw may be a JSON list or a comma/space/newline string, with or
    without a user:: prefix. Duplicates collapse. The frozen reminder list
    is used when the agent sends nothing. This turn's own event is covered
    even when the agent could not know it yet. An id that is not in that
    window and not in the event file is reported and ignored.
    """
    agent = _uniq_ids(agent_raw)
    shown = _uniq_ids(shown_raw)
    stored = _uniq_ids(stored_raw)
    auto = _uniq_ids(auto_raw)
    basis = stored or shown
    known = set(basis) | set(auto)
    unknown = []
    for eid in agent:
        if eid in known:
            continue
        found = _lookup_event(eid, events_path) if events_path else None
        if found is False:
            unknown.append(eid)
    skip = set(unknown)
    from_frozen = [x for x in basis if x not in skip]
    from_agent = [x for x in agent if x not in skip]
    from_recap = [x for x in auto if x not in skip]
    used, seen = [], set()
    for eid in from_frozen + from_agent + from_recap:
        if eid not in seen:
            seen.add(eid)
            used.append(eid)
    if from_frozen:
        required = list(from_frozen)
    elif from_agent:
        required = list(from_agent)
    else:
        required = list(from_recap)
    return {
        "used": used,
        "required": required,
        "from_frozen": from_frozen,
        "from_agent": from_agent,
        "from_recap": from_recap,
        "unknown": unknown,
    }


def l1_cover_decision(summary_text, named_rowids, head_rowid, same_turn_rowids):
    """Whether this L1 moves the watermark to the current head.

    A valid summary covers the just-stored event and earlier rows in this
    turn (recap included), not only the ids the agent managed to paste.
    An empty summary, or one with no named row and no same-turn row, does
    not move the watermark and says why.
    """
    text = " ".join(str(summary_text or "").split())
    named = []
    for x in named_rowids or []:
        try:
            named.append(int(x))
        except (TypeError, ValueError):
            continue
    same = []
    for x in same_turn_rowids or []:
        try:
            n = int(x)
        except (TypeError, ValueError):
            continue
        if n:
            same.append(n)
    try:
        head = int(head_rowid or 0)
    except (TypeError, ValueError):
        head = 0
    if not text:
        return {"ok": False, "to_rowid": None, "from_rowid": None, "error": "l1_summary is empty"}
    if not named and not same:
        return {"ok": False, "to_rowid": None, "from_rowid": None, "error": "l1_summary was not tied to a stored event"}
    if not head:
        return {"ok": False, "to_rowid": None, "from_rowid": None, "error": "l1_summary was not tied to a stored event"}
    return {"ok": True, "to_rowid": head, "from_rowid": min(named) if named else min(same), "error": ""}


def load_frozen_ids(db, user, session):
    """Frozen reminder ids. An empty path returns nothing and does not open a default db."""
    if not db:
        return []
    return _l1_freeze_load(db, user, session)


def pack_db_for_server():
    """Server-only pack path. Unit tests pass an explicit path instead of calling this."""
    env = (os.environ.get("SKV_TURN_PACK_DB") or "").strip()
    if env:
        return env
    parent = os.path.dirname(_DEFAULT_DB)
    if parent and os.path.isdir(parent):
        return _DEFAULT_DB
    return ""


def l1_cover_rowids(conn, explicit_ids, user_id, frozen_ids):
    """Rowids for an L1 cover.

    A non-empty explicit id list is used as given. Zero resolved rows stay empty.
    An empty explicit list uses the frozen set, then the uncovered window.
    """
    def rows_for(ids):
        norm = []
        for raw in ids or []:
            s = str(raw or "").strip()
            if not s:
                continue
            if "::" not in s and user_id:
                s = str(user_id) + "::" + s.replace("ev:", "")
            norm.append(s)
        if not norm:
            return []
        q = "SELECT rowid FROM event_metadata WHERE event_id IN (%s)" % ",".join("?" * len(norm))
        return [r[0] for r in conn.execute(q, norm).fetchall()]

    if isinstance(explicit_ids, str):
        explicit = [x.strip() for x in explicit_ids.replace(",", " ").split() if x.strip()]
    else:
        explicit = [str(x).strip() for x in (explicit_ids or []) if str(x or "").strip()]
    if explicit:
        return rows_for(explicit)
    if isinstance(frozen_ids, str):
        frozen = [x.strip() for x in frozen_ids.replace(",", " ").split() if x.strip()]
    else:
        frozen = [str(x).strip() for x in (frozen_ids or []) if str(x or "").strip()]
    found = rows_for(frozen) if frozen else []
    if found:
        return found
    try:
        to = conn.execute("SELECT MAX(to_rowid) FROM summary_l1").fetchone()
        watermark = int(to[0] or 0) if to else 0
    except Exception:
        watermark = 0
    return [r[0] for r in conn.execute(
        "SELECT rowid FROM event_metadata WHERE rowid>? ORDER BY rowid", (watermark,)
    ).fetchall()]


def apply_l1_cover(conn, summary_text, named_rowids, same_turn_rowids, session_id, head=None):
    """Write summary_l1.to_rowid on conn when the summary covers this head. No /data/skv path."""
    if head is None:
        row = conn.execute("SELECT MAX(rowid) FROM event_metadata").fetchone()
        head = row[0] if row and row[0] else 0
    decision = l1_cover_decision(summary_text, named_rowids, head, same_turn_rowids)
    if decision.get("ok") and session_id:
        conn.execute(
            "UPDATE summary_l1 SET from_rowid=?, to_rowid=? WHERE session_id=?",
            (decision["from_rowid"], decision["to_rowid"], session_id),
        )
    return decision


def seal_first(obj):
    """Compact turn JSON keeps seal as the first key. Other objects stay as they are."""
    if not isinstance(obj, dict) or obj.get("compact") is not True or "seal" not in obj:
        return obj
    if next(iter(obj), None) == "seal":
        return obj
    return {"seal": obj.get("seal"), **{k: v for k, v in obj.items() if k != "seal"}}


def copy_l1_error(resp, saved):
    """A rejected L1 or L2 stays visible on the turn reply."""
    if isinstance(resp, dict) and isinstance(saved, dict):
        if saved.get("l1_error"):
            resp["l1_error"] = saved["l1_error"]
        if saved.get("l2_error") and not resp.get("l2_error"):
            resp["l2_error"] = saved["l2_error"]
    return resp


def covered_with_recap(param_ids, recap_ids):
    """Union of ids the agent passed and this turn's recap ids.

    'user::ev' and bare 'ev' are the same id. Never raises.
    """
    try:
        out, seen = [], set()
        for raw in list(param_ids or []) + list(recap_ids or []):
            n = _norm_eid(raw)
            if n and n not in seen:
                seen.add(n)
                out.append(n)
        return out
    except Exception:
        try:
            return [str(x) for x in (param_ids or []) if str(x).strip()]
        except Exception:
            return []


def l1_ids_without_recap(raw, recap_ids):
    """Drop current-turn recap ids from an L1 source list. Never raises.

    A string stays a comma string. A list stays a list of bare ids.
    """
    try:
        ban = {_norm_eid(x) for x in (recap_ids or []) if _norm_eid(x)}
        kept = []
        for x in _parse_ids(raw):
            n = _norm_eid(x)
            if n and n not in ban:
                kept.append(n)
        if isinstance(raw, (list, tuple)):
            return kept
        return ",".join(kept)
    except Exception:
        return raw if raw is not None else ""


def _recap_ids_now(resp=None):
    """This turn's recap event ids: contextvar first, then the response field."""
    ids = []
    try:
        from app.rest_turn import current_recap_event_ids
        ids.extend(current_recap_event_ids() or [])
    except Exception:
        pass
    try:
        if isinstance(resp, dict) and resp.get("recap_event_ids"):
            ids.extend(_parse_ids(resp.get("recap_event_ids")))
    except Exception:
        pass
    return covered_with_recap([], ids)


def _exclude_current_recap(resp):
    """Remove this turn's recap ids from L1 required source lists. Never raises."""
    try:
        recap = _recap_ids_now(resp)
        if not recap or not isinstance(resp, dict):
            return recap
        due = resp.get("summary_due")
        if isinstance(due, dict) and due.get("l1_source_event_ids"):
            due = dict(due)
            due["l1_source_event_ids"] = l1_ids_without_recap(due.get("l1_source_event_ids"), recap)
            resp["summary_due"] = due
        duties = resp.get("duties")
        if isinstance(duties, list):
            changed = False
            new_d = []
            for d in duties:
                if isinstance(d, dict) and d.get("id") == "l1_overdue" and d.get("source_event_ids"):
                    d = dict(d)
                    d["source_event_ids"] = l1_ids_without_recap(d.get("source_event_ids"), recap)
                    changed = True
                new_d.append(d)
            if changed:
                resp["duties"] = new_d
        return recap
    except Exception:
        return []


def _gate(resp, key, stored, force):
    val = resp.get(key)
    if val in (None, "", [], {}):
        return stored or ""
    h = _hash(val)
    if not force and stored and h == stored:
        resp.pop(key, None)
        return stored
    return h


def apply_desk(resp, stored_hash, first, compressed):
    lines = list(DESK_LINES)
    h = _hash(lines)
    if first or compressed or not stored_hash:
        resp["desk"] = lines
        resp.pop("desk_delta", None)
        return h
    if h == stored_hash:
        resp.pop("desk", None)
        resp.pop("desk_delta", None)
        return h
    resp.pop("desk", None)
    resp["desk_delta"] = lines
    resp["desk_version"] = h
    return h


def recent_session_ids(user, session, n=_SESSION_TAIL):
    """Last n event ids of this session. Read-only. Empty if the shelf is missing. Never creates a db."""
    if not user or not session:
        return []
    try:
        from app import shelves
        path = os.path.join(shelves.BASE_DIR, shelves._name(user) + ".db")
        if not os.path.isfile(path):
            return []
        c = sqlite3.connect("file:%s?mode=ro" % path, uri=True)
        try:
            cols = {r[1] for r in c.execute("PRAGMA table_info(event_metadata)")}
            if "session_id" not in cols or "event_id" not in cols:
                return []
            rows = c.execute(
                "SELECT event_id FROM event_metadata WHERE session_id=? ORDER BY rowid DESC LIMIT ?",
                (session, int(n)),
            ).fetchall()
        finally:
            c.close()
        return [r[0] for r in rows if r and r[0]]
    except Exception:
        return []


def _spread(rows, n):
    rows = list(rows or [])
    if len(rows) <= n:
        return rows
    if n <= 1:
        return rows[:1]
    if n == 2:
        return [rows[0], rows[-1]]
    mid = rows[len(rows) // 2]
    return [rows[0], mid, rows[-1]]


def _load_window_shelf(user, window):
    """2-3 events plus the L1/L2 that cover them. Never creates an account db."""
    if not user or not window:
        return []
    try:
        from app import shelves
        path = os.path.join(shelves.BASE_DIR, shelves._name(user) + ".db")
        if not os.path.isfile(path):
            return []
        from app.search_window import collect
        bounds = {
            "since": window.get("since"), "until": window.get("until"),
            "since_kind": "date", "until_kind": "date", "window_set": True,
        }
        rows = [r for r in collect(user, bounds, db=path) if (r.get("content") or "").strip()]
        picked = _spread(rows, 3)
        if not picked:
            return []
        facts = []
        conn = sqlite3.connect("file:%s?mode=ro" % path, uri=True)
        try:
            ids = [r["id"] for r in picked]
            qmarks = ",".join("?" * len(ids))
            rids = [r[0] for r in conn.execute(
                "SELECT rowid FROM event_metadata WHERE event_id IN (%s)" % qmarks, ids)]
            l1s, l2s = [], []
            if rids:
                lo, hi = min(rids), max(rids)
                try:
                    l1s = conn.execute(
                        "SELECT session_id, topic, summary_text FROM summary_l1 "
                        "WHERE to_rowid >= ? AND from_rowid <= ? LIMIT 2",
                        (lo, hi),
                    ).fetchall()
                except Exception:
                    l1s = []
                try:
                    l2s = conn.execute(
                        "SELECT id, text FROM summary_l2_blocks "
                        "WHERE to_rowid >= ? AND from_rowid <= ? AND source != 'legacy_summary_l2' LIMIT 2",
                        (lo, hi),
                    ).fetchall()
                except Exception:
                    l2s = []
        finally:
            conn.close()
        stamp = str(picked[0].get("date") or "")[:16]
        for sess, topic, text in l1s:
            body = ("%s: %s" % (topic or "", text or "")).strip(": ").strip()
            if body:
                facts.append({
                    "ev": "l1:%s" % (sess or "win"), "time": stamp,
                    "fact": "[l1] " + body[:400], "layer": "l1",
                })
        for lid, text in l2s:
            if text:
                facts.append({
                    "ev": "l2:%s" % lid, "time": stamp,
                    "fact": "[l2] " + str(text)[:400], "layer": "l2",
                })
        for r in picked:
            facts.append({
                "ev": str(r.get("id") or "").split("::")[-1],
                "time": str(r.get("date") or "")[:16],
                "fact": str(r.get("content") or "")[:400],
                "layer": "event",
            })
        return [f for f in facts if f.get("ev") and f.get("fact")]
    except Exception:
        return []


def _window_pack(ctx, user, window):
    if not user or not window:
        return []
    if "window_loader" in (ctx or {}):
        loader = ctx.get("window_loader")
        if not callable(loader):
            return []
        try:
            got = loader(user, window) or []
        except Exception:
            return []
        return [f for f in got if isinstance(f, dict) and not f.get("is_self") and f.get("ev")]
    return _load_window_shelf(user, window)


def mark_lines_from_raw(raw):
    """>>> and CRITICAL lines from an event body. The search fact has those lines removed."""
    lines = []
    for ln in str(raw or "").splitlines():
        s = ln.strip()
        if s.startswith(">>>") or s.startswith("CRITICAL:"):
            lines.append(s[:2000])
        if len(lines) >= 20:
            break
    return "\n".join(lines)


def _raw_mark_text(user, event_ids, events_db=""):
    ids = []
    for ev in event_ids or []:
        sid = str(ev or "").split("::")[-1].strip()
        if sid.startswith("remember_") or sid.startswith("critical_"):
            ids.append(sid)
    ids = list(dict.fromkeys(ids))[:40]
    if (not user and not events_db) or not ids:
        return ""
    try:
        path = str(events_db or "").strip()
        if not path and user:
            from app.memory_v2 import db_path
            path = db_path(user)
        if not path or not os.path.isfile(path):
            return ""
        c = sqlite3.connect("file:%s?mode=ro" % path, uri=True, timeout=3)
        try:
            lines = []
            owner = str(user or "")
            for sid in ids:
                row = c.execute(
                    "SELECT raw_dialogue FROM event_metadata WHERE event_id=? OR event_id=? LIMIT 1",
                    (sid, owner + "::" + sid),
                ).fetchone()
                if row and row[0]:
                    lines.append(mark_lines_from_raw(row[0]))
            return "\n".join(x for x in lines if x)
        finally:
            c.close()
    except Exception:
        return ""


def finish(resp, ctx=None):
    """Apply the pack to a turn dict. Never raises. Returns the same dict."""
    try:
        return _finish(resp, ctx or {})
    except Exception:
        return resp


def _finish(resp, ctx):
    topic_query = str((ctx or {}).get("topic_query") or "")
    if isinstance(resp, dict):
        topic_query = str(resp.pop("_topic_query", "") or "") or topic_query
    if not isinstance(resp, dict):
        return resp
    if resp.get("status") in (401, 403):
        return resp
    if resp.get("ok") is False and "facts" not in resp and "verdict" not in resp and "mode" not in resp:
        return resp
    if not any(k in resp for k in ("facts", "verdict", "mode", "duties", "desk")):
        return resp
    user = ctx.get("user") or ""
    session = ctx.get("session") or "s"
    message = ctx.get("message") or ""
    if "db" in ctx:
        db = ctx.get("db") or ""
    elif os.path.isdir(os.path.dirname(_DEFAULT_DB)):
        db = os.environ.get("SKV_TURN_PACK_DB") or _DEFAULT_DB
    else:
        db = ""
    compressed = bool(ctx.get("compressed"))
    compressed_at = str(ctx.get("compressed_at") or "")
    today = ctx.get("today")
    st, existed = _load_sess(db, user, session)
    first = not existed
    penalize_ids = []
    if ctx.get("fresh_off"):
        recent_ids = []
    elif "own_fresh_ids" in ctx:
        # 17d is a score penalty, not a hard drop. Other actors are not in this set.
        penalize_ids = list(ctx.get("own_fresh_ids") or [])
        recent_ids = []
    elif "recent_ids" in ctx:
        recent_ids = ctx.get("recent_ids") or []
    elif compressed or compressed_at:
        recent_ids = []
    else:
        recent_ids = recent_session_ids(user, session)
    turn_no = int(st.get("turn") or 0) + 1
    seen_seq = list(st.get("seen_seq") or [])
    if "seen_fact_ids" in ctx:
        seen = ctx.get("seen_fact_ids") or []
        seen_seq = [(str(x), turn_no) for x in seen if x]
    elif compressed or compressed_at:
        seen = []
    else:
        seen = seen_active(seen_seq, turn_no)
    search_as = ctx.get("search_as") or ""
    if not search_as:
        try:
            from app.turn_context import current_plan
            search_as = (current_plan() or {}).get("search_as") or ""
        except Exception:
            search_as = ""
    try:
        if (os.environ.get("SKV_STABLE_FACTS") or "").strip().lower() in ("1", "on", "true", "yes"):
            from app.stable_facts import attach_facts
            resp["facts"] = attach_facts(resp.get("facts") or [], message, search_as, user)
    except Exception:
        pass
    seen_dropped = []
    facts = select_facts(
        resp.get("facts") or [],
        message=message,
        recent_ids=recent_ids,
        seen_fact_ids=seen,
        compressed=compressed,
        compressed_at=compressed_at,
        today=today,
        topic_query=topic_query,
        search_as=search_as,
        seen_out=seen_dropped,
        when=ctx.get("when"),
    )
    if not facts and seen_dropped:
        # The packed facts were all shown on recent turns: name them instead of an empty list.
        resp["facts_seen"] = seen_dropped[:3]
    else:
        resp.pop("facts_seen", None)
    records = ctx.get("records")
    criticals = ctx.get("criticals")
    if records and criticals:
        records, placed = nest_critical(records, criticals, ctx.get("rows"))
        resp["records"] = _public_records(records)
        facts = [f for f in facts if str(f.get("ev") or "").split("::")[-1] not in placed]
    window, wsrc = window_for_turn(message, ctx.get("when"), today=today)
    if window and user:
        have = {str(f.get("ev") or "").split("::")[-1] for f in facts if isinstance(f, dict)}
        for extra in _window_pack(ctx, user, window):
            ev = str(extra.get("ev") or "").split("::")[-1]
            if not ev or ev in have or extra.get("is_self"):
                continue
            if not _in_window(extra, window):
                continue
            facts.append(extra)
            have.add(ev)
    if penalize_ids:
        try:
            try:
                from app import turn_diet17 as _d17p
            except ImportError:
                import turn_diet17 as _d17p
            facts = _d17p.penalize_own_fresh(
                facts, penalize_ids, ctx.get("topic_query") or message,
            )
        except Exception:
            pass
    resp["facts"] = facts
    try:
        from app.used_ev import note_delivered, note_used, note_turn_usage
        _ref = str(resp.get("event_id") or ctx.get("session") or "")
        note_delivered(_ref, facts)
        _ans = str(ctx.get("answer") or "")
        if _ans:
            note_used(_ref, _ans, used_fact_ids=ctx.get("used_fact_ids"))
        _hits = None
        _mem = resp.get("memory") if isinstance(resp.get("memory"), dict) else None
        if _mem and _mem.get("hits"):
            _hits = _mem.get("hits")
        elif facts:
            _hits = {}
            for _i, _f in enumerate(facts, 1):
                if isinstance(_f, dict):
                    _ev = str(_f.get("ev") or _f.get("event_id") or "")
                    if _ev:
                        _hits["m%d" % _i] = _ev
        note_turn_usage(str(ctx.get("session") or ""), _ref, ctx.get("used_ids"), _hits)
    except Exception:
        pass
    if window:
        resp["window"] = window
        mapped = window_map(facts, window)
        if mapped:
            resp["window_map"] = mapped
        else:
            resp.pop("window_map", None)
        ev = ""
        for f in facts:
            if _in_window(f, window) and f.get("ev"):
                ev = str(f.get("ev")).split("::")[-1]
                break
        resp["window_hint"] = "open full event %s / memory_search since=%s until=%s" % (
            ev or "<ev>", window["since"], window["until"])
        if wsrc == "guess":
            resp["window_guess"] = True
        else:
            resp.pop("window_guess", None)
    else:
        resp.pop("window", None)
        resp.pop("window_hint", None)
        resp.pop("window_map", None)
        resp.pop("window_guess", None)
    try:
        if _when_on() and wsrc == "guess" and getattr(resolve_window, "last_warning", ""):
            resp["window_warning"] = resolve_window.last_warning
        else:
            resp.pop("window_warning", None)
    except Exception:
        pass
    duty = str(ctx.get("duty") or "").strip().lower()
    reason = str(ctx.get("duty_reason") or "").strip()
    trigger = str(ctx.get("trigger_id") or "")
    if not trigger:
        ids = _parse_ids(ctx.get("source_event_ids"))
        trigger = ids[0] if ids else ""
    if duty == "cube_nothing" and reason and trigger:
        note_closed(db, user, trigger, "cube")
    if duty == "vote_nothing" and trigger:
        note_closed(db, user, trigger, "vote")
    closed = closed_map(db, user)
    if ctx.get("closed"):
        closed.update(ctx["closed"])
    prev_duty_counts = dict(st.get("duty") or {})
    shaped, counts, core_sent, sd = shape_duties(
        resp.get("duties") or [],
        summary_due=resp.get("summary_due"),
        cube_applied=bool(ctx.get("cube_applied")),
        l1_just_saved=bool(ctx.get("l1_just_saved")),
        closed=closed,
        trigger_id=trigger,
        open_counts=prev_duty_counts,
        core_sent=bool(st.get("core_sent")),
    )
    resp["duties"] = shaped
    if sd:
        resp["summary_due"] = sd
    elif "summary_due" in resp and not resp.get("summary_due"):
        resp.pop("summary_due", None)
    collapse_rule_echoes(resp)
    try:
        _exclude_current_recap(resp)
    except Exception:
        pass
    try:
        from app.turn_layer import layers_due, auto_step_one
        auto = auto_step_one(
            st, recap=ctx.get("recap"), first=first, existed=existed,
            now=ctx.get("now"),
        )
        step_one = first or compressed or bool(compressed_at) or auto
        layer_due = layers_due(turn_no, st.get("layer_shown"), step_one=step_one)
    except Exception:
        step_one = first or compressed or bool(compressed_at)
        layer_due = step_one
    force_echo = bool(layer_due)
    if force_echo:
        st["layer_shown"] = turn_no
    st["dig_h"] = _gate(resp, "profile_digest", st.get("dig_h"), force_echo)
    st["lang_h"] = _gate(resp, "search_language_rule", st.get("lang_h"), force_echo)
    st["prof_h"] = _gate(resp, "profile", st.get("prof_h"), force_echo)
    st["desk_h"] = apply_desk(resp, st.get("desk_h"), first, compressed or bool(compressed_at))
    st["core_sent"] = 1 if core_sent else st.get("core_sent")
    sent_ids = [str(f.get("ev")) for f in facts if isinstance(f, dict) and f.get("ev")]
    if compressed or compressed_at:
        seen_seq = []
    st["seen_seq"] = seen_update(seen_seq, sent_ids, turn_no)
    st["turn"] = turn_no
    st["seen"] = [ev for ev, _n in st["seen_seq"]]
    used = _parse_ids(ctx.get("used_fact_ids"))
    if used:
        store_used_facts(db, user, ctx.get("chain") or "", str(resp.get("event_id") or session), used)
    if "board_hint" not in resp or not resp.get("board_hint"):
        commits = ctx.get("commits")
        if commits is None and resp.get("board"):
            commits = local_commits()
        hint = looks_done_hint(resp.get("board") or [], commits or [])
        if hint:
            resp["board_hint"] = hint
    closed_now = {}
    if duty in ("cube_nothing", "cube_harvest", "skills_harvest", "skills_none", "skills_skip"):
        if duty != "cube_nothing" or reason or not trigger:
            closed_now["cube"] = True
    if duty == "vote_nothing":
        closed_now["vote"] = True
    if duty == "l1_nothing":
        closed_now["l1"] = True
    if duty == "l2_nothing":
        closed_now["l2"] = True
    if duty == "sync_nothing":
        closed_now["sync"] = True
    if duty == "unsealed_gap_nothing":
        closed_now["unsealed"] = True
    if duty.startswith("rule_") and len(reason) >= 3:
        closed_now[duty[5:]] = True
    danger_call = ""
    try:
        from app import t89_rules as _t89
        draft_l1 = str(ctx.get("l1_summary") or "").strip()
        draft_l2 = str(ctx.get("l2_summary") or "").strip()
        overdue = next((d for d in (resp.get("duties") or []) if isinstance(d, dict) and d.get("id") == "l1_overdue"), None)
        due = resp.get("summary_due")
        if due or draft_l1 or draft_l2 or overdue:
            if draft_l2 and not draft_l1:
                level = 2
            elif isinstance(due, dict) and due.get("l2") and not due.get("l1") and not draft_l1:
                level = 2
            else:
                level = 1
            recap_ids = _recap_ids_now(resp)
            auto_raw = list(recap_ids)
            for raw_eid in (resp.get("event_id"), ctx.get("event_id")):
                if raw_eid:
                    auto_raw.append(raw_eid)
            if isinstance(due, dict) and due.get("l1_source_event_ids"):
                shown_raw = due.get("l1_source_event_ids")
                id_where = "summary_due.l1_source_event_ids"
            elif isinstance(overdue, dict) and overdue.get("source_event_ids"):
                shown_raw = overdue.get("source_event_ids")
                id_where = "summary_build.source_event_ids"
            else:
                shown_raw = ""
                id_where = "summary_build.source_event_ids"
            ev_db = _events_db_for(user, ctx)
            frozen_raw = _l1_freeze_load(db, user, session) if level == 1 else []
            win_ids, win_marks = [], []
            if not _uniq_ids(ctx.get("source_event_ids")) and not _uniq_ids(shown_raw) and not frozen_raw:
                try:
                    from app.duty_now import uncovered_window as _uncov_win
                    win_ids, win_marks = _uncov_win(user, level, events_db=ev_db)
                    if win_ids:
                        shown_raw = win_ids
                except Exception:
                    win_ids, win_marks = [], []
            resolved = resolve_l1_ids(
                ctx.get("source_event_ids"),
                shown_raw,
                frozen_raw,
                auto_raw,
                ev_db,
            )
            id_list = resolved["required"]
            basis_ids = set(resolved["from_frozen"] + resolved["from_agent"])
            used_set = set(resolved["used"])
            if basis_ids or ev_db:
                win_facts = [f for f in facts if isinstance(f, dict) and _norm_eid(f.get("ev")) in used_set]
            else:
                win_facts = [f for f in facts if isinstance(f, dict)]
            fact_marks = [mark_lines_from_raw(str(f.get("fact") or "")) for f in win_facts]
            material = "\n".join(x for x in fact_marks if x)
            mark_ids = [f.get("ev") for f in win_facts if f.get("ev")]
            mark_ids.extend(id_list)
            raw_marks = _raw_mark_text(user, mark_ids, events_db=ev_db)
            for extra_marks in (raw_marks, "\n".join(win_marks)):
                if extra_marks:
                    material = (material + "\n" + extra_marks).strip()
            draft = draft_l2 if level == 2 else draft_l1
            built = _t89.summary_build(level, draft or "", id_list, material, covered_ids=resolved["used"])
            if id_where == "summary_due.l1_source_event_ids":
                built["source_event_ids"] = "see summary_due.l1_source_event_ids"
                built["ready_call"] = _t89.summary_ready_call(level, "ids", where=id_where)
            built["ids_used"] = resolved["used"]
            built["ids_from_frozen"] = resolved["from_frozen"]
            built["ids_from_agent"] = resolved["from_agent"]
            built["ids_from_recap"] = resolved["from_recap"]
            if resolved["unknown"]:
                built["unknown_ids"] = resolved["unknown"]
                built["warning"] = "unknown ids ignored: " + ", ".join(resolved["unknown"])
            resp["summary_build"] = built
            if built.get("ok"):
                _l1_freeze_save(db, user, session, [])
            elif level == 1 and _uniq_ids(shown_raw):
                _l1_freeze_save(db, user, session, shown_raw)
        if ctx.get("load_portfolio") and first and user and not isinstance(resp.get("portfolio"), dict):
            from app import shelves as _sh
            lines = _t89.portfolio_public(user, _sh.BASE_DIR, _sh._name)
            if lines:
                resp["portfolio"] = lines
        if _t89.is_dangerous(message):
            rows = []
            gate = _t89.danger_gate(message, {}, rows=rows)
            resp["danger"] = gate
            if gate.get("blocked"):
                danger_call = str(gate.get("ready_call") or "")
        actor = str(ctx.get("actor") or "").strip()
        if actor and ctx.get("harvest"):
            from app import first_connect_harvest as _fc
            turn_n = None
            user = str(ctx.get("user") or "").strip()
            if user:
                try:
                    found = _fc.actor_turns(user, actor)
                except Exception:
                    found = None
                if found:
                    turn_n = found
            hint = _fc.note_file(
                actor,
                event_id=str(resp.get("event_id") or ctx.get("event_id") or ""),
                path=ctx.get("harvest_db") or None,
                turn_n=turn_n,
            )
            if hint:
                resp["first_connect_harvest"] = hint["text"]
                resp["first_connect_scan"] = hint["scan"]
    except Exception:
        pass
    if ctx.get("auto_skip") or ctx.get("directive"):
        try:
            try:
                from app import turn_diet17 as _d17
            except ImportError:
                import turn_diet17 as _d17
            if ctx.get("directive"):
                fake = [{"fact": ln, "active_slice": True} for ln in (ctx.get("directive_lines") or []) if ln]
                resp["facts"] = _d17.fit_skip_facts(fake, None, [])
                resp["guardrails"] = _d17.GUARD_LINE
            else:
                _before_diet = list(resp.get("facts") or [])
                resp["facts"] = _d17.fit_skip_facts(resp.get("facts"), resp.get("board"), resp.get("duties"))
                _signal_removed(_before_diet, resp.get("facts"), "diet", _signal_on())
        except Exception:
            pass
    if ctx.get("search_skipped"):
        resp["search_skipped"] = True
        resp["search_skip_reason"] = ctx.get("search_skip_reason") or ""
    if ctx.get("diet_quota"):
        try:
            try:
                from app import turn_diet17 as _d17
            except ImportError:
                import turn_diet17 as _d17
            _before_quota = list(resp.get("facts") or [])
            _d17.apply_quotas(
                resp,
                long_delta=bool(ctx.get("long_delta")),
                message=ctx.get("diet_message") or message,
                tier=ctx.get("token_tier") or "",
            )
            _signal_removed(_before_quota, resp.get("facts"), "diet", _signal_on())
        except Exception:
            pass
    try:
        try:
            from app import turn_diet17 as _d17h
        except ImportError:
            import turn_diet17 as _d17h
        _d17h.attach_facts_hint(resp, message, skipped=bool(ctx.get("search_skipped") or ctx.get("auto_skip")))
    except Exception:
        pass
    try:
        from app.components.recall_component import safety_net as _net
        _ids = ctx.get("recall_exclude") if "recall_exclude" in ctx else None
        _net(resp, user, message, l1_new=bool(ctx.get("l1_just_saved")), session_ids=_ids)
    except Exception:
        pass
    pre_settle_kinds = {ck for ck, _rk, _it in _collect_step_duties(resp, closed_duty=closed_now)}
    nag = {}
    try:
        from app.duty_close import nag_counts as _nag_counts, settle
        settle(resp, ctx, db, user, session, turn_no)
        nag = _nag_counts(db, user, session)
    except Exception:
        pass
    if resp.get("l1_closed") or resp.get("l1_auto") or resp.get("l1_snoozed"):
        closed_now["l1"] = True
    if resp.get("l2_closed") or resp.get("l2_auto") or resp.get("l2_snoozed"):
        closed_now["l2"] = True
    if ctx.get("_profile_closed") or resp.get("profile_applied"):
        if not any(ck == "profile" for ck, _rk, _it in _collect_step_duties(resp, closed_duty=closed_now)):
            closed_now["profile"] = True
    post_settle_kinds = {ck for ck, _rk, _it in _collect_step_duties(resp, closed_duty=closed_now)}
    active_kinds = (pre_settle_kinds | post_settle_kinds) - set(closed_now)
    if "l1" in active_kinds and "l2" in active_kinds and not nag.get("l2"):
        active_kinds.discard("l2")
    next_duty_counts = {}
    for ck in active_kinds:
        if ck in ("l1", "l2") and ck not in post_settle_kinds and nag.get(ck):
            next_duty_counts[ck] = max(int(prev_duty_counts.get(ck) or 0), int(nag[ck]))
        else:
            next_duty_counts[ck] = int(prev_duty_counts.get(ck) or 0) + 1
    st["duty"] = next_duty_counts
    try:
        from app.turn_layer import apply_payload as _layer_apply
        apply_payload_ctx = {
            "db": db,
            "user": user,
            "step_one": bool(step_one),
            "compressed": compressed or bool(compressed_at),
            "first": first,
            "today": today,
            "birthday_facts": ctx.get("birthday_facts") or [],
        }
        _layer_apply(resp, apply_payload_ctx)
    except Exception:
        pass
    try:
        from app import turn_reminders as _tr
        _tr.apply(
            resp, user, session,
            note=ctx.get("note") or "-",
            reminder_status=ctx.get("reminder_status") or "",
            turn_n=turn_no,
            now=ctx.get("now"),
        )
    except Exception:
        pass
    _save_sess(db, user, session, st)
    resp["next_step"] = next_step_for(
        resp,
        message,
        closed_duty=closed_now,
        open_counts=next_duty_counts,
        nag_counts=nag,
        sensitive=ctx.get("sensitive"),
    )
    has_duty_step = str(resp.get("next_step") or "").startswith("close duty ")
    try:   # GB-33: short / pointer message without search_as -> ask the agent to resend with its reading
        from app.context_assembler import sa_nudge
        _nudge = sa_nudge(message, ctx.get("search_as"))
        if _nudge:
            if not has_duty_step:
                _cur = resp.get("next_step") or ""
                if isinstance(_cur, str):
                    resp["next_step"] = _clean_step_line((_nudge + " " + _cur).strip(), ctx.get("sensitive"))
            resp["search_as_needed"] = True
    except Exception as _e:
        print("[turn_pack] sa nudge skipped: %s" % type(_e).__name__, flush=True)
    try:
        if not has_duty_step and _when_on() and resp.get("window_guess"):
            cur = resp.get("next_step") or ""
            if isinstance(cur, str) and "when=" not in cur:
                resp["next_step"] = _clean_step_line((_WHEN_HINT + " " + cur).strip(), ctx.get("sensitive"))
    except Exception:
        pass
    if danger_call:
        resp["next_step"] = _clean_step_line(danger_call, ctx.get("sensitive"))
    elif not has_duty_step and "step_zero(light=true)" in str(resp.get("next") or ""):
        resp["next_step"] = _clean_step_line(str(resp.get("next") or ""), ctx.get("sensitive"))
    try:
        from app.t89_rules import pin_last as _pin
        _pin(resp, "next_step")
    except Exception:
        pass
    try:
        if (os.environ.get("SKV_SIGNAL_LOG") or "").strip().lower() in ("1", "on", "true", "yes"):
            from app.signal_log import flush as _sig_flush
            _sig_flush()
    except Exception:
        pass
    return resp


def _public_records(records):
    """Short list for the turn body. Bodies are not repeated; critical lines are."""
    out = []
    for name in ("l2", "l1"):
        for rec in (records.get(name) or {}).get("included") or []:
            lines = rec.get("critical_lines") or []
            if not lines and not rec.get("id"):
                continue
            out.append({
                "layer": name,
                "id": rec.get("id") or "",
                "critical_lines": lines,
            })
    return out
