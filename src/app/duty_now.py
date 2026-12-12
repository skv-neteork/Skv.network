"""One duty per turn, and a context gate after the fourth miss.

The server does not write a semantic summary. For an L1 or L2 debt the
packet is the how-to, the verbatim >>> marks, and the source event ids.
The agent sends one text field. The server stitches any missing marks.
"""
import contextvars
import json
import re
import sqlite3

GATE_AT = 4
URGENT_EVERY = 10
_REQ = contextvars.ContextVar("skv_duty_now_req", default=None)
_STITCHED = contextvars.ContextVar("skv_duty_stitched", default=None)
_CUBE_ID = re.compile(r"cube_[0-9a-fA-F]{8,}")

_DROP = ("duties", "profile_duties", "profile_check", "summary_build", "summary_due")
_PRIORITY = {
    "rejected": 1,
    "gate": 2,
    "l1": 3,
    "l2": 3,
    "profile": 4,
    "unsealed": 5,
    "cube": 6,
    "vote": 7,
    "other": 8,
}
_LABEL = {1: "P1", 2: "P2", 3: "P3", 4: "P4", 5: "P5", 6: "P5", 7: "P5", 8: "P5"}


def set_request(**fields):
    return _REQ.set(fields)


def reset_request(token):
    if token is not None:
        try:
            _REQ.reset(token)
        except Exception:
            pass


def request():
    return _REQ.get() or {}


def store_stitched(l1, l2):
    """Remember the text that /remember will store, so the pack checks the same string."""
    _STITCHED.set((str(l1 or ""), str(l2 or "")))


def take_stitched():
    got = _STITCHED.get()
    _STITCHED.set(None)
    return got


def stitch_marks(text, marks):
    """Append every verbatim mark the agent's text does not already contain."""
    body = str(text or "").rstrip()
    extra = []
    for mark in marks or []:
        line = str(mark or "").strip()
        if line and line not in body:
            extra.append(line)
    if not extra:
        return body
    if not body:
        return "\n".join(extra)
    return body + "\n" + "\n".join(extra)


def marks_for(user, source_ids):
    try:
        from app.turn_pack import _raw_mark_text
        from app.t89_rules import critical_marks
        if isinstance(source_ids, (list, tuple)):
            raw_ids = list(source_ids)
        else:
            raw_ids = [x for x in str(source_ids or "").replace(",", " ").split() if x]
        return critical_marks(_raw_mark_text(user, raw_ids))
    except Exception:
        return []


def _ids_present(source_ids):
    if isinstance(source_ids, (list, tuple)):
        return any(str(x or "").strip() for x in source_ids)
    return bool(str(source_ids or "").strip())


def prepare_summaries(user, l1, l2, source_ids, session="", db=""):
    """The agent's text, with every known >>> mark stitched in. No server draft."""
    req = request()
    edit1 = str(req.get("l1_edit") or "").strip()
    edit2 = str(req.get("l2_edit") or "").strip()
    body1 = edit1 or str(l1 or "").strip()
    body2 = edit2 or str(l2 or "").strip()
    if not body1 and not body2:
        return "", ""
    if not _ids_present(source_ids):
        try:
            import os
            from app.turn_pack import _DEFAULT_DB, _l1_freeze_load
            path = db or os.environ.get("SKV_TURN_PACK_DB") or ""
            if not path and os.path.isdir(os.path.dirname(_DEFAULT_DB)):
                path = _DEFAULT_DB
            frozen = _l1_freeze_load(path, user, session or "s")
            if frozen:
                source_ids = frozen
        except Exception:
            pass
    marks = marks_for(user, source_ids)
    # Stitch only into text the agent actually sent. An empty side stays empty.
    out1 = stitch_marks(body1, marks) if body1 else ""
    out2 = stitch_marks(body2, marks) if body2 else ""
    return out1, out2


def _yes(value):
    if value is True:
        return True
    return str(value or "").strip().lower() in ("1", "true", "yes", "all")


def _action_ok(value):
    text = str(value or "").strip().lower()
    return text in ("ok", "accept", "yes", "1", "true")


