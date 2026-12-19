"""GB-36 C8 context block. Everything here is off unless SKV_CTX_V2 is on.

Flag off: index_text and maybe_attach return their input unchanged and do not
open a database. No embedding call lives in this module.
"""
import hashlib
import os
import re
import sqlite3
import time
from concurrent.futures import ThreadPoolExecutor

_ON = {"1", "on", "true", "yes"}

# Agent overlay. Shown only inside the ctx block when the flag is on.
# Source of truth is the English text in prompt_template_C8.md.
# prompt_template_C8_gemini.md is a backup and is not read.
# search_as inside the overlay stays in the memory's base language.
_PROMPT_PATH = "/root/gb35/prompt_template_C8.md"
_PROTOCOL_FALLBACK = """## HOW TO WORK WITH CONTEXT AND MEMORY (SKV)

### 1. Pick facts from the candidate list (0–3)
The `[MEMORY CANDIDATES]` block gives you 12–15 short one-line records from memory.
* **Presumption of emptiness:** Use in the reply, and return in `used_ids`, **only** the records (from 0 to 3) that **directly** help answer the user's current line or hold critical background.
* **Do not force a match:** If no candidate is about this line, leave `used_ids: []`. Leaving a fact unsaid is better than answering from noise.
* **Flag `[LOW_CONFIDENCE]`:** If the whole pool is marked with this flag (the server's signal that relevant records are probably missing), be twice as strict. Take a fact only when you are sure it is useful.

### 2. Write the search query (`search_as` and associations)
When you close the turn, write `search_as` (strictly 12–20 words, no lead-in) with the **two-thesis formula**:
1. **Thesis 1 (direct intent):** the concrete point of the user's current situation or question.
2. **Thesis 2 (domain / role anchor):** 3–5 keywords for the field, profession, project, or standing context this line belongs to.
Write `search_as` itself in the memory's base language.
*Example:* User mentions checking a patient consult → search_as: Patient consultation in emergency department; doctor, medicine, user's work
*If the line is empty ("ok", "got it", "next"):* send `-` as `search_as`.

### 3. Handle reminders (`[PENDING REMINDERS]`)
If the server passed active reminders with status `PENDING_REVIEW`:
* **Judge fit:** Show a reminder to the user only when it fits the current conversation, or when it does not pull them off an urgent task.
* **Return one fixed status** for each reminder id you were given, at the end of the turn:
  * `DONE` — done, discussed, or no longer relevant (do not show it again).
  * `SNOOZE(N)` — show it again after `N` turns (use when now is a bad time, for example `SNOOZE(5)`).
  * `KEEP` — leave the queue unchanged (the reminder was not shown and its condition has not arrived).
"""


def protocol_text():
    """English agent overlay. The file wins; the fallback is that same text."""
    path = os.environ.get("SKV_CTX_PROMPT") or _PROMPT_PATH
    try:
        with open(path, encoding="utf-8") as fh:
            text = fh.read().strip()
        if text:
            return text
    except OSError:
        pass
    return _PROTOCOL_FALLBACK.strip()

EXPAND_HINT = "Need more than a line? Put +mN in used_ids on your next turn (e.g. used_ids=\"m2,+m3\"); that turn returns ctx.expand with the L1 chunk and raw text. Use it only when the one-liner is not enough."

_SEAL_INLINE = re.compile(r"🔐\s*SKV\s*\|[^\n]*")
_BOILER = re.compile(
    r"(?im)^[ \t]*(?:recap\s*:|tool recap\b|duty\s*=|duty_reason\b|reminder_status\b|"
    r"PENDING_REVIEW\b|\[LOW_CONFIDENCE\]|instructions to build\b|BUILD_PROGRESS\b).*$"
)
_STATUS = re.compile(r"(?im)^[ \t]*(?:verdict|status)\s*[:=].*$")
_SERVICE = re.compile(
    r"(?i)^\s*(?:q:\s*)?"
    r"(?:\[?(?:tool|tool_call|tool result|function_call)\b|"
    r"build[_ ](?:done|report)|BUILD_DONE|turn diagnostics|"
    r"diag(?:nostics)?:|verdict\s*[:=]|"
    r'\{\s*"(?:verdict|tool|seal|duties)")'
)
_SERVICE_KIND = {"tool", "tool_call", "build_report", "diagnostic", "diag", "system", "hook", "service"}
_SNOOZE = re.compile(r"^SNOOZE\((\d+)\)$")
_WS = re.compile(r"\s+")
_DIGITS = re.compile(r"\d+")


