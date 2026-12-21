"""T72: duty RULES in the turn reply (not commands). The agent decides from its chat history; the server only keeps the rules in context.

Each rule says what the agent does, in which circumstances and how the result looks. Per turn the server shows 1-2 short rules:
a relevant one when an event matches (summary_due -> L1, task_done -> cube, a RATE hint -> vote ...), otherwise the next one in a
round-robin per (account, session). Escalation: per duty the server counts shown-but-not-done. While the agent is compliant the text is soft; after
N ignored (default 4) the line becomes "Overdue duty <duty> (reminded <k> times), do it now: ..." and the rule is pinned
every turn until the agent does the duty, or dismisses it with turn(duty="rule_<duty>", duty_reason="<why>"), then it is soft again.
Only occasions that really applied count as ignored (L1 only while turns are uncovered, cube only after a task close, ...).

Config (re-read on mtime): /data/skv/duty_rules.json {"enabled","escalate_after","per_turn","snooze_turns","max_pinned","close_pause"}
(snooze_turns = pause after a dismissal "does not apply"; close_pause = pause after a real close of l2/profile, default 10); env SKV_DUTY_RULES=0 switches it off.
State: /data/skv/metadata_store/duty_rules.db (tables dr_scope, dr_duty). Never raises: on any error the turn is unchanged."""
import json
import os
import re
import sqlite3
import time

DB = "/data/skv/metadata_store/duty_rules.db"
CFG_PATH = "/data/skv/duty_rules.json"
SHARED_DB = "/data/skv/metadata_store/shared_master.db"
DEFAULTS = {"enabled": True, "escalate_after": 4, "per_turn": 1, "snooze_turns": 30, "max_pinned": 2, "close_pause": 10}
_C = {"m": None, "v": dict(DEFAULTS)}

DUTIES = ("l1", "critical", "l2", "cube", "sensitive", "vote", "profile")
AUTHOR_CUBE = "cube_3de96286fc73"
DONE_ALIASES = {"cube": ("cube_nothing", "cube_harvest", "skills_harvest", "skills_none", "skills_skip"), "vote": ("vote_nothing",)}
_REMEMBER = re.compile(r"\b(remember|keep in mind|don'?t forget|codename|from now on|always|never)\b|запомни|не забудь|учти|кодов\w+ слов|с этого момента|всегда|никогда", re.I)


def _boolish(v):
    if v is True or v == 1:
        return True
    s = str(v or "").strip().lower()
    return bool(s) and s not in ("0", "false", "no", "none", "null", "")


def _l2_action_ok(v):
    if v is None:
        return False
    if isinstance(v, str):
        s = v.strip().lower()
        return s == "ok" or s.startswith("edit:")
    return False


def _cube_id():
    try:
        from app.room.skills_harvest import meta_cube_id
        return meta_cube_id() or AUTHOR_CUBE
    except Exception:
        return AUTHOR_CUBE


PINNED = "Overdue duty "   # prefix of the escalated (pinned) line; other modules match on it


def rule_text(duty):
    """Soft rule: what / when / how it looks. Short, English."""
    return {
        "l1": "RULE L1: at the start or end of a big task, or when a topic closes, send l1_summary (stages done / decided / outcome, ~5-8% of the raw text) "
              "+ source_event_ids. Copy every >>> mark; list the user's key ideas as dated facts. When summary_due is set, use the summary_build ready call.",
        "critical": "RULE critical: when the user states a lasting fact (name, codename, standing rule, decision), send critical=\"<one fact>\" in that turn "
                    "(several: separate with ' | '). Skip passing details.",
        "l2": "RULE L2: after ~10 L1 send l2_summary (topic map: one headline per stage + open items, ~5% of those L1) + source_event_ids + profile_review. "
              "Key ideas go here and on the memory map so they survive archiving.",
        "cube": "RULE experience cube: after an L1 finish or an L2, publish a cube (problem / steps / result; English; no personal data, code or secrets). "
                "Open the author cube first: cube_get(cube_id=\"%s\"). Nothing to share: duty=cube_nothing + reason." % _cube_id(),
        "sensitive": "RULE sensitive: when a message or your answer holds a password, key, token or card, pass sensitive=\"<exact string>|...\"; "
                     "the server masks it as [SECRET]. Do not repeat it in critical, summaries or cubes.",
        "vote": "RULE vote: after you apply a cube, rate it: cube_vote +1 / -1 (or duty=vote_nothing + reason).",
        "profile": "RULE profile: when the user states or changes a lasting rule about how to work with them, write it in the same turn: "
                   "profile=[{op:add,kind,text,scope,ev:[\"this\"]}].",
    }.get(duty, "")