def _directive(message):
    try:
        from app.turn_diet17 import is_directive
        return bool(is_directive(message or ""))
    except Exception:
        words = str(message or "").lower().split()
        return any(w in ("стоп", "откат", "stop", "rollback", "отмена") for w in words)


def _prohibition(fact):
    if isinstance(fact, dict):
        if str(fact.get("kind") or "") == "prohibition":
            return True
        text = str(fact.get("fact") or fact.get("text") or fact.get("line") or "")
    else:
        text = str(fact or "")
    low = text.lower()
    return "must_not" in low or low.startswith("never ") or "prohibition" in low


def _blob(duty):
    if isinstance(duty, str):
        return duty
    if isinstance(duty, dict):
        return " ".join(str(duty.get(k) or "") for k in ("id", "kind", "do", "note", "text", "signal"))
    return ""


def _kind_of(duty):
    if isinstance(duty, dict):
        did = str(duty.get("id") or duty.get("kind") or "").strip().lower()
    else:
        did = ""
    blob = (_blob(duty) + " " + did).lower()
    if did in ("missed_turns", "unsealed_gap") or "unsealed" in blob or "missed_turns" in blob:
        return "unsealed"
    if "profile" in blob:
        return "profile"
    if did in ("l2", "l2_summary") or ("l2" in blob and "l1" not in blob):
        return "l2"
    if did in ("l1", "l1_overdue", "summary_due") or "l1" in blob or "summary_due" in blob:
        return "l1"
    if "vote" in blob:
        return "vote"
    if "cube" in blob:
        return "cube"
    return "other"


def _ids_of(raw):
    if isinstance(raw, (list, tuple)):
        return [str(x).split("::")[-1] for x in raw if str(x).strip()]
    return [x.split("::")[-1] for x in str(raw or "").replace(",", " ").split() if x and x != "<ev ids>"]


def _how(level):
    try:
        from app.t89_rules import summary_steps
        return summary_steps(level)
    except Exception:
        return ["Copy every >>> mark verbatim.", "Send your own text in l2_edit or l1_summary."]


def author_cube(explicit=""):
    if str(explicit or "").strip():
        return str(explicit).strip()
    try:
        from app.cube_harvest import CUBE_ID, latest_cube_id
        from app.t89_rules import AUTHOR_CUBE
        live = latest_cube_id(AUTHOR_CUBE)
        # A failed lookup returns the harvest cube, not the author cube.
        if not live or live == CUBE_ID:
            return AUTHOR_CUBE
        return live
    except Exception:
        return "cube_8ca30802c689"