def enabled():
    return (os.environ.get("SKV_CTX_V2") or "").strip().lower() in _ON


def _on(name, default="0"):
    return (os.environ.get(name) if os.environ.get(name) is not None else default).strip().lower() in _ON


def _fparam(name, default):
    raw = os.environ.get(name)
    if raw is None or raw == "":
        return float(default)
    try:
        return float(raw)
    except (TypeError, ValueError):
        return float(default)


def _iparam(name, default):
    raw = os.environ.get(name)
    if raw is None or raw == "":
        return int(default)
    try:
        return int(raw)
    except (TypeError, ValueError):
        return int(default)


def b_cos():
    return _fparam("SKV_CTX_B_COS", 0.45)


def excl_turns():
    return _iparam("SKV_CTX_EXCL_TURNS", 6)


def fact_cos():
    return _fparam("SKV_CTX_FACT_COS", 0.55)


def z_cut_on():
    return _on("SKV_CTX_ZCUT", "0")


def z_value():
    return _fparam("SKV_CTX_Z", 2.5)


def z_low():
    return _fparam("SKV_CTX_Z_LOW", 3.0)


def remind_k():
    return _iparam("SKV_CTX_REMIND_K", 10)


def dup_cos():
    return _fparam("SKV_CTX_DUP_COS", 0.85)


def strip_meta(text):
    """Drop seals, overlay/duty lines, service statuses, and tool-recap lines.

    A line that is only the seal goes away. A seal glued onto a sentence is cut
    out and the sentence stays, including a decimal score.
    """
    s = str(text or "")
    if not s:
        return ""
    kept = []
    for line in s.splitlines():
        if re.match(r"^\s*🔐\s*SKV\b", line):
            continue
        if _BOILER.match(line) or _STATUS.match(line):
            continue
        line = _SEAL_INLINE.sub("", line)
        line = line.strip()
        if line:
            kept.append(line)
    return _WS.sub(" ", " ".join(kept)).strip()


def index_text(raw):
    """FTS/embedding text. Flag off returns the same string."""
    if not enabled():
        return raw
    return strip_meta(raw)


def one_line(text, tokens=25):
    """Short candidate line. tokens is len/2.5, the same estimator the ctxtest uses."""
    parts = strip_meta(text).split()
    out = []
    for word in parts:
        trial = " ".join(out + [word])
        if out and (len(trial) / 2.5) > tokens:
            break
        out.append(word)
    return " ".join(out)


def last_n_ids(ids, n=None):
    """First n distinct event ids. Caller passes newest-first."""
    if n is None:
        n = excl_turns()
    out = []
    for raw in ids or []:
        eid = str(raw or "").strip()
        if not eid or eid in out:
            continue
        out.append(eid)
        if len(out) >= n:
            break
    return out


def _cos(a, b):
    if not a or not b or len(a) != len(b):
        return 0.0
    dot = 0.0
    na = 0.0
    nb = 0.0
    for x, y in zip(a, b):
        dot += x * y
        na += x * x
        nb += y * y
    if na <= 0 or nb <= 0:
        return 0.0
    return dot / ((na ** 0.5) * (nb ** 0.5))


def z_stats(scores, z=2.5, z_low_value=3.0):
    """mu and sigma over the whole score vector. Population sigma.

    A candidate passes at mu + z*sigma. top_z < z_low_value marks low confidence.
    """
    xs = []
    for s in scores or []:
        try:
            xs.append(float(s))
        except (TypeError, ValueError):
            continue
    if not xs:
        return {"mu": 0.0, "sigma": 0.0, "cut": None, "top_z": 0.0, "low": True}
    mu = sum(xs) / len(xs)
    var = sum((x - mu) ** 2 for x in xs) / len(xs)
    sigma = var ** 0.5
    if sigma < 1e-9:
        return {"mu": mu, "sigma": 0.0, "cut": None, "top_z": 0.0, "low": True}
    top_z = (max(xs) - mu) / sigma
    return {"mu": mu, "sigma": sigma, "cut": mu + z * sigma, "top_z": top_z, "low": top_z < z_low_value}