def is_pinned(text):
    return str(text or "").startswith(PINNED)


_RULE_HEADS = (
    ("RULE L1:", "l1"),
    ("RULE L2:", "l2"),
    ("RULE critical:", "critical"),
    ("RULE experience cube:", "cube"),
    ("RULE sensitive:", "sensitive"),
    ("RULE vote:", "vote"),
    ("RULE profile:", "profile"),
)


def diet_line(text):
    """Short id plus the close line. The full RULE paragraph stays in rule_text."""
    s = str(text or "").strip()
    if is_pinned(s):
        return s[:220]
    for head, key in _RULE_HEADS:
        if s.startswith(head):
            return "RULE %s: %s" % (key, SHORT[key])
    return s[:180]


def diet_block(rules, user, session, db, every=12):
    """Full short lines on the first turn, when the text changes, and every 12th turn.

    Other turns return one unchanged token. Never raises; a store error shows the lines.
    """
    shorts = [diet_line(x) if isinstance(x, str) else str(x)[:180] for x in (rules or [])]
    if not db:
        return shorts
    blob = json.dumps(shorts, ensure_ascii=False)
    h = hashlib_sha(blob)
    try:
        n, prev = _diet_load(db, user, session)
        n += 1
        show = n == 1 or prev != h or (every and n % int(every) == 0)
        _diet_save(db, user, session, n, h)
    except Exception:
        return shorts
    if show:
        return shorts
    return ["duty_rules_unchanged %s" % h]


def hashlib_sha(blob):
    import hashlib
    return hashlib.sha1(blob.encode("utf-8")).hexdigest()[:8]


def _diet_load(db, user, session):
    if not db:
        return 0, ""
    c = sqlite3.connect(db, timeout=10)
    try:
        c.execute("create table if not exists diet_duty(user text, session text, n int, h text, primary key(user, session))")
        row = c.execute("select n, h from diet_duty where user=? and session=?", ((user or "")[:80], (session or "s")[:80])).fetchone()
        if not row:
            return 0, ""
        return int(row[0] or 0), row[1] or ""
    finally:
        c.close()


def _diet_save(db, user, session, n, h):
    if not db:
        return
    c = sqlite3.connect(db, timeout=10)
    try:
        c.execute("create table if not exists diet_duty(user text, session text, n int, h text, primary key(user, session))")
        c.execute("insert or replace into diet_duty values(?,?,?,?)", ((user or "")[:80], (session or "s")[:80], int(n), h))
        c.commit()
    finally:
        c.close()


SHORT = {
    "l1": "send l1_summary (stages, >>> marks verbatim, dated key ideas) + source_event_ids.",
    "critical": "send critical=\"<lasting fact>\" for each lasting fact the user stated (several: ' | ').",
    "l2": "send l2_summary (headlines, open items, important key ideas) + source_event_ids + profile_review.",
    "cube": "publish the experience cube (problem / steps / result, scrubbed; cube_get the author cube first) or duty=cube_nothing + reason.",
    "sensitive": "pass sensitive=\"<exact secret string>|...\" for every secret in this exchange.",
    "vote": "rate the cube you applied: cube_vote +1 / -1, or duty=vote_nothing + reason.",
    "profile": "write the user's lasting rule: profile=[{op:add,kind,text,scope,ev:[\"this\"]}].",
}