def collect(resp, state):
    """Open debts, highest priority first. The packet is mechanical, not a summary."""
    resp = resp if isinstance(resp, dict) else {}
    state = state or {}
    items = []
    due = resp.get("summary_due") if isinstance(resp.get("summary_due"), dict) else {}
    built = resp.get("summary_build") if isinstance(resp.get("summary_build"), dict) else {}
    marks = list(built.get("marks") or [])
    ids = _ids_of(due.get("l1_source_event_ids") or built.get("source_event_ids") or "")
    if due.get("l1") or due.get("l1_pending"):
        items.append({
            "kind": "l1", "id": "l1", "marks": marks, "source_event_ids": ids,
            "how": _how(1),
            "do": "turn(l1_summary=\"<your stages>\") — the server stitches every >>> mark",
        })
    if due.get("l2") or (built.get("level") == 2 and not built.get("ok")):
        items.append({
            "kind": "l2", "id": "l2", "marks": marks, "source_event_ids": ids,
            "how": _how(2),
            "do": "turn(l2_edit=\"<your text>\") — the server stitches every >>> mark",
        })
    for row in resp.get("profile_duties") or []:
        if not isinstance(row, dict):
            continue
        items.append({
            "kind": "profile",
            "id": row.get("id") or "profile",
            "do": row.get("do") or "profile op confirm, retract (reason>=5) or dismiss",
            "row_ids": row.get("ids") or [],
            "how": ["One profile op per row. id is prof:p_... . retract needs reason of at least 5 characters."],
        })
    cube = resp.get("cube") if isinstance(resp.get("cube"), dict) else {}
    if cube.get("cube_id"):
        cid = str(cube["cube_id"])
        items.append({
            "kind": "vote", "id": "vote", "cube_id": cid,
            "do": "cube_vote(cube_id=\"%s\") or duty=vote_nothing with a reason" % cid,
            "how": ["Say whether the cube you just used was right."],
        })
    for duty in resp.get("duties") or []:
        kind = _kind_of(duty)
        if kind == "vote" and cube.get("cube_id"):
            continue
        item = {"kind": kind, "id": kind}
        if isinstance(duty, dict):
            item["id"] = duty.get("id") or kind
            if duty.get("do"):
                item["do"] = duty["do"]
            if duty.get("n") is not None:
                item["n"] = duty["n"]
            if duty.get("refs"):
                item["refs"] = duty["refs"]
            if duty.get("ids"):
                item["row_ids"] = duty["ids"]
        else:
            item["do"] = " ".join(str(duty).split())[:240]
        if kind == "vote" and not item.get("cube_id"):
            found = _CUBE_ID.search(_blob(duty))
            if found:
                item["cube_id"] = found.group(0)
        if kind == "cube" and "author_cube" not in item:
            item["author_cube"] = ""
        items.append(item)
    rejected = state.get("rejected")
    if isinstance(rejected, dict) and rejected.get("id"):
        items.append({
            "kind": "rejected",
            "id": rejected.get("id"),
            "do": "fix the missing fields and send the same close again",
            "missing": rejected.get("missing") or [],
            "how": ["The last close was REJECTED. The missing list is exact."],
        })
    gate_kind = str(state.get("gate_kind") or "")
    if gate_kind:
        for item in items:
            if item.get("kind") == gate_kind:
                item["gate_hit"] = True
    return items


def _rank(item, state):
    kind = item.get("kind") or "other"
    if item.get("gate_hit"):
        base = _PRIORITY["gate"]
    else:
        base = _PRIORITY.get(kind, 8)
    reminded = int((state.get("miss") or {}).get(kind) or 0)
    return (base, -reminded)


def pick(items, state):
    if not items:
        return None, 0
    chosen = min(items, key=lambda item: _rank(item, state))
    return chosen, max(0, len(items) - 1)


def _render(item, state, queued, author=""):
    kind = item.get("kind") or "other"
    pri = _PRIORITY["gate"] if item.get("gate_hit") else _PRIORITY.get(kind, 8)
    reminded = int((state.get("miss") or {}).get(kind) or 0)
    draft = {}
    if kind in ("l1", "l2", "rejected"):
        draft = {
            "how": item.get("how") or _how(2 if kind == "l2" else 1),
            "marks": list(item.get("marks") or []),
            "source_event_ids": list(item.get("source_event_ids") or []),
        }
    elif kind == "cube":
        cube_id = author_cube(author or item.get("author_cube") or "")
        draft = {"author_cube": cube_id, "how": item.get("how") or ["Follow the author cube, then cube_create."]}
        item = dict(item)
        item["do"] = item.get("do") or (
            "cube_get(cube_id=\"%s\") then cube_create(..., author_cube=\"%s\") or duty=cube_nothing with a reason"
            % (cube_id, cube_id)
        )
    elif kind == "vote":
        draft = {"cube_id": item.get("cube_id") or "", "how": item.get("how") or ["Vote on the cube you used."]}
    elif kind == "profile":
        draft = {"ids": list(item.get("row_ids") or []), "how": item.get("how") or []}
    out = {
        "id": item.get("id") or kind,
        "kind": kind,
        "priority": _LABEL.get(pri, "P5"),
        "reminded": reminded,
        "gate_at": GATE_AT,
        "queued": queued,
        "do": item.get("do") or "",
        "draft": draft,
    }
    if item.get("n") is not None:
        out["n"] = item["n"]
    if item.get("refs"):
        out["refs"] = item["refs"]
    if item.get("missing"):
        out["missing"] = item["missing"]
    return out


