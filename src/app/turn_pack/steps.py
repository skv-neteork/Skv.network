"""Next-step and duty-kind helpers. Bodies moved unchanged from turn_pack.py."""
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

def _step_duty_kind(duty):
    if isinstance(duty, dict):
        did = str(duty.get("id") or "").strip().lower()
        dkind = str(duty.get("kind") or "").strip().lower()
        if did in ("duty_rules", "duties_more"):
            return "other"
        if did == "unsealed_gap" or dkind == "unsealed_gap":
            return "unsealed"
        if did == "rule_sensitive" or dkind == "sensitive":
            return "sensitive"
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
        if did == "housekeeping" or dkind == "housekeeping":
            return "housekeeping"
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
    m = _OVERDUE_RULE_RE.search(s)
    if m:
        return m.group(1).lower()
    low = s.lower()
    if low.startswith(("rule ", "duty_rules_unchanged", "{'id': 'duty_rules'", '{"id": "duty_rules"')) or "cube nudge:" in low:
        return "other"
    if "unsealed_gap" in low or "without seal: send recap" in low or low.startswith("unsealed:"):
        return "unsealed"
    if "search_as_missing" in low:
        return "search_as"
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
    if "housekeeping" in low or "cleanup_ok" in low or "clean_ok" in low:
        return "housekeeping"
    if "missed" in low:
        return "missed"
    return "other"


def _rule_overdue_counts(resp):
    counts = {}
    for d in (resp.get("duties") or []) if isinstance(resp, dict) else []:
        items = (d.get("rules") or []) if (isinstance(d, dict) and d.get("id") == "duty_rules") else ([d] if isinstance(d, str) else [])
        for r in items:
            if not isinstance(r, str):
                continue
            m = _OVERDUE_RULE_RE.search(r.strip())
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
    if kind == "housekeeping":
        return (
            'close duty housekeeping: call board(action="cleanup", ops=[...]) '
            'or turn(duty="cleanup_ok", duty_reason="reviewed, all still relevant") %s' % tag
        )
    if kind == "reminder":
        rid = str((item or {}).get("id") or "<id>") if isinstance(item, dict) else "<id>"
        do_txt = str((item or {}).get("do") or (item or {}).get("text") or item or "").strip()[:140]
        return 'reminder %s due: %s -> handle it, then turn(note="remind done %s")' % (rid, do_txt, rid)
    if kind == "search_as":
        return 'close duty search_as: call turn(search_as="<3-8 word meaning>") or turn(search_as="-") %s' % tag
    return "close duty %s: %s %s" % (kind, _close_line(item, hang), tag)


RECALL_INTENT_RE = re.compile(
    r"(?i)(?:"
    r"\b(?:remember|recall|forgot|forgotten|discussed|we\s+talked|last\s+time|did\s+we|earlier|"
    r"yesterday|last\s+week|week\s+ago|what\s+did\s+we|where\s+is|where\s+did|who\s+said|when\s+did)\b"
    r"|(?:помнишь|вспомни|забыл|обсуждали|говорили|решили|вчера|позавчера|"
    r"на\s+прошлой\s+неделе|неделю\s+назад|когда\s+мы|что\s+мы|где\s+(?:лежит|находится|архив))"
    r")"
)

_MANDATORY_KINDS = frozenset({"sensitive", "l1", "l2", "reminder", "profile", "profile_fact", "unsealed", "missed", "critical"})
_OPTIONAL_DUTY_KINDS = frozenset({"cube", "vote", "housekeeping"})

VIOLATION_BADGES = {
    "l1": "[L1 ✗]",
    "l2": "[L2 ✗]",
    "housekeeping": "[CLEAN ✗]",
    "vote": "[VOTE ✗]",
    "cube": "[CUBE ✗]",
    "unsealed": "[GAP ✗]",
    "missed": "[GAP ✗]",
}
VIOLATION_BADGE_ORDER = (
    "[L1 ✗]",
    "[L2 ✗]",
    "[CLEAN ✗]",
    "[VOTE ✗]",
    "[CUBE ✗]",
    "[GAP ✗]",
)
VIOLATION_MISS_THRESHOLD = 2
_VIOLATION_LABELS = {
    "[L1 ✗]": "L1 summary overdue",
    "[L2 ✗]": "L2 summary overdue",
    "[CLEAN ✗]": "housekeeping overdue",
    "[VOTE ✗]": "cube vote overdue",
    "[CUBE ✗]": "cube duty overdue",
    "[GAP ✗]": "memory gap overdue",
}


