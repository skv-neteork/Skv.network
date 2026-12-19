"""Fact selection for the turn pack. Bodies moved unchanged from turn_pack.py."""
from __future__ import annotations


def _pull_core():
    from . import core as _core
    g = globals()
    for key, val in vars(_core).items():
        if key.startswith("__"):
            continue
        g[key] = val


_pull_core()
del _pull_core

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


def _is_critical_fact(fact):
    layer = str(fact.get("layer") or "").lower()
    text = str(fact.get("fact") or "")
    return layer == "critical" or text.lower().startswith("[critical]") or text.startswith("CRITICAL:")


def _signal_drop(ev, reason, on):
    if not on or not ev:
        return
    try:
        from app.signal_log import note_drop
        note_drop(ev, reason)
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