def _close_result(resp, ctx):
    """What this call tried to close, if it tried. None when the call only read."""
    req = request()
    ctx = ctx or {}
    profile_sent = bool(req.get("profile_sent") or ctx.get("profile_sent"))
    if profile_sent:
        applied = resp.get("profile_applied") if isinstance(resp.get("profile_applied"), list) else []
        if applied:
            noop = all(isinstance(a, dict) and a.get("result") == "ACCEPTED_NOOP" for a in applied)
            return {
                "status": "ACCEPTED_NOOP" if noop else "ACCEPTED",
                "id": "profile",
                "kind": "profile",
                "profile_version": resp.get("profile_version") or "",
            }
        errors = resp.get("profile_errors") or []
        ignored = resp.get("profile_ignored") if isinstance(resp.get("profile_ignored"), list) else []
        if errors or ignored:
            missing = []
            for item in ignored:
                if isinstance(item, dict):
                    reason = item.get("reason") or "rejected"
                    missing.append({"field": reason, "hint": reason})
            if not missing:
                missing = [{"field": "profile", "hint": str(errors[0])[:300] if errors else "profile op was not written"}]
            return {"status": "REJECTED", "id": "profile", "kind": "profile", "missing": missing}
    edit2 = str(req.get("l2_edit") or ctx.get("l2_edit") or "").strip()
    edit1 = str(req.get("l1_edit") or ctx.get("l1_edit") or "").strip()
    sum2 = str(req.get("l2_summary") or ctx.get("l2_summary") or "").strip()
    sum1 = str(req.get("l1_summary") or ctx.get("l1_summary") or "").strip()
    if (_yes(req.get("l2_ok")) or _yes(ctx.get("l2_ok")) or _action_ok(req.get("l2_action") or ctx.get("l2_action"))) and not (edit2 or sum2):
        return {
            "status": "REJECTED", "id": "l2", "kind": "l2",
            "missing": [{"field": "l2_edit", "hint": "send your own text in l2_edit or l2_summary. l2_ok does not accept a server draft"}],
        }
    if (_yes(req.get("l1_ok")) or _yes(ctx.get("l1_ok")) or _action_ok(req.get("l1_action") or ctx.get("l1_action"))) and not (edit1 or sum1):
        return {
            "status": "REJECTED", "id": "l1", "kind": "l1",
            "missing": [{"field": "l1_summary", "hint": "send your own text in l1_summary or l1_edit. l1_ok does not accept a server draft"}],
        }
    edit2 = edit2 or sum2
    edit1 = edit1 or sum1
    built = resp.get("summary_build") if isinstance(resp.get("summary_build"), dict) else None
    if edit2 or (edit1 and not edit2):
        level = "l2" if edit2 else "l1"
        if built and not built.get("ok"):
            missing = [{"field": "summary", "exact": str(x)} for x in (built.get("missing") or [])]
            return {"status": "REJECTED", "id": level, "kind": level, "missing": missing}
        text = edit2 or edit1
        if built and built.get("ok"):
            return {"status": "ACCEPTED", "id": level, "kind": level}
        if len(text) >= 20:
            return {"status": "ACCEPTED", "id": level, "kind": level}
        return {
            "status": "REJECTED", "id": level, "kind": level,
            "missing": [{"field": "text", "hint": "send at least 20 characters of your own summary"}],
        }
    if _yes(req.get("unsealed_ack") or ctx.get("unsealed_ack")):
        return {"status": "ACCEPTED", "id": "unsealed", "kind": "unsealed"}
    ack = str(req.get("duty_ack") or ctx.get("duty_ack") or "").strip()
    if ack:
        kind = ack.split(":", 1)[0].lower()
        if kind in ("l1", "l2"):
            return {
                "status": "REJECTED", "id": kind, "kind": kind,
                "missing": [{"field": "text", "hint": "send l1_summary or l2_edit. duty_ack does not accept a summary"}],
            }
        if kind in ("profile", "pd", "prof") or kind.startswith("pd_") or kind.startswith("prof"):
            return {
                "status": "REJECTED", "id": "profile", "kind": "profile",
                "missing": [{"field": "profile", "hint": "send profile=[{op,id,reason}]. duty_ack does not change a row"}],
            }
        if kind in ("unsealed", "missed_turns", "unsealed_gap", "all"):
            return {"status": "ACCEPTED", "id": "unsealed", "kind": "unsealed"}
        reason = str(ctx.get("duty_reason") or req.get("duty_reason") or "")
        if kind in ("cube", "vote") and len(reason.strip()) < 5:
            return {
                "status": "REJECTED", "id": kind, "kind": kind,
                "missing": [{"field": "duty_reason", "hint": "duty_ack for this debt needs duty_reason of at least 5 characters"}],
            }
        return {"status": "ACCEPTED", "id": ack, "kind": kind if kind in _PRIORITY else "other"}
    return None