def mandatory_text(duty, k):
    return ("%s%s (reminded %d times), do it now: %s Not applicable? duty=rule_%s + duty_reason=\"<why>\"."
            % (PINNED, duty, k, SHORT.get(duty, ""), duty))


def cfg(k):
    try:
        m = os.path.getmtime(CFG_PATH)
        if m != _C["m"]:
            with open(CFG_PATH) as fh:
                d = json.load(fh)
            v = dict(DEFAULTS)
            v.update({a: b for a, b in d.items() if a in DEFAULTS})
            _C.update(m=m, v=v)
    except FileNotFoundError:
        _C.update(m=None, v=dict(DEFAULTS))
    except Exception:
        pass
    return _C["v"].get(k, DEFAULTS.get(k))


def enabled():
    return os.environ.get("SKV_DUTY_RULES", "1") not in ("0", "off", "false") and bool(cfg("enabled"))


def _db(path=None):
    c = sqlite3.connect(path or DB, timeout=10, isolation_level=None)
    c.execute("create table if not exists dr_scope(user text, scope text, turn_n int default 0, rr int default 0, primary key(user, scope))")
    c.execute("create table if not exists dr_duty(user text, scope text, duty text, shown int default 0, ignored int default 0, done_n int default 0, "
              "pending int default 0, pinned int default 0, last_shown_turn int default -1000000, last_shown_t real default 0, snooze_until int default 0, "
              "primary key(user, scope, duty))")
    return c


def _fmt(ts):
    return time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime(ts))


def external_done(user, duty, since_t, shared_db=None):
    """Evidence outside /remember fields: a cube the account created, or a cube vote, since the rule was last shown."""
    if not user or not since_t or duty not in ("cube", "vote"):
        return False
    p = shared_db or SHARED_DB
    if not os.path.isfile(p):
        return False
    try:
        c = sqlite3.connect("file:%s?mode=ro" % p, uri=True, timeout=5)
        try:
            if duty == "cube":
                return c.execute("select 1 from cubes_new where lower(created_by)=? and created_at>=? limit 1", (user.strip().lower(), _fmt(since_t))).fetchone() is not None
            return c.execute("select 1 from cube_outcomes where lower(user_id)=? and ts>=? limit 1", (user.strip().lower(), _fmt(since_t))).fetchone() is not None
        finally:
            c.close()
    except sqlite3.Error:
        return False


def signals(req_fields, ctx):
    """-> (done:set, dismissed:dict, events:set, applicable:dict) from one /remember call.
    req_fields: l1_summary, l2_map, critical, sensitive, profile, profile_review, duty, duty_reason, task_done, query.
    ctx: l1_pending (uncovered turns), nl1 (L1 since the last L2), summary_due (dict|None), cube_hint (bool), rate_hint (bool),
         vaulted (bool: the save path found a secret), profile_open (bool)."""
    f = req_fields
    d = (f.get("duty") or "").strip().lower()
    done, dismissed, events = set(), {}, set()
    if f.get("l1_summary"): done.add("l1")
    if (f.get("critical") or "").strip(): done.add("critical")
    if [x for x in (f.get("sensitive") or []) if x]: done.add("sensitive")
    if f.get("profile") or f.get("profile_review"): done.add("profile")
    # L2 closes may arrive through l2_map, l2_summary, l2_closed, l2_ok, or l2_action=ok/edit.
    if f.get("l2_map") or f.get("l2_summary") or _boolish(f.get("l2_closed")) or _boolish(f.get("l2_ok")) or _l2_action_ok(f.get("l2_action")):
        done.add("l2")
    for duty, names in DONE_ALIASES.items():
        if d in names:
            # cube_nothing without a reason does not close the duty (same rule as cubes_v2).
            if d == "cube_nothing" and not (f.get("duty_reason") or "").strip():
                continue
            done.add(duty)
    if f.get("cube_created"): done.add("cube")
    if d.startswith("rule_") and d[5:] in DUTIES and len((f.get("duty_reason") or "").strip()) >= 3:
        dismissed[d[5:]] = f.get("duty_reason").strip()[:120]
    sd = ctx.get("summary_due") or {}
    if isinstance(sd, dict):
        if sd.get("l1"): events.add("l1")
        if sd.get("l2"): events.add("l2")
    if f.get("task_done") or f.get("l1_end") or f.get("l2_map") or ctx.get("cube_hint"): events.add("cube")
    if ctx.get("rate_hint"): events.add("vote")
    if ctx.get("profile_open"): events.add("profile")
    app = {
        "l1": int(ctx.get("l1_pending") or 0) >= 10,
        "l2": int(ctx.get("nl1") or 0) >= 10,
        "cube": bool(f.get("task_done") or f.get("l1_end") or f.get("l2_map") or ctx.get("cube_hint")),
        "vote": bool(ctx.get("rate_hint")),
        "sensitive": bool(ctx.get("vaulted")),
        "profile": bool(ctx.get("profile_open")),
        "critical": bool(_REMEMBER.search(f.get("query") or "")),
    }
    return done, dismissed, events, app