def fetch_lists(fn_a, fn_b):
    """Run list A and list B at the same time. The caller ranks; this only overlaps them."""
    with ThreadPoolExecutor(max_workers=2) as pool:
        fa = pool.submit(fn_a)
        fb = pool.submit(fn_b)
        return fa.result(), fb.result()


_SUMMARY_MARK = re.compile(r"\[l[12]\]", re.I)
_SUMMARY_KIND = {"l1", "l2", "summary", "summary_l1", "summary_l2"}


def _is_summary_row(raw):
    if not isinstance(raw, dict):
        return False
    kind = str(raw.get("kind") or raw.get("layer") or "").lower()
    if kind in _SUMMARY_KIND:
        return True
    text = str(raw.get("text") or raw.get("fact") or raw.get("summary") or "")
    return bool(_SUMMARY_MARK.search(text))


def _is_service_row(raw):
    if not isinstance(raw, dict):
        return False
    kind = str(raw.get("kind") or raw.get("layer") or "").lower()
    if kind in _SERVICE_KIND:
        return True
    src = str(raw.get("source") or raw.get("src") or "").lower()
    if src.startswith(("hook", "server_fallback", "tool")):
        return True
    text = str(raw.get("text") or raw.get("fact") or raw.get("summary") or "")
    return bool(_SERVICE.search(text))


def downrank(items):
    """Q/A rows first. Service rows move after normal rows, then summaries last.

    SKV_CTX_SERVICE_DOWN defaults to 1. Turning it off restores the old
    two-way order: non-summary rows in original order, then summary rows.
    """
    if (os.environ.get("SKV_CTX_SERVICE_DOWN", "1") or "1").strip().lower() in _ON:
        qa, service, summ = [], [], []
        for raw in items or []:
            if _is_summary_row(raw):
                summ.append(raw)
            elif _is_service_row(raw):
                service.append(raw)
            else:
                qa.append(raw)
        return qa + service + summ
    qa, summ = [], []
    for raw in items or []:
        (summ if _is_summary_row(raw) else qa).append(raw)
    return qa + summ


def _as_item(raw):
    if not isinstance(raw, dict):
        return None
    eid = str(raw.get("event_id") or raw.get("ev") or "").strip()
    if eid.startswith("ev:"):
        eid = eid[3:]
    if not eid:
        return None
    text = str(raw.get("text") or raw.get("fact") or raw.get("summary") or "")
    cos = raw.get("cos")
    if cos is None and raw.get("score") is not None:
        cos = raw.get("score")
    item = {
        "event_id": eid,
        "text": text,
        "cos": cos,
        "vec": raw.get("vec"),
    }
    return item


def from_facts(facts, cap=15):
    """Split already-retrieved hits into list A and list B. No new vector search.

    The first eight stay in A. The rest go to B with cos 1.0 so a cosine floor
    does not drop a hit the turn already has. source for the block is turn_facts.
    """
    rows = downrank(facts or [])
    a, b = [], []
    for i, raw in enumerate(rows):
        if i >= cap:
            break
        item = _as_item(raw)
        if not item:
            continue
        if len(a) < 8:
            a.append(item)
        else:
            item = dict(item)
            item["cos"] = 1.0
            b.append(item)
    return a, b


def _top(items, n, skip, pred=None):
    out = []
    for raw in items or []:
        item = _as_item(raw)
        if not item or item["event_id"] in skip:
            continue
        if pred and not pred(item):
            continue
        out.append(item)
        if len(out) >= n:
            break
    return out


def _near_dup(kept, item, limit):
    vec = item.get("vec")
    if not vec:
        return False
    for prev in kept:
        if prev.get("vec") and _cos(prev["vec"], vec) > limit:
            return True
    return False