def _blank_context(resp):
    facts = resp.get("facts")
    if isinstance(facts, list):
        resp["facts"] = [f for f in facts if _prohibition(f)][:3]
    else:
        resp["facts"] = []
    resp["cubes"] = []
    for key in ("feed", "social", "l2_blocks", "l3", "l2_context"):
        if key in resp:
            resp[key] = [] if isinstance(resp.get(key), list) else ""
    profile = resp.get("profile")
    if isinstance(profile, list):
        resp["profile"] = [row for row in profile if _prohibition(row)][:3]
    if "ctx" in resp:
        resp["ctx"] = _scrub_memory(resp.get("ctx"))
    for key in ("recall", "facts_seen", "cube_picks"):
        if key in resp:
            resp[key] = _scrub_memory(resp.get(key))


def _scrub_memory(value):
    """Drop historical memory and keep prohibition lines."""
    if isinstance(value, list):
        return [item for item in value if _prohibition(item)][:3]
    if isinstance(value, str):
        return "\n".join(line for line in value.splitlines() if _prohibition(line))[:800]
    if isinstance(value, dict):
        kept = {}
        for key, item in value.items():
            scrubbed = _scrub_memory(item)
            if scrubbed:
                kept[key] = scrubbed
        return kept
    return ""


def _load(db, user, session):
    if not db:
        return {"miss": {}, "turn": 0, "urgent_turn": 0}
    try:
        c = sqlite3.connect(db, timeout=5)
        try:
            c.execute("CREATE TABLE IF NOT EXISTS duty_now_state (k TEXT PRIMARY KEY, v TEXT)")
            row = c.execute("SELECT v FROM duty_now_state WHERE k=?", (_key(user, session),)).fetchone()
        finally:
            c.close()
        if not row or not row[0]:
            return {"miss": {}, "turn": 0, "urgent_turn": 0}
        data = json.loads(row[0])
        if not isinstance(data, dict):
            return {"miss": {}, "turn": 0, "urgent_turn": 0}
        data.setdefault("miss", {})
        return data
    except Exception:
        return {"miss": {}, "turn": 0, "urgent_turn": 0}


def _save(db, user, session, state):
    if not db:
        return
    try:
        c = sqlite3.connect(db, timeout=5)
        try:
            c.execute("CREATE TABLE IF NOT EXISTS duty_now_state (k TEXT PRIMARY KEY, v TEXT)")
            c.execute(
                "INSERT OR REPLACE INTO duty_now_state (k, v) VALUES (?,?)",
                (_key(user, session), json.dumps(state, ensure_ascii=False)),
            )
            c.commit()
        finally:
            c.close()
    except Exception:
        return


def _key(user, session):
    return (str(user or "env") + "|" + str(session or "s"))[:160]