def _l1_has_empty_sources(resp, item):
    """True when an L1 candidate explicitly carries empty source_event_ids or lacks any real summary_due."""
    def _nonempty(raw):
        if isinstance(raw, (list, tuple)):
            return any(str(x or "").strip() for x in raw)
        return bool(str(raw or "").strip())

    sd = resp.get("summary_due") if isinstance(resp, dict) and isinstance(resp.get("summary_due"), dict) else {}
    pkg = sd.get("l1_package") if isinstance(sd.get("l1_package"), dict) else None
    if pkg is not None and not _nonempty(pkg.get("source_event_ids")):
        return True
    if "l1_source_event_ids" in sd and not _nonempty(sd.get("l1_source_event_ids")) and not (pkg and _nonempty(pkg.get("source_event_ids"))):
        return True
    if isinstance(item, dict):
        if "source_event_ids" in item and not _nonempty(item.get("source_event_ids")):
            return True
        if "l1_source_event_ids" in item and not _nonempty(item.get("l1_source_event_ids")):
            return True
    if not (sd.get("l1") or sd.get("l1_pending") or pkg):
        if isinstance(item, dict) and _nonempty(item.get("source_event_ids")):
            return False
        return True
    return False


def detect_seal_violations(
    resp,
    closed_duty=None,
    open_counts=None,
    nag_counts=None,
    extra_candidates=None,
):
    """Return ordered list of (badge, ck, rk, item, hang) for duties overdue >= 2 turns."""
    closed = dict(closed_duty or {})
    if isinstance(resp, dict):
        if resp.get("l1_closed") or resp.get("l1_snoozed"):
            closed["l1"] = True
        if resp.get("l2_closed") or resp.get("l2_snoozed"):
            closed["l2"] = True
    candidates = list(_collect_step_duties(resp, closed_duty=closed))
    seen_ck = {ck for ck, _rk, _it in candidates}
    for ck, rk, item in (extra_candidates or []):
        if ck not in seen_ck and not closed.get(ck):
            seen_ck.add(ck)
            candidates.append((ck, rk, item))
    if not candidates:
        return []
    rule_counts = _rule_overdue_counts(resp)
    by_badge = {}
    for ck, rk, item in candidates:
        if ck == "l1" and _l1_has_empty_sources(resp, item):
            continue
        badge = VIOLATION_BADGES.get(ck)
        if not badge:
            continue
        hang = _hang_turns(ck, item, open_counts=open_counts, nag_counts=nag_counts, rule_counts=rule_counts)
        if hang < VIOLATION_MISS_THRESHOLD:
            continue
        prev = by_badge.get(badge)
        if prev is None or hang > prev[4]:
            by_badge[badge] = (badge, ck, rk, item, hang)
    return [by_badge[b] for b in VIOLATION_BADGE_ORDER if b in by_badge]


def apply_seal_violations(resp, violations):
    """Append overdue violation badges (>= 2 misses) to resp['seal']; keep clean turns unchanged."""
    if not isinstance(resp, dict):
        return
    seal = resp.get("seal")
    if not isinstance(seal, str) or "SKV" not in seal:
        return
    active = [v[0] for v in (violations or [])]
    active_set = set(active)
    updated = seal
    for badge in VIOLATION_BADGE_ORDER:
        if badge not in active_set and badge in updated:
            updated = updated.replace(" " + badge, "").replace(badge, "")
    updated = updated.rstrip()
    for badge in active:
        if badge not in updated:
            updated = updated + " " + badge
    if updated != seal:
        resp["seal"] = updated


def _violation_guidance_line(badge, ck, rk, item, hang, resp, sensitive=None):
    """Concise 1-line violation explanation + exact closing command/parameter."""
    action = _step_close_action(ck, rk, item, hang, resp)
    cmd = re.sub(r"^close\s+duty\s+[a-z0-9_]+:\s*", "", action, flags=re.I)
    cmd = re.sub(r"\s*\(hanging\s+\d+\s+turns?\)\s*$", "", cmd, flags=re.I).strip()
    label = _VIOLATION_LABELS.get(badge, "duty overdue")
    return _clean_step_line("%s %s (%d turns): %s" % (badge, label, hang, cmd), sensitive=sensitive)


def has_recall_intent(message=""):
    """True when the user message asks about past events/decisions or a specific date."""
    text = str(message or "").strip()
    if not text:
        return False
    if RECALL_INTENT_RE.search(text):
        return True
    return bool(re.search(r"\b20\d{2}-\d{2}-\d{2}\b|\b\d{1,2}\.\d{1,2}\.20\d{2}\b", text))