def build_block(list_a, list_b, facts=None, exclude=None, b_scores=None, cos_b=None, fact_min=None,
                zcut=None, z=None, z_low_value=None, dup=None, cap=15, words=None):
    """Two lists, not one blended rank. A is baseline top-8 with no cosine floor.

    B is top-8 after its own floor: fixed cos, or z-score when zcut is on.
    Union keeps A then new B rows. Near-duplicates need a vec; without one the
    row stays. Facts that are not already in the block are f1.. and share the cap.
    """
    if words is None:
        words = _iparam("SKV_CTX_WORDS", 38)
    if cos_b is None:
        cos_b = b_cos()
    if fact_min is None:
        fact_min = fact_cos()
    if zcut is None:
        zcut = z_cut_on()
    if z is None:
        z = z_value()
    if z_low_value is None:
        z_low_value = z_low()
    if dup is None:
        dup = dup_cos()
    skip = set(exclude or [])
    list_a = downrank(list_a)
    list_b = downrank(list_b)
    facts = downrank(facts)
    chosen_a = _top(list_a, 8, skip)
    stats = z_stats(b_scores if b_scores is not None else [it.get("cos") for it in (list_b or []) if isinstance(it, dict)], z, z_low_value)
    if zcut:
        cut = stats["cut"]
        def pred(item, floor=cut):
            if floor is None:
                return False
            try:
                return float(item.get("cos")) >= floor
            except (TypeError, ValueError):
                return False
        chosen_b = _top(list_b, 8, skip, pred)
        low = bool(stats["low"])
    else:
        def pred(item, floor=cos_b):
            try:
                return float(item.get("cos")) >= floor
            except (TypeError, ValueError):
                return False
        chosen_b = _top(list_b, 8, skip, pred)
        low = False
    merged = []
    seen = set()
    for item in chosen_a + chosen_b:
        if item["event_id"] in seen:
            continue
        if _near_dup(merged, item, dup):
            continue
        seen.add(item["event_id"])
        merged.append(item)
        if len(merged) >= cap:
            break
    fact_rows = []
    if len(merged) < cap:
        for raw in facts or []:
            item = _as_item(raw)
            if not item or item["event_id"] in seen or item["event_id"] in skip:
                continue
            try:
                cos = float(item.get("cos"))
            except (TypeError, ValueError):
                continue
            if cos < fact_min:
                continue
            seen.add(item["event_id"])
            fact_rows.append(item)
            if len(merged) + len(fact_rows) >= cap:
                break
    lines = []
    mapping = {}
    for i, item in enumerate(merged, 1):
        sid = "m%d" % i
        mapping[sid] = item["event_id"]
        lines.append("%s %s" % (sid, one_line(item["text"], words)))
    for i, item in enumerate(fact_rows, 1):
        sid = "f%d" % i
        mapping[sid] = item["event_id"]
        lines.append("%s %s" % (sid, one_line(item["text"], words)))
    return {
        "lines": lines,
        "map": mapping,
        "low_confidence": low,
        "n_a": len(chosen_a),
        "n_b": len(chosen_b),
        "n": len(lines),
        "mark": "[LOW_CONFIDENCE]" if low else "",
    }


_MEM = {}


def reset_memory():
    _MEM.clear()


def _mem(session):
    return _MEM.setdefault(session or "", {"map": {}, "log": []})


def save_map(session, mapping, conn=None):
    session = session or ""
    if conn is None:
        _mem(session)["map"] = dict(mapping or {})
        return
    conn.execute(
        "CREATE TABLE IF NOT EXISTS ctx_id_map (session TEXT, short_id TEXT, event_id TEXT, PRIMARY KEY(session, short_id))"
    )
    conn.execute("DELETE FROM ctx_id_map WHERE session=?", (session,))
    conn.executemany(
        "INSERT INTO ctx_id_map(session, short_id, event_id) VALUES (?,?,?)",
        [(session, k, v) for k, v in (mapping or {}).items()],
    )


def load_map(session, conn=None):
    session = session or ""
    if conn is None:
        return dict(_mem(session)["map"])
    try:
        rows = conn.execute("SELECT short_id, event_id FROM ctx_id_map WHERE session=?", (session,)).fetchall()
    except sqlite3.Error:
        return {}
    return {r[0]: r[1] for r in rows}


