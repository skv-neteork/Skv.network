"""Compact actionable recipes for L1, L2, cube, and sync duties.

Each recipe has four short fields:
  start — exact ids/window to inspect
  how — the close call
  cube_of_cubes — pointer only (never full cube text)
  nothing_exit — skip/close when there is nothing worth recording
"""

RECIPE_KINDS = ("l1", "l2", "cube", "sync")
CUBE_OF_CUBES_FALLBACK = "cube_2e1639aa7e1e"
NOTHING_MIN = 5
# Keep the whole recipe object well under the normal turn token cap.
RECIPE_MAX_CHARS = 900

NOTHING_DUTIES = frozenset((
    "l1_nothing", "l2_nothing", "cube_nothing", "vote_nothing",
    "sync_nothing", "skills_none", "skills_skip", "cube_harvest",
    "skills_harvest", "cleanup_ok", "clean_ok", "housekeeping_ok",
))


def cube_of_cubes_id(explicit=""):
    if str(explicit or "").strip():
        return str(explicit).strip()
    try:
        from app.duty_now import author_cube
        return author_cube()
    except Exception:
        return CUBE_OF_CUBES_FALLBACK


def _ids(raw, cap=12):
    if isinstance(raw, (list, tuple)):
        vals = [str(x).split("::")[-1] for x in raw if str(x).strip()]
    else:
        vals = [x.split("::")[-1] for x in str(raw or "").replace(",", " ").split() if x]
    out, seen = [], set()
    for v in vals:
        if v in seen:
            continue
        seen.add(v)
        out.append(v)
        if len(out) >= cap:
            break
    return out


def _ptr(cid):
    cid = str(cid or CUBE_OF_CUBES_FALLBACK).strip() or CUBE_OF_CUBES_FALLBACK
    return 'cube_get(cube_id="%s") on demand; do not inline the cube' % cid


def _clip(text, n=220):
    s = " ".join(str(text or "").split())
    if len(s) <= n:
        return s
    return s[: n - 1].rstrip() + "…"


def recipe_for(kind, item=None, author=""):
    """Return a compact recipe dict for one of RECIPE_KINDS (aliases: cubes, vote)."""
    item = item if isinstance(item, dict) else {}
    k = str(kind or item.get("kind") or "").strip().lower()
    if k in ("cubes", "vote", "harvest"):
        k = "cube"
    if k not in RECIPE_KINDS:
        k = "sync" if k in ("while_away", "handoff", "cross_agent") else k
    cid = cube_of_cubes_id(author or item.get("author_cube") or "")
    ptr = _ptr(cid)
    ids = _ids(item.get("source_event_ids") or item.get("event_ids") or item.get("ids") or [])
    id_csv = ",".join(ids)
    if k == "l1":
        start = "events " + (id_csv if id_csv else "(summary_due.l1_source_event_ids)")
        how = 'turn(l1_summary="<stages: done / decided / outcome>", source_event_ids="%s")' % (id_csv or "<ids>")
        nothing = 'turn(duty="l1_nothing", duty_reason="<why, >=%d chars>")' % NOTHING_MIN
        do = how + ' or turn(duty="l1_nothing", duty_reason="...")'
    elif k == "l2":
        start = "L1 window " + (id_csv if id_csv else "(summary_due / last L1 ids)")
        how = 'turn(l2_edit="<topic map + open items>", source_event_ids="%s")' % (id_csv or "<ids>")
        nothing = 'turn(duty="l2_nothing", duty_reason="<why, >=%d chars>")' % NOTHING_MIN
        do = how + ' or turn(duty="l2_nothing", duty_reason="...")'
    elif k == "cube":
        vote_id = str(item.get("cube_id") or "").strip()
        start = "author %s" % cid
        if vote_id:
            start += "; used %s" % vote_id
            how = 'cube_vote(cube_id="%s", vote=1) or cube_create after cube_get' % vote_id
            nothing = 'turn(duty="vote_nothing", duty_reason="<why, >=%d chars>")' % NOTHING_MIN
            do = how + ' or turn(duty="vote_nothing", duty_reason="...")'
        else:
            how = 'cube_get(cube_id="%s") then cube_create(...)' % cid
            nothing = 'turn(duty="cube_nothing", duty_reason="<why, >=%d chars>")' % NOTHING_MIN
            do = how + ' or turn(duty="cube_nothing", duty_reason="...")'
    else:
        k = "sync"
        away = _clip(item.get("while_away") or item.get("do") or "")
        start = "while_away " + (away or "(peer turns since last seal)")
        if id_csv:
            start += " ids " + id_csv
        how = 'turn(recap=[{ref,user,answer}], search_as="peer sync") — cite [ev:id@agent]'
        nothing = 'turn(duty="sync_nothing", duty_reason="<why, >=%d chars>")' % NOTHING_MIN
        do = how + ' or turn(duty="sync_nothing", duty_reason="...")'
    recipe = {
        "start": _clip(start, 180),
        "how": how,
        "cube_of_cubes": ptr,
        "nothing_exit": nothing,
    }
    blob = "".join(recipe.values())
    if len(blob) > RECIPE_MAX_CHARS:
        recipe["start"] = _clip(recipe["start"], 80)
    return recipe, do, k


def attach(shown, item=None, author=""):
    """Put recipe on a duty_now packet. Keep existing keys; never empty do."""
    if not isinstance(shown, dict):
        return shown
    kind = str(shown.get("kind") or (item or {}).get("kind") or "")
    orig = str(kind or "").strip().lower()
    rec, do, k = recipe_for(kind, item if isinstance(item, dict) else shown, author=author)
    if orig in RECIPE_KINDS:
        shown["recipe"] = rec
        shown["do"] = do
    elif not str(shown.get("do") or "").strip():
        shown["do"] = do
    return shown


def is_nothing_duty(duty):
    raw = str(duty or "").strip().lower()
    head = raw.split(":", 1)[0].strip()
    return head in NOTHING_DUTIES


def nothing_kind(duty):
    raw = str(duty or "").strip().lower().split(":", 1)[0].strip()
    if raw in ("l1_nothing",):
        return "l1"
    if raw in ("l2_nothing",):
        return "l2"
    if raw in ("cube_nothing", "skills_none", "skills_skip", "cube_harvest", "skills_harvest"):
        return "cube"
    if raw in ("vote_nothing",):
        return "vote"
    if raw in ("sync_nothing",):
        return "sync"
    return ""


def parse_nothing_exit(duty="", duty_ack="", duty_reason=""):
    """Unified parser for nothing_exit across duty and duty_ack. Returns (kind, reason_ok, raw_head) or None."""
    for candidate in (duty, duty_ack):
        raw = str(candidate or "").strip()
        if not raw:
            continue
        if is_nothing_duty(raw):
            head = raw.split(":", 1)[0].strip().lower()
            nkind = nothing_kind(head) or "other"
            ok = len(str(duty_reason or "").strip()) >= NOTHING_MIN
            return nkind, ok, head
    return None


def duty_allowed(duty):
    """True for known nothing_exit values and other existing duty strings (never reject unknown)."""
    raw = str(duty or "").strip().lower()
    if not raw:
        return True
    head = raw.split(":", 1)[0].strip()
    if head in NOTHING_DUTIES:
        return True
    if head.startswith("rule_"):
        return True
    return True