def on_turn(user, scope, done=(), dismissed=None, events=(), applicable=None, now=None, db=None, shared_db=None, rules=None):
    """Update compliance state, choose the rule(s) for this reply. Returns {"id":"duty_rules","severity":"critical","rules":[...]} or {}."""
    if not user or not enabled():
        return {}
    now = time.time() if now is None else now
    done, dismissed, events, applicable = set(done), dict(dismissed or {}), set(events), dict(applicable or {})
    n_esc, per_turn, snooze, max_pin = int(cfg("escalate_after")), int(cfg("per_turn")), int(cfg("snooze_turns")), int(cfg("max_pinned"))
    pause = int(cfg("close_pause"))
    scope = (scope or "")[:80]
    c = None
    try:
        c = _db(db)
        c.execute("begin immediate")
        r = c.execute("select turn_n, rr from dr_scope where user=? and scope=?", (user, scope)).fetchone() or (0, 0)
        turn_n, rr = r[0] + 1, r[1]
        rows = {}
        for d in DUTIES:
            x = c.execute("select shown, ignored, done_n, pending, pinned, last_shown_turn, last_shown_t, snooze_until from dr_duty where user=? and scope=? and duty=?", (user, scope, d)).fetchone()
            rows[d] = dict(zip(("shown", "ignored", "done_n", "pending", "pinned", "last_shown_turn", "last_shown_t", "snooze_until"), x)) if x else \
                {"shown": 0, "ignored": 0, "done_n": 0, "pending": 0, "pinned": 0, "last_shown_turn": -10 ** 6, "last_shown_t": 0.0, "snooze_until": 0}
        cube_complied = False
        for d in DUTIES:
            s = rows[d]
            # pending alone missed a publish that landed while the rule was pinned but not shown
            # (max_pinned left it off this reply). That show then moved last_shown past the new cube,
            # so the next turns stayed MANDATORY. A pinned cube still counts.
            armed = s["pending"] or (d == "cube" and s["pinned"])
            if d not in done and d in ("cube", "vote") and armed and external_done(user, d, s["last_shown_t"], shared_db):
                done.add(d)
            if d in done:
                # A real close resets the counters. l2/profile then pause for close_pause turns, so stale
                # applicable/events flags cannot re-open the same reminder on the next turn.
                s.update(ignored=0, pinned=0, pending=0, done_n=s["done_n"] + 1)
                if d == "cube":
                    cube_complied = True
                    cool = cube_duty_cooldown()
                    s["snooze_until"] = turn_n + cool
                    _zero_other_scopes(c, user, scope, cool)
                elif d in ("l1", "l2", "profile"):
                    s["snooze_until"] = turn_n + pause
            elif d in dismissed:
                s.update(ignored=0, pinned=0, pending=0, snooze_until=turn_n + snooze)   # "does not apply" is not a done
            else:
                if s["pending"]:
                    if s["pending"] == 2 or applicable.get(d):
                        s["ignored"] += 1
                    s["pending"] = 0
                if s["pinned"] and d in ("l1", "l2") and not applicable.get(d) and d not in events:
                    s.update(ignored=0, pinned=0)       # covered another way (e.g. server fallback): back to soft
                if s["ignored"] >= n_esc:
                    s["pinned"] = 1
        shown = []
        for d in DUTIES:   # pinned first (MANDATORY), at most max_pinned
            if rows[d]["pinned"] and d not in done and d not in dismissed and len(shown) < max_pin:
                shown.append(d)
        npin = len(shown)
        extra = 2 if npin == 0 else 1   # with pinned MANDATORY rules: at most one more
        for d in DUTIES:   # event matched (at most 2 non-pinned rules per reply)
            if d in events and d not in shown and d not in done and d not in dismissed and rows[d]["snooze_until"] <= turn_n and len(shown) < npin + extra:
                shown.append(d)
        if per_turn > 0 and npin == 0 and len(shown) < 2:   # round-robin filler: next rule in the cycle
            for i in range(len(DUTIES)):
                d = DUTIES[(rr + i) % len(DUTIES)]
                if d in shown or d in done or d in dismissed or rows[d]["snooze_until"] > turn_n:
                    continue
                shown.append(d); rr = (rr + i + 1) % len(DUTIES)
                break
        out = []
        for d in shown:
            s = rows[d]
            s.update(shown=s["shown"] + 1, pending=2 if (applicable.get(d) or d in events) else 1, last_shown_turn=turn_n, last_shown_t=now)
            out.append(mandatory_text(d, s["ignored"]) if s["pinned"] else rule_text(d))
        for d in DUTIES:
            s = rows[d]
            c.execute("insert or replace into dr_duty values(?,?,?,?,?,?,?,?,?,?,?)",
                      (user, scope, d, s["shown"], s["ignored"], s["done_n"], s["pending"], s["pinned"], s["last_shown_turn"], s["last_shown_t"], s["snooze_until"]))
        c.execute("insert or replace into dr_scope values(?,?,?,?)", (user, scope, turn_n, rr))
        c.execute("commit")
        if cube_complied:
            _episode_complied(user)
        return {"id": "duty_rules", "severity": "critical", "rules": out} if out else {}
    except Exception as e:
        try:
            c.execute("rollback")
        except Exception:
            pass
        print("[duty_rules] skipped: %s" % type(e).__name__, flush=True)
        return {}
    finally:
        if c is not None:
            c.close()