def _parse_short_pairs(raw):
    if raw is None or raw == "" or raw == []:
        return []
    if isinstance(raw, (list, tuple)):
        items = raw
    else:
        text = str(raw).strip()
        if text.startswith("["):
            import json
            try:
                items = json.loads(text)
            except Exception:
                return []
        else:
            items = re.split(r"[\s,]+", text)
    pairs = []
    seen = {}
    order = []
    for one in items or []:
        token = str(one or "").strip()
        expand = False
        if token.startswith("+"):
            expand = True
            token = token[1:].strip()
        sid = token
        if not sid:
            continue
        if sid not in seen:
            seen[sid] = expand
            order.append(sid)
        elif expand and not seen[sid]:
            seen[sid] = True
    return [(sid, seen[sid]) for sid in order]


def parse_short_ids(raw):
    return [sid for sid, _ in _parse_short_pairs(raw)]


def parse_expand_ids(raw):
    return [sid for sid, expand in _parse_short_pairs(raw) if expand][:3]


def expand_items(session, sids, db_path, conn=None):
    """Resolve +ids (+mN/+fN via previous-turn map, or +ev:<id> directly) and fetch L1 chunk plus raw text."""
    try:
        if not sids or not db_path or not os.path.isfile(db_path):
            return []
        has_direct_ev = any(str(s or "").startswith("ev:") for s in sids)
        mapping = load_map(session, conn)
        if not mapping and not has_direct_ev:
            return []
        conn_db = sqlite3.connect("file:%s?mode=ro" % db_path, uri=True, timeout=3)
        try:
            out = []
            for sid in sids:
                sid_s = str(sid or "").strip()
                if sid_s.startswith("ev:"):
                    raw_ev = sid_s[3:].strip()
                    if not raw_ev:
                        continue
                    tail = raw_ev.split("::")[-1]
                    row = conn_db.execute(
                        "SELECT rowid, event_id, raw_dialogue FROM event_metadata WHERE event_id=? OR event_id LIKE ? ORDER BY rowid DESC LIMIT 1",
                        (raw_ev, "%::" + tail),
                    ).fetchone()
                    if row is None:
                        continue
                    rid, eid, raw = row[0], row[1], row[2] or ""
                    if raw.startswith("[archived] "):
                        try:
                            from app import archive_store
                            z = conn_db.execute("SELECT raw_dialogue, body_z FROM event_archive WHERE event_id=?", (eid,)).fetchone()
                            if z:
                                raw = archive_store.text_of(z[0], z[1]) or raw
                        except Exception:
                            pass
                    raw = raw[:1200]
                    l1 = ""
                    try:
                        lrow = conn_db.execute(
                            "SELECT summary_text FROM summary_l1 WHERE from_rowid <= ? AND to_rowid >= ? ORDER BY rowid DESC LIMIT 1",
                            (rid, rid),
                        ).fetchone()
                        if lrow and lrow[0]:
                            l1 = str(lrow[0])[:600]
                    except Exception:
                        l1 = ""
                    out.append({"id": sid_s, "event_id": eid, "l1": l1, "raw": raw})
                    continue

                eid = (mapping or {}).get(sid_s)
                if not eid:
                    continue
                if eid.startswith("l1:"):
                    try:
                        n = int(eid.split(":", 1)[1])
                    except ValueError:
                        continue
                    row = conn_db.execute(
                        "SELECT summary_text FROM summary_l1 WHERE rowid=?",
                        (n,),
                    ).fetchone()
                    l1 = (str(row[0]) if row and row[0] else "")[:1200]
                    raw = ""
                else:
                    if eid.startswith("ev:"):
                        eid = eid[3:].strip()
                    row = conn_db.execute("SELECT rowid, raw_dialogue, event_id FROM event_metadata WHERE event_id=?", (eid,)).fetchone()
                    if row is None and "::" not in eid and eid:
                        # short ev in the saved map: resolve like the direct +ev branch
                        row = conn_db.execute(
                            "SELECT rowid, raw_dialogue, event_id FROM event_metadata WHERE event_id LIKE ? ORDER BY rowid DESC LIMIT 1",
                            ("%::" + eid,),
                        ).fetchone()
                    if row is None:
                        continue
                    rid, raw = row[0], row[1] or ""
                    eid = row[2] or eid
                    if raw.startswith("[archived] "):
                        try:
                            from app import archive_store
                            z = conn_db.execute("SELECT raw_dialogue, body_z FROM event_archive WHERE event_id=?", (eid,)).fetchone()
                            if z:
                                raw = archive_store.text_of(z[0], z[1]) or raw
                        except Exception:
                            pass   # keep the archive marker
                    raw = raw[:1200]
                    l1 = ""
                    try:
                        lrow = conn_db.execute(
                            "SELECT summary_text FROM summary_l1 WHERE from_rowid <= ? AND to_rowid >= ? ORDER BY rowid DESC LIMIT 1",
                            (rid, rid),
                        ).fetchone()
                        if lrow and lrow[0]:
                            l1 = str(lrow[0])[:600]
                    except Exception:
                        l1 = ""
                out.append({"id": sid_s, "event_id": eid, "l1": l1, "raw": raw})
            total = sum(len(it["l1"]) + len(it["raw"]) for it in out)
            if total > 3000:
                for it in reversed(out):
                    if total <= 3000:
                        break
                    over = total - 3000
                    cur_raw_len = len(it["raw"])
                    if cur_raw_len >= over:
                        it["raw"] = it["raw"][:cur_raw_len - over]
                        total -= over
                        break
                    else:
                        total -= cur_raw_len
                        it["raw"] = ""
            return out
        finally:
            conn_db.close()
    except Exception:
        return []