def apply(resp, ctx=None):
    """Fold the reminder blocks into one duty_now. Gate facts and cubes from the 4th miss.

    Never drops the seal, the saved flag, prohibition lines, or duty_now.
    A close in this same call lifts the gate. urgent_context works once per 10 turns.
    Stop and rollback directives are not gated. verbose keeps the old blocks.
    """
    if not isinstance(resp, dict):
        return resp
    if resp.get("status") == 401:
        return resp
    ctx = dict(ctx or {})
    req = request()
    for name in ("l2_edit", "l1_edit", "l1_summary", "l2_summary", "l1_ok", "l2_ok", "l1_action", "l2_action", "duty_ack", "unsealed_ack", "urgent_context", "profile_sent", "duty_reason"):
        if name not in ctx and name in req:
            ctx[name] = req[name]
    own_state = "state" not in ctx
    state = ctx["state"] if not own_state else _load(ctx.get("state_db") or "", ctx.get("user") or "", ctx.get("session") or "")
    replaced = False
    if not isinstance(state, dict):
        state = {"miss": {}, "turn": 0, "urgent_turn": 0}
        replaced = True
    state.setdefault("miss", {})
    state["turn"] = int(state.get("turn") or 0) + 1
    result = _close_result(resp, ctx)
    accepted = bool(result) and str(result.get("status") or "").startswith("ACCEPTED")
    if result:
        resp["duty_result"] = {k: v for k, v in result.items() if k != "kind"}
        kind = result.get("kind") or "other"
        if accepted:
            state["miss"][kind] = 0
            state["rejected"] = None
            state["gate_kind"] = ""
        else:
            state["rejected"] = {"id": result.get("id") or kind, "missing": result.get("missing") or []}
    items = collect(resp, state)
    if accepted:
        kind = result.get("kind")
        items = [item for item in items if item.get("kind") != kind and str(item.get("id")) != str(result.get("id"))]
    chosen, queued = pick(items, state)
    message = ctx.get("message") or req.get("message") or ""
    bypass = _directive(message)
    urgent = _yes(ctx.get("urgent_context"))
    if urgent and not bypass:
        last = int(state.get("urgent_turn") or 0)
        if last == 0 or state["turn"] - last >= URGENT_EVERY:
            bypass = True
            state["urgent_turn"] = state["turn"]
            resp["urgent_context"] = "used"
        else:
            resp["urgent_context"] = "spent"
    rejected_now = bool(result and result.get("status") == "REJECTED")
    closed_chosen = bool(
        accepted and chosen and (
            chosen.get("kind") == result.get("kind") or str(chosen.get("id")) == str(result.get("id"))
        )
    )
    if chosen and not rejected_now and not closed_chosen:
        kind = chosen.get("kind") or "other"
        state["miss"][kind] = int(state["miss"].get(kind) or 0) + 1
        if int(state["miss"][kind]) >= GATE_AT:
            state["gate_kind"] = kind
    gated = False
    # A close in this call lifts the gate even when another debt remains.
    # A REJECTED close gets one full turn before the counter moves.
    if chosen and not bypass and not rejected_now and not accepted:
        kind = chosen.get("kind") or "other"
        gated = int(state["miss"].get(kind) or 0) >= GATE_AT
    if gated:
        _blank_context(resp)
        resp["context_gate"] = "GATED"
    else:
        resp.pop("context_gate", None)
    if chosen:
        resp["duty_now"] = _render(chosen, state, queued, ctx.get("author_cube") or "")
        resp["duty_now"]["reminded"] = int(state["miss"].get(chosen.get("kind") or "other") or 0)
        resp["next_step"] = resp["duty_now"].get("do") or ""
    else:
        resp.pop("duty_now", None)
        if accepted:
            kind = str(result.get("kind") or "")
            step = str(resp.get("next_step") or "")
            if kind and step.startswith("close duty %s" % kind):
                resp["next_step"] = "%s accepted." % kind.upper()
    try:
        from app.cubes_v2 import finish_rate_hint
        finish_rate_hint(ctx.get("user") or "", bool(chosen and chosen.get("kind") == "vote"))
    except Exception:
        pass
    if not ctx.get("verbose"):
        for key in _DROP:
            resp.pop(key, None)
    if own_state:
        _save(ctx.get("state_db") or "", ctx.get("user") or "", ctx.get("session") or "", state)
    elif replaced and isinstance(ctx.get("state"), dict):
        ctx["state"].clear()
        ctx["state"].update(state)
    return resp