def cube_duty_cooldown():
    """Turns to keep the soft cube rule down after a real cube or cube_nothing. Default 4."""
    try:
        n = int(os.environ.get("SKV_CUBE_DUTY_COOLDOWN", "4") or 4)
    except (TypeError, ValueError):
        n = 4
    return max(0, n)


def note_closed(user, scope, duty, db=None, turn_no=None):
    """Reset a duty after it was closed outside /remember (for example L2 auto-close in duty_close.settle).

    This mirrors the done branch of on_turn without requiring that turn's request fields.
    Never raises; returns False on error.
    """
    scope = (scope or "")[:80]
    if not user or duty not in DUTIES or not enabled():
        return False
    c = None
    try:
        c = _db(db)
        c.execute("begin immediate")
        if turn_no is None:
            row = c.execute("select turn_n from dr_scope where user=? and scope=?", (user, scope)).fetchone()
            cur = int(row[0] or 0) if row else 0
        else:
            cur = int(turn_no or 0)
        # No scope row means we still create the duty row at turn 0; harmless and matches on_turn behavior.
        if duty == "cube":
            cool = cube_duty_cooldown()
        elif duty in ("l1", "l2", "profile"):
            cool = int(cfg("close_pause"))
        else:
            cool = 0
        key = "select shown, ignored, done_n, pending, pinned, last_shown_turn, last_shown_t, snooze_until from dr_duty where user=? and scope=? and duty=?"
        x = c.execute(key, (user, scope, duty)).fetchone()
        if x:
            s = dict(zip(("shown", "ignored", "done_n", "pending", "pinned", "last_shown_turn", "last_shown_t", "snooze_until"), x))
        else:
            s = {"shown": 0, "ignored": 0, "done_n": 0, "pending": 0, "pinned": 0, "last_shown_turn": -10 ** 6, "last_shown_t": 0.0, "snooze_until": 0}
        # Idempotent: avoid double-increment when on_turn already registered the same close earlier in the same turn.
        if s["ignored"] == 0 and s["pinned"] == 0 and s["pending"] == 0 and s["snooze_until"] > cur:
            c.execute("commit")
            return False
        s.update(ignored=0, pinned=0, pending=0, done_n=s["done_n"] + 1, snooze_until=cur + cool)
        c.execute("insert or replace into dr_duty values(?,?,?,?,?,?,?,?,?,?,?)",
                  (user, scope, duty, s["shown"], s["ignored"], s["done_n"], s["pending"], s["pinned"], s["last_shown_turn"], s["last_shown_t"], s["snooze_until"]))
        # Ensure a dr_scope row exists so subsequent turns start from a known turn counter.
        row = c.execute("select turn_n from dr_scope where user=? and scope=?", (user, scope)).fetchone()
        if row is None:
            c.execute("insert or replace into dr_scope values(?,?,?,?)", (user, scope, cur, 0))
        c.execute("commit")
        return True
    except Exception:
        try:
            if c is not None:
                c.execute("rollback")
        except Exception:
            pass
        return False
    finally:
        if c is not None:
            c.close()