def _metrics_path(db=None):
    if db:
        return str(db)
    return os.environ.get("SKV_CTX_METRICS_DB") or "/data/skv/metadata_store/ctx_metrics.db"


def record_expand(session, items, db=None):
    try:
        path = _metrics_path(db)
        conn = sqlite3.connect(path, timeout=3)
        try:
            conn.execute(
                "CREATE TABLE IF NOT EXISTS ctx_expand (session TEXT, ts REAL, sid TEXT, event_id TEXT, used_later INTEGER DEFAULT 0)"
            )
            now = time.time()
            conn.executemany(
                "INSERT INTO ctx_expand(session, ts, sid, event_id, used_later) VALUES (?,?,?,?,0)",
                [(session or "", now, it["id"], it["event_id"]) for it in items],
            )
            conn.commit()
        finally:
            conn.close()
    except Exception:
        pass


def mark_used(session, event_ids, db=None):
    if not event_ids:
        return
    try:
        path = _metrics_path(db)
        conn = sqlite3.connect(path, timeout=3)
        try:
            conn.execute(
                "CREATE TABLE IF NOT EXISTS ctx_expand (session TEXT, ts REAL, sid TEXT, event_id TEXT, used_later INTEGER DEFAULT 0)"
            )
            now = time.time()
            cutoff = now - 6 * 3600
            uniq = list(set(event_ids))
            for eid in uniq:
                conn.execute(
                    "UPDATE ctx_expand SET used_later=1 WHERE session=? AND used_later=0 AND ts >= ? AND event_id=?",
                    (session or "", cutoff, eid),
                )
            conn.commit()
        finally:
            conn.close()
    except Exception:
        pass


def expand_stats(db=None, since_ts=0):
    try:
        path = _metrics_path(db)
        if not os.path.isfile(path):
            return {"expanded": 0, "used_after": 0, "rate": 0.0}
        conn = sqlite3.connect(path, timeout=3)
        try:
            conn.execute(
                "CREATE TABLE IF NOT EXISTS ctx_expand (session TEXT, ts REAL, sid TEXT, event_id TEXT, used_later INTEGER DEFAULT 0)"
            )
            if since_ts:
                row = conn.execute(
                    "SELECT COUNT(*), COALESCE(SUM(used_later),0) FROM ctx_expand WHERE ts >= ?",
                    (since_ts,),
                ).fetchone()
            else:
                row = conn.execute(
                    "SELECT COUNT(*), COALESCE(SUM(used_later),0) FROM ctx_expand"
                ).fetchone()
        finally:
            conn.close()
        n = int(row[0] or 0)
        m = int(row[1] or 0)
        rate = round(m / n, 3) if n else 0.0
        return {"expanded": n, "used_after": m, "rate": rate}
    except Exception:
        return {"expanded": 0, "used_after": 0, "rate": 0.0}