def _sa_text(search_as=""):
    if isinstance(search_as, (list, tuple)):
        return " ".join(str(x).strip() for x in search_as if str(x).strip() and str(x).strip() != "-")
    s = str(search_as or "").strip()
    return "" if s in ("", "-") else s


def next_step_for(resp, message="", closed_duty=None, open_counts=None, nag_counts=None, sensitive=None, search_as=""):
    """Name the single most urgent open duty's concrete close action and hang count.

    kind=other and soft textbook rules never drive the line. Closed duties on
    this turn are skipped. Only suggests searching when facts are empty AND
    there is an explicit time window or recall intent (or search_as).
    Always one compact line, scrubbed of secrets.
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
        return _clean_step_line(
            "search first: memory_search(since=%s, until=%s)" % (window.get("since"), window.get("until")),
            sensitive=sensitive,
        )
    if weak and (has_recall_intent(message) or _sa_text(search_as)):
        return _clean_step_line(search_first_line(message, search_as=search_as), sensitive=sensitive)
    return "answer"


def classify_guidance(
    resp,
    message="",
    search_as="",
    closed_duty=None,
    open_counts=None,
    nag_counts=None,
    sensitive=None,
    danger_call="",
    violations=None,
    capture_hint="",
):
    """Separate linear mandatory steps (save turn, close open duty, guard secrets)
    from optional choices (dig deeper, board, cubes)."""
    from app.t89_rules import search_first_line
    mandatory = []
    optional = []
    if danger_call:
        mandatory.append(_clean_step_line("guard danger: " + str(danger_call), sensitive=sensitive))
    if isinstance(resp, dict) and "step_zero(light=true)" in str(resp.get("next") or ""):
        mandatory.append(_clean_step_line(str(resp.get("next") or ""), sensitive=sensitive))

    candidates = _collect_step_duties(resp, closed_duty=closed_duty)
    rule_counts = _rule_overdue_counts(resp) if candidates else {}
    if violations is None:
        violations = detect_seal_violations(
            resp,
            closed_duty=closed_duty,
            open_counts=open_counts,
            nag_counts=nag_counts,
        )
    viol_by_ck = {ck: (badge, rk, item, hang) for badge, ck, rk, item, hang in (violations or [])}
    seen_m, seen_o, seen_badges = set(), set(), set()
    for badge, ck, rk, item, hang in (violations or []):
        if badge not in seen_badges:
            seen_badges.add(badge)
            seen_m.add(ck)
            mandatory.append(_violation_guidance_line(badge, ck, rk, item, hang, resp, sensitive=sensitive))
    for ck, rk, item in candidates:
        if ck in viol_by_ck or VIOLATION_BADGES.get(ck) in seen_badges:
            continue
        hang = _hang_turns(ck, item, open_counts=open_counts, nag_counts=nag_counts, rule_counts=rule_counts)
        line = _clean_step_line(_step_close_action(ck, rk, item, hang, resp), sensitive=sensitive)
        overdue = _is_overdue_item(ck, rk, item, hang, resp, rule_counts)
        if ck in _MANDATORY_KINDS or rk in _MANDATORY_KINDS or overdue:
            if ck not in seen_m:
                seen_m.add(ck)
                mandatory.append(line)
        elif ck in _OPTIONAL_DUTY_KINDS:
            if ck not in seen_o:
                seen_o.add(ck)
                prefix = "housekeeping: " if ck == "housekeeping" else "cubes: "
                optional.append(prefix + line)

    if not mandatory:
        mandatory.append("save turn: answer and end with the server seal")

    # Optional choices: dig deeper, board, cubes
    if isinstance(resp, dict):
        weak = not resp.get("facts")
        window = resp.get("window") or {}
        if resp.get("window_hint"):
            optional.append(_clean_step_line("dig deeper: " + str(resp.get("window_hint")), sensitive=sensitive))
        elif weak and (window or has_recall_intent(message) or _sa_text(search_as)):
            optional.append(_clean_step_line("dig deeper: " + search_first_line(message, search_as=search_as), sensitive=sensitive))
        if resp.get("board_hint"):
            optional.append(_clean_step_line("board: " + str(resp.get("board_hint")), sensitive=sensitive))
        if resp.get("drive_hint"):
            optional.append(_clean_step_line("drive: " + str(resp.get("drive_hint")), sensitive=sensitive))
        if resp.get("suggested_cubes") and "cube" not in seen_o:
            optional.append("cubes: inspect suggested_cubes with cube(action=\"get\", cube_id=...)")
    if capture_hint:
        _ch_line = _clean_step_line(str(capture_hint), sensitive=sensitive)
        if _ch_line:
            optional.append(_ch_line)

    return {"mandatory": mandatory, "optional": optional}