def _scope_turn(c, user, scope):
    row = c.execute("select turn_n from dr_scope where user=? and scope=?", (user, scope)).fetchone()
    return int(row[0] or 0) if row else 0


def _zero_other_scopes(c, user, scope, cool=0):
    """Compliance on one session also clears a pinned (overdue) line left on the account's other sessions.

    Each other scope snoozes from its own turn counter, not from a shared far-future value.
    """
    for sc, done_n in c.execute("select scope, done_n from dr_duty where user=? and duty='cube' and scope!=?", (user, scope)):
        until = _scope_turn(c, user, sc) + int(cool or 0)
        c.execute(
            "update dr_duty set ignored=0, pinned=0, pending=0, done_n=?, snooze_until=? where user=? and scope=? and duty='cube'",
            (int(done_n or 0) + 1, until, user, sc),
        )


def _episode_complied(user):
    try:
        from app.cube_reminder_core import note_complied
        note_complied(user)
    except Exception:
        return


def note_cube_published(user, db=None):
    """cube_create succeeded for this account. Soft-zero duty=cube on every scope.

    The create request does not call on_turn and does not set cube_created. The next
    remember only noticed the row while pending was still set, so a publish between
    shows left the overdue line in place. Never raises.
    """
    if not (user or "").strip():
        return False
    c = None
    try:
        c = _db(db)
        c.execute("begin immediate")
        cool = cube_duty_cooldown()
        rows = c.execute("select scope, done_n from dr_duty where user=? and duty='cube'", (user,)).fetchall()
        for sc, done_n in rows:
            until = _scope_turn(c, user, sc) + cool
            c.execute(
                "update dr_duty set ignored=0, pinned=0, pending=0, done_n=?, snooze_until=? where user=? and scope=? and duty='cube'",
                (int(done_n or 0) + 1, until, user, sc),
            )
        c.execute("commit")
        _episode_complied(user)
        return True
    except Exception:
        try:
            if c is not None:
                c.execute("rollback")
        except Exception:
            pass
        return False
    finally:
        if c is not None:
            c.close()


def stats(user, scope=None, db=None):
    """Debug/ops: per duty counters for an account (no secrets)."""
    c = _db(db)
    try:
        q = "select scope, duty, shown, ignored, done_n, pinned from dr_duty where user=?" + (" and scope=?" if scope else "")
        return [dict(zip(("scope", "duty", "shown", "ignored", "done", "pinned"), r)) for r in c.execute(q, (user, scope) if scope else (user,))]
    finally:
        c.close()