def resolve_used(session, raw, conn=None):
    """Map short ids from the previous turn. Unknown ids are dropped, not an error.

    Logging only: the returned list does not change ranking.
    """
    mapping = load_map(session, conn)
    resolved = []
    for sid in parse_short_ids(raw):
        eid = mapping.get(sid)
        if not eid:
            continue
        resolved.append({"id": sid, "event_id": eid})
    if conn is None:
        _mem(session or "")["log"].extend(resolved)
    else:
        conn.execute(
            "CREATE TABLE IF NOT EXISTS ctx_used_log (id INTEGER PRIMARY KEY, session TEXT, short_id TEXT, event_id TEXT)"
        )
        conn.executemany(
            "INSERT INTO ctx_used_log(session, short_id, event_id) VALUES (?,?,?)",
            [(session or "", row["id"], row["event_id"]) for row in resolved],
        )
    return resolved


def reminder_norm(text):
    s = _DIGITS.sub(" ", str(text or "").lower())
    return _WS.sub(" ", s).strip()


def reminder_hash(text):
    return hashlib.sha256(reminder_norm(text).encode("utf-8")).hexdigest()


def ensure_reminders(conn):
    conn.execute(
        """CREATE TABLE IF NOT EXISTS ctx_reminders (
            id TEXT PRIMARY KEY,
            user TEXT NOT NULL,
            hash TEXT NOT NULL,
            text TEXT NOT NULL,
            status TEXT NOT NULL,
            due_turn INTEGER NOT NULL,
            last_shown INTEGER
        )"""
    )
    conn.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS ctx_reminders_active ON ctx_reminders(user, hash) WHERE status='active'"
    )


def enqueue_reminder(conn, user, text, turn_n=0):
    """Insert an active reminder. A duplicate active hash is a no-op, not an error."""
    ensure_reminders(conn)
    user = str(user or "")
    digest = reminder_hash(text)
    row = conn.execute(
        "SELECT id FROM ctx_reminders WHERE user=? AND hash=? AND status='active'",
        (user, digest),
    ).fetchone()
    if row:
        return {"id": row[0], "duplicate": True}
    nid = "r%d" % (conn.execute("SELECT COUNT(*) FROM ctx_reminders").fetchone()[0] + 1)
    conn.execute(
        "INSERT INTO ctx_reminders(id, user, hash, text, status, due_turn, last_shown) VALUES (?,?,?,?, 'active', ?, NULL)",
        (nid, user, digest, str(text or ""), int(turn_n)),
    )
    return {"id": nid, "duplicate": False}


def _parse_statuses(raw):
    if not raw:
        return []
    items = raw
    if isinstance(raw, str):
        import json
        try:
            items = json.loads(raw)
        except Exception:
            return []
    if isinstance(items, dict):
        items = [items]
    if not isinstance(items, list):
        return []
    return [x for x in items if isinstance(x, dict)]


def apply_reminder_status(conn, user, turn_n, raw):
    """DONE closes. SNOOZE(N) hides N turns. KEEP leaves the row. Unknown id is ignored."""
    ensure_reminders(conn)
    user = str(user or "")
    applied = []
    for item in _parse_statuses(raw):
        rid = str(item.get("id") or "").strip()
        state = str(item.get("s") or item.get("status") or "").strip().upper()
        row = conn.execute(
            "SELECT id, status FROM ctx_reminders WHERE id=? AND user=?",
            (rid, user),
        ).fetchone()
        if not row:
            continue
        if state == "DONE":
            conn.execute("UPDATE ctx_reminders SET status='done' WHERE id=?", (rid,))
            applied.append({"id": rid, "s": "DONE"})
        elif state == "KEEP":
            applied.append({"id": rid, "s": "KEEP"})
        else:
            m = _SNOOZE.match(state)
            if not m:
                continue
            n = int(m.group(1))
            if n < 1 or n > 50:
                continue
            conn.execute(
                "UPDATE ctx_reminders SET due_turn=? WHERE id=? AND status='active'",
                (int(turn_n) + n, rid),
            )
            applied.append({"id": rid, "s": "SNOOZE(%d)" % n})
    return applied


def due_reminders(conn, user, turn_n, k=None):
    """Active reminders that are due and were not shown in the last k turns.

    The return marks each one PENDING_REVIEW and records last_shown.
    """
    ensure_reminders(conn)
    if k is None:
        k = remind_k()
    user = str(user or "")
    now = int(turn_n)
    out = []
    rows = conn.execute(
        "SELECT id, text, due_turn, last_shown FROM ctx_reminders WHERE user=? AND status='active' ORDER BY id",
        (user,),
    ).fetchall()
    for rid, text, due, shown in rows:
        if int(due or 0) > now:
            continue
        if shown is not None and now - int(shown) < int(k):
            continue
        conn.execute("UPDATE ctx_reminders SET last_shown=? WHERE id=?", (now, rid))
        out.append({"id": rid, "status": "PENDING_REVIEW", "text": text})
    return out


def live_path(path):
    ap = os.path.abspath(path or "")
    return ap == "/data/skv" or ap.startswith("/data/skv/")


def strip_fts(conn):
    """Rewrite FTS body text on a caller-supplied connection. No embeddings."""
    changed = 0
    for table in ("events_fts_stem", "events_fts"):
        try:
            rows = conn.execute("SELECT rowid, body FROM %s" % table).fetchall()
        except sqlite3.Error:
            continue
        for rowid, body in rows:
            cleaned = strip_meta(body or "")
            if cleaned == (body or ""):
                continue
            conn.execute("UPDATE %s SET body=? WHERE rowid=?" % table, (cleaned, rowid))
            changed += 1
    return changed


def maybe_attach(reply, message="", search_as="", associations="", session_id="", used_ids=None,
                 reminder_status=None, turn_n=0, user="", conn=None, list_a=None, list_b=None,
                 facts=None, b_scores=None, exclude=None, db_path=""):
    """Add reply['ctx'] only when the flag is on. Otherwise return the same object."""
    if not enabled() or not isinstance(reply, dict):
        return reply
    try:
        query = strip_meta(" ".join(x for x in (str(message or ""), str(search_as or ""), str(associations or "")) if x))
        source = ""
        use_facts = list(facts or [])
        use_a = list(list_a or [])
        use_b = list(list_b or [])
        if not use_a and not use_b and use_facts:
            use_a, use_b = from_facts(use_facts)
            use_facts = []
            source = "turn_facts"
        block = build_block(use_a, use_b, facts=use_facts, exclude=exclude or [], b_scores=b_scores)
        if source:
            block["source"] = source
        block["query"] = query
        block["protocol"] = protocol_text()

        if block.get("lines"):
            block["expand_hint"] = EXPAND_HINT

        old_map = load_map(session_id, conn)
        expand_sids = parse_expand_ids(used_ids)
        used_sids = parse_short_ids(used_ids)
        mark_event_ids = []
        for sid in used_sids:
            if sid not in expand_sids:
                eid = old_map.get(sid)
                if eid:
                    mark_event_ids.append(eid)
        if mark_event_ids:
            mark_used(session_id, mark_event_ids)
        if db_path and expand_sids:
            block["expand"] = expand_items(session_id, expand_sids, db_path, conn)
            if block["expand"]:
                record_expand(session_id, block["expand"])

        if conn is not None or used_ids:
            block["used_resolved"] = resolve_used(session_id, used_ids, conn)
        try:
            from app.used_ev import note_turn_usage
            note_turn_usage(session_id or "", str(reply.get("event_id") or session_id or ""), used_ids, block.get("map") or {})
        except Exception:
            pass
        save_map(session_id, block["map"], conn)
        if conn is not None:
            block["reminder_applied"] = apply_reminder_status(conn, user or session_id, turn_n, reminder_status)
            block["reminders"] = due_reminders(conn, user or session_id, turn_n)
        reply["ctx"] = block
    except Exception:
        return reply
    return reply
