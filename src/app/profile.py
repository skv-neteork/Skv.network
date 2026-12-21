"""SKV user profile layer: lasting rules about HOW to work with this user (docs/user_profile_design.md).
One core for MCP, REST and Guards: schema, op validation, apply, duties, server fallback, relevance, step_zero block, dig.
Data lives in the account db (profile_rows (named so to avoid the legacy memory_v2_windows user_profile table), profile_log, profile_duties, profile_state); the per-account
feature flag lives in shared_master.db (profile_flags). Rows are never deleted: correct = supersede, delete = retract."""
import hashlib, json, os, re, sqlite3, threading, time, uuid

SHARED_DB = "/data/skv/metadata_store/shared_master.db"
KINDS = ("prohibition", "rule", "decision", "preference", "identity", "fact")
OPS = ("add", "supersede", "retract", "confirm", "dismiss", "merge")
# fact is context about the person, never a hard rule. 5..15 words, with a name or "owner".
ACCEPTED = {
    "dismiss": {"op": "dismiss", "duty_id": "pd_<id>", "reason": ">=10 chars; duty status must be open"},
    "retract": {"op": "retract", "id": "prof:p_<id>", "reason": ">=5 chars", "duty_id": "optional pd_<id> of an open duty to close"},
    "confirm": {"op": "confirm", "id": "prof:p_<id>", "duty_id": "optional pd_<id> of an open duty to close"},
}
HINTS = {
    "shape": "profile is a JSON list of ops. dismiss: {op,duty_id,reason>=10}. retract: {op,id:prof:p_...,reason>=5}. confirm: {op,id:prof:p_...}.",
    "invalid_json": "profile must be a JSON list of ops, not a sentence. " + "dismiss: {op,duty_id,reason>=10}. retract: {op,id:prof:p_...,reason>=5}. confirm: {op,id:prof:p_...}.",
    "not_a_list": "profile must be a list of ops. " + "dismiss: {op,duty_id,reason>=10}. retract: {op,id:prof:p_...,reason>=5}. confirm: {op,id:prof:p_...}.",
    "not_a_dict": "each op is an object. dismiss: {op,duty_id,reason>=10}. retract: {op,id:prof:p_...,reason>=5}. confirm: {op,id:prof:p_...}.",
    "bad_op": "op must be add|supersede|retract|confirm|dismiss.",
    "bad_key": "use id (prof:p_...) for retract, confirm and supersede. prof_id is not a field. dismiss uses duty_id (pd_...).",
    "missing_id": "retract, confirm and supersede need id: prof:p_... .",
    "missing_duty_id": "dismiss needs duty_id: pd_... and reason of at least 10 characters. The duty must be open.",
    "unknown_duty": "no profile duty with that duty_id.",
    "duty_closed": "dismiss only applies to a duty whose status is open. A fallback or resolved duty stays closed.",
    "dismiss_reason_short": "dismiss needs reason of at least 10 characters.",
    "reason_short": "retract and supersede need reason of at least 5 characters.",
    "unknown_id": "no profile row with that id. Pass id as prof:p_... or p_....",
    "not_active": "retract, confirm and supersede need an active row. The message names the current head.",
    "bad_fact": "kind fact is context: 5 to 15 words, and the text contains the person's name or the word owner.",
    "profile_off": "the profile layer is off for this account, so the op was not written.",
    "not_applied": "this op was valid, but another op in the same turn was rejected, so nothing was written.",
    "precheck_failed": "profile precheck failed, so the op was not written.",
    "apply_failed": "profile apply failed, so the op was not written.",
    "dropped": "this op was not applied. It is listed so the turn does not drop it silently.",
}
AUTHORS = ("agent", "server_fallback", "import", "user")
DEFAULTS = {"profile_turn_rows": 5, "profile_turn_bytes": 800, "profile_sz_bytes": 1500, "profile_sz_rows": 12,
            "profile_fallback_grace_turns": 5, "candidate_resolve_turns": 2, "profile_l2_warn_reviews": 3,
            "profile_max_ops": 10, "profile_text_max": 300, "profile_dup_jaccard": 0.85}
SELF_CHECK_ITEM = ("Answer does not violate the PROFILE rows shown (%s); if it must, say why or supersede the row. "
                   "Resolve open profile duties (profile_candidate / profile_conflict / profile_unconfirmed) with profile ops or dismiss.")


def cfg(k):
    try:
        from app import memory_v2 as _mv2
        v = _mv2.config().get(k)
        if v is not None:
            return type(DEFAULTS[k])(v)
    except Exception:
        pass
    return DEFAULTS[k]


def _now():
    return time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime())


# ─── flag ───
def _flags():
    c = sqlite3.connect(SHARED_DB, timeout=30)
    c.execute("CREATE TABLE IF NOT EXISTS profile_flags (user_id TEXT PRIMARY KEY, enabled INTEGER NOT NULL DEFAULT 0, updated_at TEXT)")
    return c


def enabled(uid):
    if not uid:
        return False
    try:
        c = _flags()
        r = c.execute("SELECT enabled FROM profile_flags WHERE user_id=?", (uid,)).fetchone()
        c.close()
        return bool(r and r[0])
    except Exception:
        return False


def set_flag(uid, on):
    c = _flags()
    c.execute("INSERT OR REPLACE INTO profile_flags (user_id, enabled, updated_at) VALUES (?,?,?)", (uid, 1 if on else 0, _now()))
    c.commit(); c.close()
    return {"user_id": uid, "profile_enabled": bool(on)}


# ─── schema ───
def ensure(c):
    c.executescript("""
    CREATE TABLE IF NOT EXISTS profile_rows (
      id TEXT PRIMARY KEY, kind TEXT NOT NULL, text TEXT NOT NULL, scope TEXT NOT NULL DEFAULT 'global',
      status TEXT NOT NULL DEFAULT 'active', supersedes_id TEXT, superseded_by TEXT, source_event_ids TEXT NOT NULL,
      author TEXT NOT NULL, agent_name TEXT, confidence REAL NOT NULL DEFAULT 0.9, priority INTEGER NOT NULL DEFAULT 2,
      keywords TEXT, reason TEXT, created_at TEXT NOT NULL, updated_at TEXT NOT NULL);
    CREATE INDEX IF NOT EXISTS prof_rows_status ON profile_rows(status, scope);
    CREATE TABLE IF NOT EXISTS profile_log (seq INTEGER PRIMARY KEY AUTOINCREMENT, profile_id TEXT, op TEXT,
      before_json TEXT, after_json TEXT, turn_event_id TEXT, author TEXT, at TEXT);
    CREATE TABLE IF NOT EXISTS profile_duties (id TEXT PRIMARY KEY, kind TEXT, event_id TEXT, signal TEXT, ref_ids TEXT,
      opened_turn INTEGER, status TEXT, resolution TEXT, resolved_at TEXT);
    CREATE TABLE IF NOT EXISTS profile_state (k TEXT PRIMARY KEY, v TEXT);
    CREATE TABLE IF NOT EXISTS profile_vec (id TEXT PRIMARY KEY, h TEXT, v BLOB);
    """)
    cols = {r[1] for r in c.execute("PRAGMA table_info(profile_rows)").fetchall()}
    for col in ("orig_scope", "split_batch", "chain_id"):
        if col not in cols:
            try:
                c.execute("ALTER TABLE profile_rows ADD COLUMN %s TEXT DEFAULT ''" % col)
            except sqlite3.OperationalError:
                pass
    dcols = {r[1] for r in c.execute("PRAGMA table_info(profile_duties)").fetchall()}
    if "chain_id" not in dcols:
        try:
            c.execute("ALTER TABLE profile_duties ADD COLUMN chain_id TEXT DEFAULT ''")
        except sqlite3.OperationalError:
            pass


# ─── per-account time zone (display only; storage stays UTC) ───
def get_tz(uid):
    try:
        c = _db(uid)
        try:
            return _st(c, "tz", "UTC") or "UTC"
        finally:
            c.close()
    except Exception:
        return "UTC"


def set_tz(uid, tz):
    from zoneinfo import ZoneInfo
    ZoneInfo(tz)   # raises on an unknown zone
    c = _db(uid)
    try:
        _st_set(c, "tz", tz); c.commit()
    finally:
        c.close()
    return tz


# ─── multilingual semantic match for profile rows (MiniLM mml12; RU message vs EN rule) ───
SEM_TAG, SEM_MIN, SEM_BAND = "mml12", 0.33, 0.10   # cos floor; keep only rows near the best match


def _row_vecs(c, rows):
    import numpy as np
    from app import semantic as _sem
    have = {i: (h, v) for i, h, v in c.execute("SELECT id, h, v FROM profile_vec")}
    out, todo = {}, []
    for r in rows:
        h = hashlib.sha1((r["text"] + "|" + (r["keywords"] or "")).encode()).hexdigest()[:12]
        if r["id"] in have and have[r["id"]][0] == h:
            out[r["id"]] = np.frombuffer(have[r["id"]][1], dtype=np.float32)
        else:
            todo.append((r, h))
    if todo:
        vecs = _sem.embed([r["text"] + " " + (r["keywords"] or "") for r, _ in todo], tag=SEM_TAG)
        for (r, h), v in zip(todo, vecs):
            c.execute("INSERT OR REPLACE INTO profile_vec (id, h, v) VALUES (?,?,?)", (r["id"], h, v.astype("float32").tobytes()))
            out[r["id"]] = v
    return out


def _sem_scores(c, rows, q):
    if not (q or "").strip() or not rows:
        return {}
    try:
        from app import semantic as _sem
        rv = _row_vecs(c, rows)
        qv = _sem.embed([q[:1000]], tag=SEM_TAG)[0]
        return {i: float(v @ qv) for i, v in rv.items()}
    except Exception as e:
        print(f"[profile] semantic skipped: {e}", flush=True)
        return {}


def _db(uid):
    from app import shelves as _sh
    c = _sh.connect(uid)
    ensure(c)
    return c


def _st(c, k, d=None):
    r = c.execute("SELECT v FROM profile_state WHERE k=?", (k,)).fetchone()
    return r[0] if r else d


def _st_set(c, k, v):
    c.execute("INSERT OR REPLACE INTO profile_state (k, v) VALUES (?,?)", (k, str(v)))


def _norm_pid(raw):
    """Accept prof:p_... and a bare p_... as the same row id."""
    return str(raw or "").strip().removeprefix("prof:")


def _row(c, pid):
    pid = _norm_pid(pid)
    r = c.execute("SELECT * FROM profile_rows WHERE id=?", (pid,)).fetchone()
    if not r:
        return None
    return dict(zip([d[0] for d in c.execute("SELECT * FROM profile_rows LIMIT 0").description], r))


def _is_primary(uid="", chain_id=""):
    ch = str(chain_id or "").strip()
    if not ch or ch == "session":
        return True
    try:
        from app import board as _bd
        prim = _bd.primary_chain_id(uid)
        if prim:
            return ch == prim
        return ch in ("main", "основная")
    except Exception:
        return ch in ("main", "основная")


def _chain_visible(row_chain, uid="", chain_id=""):
    ch = str(chain_id or "").strip()
    if not ch or ch == "session":
        return True
    rc = str(row_chain or "").strip()
    if rc:
        return rc == ch
    return _is_primary(uid, ch)


def _is_non_primary(uid="", chain_id=""):
    ch = str(chain_id or "").strip()
    if not ch or ch == "session":
        return False
    return not _is_primary(uid, ch)


def _st_key(k, uid="", chain_id=""):
    ch = str(chain_id or "").strip()
    if _is_non_primary(uid, ch):
        return f"{k}@{ch}"
    return k


def _active(c, project="", uid="", chain_id=""):
    """Active rows: global always; project:<name> only when that project is active. Scoped by chain_id."""
    cur = c.execute("SELECT * FROM profile_rows WHERE status='active'")
    cols = [d[0] for d in cur.description]
    rows = [dict(zip(cols, r)) for r in cur.fetchall()]
    ap = (project or "").strip().lower()
    out = []
    for r in rows:
        if not _chain_visible(r.get("chain_id") or "", uid=uid, chain_id=chain_id):
            continue
        sc = r.get("scope") or "global"
        if sc == "global":
            out.append(r)
            continue
        if sc.startswith("project:"):
            name = sc.split(":", 1)[1].strip().lower()
            if ap and name == ap:
                out.append(r)
    return out


def version(c, uid="", chain_id=""):
    cols = {r[1] for r in c.execute("PRAGMA table_info(profile_rows)").fetchall()}
    ch_expr = "chain_id" if "chain_id" in cols else "''"
    raw_rows = c.execute(f"SELECT id, updated_at, {ch_expr} FROM profile_rows WHERE status='active' ORDER BY id").fetchall()
    rows = [(r[0], r[1]) for r in raw_rows if _chain_visible(r[2], uid=uid, chain_id=chain_id)]
    rev = str(_st(c, _st_key("profile_rev", uid, chain_id), "") or "")
    payload = rows if not rev or rev == "0" else {"rows": rows, "rev": rev}
    return hashlib.sha1(json.dumps(payload).encode()).hexdigest()[:8]


def _head(c, pid):
    pid = _norm_pid(pid)
    seen = set()
    while pid and pid not in seen:
        seen.add(pid)
        r = c.execute("SELECT status, superseded_by FROM profile_rows WHERE id=?", (pid,)).fetchone()
        if not r or r[0] != "superseded" or not r[1]:
            return pid
        pid = r[1]
    return pid


# ─── text helpers ───
_STOPW = set("""the and for that this with from have will your you are not but all any can into when what which they them then than
just also only very more most such about after before again always never dont don't do does did use using user agent answer
это как что чтобы для при или его она они оно тут там так уже ещё еще всегда никогда надо нужно можно будет было есть если
когда потом сначала только тоже очень себя меня мне мой моя наш ваш""".split())


def _toks(s):
    out = set()
    for w in re.findall(r"[\w-]{3,}", (s or "").lower()):
        if w in _STOPW or w.isdigit():
            continue
        out.add(w[:6] if re.search(r"[а-яё]", w) else w[:8])
    return out


def _jacc(a, b):
    a, b = _toks(a), _toks(b)
    return len(a & b) / float(len(a | b)) if a and b else 0.0


_SECRET_RX = [
    re.compile(r"\[SECRET\]"),
    re.compile(r"(?i)(?:secret|token|api[ _-]?key|password|passcode|пароль|токен|ключ)\s*(?:is|=|:|—|-|это)\s*[\"«']?(?=[^\s\"«']*\d)[A-Za-z0-9][\w\-.@/+=]{5,}"),
    re.compile(r"\bsk_[A-Za-z0-9]{12,}"), re.compile(r"\bgh[pousr]_[A-Za-z0-9]{20,}"), re.compile(r"\bgithub_pat_\w{20,}"),
    re.compile(r"\bAKIA[0-9A-Z]{16}\b"), re.compile(r"\b(?:xox[abpr]|sk-)[A-Za-z0-9-]{16,}"),
    re.compile(r"\b[0-9a-fA-F]{32,}\b"), re.compile(r"\beyJ[\w-]{10,}\.[\w-]{10,}\.[\w-]{5,}"),
    re.compile(r"[\w.+-]+@[\w-]+\.[\w.]{2,}"), re.compile(r"(?<![\w-])\+\d[\d\s().-]{8,}\d(?!\w)"), re.compile(r"\b\d{3}[\s.-]\d{3}[\s.-]\d{2}[\s.-]?\d{2}\b"),
    re.compile(r"\b(?:\d{4}[ -]){3}\d{4}\b"),
]


def secret_hit(text):
    t = text or ""
    for rx in _SECRET_RX:
        m = rx.search(t)
        if m:
            return m.group(0)[:6] + "…"
    return ""


# signal lexicon (design 5.2). A trusted cube 'cube_profile_signals_lexicon' (one regex per line) overrides it.
_SIGNALS_DEFAULT = [r"\bвсегда\b", r"\bникогда\b", r"\bне надо\b", r"\bне делай", r"\bхочу,? чтобы\b", r"\bпредпочитаю\b",
                    r"\bзапомни\b", r"\bправило\b", r"\bвпредь\b", r"\bс этого момента\b", r"\bбольше не\b", r"\bлучше так\b",
                    r"\bдавай всегда\b", r"\bдаю добро\b.{0,80}\bно\b", r"\balways\b", r"\bnever\b", r"\bdon'?t\b", r"\bprefer\b",
                    r"\bfrom now on\b", r"\bremember that\b", r"\brule\b"]
_SIG_CACHE = {"t": 0, "rx": None}


def _signals():
    if _SIG_CACHE["rx"] is not None and time.time() - _SIG_CACHE["t"] < 300:
        return _SIG_CACHE["rx"]
    pats = _SIGNALS_DEFAULT
    try:
        sc = sqlite3.connect(SHARED_DB, timeout=10)
        r = sc.execute("SELECT rules_markdown FROM cubes_new WHERE cube_id='cube_profile_signals_lexicon' AND coalesce(status,'') NOT IN ('deprecated','archived','quarantine')").fetchone()
        sc.close()
        if r and r[0]:
            lines = [l.strip() for l in r[0].splitlines() if l.strip() and not l.strip().startswith("#")]
            if lines:
                pats = lines
    except Exception:
        pass
    rx = []
    for p in pats:
        try:
            rx.append(re.compile(p, re.I))
        except re.error:
            pass
    _SIG_CACHE.update(t=time.time(), rx=rx)
    return rx


_DURABLE = re.compile(r"\b(всегда|никогда|впредь|с этого момента|отныне|каждый раз|по умолчанию|запомни|правило|давай всегда|always|never|from now on|every time|by default|remember that|rule)\b", re.I)


def _candidate_ok(c, sig, msg):
    """Plan #4: a profile candidate needs durable wording, or the same weak signal twice (two observations).
    'make this shorter' is turn-local. Switch off with profile_candidate_strict=false in turn_diet.json."""
    if not diet_cfg("profile_candidate_strict", True) or _DURABLE.search(msg or ""):
        return True
    toks = sorted(_toks(sig))[:12]
    try:
        seen = json.loads(_st(c, "weak_sigs", "[]") or "[]")
    except Exception:
        seen = []
    hit = any(len(set(toks) & set(s)) >= 2 for s in seen)
    _st_set(c, "weak_sigs", json.dumps((seen + [toks])[-20:]))
    return hit


def detect_signal(msg):
    m0 = msg or ""
    for rx in _signals():
        m = rx.search(m0)
        if m:
            return m0[max(0, m.start() - 10): m.end() + 40].strip()
    return ""


_AGENT_MSG = re.compile(
    r"(?i)(instructions to build|\bduty\s*=|\bduty_reason\b|\btool recap\b|^recap\s*:|\bBUILD_PROGRESS\b)"
)


def agent_authored_message(text):
    """Duty text, a tool recap, or instructions aimed at Build. Not a user reply."""
    t = str(text or "").strip()
    if not t:
        return False
    if _USER_SAID.match(t):
        return True
    return bool(_AGENT_MSG.search(t))


# ─── validation ───
def _ev_norm(c, uid, ev, cur_eid):
    e = str(ev or "").strip().replace("[", "").replace("]", "")
    if e.startswith("ev:"):
        e = e[3:]
    if e in ("", "this", "current", "this_turn") or e == "__current__":
        return cur_eid or "__current__", None
    if "::" in e and not e.startswith(uid + "::"):
        return None, "ev %s belongs to another account" % e
    full = e if "::" in e else uid + "::" + e
    if cur_eid and full == cur_eid:
        return full, None
    for t in ("event_metadata", "event_archive"):
        try:
            if c.execute("SELECT 1 FROM %s WHERE event_id=?" % t, (full,)).fetchone():
                return full, None
        except sqlite3.OperationalError:
            pass
    return None, "ev %s does not exist in your memory" % e


def _scope_ok(s):
    return s == "global" or bool(re.match(r"^(project|topic):[\w .\-/]{1,60}$", s or ""))


class _ErrList(list):
    """Error strings plus .ignored. A plain list cannot hold attributes."""


def _with_ignored(messages, ignored):
    out = _ErrList(messages or [])
    out.ignored = list(ignored or [])
    return out


def _note(errs, ignored, i, reason, msg):
    errs.append(msg)
    ignored.append({"op_index": int(i), "reason": reason})


_SHORTHAND_KIND_RE = re.compile(
    r"^(prohibition|rule|decision|preference|identity|fact)\s*:\s*(.*)$",
    re.I | re.S,
)
_BARE_OP_VERB_RE = re.compile(
    r"^(?:dismiss|retract|confirm|supersede|delete|merge)\b",
    re.I,
)


def _string_to_add_op(raw):
    """Convert a plain string shorthand like 'RULE: ...' or '...' into an add op dict."""
    s = str(raw or "").strip()
    m = _SHORTHAND_KIND_RE.match(s)
    if m:
        kind = m.group(1).lower()
        text = m.group(2).strip()
    else:
        kind = "rule"
        text = s
    return {"op": "add", "kind": kind, "text": text, "scope": "global", "ev": ["this"]}


def _parse_ops(ops, depth=0):
    """Return (list, reason). reason is '' when the payload is a list of ops.

    A JSON string is parsed, including a string that was encoded twice.
    {"ops":[...]} is the list. One object is one op.
    A plain non-JSON string or a list containing plain strings is accepted as
    shorthand for {"op":"add", ...} (with optional KIND: prefix).
    """
    if ops is None:
        return [], ""
    if depth > 3:
        return None, "not_a_list"
    if isinstance(ops, (str, bytes)):
        raw = ops.decode("utf-8", "replace") if isinstance(ops, bytes) else ops
        stripped = raw.strip()
        if not stripped:
            return [], ""
        try:
            parsed = json.loads(stripped)
        except Exception:
            if stripped[0] in ("{", "[") or _BARE_OP_VERB_RE.match(stripped):
                return None, "invalid_json"
            return [_string_to_add_op(stripped)], ""
        if isinstance(parsed, str):
            return _parse_ops(parsed, depth + 1)
        return _parse_ops(parsed, depth + 1)
    if isinstance(ops, dict):
        if not str(ops.get("op") or "").strip() and "ops" in ops:
            return _parse_ops(ops.get("ops"), depth + 1)
        ops = [ops]
    if not isinstance(ops, list):
        return None, "not_a_list"
    out = []
    for item in ops:
        if isinstance(item, str):
            out.append(_string_to_add_op(item))
        else:
            out.append(item)
    return out, ""


def _ops_list(ops):
    """JSON list, one object, or None when the payload is not a list of ops."""
    items, reason = _parse_ops(ops)
    if reason:
        return None
    return items


def _coerce_ops(ops):
    """Parsed list when the payload is ops. The original value when it must be rejected."""
    if ops is None:
        return None
    items, reason = _parse_ops(ops)
    if reason:
        return ops
    return items


def _norm_fact(text):
    return re.sub(r"\s+", " ", re.sub(r"[^\w\s]+", " ", str(text or ""), flags=re.U)).strip().lower()


def _fact_overlap(a, b):
    ta = {w for w in re.findall(r"[\w]+", _norm_fact(a)) if len(w) >= 2}
    tb = {w for w in re.findall(r"[\w]+", _norm_fact(b)) if len(w) >= 2}
    if not ta or not tb:
        return 0.0
    return len(ta & tb) / float(min(len(ta), len(tb)))


_NAME_STOP = {
    "the", "a", "an", "and", "or", "to", "in", "on", "for", "of", "this", "that",
    "это", "на", "для", "или", "как",
}


def fact_shape_error(text):
    """Empty when a fact is atomic context. Otherwise a short reason."""
    words = [w for w in str(text or "").split() if w]
    if not (5 <= len(words) <= 15):
        return "a fact is 5..15 words"
    if re.search(r"(?i)\bowner\b", text or ""):
        return ""
    for m in re.finditer(r"\b[A-ZА-ЯЁ][a-zа-яё]{1,}\b", text or ""):
        if m.group(0).lower() not in _NAME_STOP:
            return ""
    return "a fact must contain the person's name or the word owner"


def matching_fact(rows, text):
    """Active fact row with the same normalized text or token-overlap >= 0.8."""
    norm = _norm_fact(text)
    for r in rows or []:
        if str(r.get("kind") or "") != "fact":
            continue
        if str(r.get("status") or "active") not in ("active", "confirmed"):
            continue
        if _norm_fact(r.get("text") or "") == norm or _fact_overlap(r.get("text") or "", text) >= 0.8:
            return r
    return None


_Q_WORD = re.compile(
    r"(?i)^\s*(?:what|which|who|when|where|why|how|is|are|do|does|did|can|should|would|could|"
    r"нужен\s+ли|надо\s+ли|нужно\s+ли|стоит\s+ли|можно\s+ли|"
    r"что|как|какой|какая|какие|кто|где|когда|почему|зачем)\b"
)
_Q_INNER = re.compile(r"(?i)(нужен\s+ли|надо\s+ли|нужно\s+ли|стоит\s+ли|можно\s+ли|do i need|should i|is it needed)")
_USER_SAID = re.compile(r"(?i)^\s*user said\s*:")
_META_TALK = re.compile(r"(?i)\b(recap|пересказ|meta-discussion)\b")


def is_rule_junk(text):
    """True for a question, a recap, or a 'User said:' quote. Those are not lasting rules."""
    t = " ".join(str(text or "").split())
    if not t:
        return True
    if t.endswith("?") or t.endswith("？"):
        return True
    if _USER_SAID.match(t) or _Q_INNER.search(t) or _Q_WORD.match(t) or _META_TALK.search(t):
        return True
    return False


def profile_results(raw, ignored=None, applied=None, done=False):
    """One result per input op. done=False leaves the list empty (precheck has not decided)."""
    if not done:
        return []
    ignored = list(ignored or [])
    applied = list(applied or [])
    by_i = {}
    for item in ignored:
        if isinstance(item, dict) and item.get("op_index") is not None:
            by_i[int(item["op_index"])] = item
    applied_by = {}
    for item in applied:
        if isinstance(item, dict) and item.get("op_index") is not None:
            applied_by[int(item["op_index"])] = item
    items = _ops_list(raw)
    if items is None:
        reason = (ignored[0].get("reason") if ignored else "") or "not_a_list"
        return [{"op_index": 0, "op": "", "status": "rejected", "error": reason, "hint": HINTS.get(reason, HINTS["shape"])}]
    if not items and not ignored:
        return []
    out = []
    batch_failed = bool(ignored)
    for i, o in enumerate(items):
        op = str(o.get("op") or "").strip().lower() if isinstance(o, dict) else ""
        if i in by_i:
            reason = by_i[i].get("reason") or "rejected"
            row = {"op_index": i, "op": op, "status": "rejected", "error": reason, "hint": HINTS.get(reason, HINTS["shape"])}
            out.append(row)
            continue
        hit = applied_by.get(i)
        if hit:
            row = {"op_index": i, "op": op or hit.get("op") or "", "status": "applied"}
            if hit.get("id"):
                row["id"] = hit["id"]
            if hit.get("duty_id"):
                row["duty_id"] = hit["duty_id"]
            if hit.get("duty_status"):
                row["duty_status"] = hit["duty_status"]
            if hit.get("supersedes"):
                row["supersedes"] = hit["supersedes"]
            if hit.get("op") and hit.get("op") != op:
                row["applied_as"] = hit["op"]
            if hit.get("result"):
                row["result"] = hit["result"]
            out.append(row)
            continue
        if batch_failed:
            out.append({"op_index": i, "op": op, "status": "rejected", "error": "not_applied", "hint": HINTS["not_applied"]})
            continue
        out.append({"op_index": i, "op": op, "status": "rejected", "error": "dropped", "hint": HINTS["dropped"]})
    return out


def ack_fields(pc):
    """Profile keys a turn response copies from a precheck or apply dict."""
    pc = pc if isinstance(pc, dict) else {}
    out = {}
    errs = pc.get("profile_errors")
    if errs is None:
        errs = pc.get("errors")
    if errs:
        out["profile_errors"] = list(errs)
    ig = pc.get("profile_ignored")
    if ig:
        out["profile_ignored"] = list(ig)
    pr = pc.get("profile_results")
    if pr:
        out["profile_results"] = list(pr)
    note = pc.get("profile_note")
    if note:
        out["profile_note"] = note
    return out


def failed_ack(raw, reason="precheck_failed"):
    """One rejected result per op when precheck or apply did not run."""
    items = _ops_list(raw)
    if not items:
        ig = [{"op_index": 0, "reason": reason}]
        return {
            "profile_ignored": ig,
            "profile_results": [{
                "op_index": 0, "op": "", "status": "rejected", "error": reason,
                "hint": HINTS.get(reason, HINTS["shape"]),
            }],
        }
    ig = [{"op_index": i, "reason": reason} for i in range(len(items))]
    return {"profile_ignored": ig, "profile_results": profile_results(items, ig, None, done=True)}


def _reject_parse(reason):
    if reason == "not_a_list":
        return _with_ignored(["profile must be a list of ops"], [{"op_index": 0, "reason": "not_a_list"}]), []
    return _with_ignored(["profile must be a JSON list of ops"], [{"op_index": 0, "reason": "invalid_json"}]), []


def validate(c, uid, ops, cur_eid=None, author="agent"):
    """-> (errors, normalized ops). errors.ignored is [{op_index, reason}, ...] for each dropped op. No writes."""
    errs, out, ignored = [], [], []
    if ops is None:
        return _with_ignored([], []), []
    ops, why = _parse_ops(ops)
    if why:
        return _reject_parse(why)
    if len(ops) > cfg("profile_max_ops"):
        return _with_ignored(
            ["too many profile ops in one turn (%d > %d)" % (len(ops), cfg("profile_max_ops"))],
            [{"op_index": 0, "reason": "too_many"}],
        ), []
    try:
        active = _active(c)
    except Exception:
        active = []
    for i, o in enumerate(ops):
        p = "profile[%d]" % i
        if not isinstance(o, dict):
            _note(errs, ignored, i, "not_a_dict", p + ": op must be an object"); continue
        op = str(o.get("op") or "").strip().lower()
        if op not in OPS:
            _note(errs, ignored, i, "bad_op", p + ": op must be one of " + "|".join(OPS)); continue
        n = {"op": op, "reason": str(o.get("reason") or "").strip()[:300], "op_index": i}
        if op == "dismiss":
            did = _norm_pid(o.get("duty_id"))
            if not did:
                _note(errs, ignored, i, "missing_duty_id", p + ": " + HINTS["missing_duty_id"]); continue
            try:
                r = c.execute("SELECT status FROM profile_duties WHERE id=?", (did,)).fetchone()
            except Exception:
                r = None
            if not r:
                _note(errs, ignored, i, "unknown_duty", p + ": unknown duty_id %s" % did); continue
            if r[0] != "open":
                _note(errs, ignored, i, "duty_closed", p + ": duty %s is already %s. %s" % (did, r[0], HINTS["duty_closed"])); continue
            if len(n["reason"]) < 10:
                _note(errs, ignored, i, "dismiss_reason_short", p + ": dismiss needs reason (>=10 chars)"); continue
            n["duty_id"] = did; out.append(n); continue
        evs = o.get("ev", o.get("source_event_ids"))
        evs = [x for x in re.split(r"[,\s]+", evs) if x] if isinstance(evs, str) else list(evs or [])
        if evs == ["unlinked"]:
            ur = str(o.get("unlinked_reason") or "").strip()
            if author != "import" and len(ur) < 10:
                _note(errs, ignored, i, "unlinked_reason", p + ": ev 'unlinked' needs unlinked_reason (>=10 chars)"); continue
            n["ev"], n["unlinked_reason"] = [], ur
        else:
            if not evs:
                evs = ["__current__"]
            good = []
            for e in evs[:20]:
                f, er = _ev_norm(c, uid, e, cur_eid)
                if er:
                    errs.append(p + ": " + er)
                else:
                    good.append(f)
            if len(good) != len(evs[:20]):
                if not any(x.get("op_index") == i for x in ignored):
                    ignored.append({"op_index": i, "reason": "bad_ev"})
                continue
            n["ev"] = list(dict.fromkeys(good))
        if op in ("add", "supersede", "merge"):
            text = re.sub(r"\s+", " ", str(o.get("text") or "")).strip()
            if not text or len(text) > cfg("profile_text_max"):
                _why = "empty_text" if not text else "drop_overlong"
                _note(errs, ignored, i, _why, p + ": text must be 1..%d chars (one rule per row)" % cfg("profile_text_max")); continue
            s = secret_hit(text)
            if s:
                _note(errs, ignored, i, "secret", p + ": text looks like a secret or contact (%s): secrets and contacts go to the Vault; reference vault:<name> instead" % s); continue
            scope = str(o.get("scope") or "global").strip()
            if scope.startswith("agent:"):
                _note(errs, ignored, i, "bad_scope", p + ": scope agent:<name> is not supported (one profile per account)"); continue
            if not _scope_ok(scope):
                _note(errs, ignored, i, "bad_scope", p + ": scope must be global | project:<name> | topic:<tag>"); continue
            n.update(text=text, scope=scope, keywords=str(o.get("keywords") or "")[:200])
            try:
                pr = int(o.get("priority") or 0)
            except Exception:
                pr = 0
        if op == "add":
            kind = str(o.get("kind") or "").strip().lower()
            if kind not in KINDS:
                _note(errs, ignored, i, "bad_kind", p + ": kind must be one of " + "|".join(KINDS)); continue
            n["kind"] = kind
            n["priority"] = pr if pr in (1, 2, 3) else (1 if kind == "prohibition" else 2)
            if kind == "fact":
                shape = fact_shape_error(text)
                if shape:
                    _note(errs, ignored, i, "bad_fact", p + ": " + shape); continue
                prev = matching_fact(active, text) or matching_fact(out, text)
                if prev and prev.get("id"):
                    n["op"] = "supersede"
                    n["id"] = _norm_pid(prev["id"])
                    if len(n["reason"]) < 5:
                        n["reason"] = "newer fact replaces the overlapping fact"
                    out.append(n)
                    continue
                if prev:
                    _note(errs, ignored, i, "near_duplicate", p + ": near-duplicate of a fact already in this turn"); continue
            else:
                dup = next((r for r in active if r["scope"] == n["scope"] and _jacc(r["text"], text) >= cfg("profile_dup_jaccard")), None)
                dup = dup or next((x for x in out if x.get("op") == "add" and _jacc(x["text"], text) >= cfg("profile_dup_jaccard")), None)
                if dup and dup.get("id"):
                    # The row is already there. A repeat add closes the duty and bumps the version.
                    n["op"] = "noop"
                    n["id"] = _norm_pid(dup["id"])
                    n["result"] = "ACCEPTED_NOOP"
                    out.append(n)
                    continue
                if dup:
                    _note(errs, ignored, i, "near_duplicate", p + ": near-duplicate of %s: use confirm or supersede (dup_of=%s)" % ((dup.get("id") or "an op in this turn"), dup.get("id") or "")); continue
        if op in ("supersede", "retract", "confirm"):
            if not str(o.get("id") or "").strip() and str(o.get("prof_id") or o.get("profile_id") or "").strip():
                _note(errs, ignored, i, "bad_key", p + ": " + HINTS["bad_key"]); continue
            pid = _norm_pid(o.get("id"))
            if not pid:
                _note(errs, ignored, i, "missing_id", p + ": " + HINTS["missing_id"]); continue
            r = _row(c, pid)
            if not r:
                _note(errs, ignored, i, "unknown_id", p + ": unknown profile id %s" % pid); continue
            if r["status"] != "active":
                h = _head(c, pid)
                _note(errs, ignored, i, "not_active", p + ": %s is %s; current head is %s" % (pid, r["status"], h if h != pid else "none (retracted)")); continue
            if op in ("supersede", "retract") and len(n["reason"]) < 5:
                _note(errs, ignored, i, "reason_short", p + ": %s needs reason (>=5 chars); the row is unchanged" % op); continue
            n["id"] = pid
            extra_duty = _norm_pid(o.get("duty_id"))
            if extra_duty:
                n["duty_id"] = extra_duty
            if op == "supersede":
                kind = str(o.get("kind") or r["kind"]).strip().lower()
                if kind not in KINDS:
                    _note(errs, ignored, i, "bad_kind", p + ": kind must be one of " + "|".join(KINDS)); continue
                n["kind"] = kind
                n["priority"] = pr if pr in (1, 2, 3) else r["priority"]
        if op == "merge":
            raw_ids = o.get("ids") or o.get("merge_ids") or []
            if isinstance(raw_ids, str):
                raw_ids = [x for x in re.split(r"[,\s]+", raw_ids) if x]
            mids = []
            for raw_id in ([o.get("id")] if o.get("id") else []) + list(raw_ids or []):
                mpid = _norm_pid(raw_id)
                if mpid and mpid not in mids:
                    mids.append(mpid)
            if len(mids) < 2:
                _note(errs, ignored, i, "missing_id", p + ": merge needs at least 2 active ids in ids=[...]"); continue
            mrows = []
            bad_merge = False
            for mpid in mids:
                mr = _row(c, mpid)
                if not mr:
                    _note(errs, ignored, i, "unknown_id", p + ": unknown profile id %s" % mpid); bad_merge = True; break
                if mr["status"] != "active":
                    _note(errs, ignored, i, "not_active", p + ": %s is %s" % (mpid, mr["status"])); bad_merge = True; break
                mrows.append(mr)
            if bad_merge:
                continue
            kind = str(o.get("kind") or mrows[0]["kind"]).strip().lower()
            if kind not in KINDS:
                _note(errs, ignored, i, "bad_kind", p + ": kind must be one of " + "|".join(KINDS)); continue
            if not o.get("scope"):
                n["scope"] = mrows[0]["scope"]
            n["ids"] = mids
            n["kind"] = kind
            n["priority"] = pr if pr in (1, 2, 3) else min(int(r["priority"] or 2) for r in mrows)
            if len(n["reason"]) < 5:
                n["reason"] = "merged in housekeeping"
        out.append(n)
    return _with_ignored(errs, ignored), out


def check_review(c, review, has_l2):
    """profile_review rules tied to L2 (design 5.1). -> (errors, warnings, review_ops). Warn-only for the first N L2 per account."""
    if not has_l2 and not review:
        return [], [], None
    if isinstance(review, list):
        review = {"ops": review}
    if isinstance(review, str):
        try:
            review = json.loads(review) if review.strip().startswith("{") else {"no_changes": True, "reason": review}
        except Exception:
            return ["profile_review must be JSON {ops:[...]} or {no_changes:true, reason}"], [], None
    probs, rops = [], None
    if not has_l2:
        return [], ["profile_review sent without l2_summary: its ops are applied, no_changes is ignored"], (review or {}).get("ops")
    if not review:
        probs.append("L2 rejected: profile_review required (send profile_review={ops:[...]} or {no_changes:true, reason:'<why, >=20 chars>'})")
    elif review.get("no_changes"):
        if len(str(review.get("reason") or "").strip()) < 20:
            probs.append("profile_review.no_changes needs reason >= 20 chars")
        op_open = c.execute("SELECT id FROM profile_duties WHERE status='open' AND kind='profile_candidate'").fetchall()
        if op_open:
            probs.append("profile_review.no_changes rejected: open profile candidates %s: resolve (add/supersede) or dismiss them" % ", ".join(r[0] for r in op_open))
    else:
        rops = review.get("ops")
        if not isinstance(rops, list):
            probs.append("profile_review.ops must be a list (or send no_changes:true + reason)")
    warned = int(_st(c, "l2_warned", 0) or 0)
    if probs and warned < cfg("profile_l2_warn_reviews"):
        return [], ["WARN-ONLY (%d of %d L2 left before hard reject): would have rejected: %s" % (cfg("profile_l2_warn_reviews") - warned, cfg("profile_l2_warn_reviews"), p) for p in probs], rops
    return probs, [], rops


def _due_mark(c, ops):
    """[PROFILE ✗] when an open candidate is older than candidate_resolve_turns and this turn's ops do not resolve it."""
    cur = int(_st(c, "turn_n", 0) or 0) + 1
    resolved = {_norm_pid(o.get("duty_id")) for o in ops if o.get("op") == "dismiss" and _norm_pid(o.get("duty_id"))}
    evs = {e for o in ops for e in (o.get("ev") or [])}
    for did, ev, opened in c.execute("SELECT id, event_id, opened_turn FROM profile_duties WHERE status='open' AND kind='profile_candidate'").fetchall():
        if _norm_pid(did) in resolved or ev in evs:
            continue
        if cur - int(opened or 0) > cfg("candidate_resolve_turns"):
            return "[PROFILE ✗]"
    return ""


def separable(errors):
    """True only when every error is the length cap or the L2-review requirement.

    Those two can be dropped so the turn still saves. Any other profile error rejects the turn.
    """
    if not errors:
        return False
    for e in errors:
        s = str(e)
        if "text must be 1.." in s and "chars (one rule per row)" in s:
            continue
        if "L2 rejected: profile_review required" in s:
            continue
        return False
    return True


def drop_overlong(ops):
    """Drop add/supersede ops whose text is outside 1..profile_text_max. Other ops stay.

    drop_overlong.last_ignored lists {op_index, reason} for what was removed.
    """
    drop_overlong.last_ignored = []
    if ops is None:
        return None
    raw = ops
    was_dict = False
    if isinstance(ops, (str, bytes)):
        try:
            ops = json.loads(ops or "[]")
        except Exception:
            drop_overlong.last_ignored = [{"op_index": 0, "reason": "invalid_json"}]
            return raw
    if isinstance(ops, dict):
        ops = [ops]
        was_dict = True
    if not isinstance(ops, list):
        drop_overlong.last_ignored = [{"op_index": 0, "reason": "not_a_list"}]
        return raw
    cap = cfg("profile_text_max")
    kept = []
    for i, o in enumerate(ops):
        if not isinstance(o, dict):
            kept.append(o)
            continue
        op = str(o.get("op") or "").strip().lower()
        if op in ("add", "supersede", "merge"):
            text = re.sub(r"\s+", " ", str(o.get("text") or "")).strip()
            if not text or len(text) > cap:
                drop_overlong.last_ignored.append({"op_index": i, "reason": "empty_text" if not text else "drop_overlong"})
                continue
        kept.append(o)
    if was_dict:
        return kept[0] if kept else None
    return kept or None


def _ignored_of(*groups):
    out = []
    for g in groups:
        out.extend(list(getattr(g, "ignored", []) or []))
    return out


def _off_ignored(ops):
    try:
        parsed = ops
        if isinstance(parsed, (str, bytes)):
            parsed = json.loads(parsed or "[]")
        if isinstance(parsed, dict):
            parsed = [parsed]
        if not isinstance(parsed, list):
            return [{"op_index": 0, "reason": "not_a_list"}]
        return [{"op_index": i, "reason": "profile_off"} for i, _o in enumerate(parsed)]
    except Exception:
        return [{"op_index": 0, "reason": "invalid_json"}]


def precheck(uid, ops=None, review=None, has_l2=False, profile=None, profile_review=None, chain_id=""):
    """Called by the wrappers BEFORE the seal is reserved and by /remember before anything is stored.

    profile= and profile_review= are aliases. A list passed as profile_review is ops, not an L2 review.
    """
    try:
        if ops is None and profile is not None:
            ops = profile
        if review is None and profile_review is not None:
            if isinstance(profile_review, (list, tuple)) or (
                isinstance(profile_review, str) and profile_review.lstrip()[:1] == "["
            ):
                if ops is None:
                    ops = list(profile_review) if not isinstance(profile_review, str) else profile_review
            else:
                review = profile_review
        from app.t89_rules import split_portfolio
        ops, _portfolio_ops = split_portfolio(ops)
    except Exception:
        pass
    if not enabled(uid):
        ig = _off_ignored(ops) if (ops or review) else []
        return {"ok": True, "enabled": False, "errors": [], "warnings": (["profile layer is off for this account: profile fields ignored"] if (ops or review) else []), "seal_mark": "", "profile_ignored": ig, "profile_results": profile_results(ops, ig, None, done=bool(ig))}
    c = _db(uid)
    try:
        errs, nops = validate(c, uid, ops, None)
        rerrs, warns, rops = check_review(c, review, has_l2)
        e2, nrops = validate(c, uid, rops, None) if rops else ([], [])
        ignored = _ignored_of(errs, e2)
        errs += rerrs + ["profile_review." + x for x in e2]
        return {"ok": not errs, "enabled": True, "errors": errs, "warnings": warns, "seal_mark": "" if errs else _due_mark(c, nops + nrops), "profile_ignored": ignored, "profile_results": profile_results(ops, ignored, None, done=bool(errs))}
    finally:
        c.close()


# ─── apply ───
def _log(c, pid, op, before, after, eid, author):
    c.execute("INSERT INTO profile_log (profile_id, op, before_json, after_json, turn_event_id, author, at) VALUES (?,?,?,?,?,?,?)",
              (pid, op, json.dumps(before, ensure_ascii=False) if before else None, json.dumps(after, ensure_ascii=False) if after else None, eid, author, _now()))


def _links(c, pid, evs, method):
    from app import source_links as _sl
    _sl.ensure(c)
    _sl._put(c, "prof:" + pid, "profile", evs, method, force=True)


def _new_row(c, n, eid, author, agent_name, conf, supersedes=None, chain_id=""):
    pid = "p_" + uuid.uuid4().hex[:8]
    now = _now()
    evs = [eid if e == "__current__" else e for e in n.get("ev") or []]
    ch = str(chain_id or "").strip()
    if ch == "session":
        ch = ""
    c.execute("INSERT INTO profile_rows (id, kind, text, scope, status, supersedes_id, source_event_ids, author, agent_name, confidence, priority, keywords, reason, created_at, updated_at, chain_id) "
              "VALUES (?,?,?,?,'active',?,?,?,?,?,?,?,?,?,?,?)",
              (pid, n["kind"], n["text"], n["scope"], supersedes, json.dumps(evs or ["unlinked"]), author, agent_name, conf, n["priority"],
               n.get("keywords") or "", n.get("reason") or n.get("unlinked_reason") or "", now, now, ch))
    _links(c, pid, evs, author if author != "agent" else "agent")
    return pid, evs


def _stamp_applied(row, n):
    if isinstance(n, dict) and n.get("op_index") is not None:
        row["op_index"] = int(n["op_index"])
    if isinstance(n, dict) and n.get("origin"):
        row["origin"] = n["origin"]
    return row


def _resolve_extra_duty(c, n, row):
    """Close an optional duty_id. A missing or already closed duty does not fail the row op."""
    did = _norm_pid((n or {}).get("duty_id"))
    if not did:
        return row
    row["duty_id"] = did
    try:
        st = c.execute("SELECT status FROM profile_duties WHERE id=?", (did,)).fetchone()
    except Exception:
        st = None
    if not st:
        row["duty_status"] = "unknown_duty"
        return row
    if st[0] == "open":
        c.execute(
            "UPDATE profile_duties SET status='resolved', resolution=?, resolved_at=? WHERE id=? AND status='open'",
            ("%s %s" % (n.get("op") or "", row.get("id") or did), _now(), did),
        )
        row["duty_status"] = "resolved"
    else:
        row["duty_status"] = st[0]
    return row


def _close_row_duties(c, pid):
    """Close open duties whose ref_ids name this row. A repeat add must not leave the nag up."""
    pid = _norm_pid(pid)
    if not pid:
        return
    for did, ref in c.execute("SELECT id, ref_ids FROM profile_duties WHERE status='open'").fetchall():
        try:
            ids = json.loads(ref or "[]")
        except Exception:
            ids = []
        flat = {_norm_pid(x) for x in ids}
        if pid in flat:
            c.execute(
                "UPDATE profile_duties SET status='resolved', resolution=?, resolved_at=? WHERE id=? AND status='open'",
                ("ACCEPTED_NOOP " + pid, _now(), did),
            )


def _apply_ops(c, ops, eid, author, agent_name, chain_id=""):
    applied = []
    conf = 0.9 if author in ("agent", "user") else (0.8 if author == "import" else 0.55)
    for n in ops:
        op = n["op"]
        if op == "noop":
            _close_row_duties(c, n.get("id"))
            npid = _norm_pid(n.get("id"))
            row = _stamp_applied({"op": "add", "id": "prof:" + npid, "result": "ACCEPTED_NOOP"}, n)
            _resolve_extra_duty(c, n, row)
            applied.append(row)
            for e in n.get("ev") or []:
                ee = eid if e == "__current__" else e
                if not ee:
                    continue
                c.execute(
                    "UPDATE profile_duties SET status='resolved', resolution=?, resolved_at=? "
                    "WHERE status='open' AND kind='profile_candidate' AND event_id=?",
                    ("ACCEPTED_NOOP " + row["id"], _now(), ee),
                )
            continue
        if op == "dismiss":
            c.execute("UPDATE profile_duties SET status='resolved', resolution=?, resolved_at=? WHERE id=?", ("dismissed: " + n["reason"], _now(), n["duty_id"]))
            applied.append(_stamp_applied({"op": op, "duty_id": n["duty_id"]}, n)); continue
        if op == "add":
            pid, evs = _new_row(c, n, eid, author, agent_name, conf, chain_id=chain_id)
            _log(c, pid, "add", None, _row(c, pid), eid, author)
            applied.append(_resolve_extra_duty(c, n, _stamp_applied({"op": op, "id": "prof:" + pid}, n)))
        elif op == "supersede":
            tid = _norm_pid(n["id"])
            old = _row(c, tid)
            pid, evs = _new_row(c, n, eid, author, agent_name, conf, supersedes=tid, chain_id=chain_id)
            c.execute("UPDATE profile_rows SET status='superseded', superseded_by=?, reason=?, updated_at=? WHERE id=?", (pid, n["reason"], _now(), tid))
            _log(c, tid, "supersede", old, _row(c, pid), eid, author)
            applied.append(_resolve_extra_duty(c, n, _stamp_applied({"op": op, "id": "prof:" + pid, "supersedes": "prof:" + tid}, n)))
        elif op == "retract":
            tid = _norm_pid(n["id"])
            old = _row(c, tid)
            c.execute("UPDATE profile_rows SET status='retracted', reason=?, updated_at=? WHERE id=?", (n["reason"], _now(), tid))
            _log(c, tid, "retract", old, _row(c, tid), eid, author)
            applied.append(_resolve_extra_duty(c, n, _stamp_applied({"op": op, "id": "prof:" + tid}, n)))
        elif op == "merge":
            mids = list(n.get("ids") or [])
            merged_evs = list(n.get("ev") or [])
            olds = {}
            for tid in mids:
                old = _row(c, tid)
                if old:
                    olds[tid] = old
                    for se in json.loads(old.get("source_event_ids") or "[]"):
                        if se and se != "unlinked" and se not in merged_evs:
                            merged_evs.append(se)
            n_new = dict(n, ev=merged_evs)
            pid, evs = _new_row(c, n_new, eid, author, agent_name, conf, supersedes=mids[0] if mids else None)
            now_s = _now()
            for tid in mids:
                c.execute("UPDATE profile_rows SET status='superseded', superseded_by=?, reason=?, updated_at=? WHERE id=?", (pid, n["reason"], now_s, tid))
                _log(c, tid, "merge", olds.get(tid), _row(c, pid), eid, author)
                _close_row_duties(c, tid)
            applied.append(_resolve_extra_duty(c, n, _stamp_applied({"op": "merge", "id": "prof:" + pid, "merged": ["prof:" + x for x in mids]}, n)))
        elif op == "confirm":
            tid = _norm_pid(n["id"])
            old = _row(c, tid)
            evs = list(dict.fromkeys(json.loads(old["source_event_ids"] or "[]") + [eid if e == "__current__" else e for e in n.get("ev") or []]))
            evs = [e for e in evs if e and e != "unlinked"]
            c.execute("UPDATE profile_rows SET author=CASE WHEN author='server_fallback' THEN 'agent' ELSE author END, confidence=max(confidence, 0.9), "
                      "source_event_ids=?, updated_at=? WHERE id=?", (json.dumps(evs or ["unlinked"]), _now(), tid))
            _links(c, tid, evs, "agent")
            _log(c, tid, "confirm", old, _row(c, tid), eid, author)
            applied.append(_resolve_extra_duty(c, n, _stamp_applied({"op": op, "id": "prof:" + tid}, n)))
        if op in ("add", "supersede", "merge"):
            for e in n.get("ev") or []:
                ee = eid if e == "__current__" else e
                c.execute("UPDATE profile_duties SET status='resolved', resolution=?, resolved_at=? WHERE status='open' AND kind='profile_candidate' AND event_id=?",
                          ("%s %s" % (op, applied[-1]["id"]), _now(), ee))
    return applied


_NEG = re.compile(r"(?i)\b(никогда|не надо|не делай|не|never|don'?t|do not|no)\b")
_POS = re.compile(r"(?i)\b(всегда|always)\b")


def _polarity(t):
    return -1 if _NEG.search(t or "") else (1 if _POS.search(t or "") else 0)


def _conflicts(c, new_ids):
    """Server negation heuristic: same scope, opposite polarity, strong word overlap -> profile_conflict duty."""
    act = _active(c)
    out = []
    for nid in new_ids:
        a = next((r for r in act if r["id"] == nid), None)
        if not a:
            continue
        for b in act:
            if b["id"] == nid or b["scope"] != a["scope"]:
                continue
            pa, pb = _polarity(a["text"]), _polarity(b["text"])
            ta = _toks(_NEG.sub(" ", _POS.sub(" ", a["text"])))
            tb = _toks(_NEG.sub(" ", _POS.sub(" ", b["text"])))
            ov = len(ta & tb) / float(min(len(ta), len(tb)) or 1)
            if pa and pb and pa != pb and ov >= 0.6:
                key = json.dumps(sorted([a["id"], b["id"]]))
                if not c.execute("SELECT 1 FROM profile_duties WHERE kind='profile_conflict' AND status='open' AND ref_ids=?", (key,)).fetchone():
                    out.append(key)
    return out


def _open_duty(c, kind, eid, signal, ref_ids=None, turn_n=0, chain_id=""):
    did = "pd_" + uuid.uuid4().hex[:8]
    ch = str(chain_id or "").strip()
    if ch == "session":
        ch = ""
    c.execute("INSERT INTO profile_duties (id, kind, event_id, signal, ref_ids, opened_turn, status, chain_id) VALUES (?,?,?,?,?,?,'open',?)",
              (did, kind, eid, signal[:200], ref_ids, turn_n, ch))
    return did


def _refresh_duties(c):
    """Close conflict/unconfirmed duties whose rows were superseded, retracted, confirmed or narrowed."""
    for did, kind, ref in c.execute("SELECT id, kind, ref_ids FROM profile_duties WHERE status='open' AND kind IN ('profile_conflict','profile_unconfirmed')").fetchall():
        ids = json.loads(ref or "[]")
        rows = [_row(c, i) for i in ids]
        done = False
        if kind == "profile_conflict":
            done = any(not r or r["status"] != "active" for r in rows) or len({r["scope"] for r in rows if r}) > 1
        else:
            done = all(not r or r["status"] != "active" or r["author"] != "server_fallback" for r in rows)
        if done:
            c.execute("UPDATE profile_duties SET status='resolved', resolution='rows changed', resolved_at=? WHERE id=?", (_now(), did))


def apply(uid, eid, user_msg="", answer="", ops=None, review=None, has_l2=False, author="agent", agent_name="", actor_id="", session_id="", chain_id=""):
    """After the turn event is stored: apply ops (one transaction), L2 counters, candidate/conflict duties, aging, fallback."""
    try:
        if user_msg and author in ("agent", "user"):
            from app import cube_consent as _cc
            _cc.observe(uid, user_msg, "turn", eid)
    except Exception as _e:
        print("[cube_consent] observe failed:", _e, flush=True)
    pf = {}
    ops = _coerce_ops(ops)
    try:
        from app import t89_rules as _t89
        ops, pf = _t89.take_portfolio(uid, ops, _db)
    except Exception:
        pf = {}
    if not enabled(uid):
        out = {"portfolio": pf} if pf else {}
        ig = _off_ignored(ops) if ops else []
        if ig:
            out = dict(out)
            out["profile_ignored"] = ig
            out["profile_results"] = profile_results(ops, ig, None, done=True)
            out["profile_note"] = "profile layer is off for this account: profile fields ignored"
        return out
    c = _db(uid)
    res = {}
    try:
        c.execute("BEGIN IMMEDIATE")
        errs, nops = validate(c, uid, ops, eid, author)
        rerrs, warns, rops = check_review(c, review, has_l2)
        e2, nrops = validate(c, uid, rops, eid, author) if rops else ([], [])
        if errs or rerrs or e2:
            c.rollback()
            ig = _ignored_of(errs, e2)
            out = {"profile_errors": errs + rerrs + e2, "profile_applied": [], "profile_ignored": ig, "profile_results": profile_results(ops, ig, None, done=True)}
            missing = [{"field": item.get("reason") or "rejected", "hint": HINTS.get(item.get("reason") or "", HINTS["shape"])} for item in ig]
            if not missing:
                missing = [{"field": "profile", "hint": str((errs or rerrs or e2)[0])[:300]}]
            out["duty_result"] = {"status": "REJECTED", "id": "profile", "missing": missing}
            if pf:
                out["portfolio"] = pf
            return out
        mark = _due_mark(c, nops + nrops)
        tn_k = _st_key("turn_n", uid, chain_id)
        tn = int(_st(c, tn_k, 0) or 0) + (1 if eid else 0)
        _st_set(c, tn_k, tn)
        for n in nops:
            n["origin"] = "profile"
        for n in nrops:
            n["origin"] = "review"
        applied = _apply_ops(c, nops + nrops, eid, author, agent_name, chain_id=chain_id)
        mutated = [a for a in applied if a.get("op") in ("add", "supersede", "retract", "confirm") and a.get("result") != "ACCEPTED_NOOP"]
        if mutated:
            editor = (actor_id or agent_name or session_id or author or "").strip()
            cids = [str(a.get("id") or "") for a in mutated if a.get("id")]
            csum = ", ".join("%s %s" % (a.get("op") or "", a.get("id") or "") for a in mutated[:4]).strip()
            _st_set(c, _st_key("last_edited_by", uid, chain_id), editor)
            _st_set(c, _st_key("last_changed_ids", uid, chain_id), json.dumps(cids[-10:], ensure_ascii=False))
            _st_set(c, _st_key("last_changed_summary", uid, chain_id), csum[:160])
            for a in mutated:
                sc = str(a.get("scope") or "")
                if sc.startswith("project:"):
                    pslug = sc.split(":", 1)[1].strip()
                    if pslug:
                        try:
                            from app import board as _bd
                            _bd.record_project_edit(uid, pslug, editor=editor, item_id=str(a.get("id") or ""), summary=csum[:160])
                        except Exception:
                            pass
        if has_l2:
            if review:
                _st_set(c, "l2_skip_streak", 0)
            else:
                _st_set(c, "l2_skip_streak", int(_st(c, "l2_skip_streak", 0) or 0) + 1)
            if warns:
                _st_set(c, "l2_warned", int(_st(c, "l2_warned", 0) or 0) + 1)
            elif review:
                _st_set(c, "l2_warned", max(int(_st(c, "l2_warned", 0) or 0), 0))
        new_ids = [_norm_pid(a["id"]) for a in applied if a.get("op") in ("add", "supersede") and a.get("result") != "ACCEPTED_NOOP"]
        for key in _conflicts(c, new_ids):
            _open_duty(c, "profile_conflict", eid, "rows contradict: " + key, key, tn, chain_id=chain_id)
        sig = ""
        if eid and user_msg and author == "agent" and not agent_authored_message(user_msg):
            sig = detect_signal(user_msg)
        handled = any(eid in (n.get("ev") or []) or "__current__" in (n.get("ev") or []) for n in nops + nrops if n["op"] in ("add", "supersede", "confirm", "retract", "noop"))
        if sig and not handled and _candidate_ok(c, sig, user_msg):
            _open_duty(c, "profile_candidate", eid, sig, None, tn, chain_id=chain_id)
        _refresh_duties(c)
        expired = []
        if eid:
            dcols_ex = {r[1] for r in c.execute("PRAGMA table_info(profile_duties)").fetchall()}
            dch_ex = "chain_id" if "chain_id" in dcols_ex else "''"
            for did, dev, opened, signal, dch in c.execute(f"SELECT id, event_id, opened_turn, signal, {dch_ex} FROM profile_duties WHERE status='open' AND kind='profile_candidate'").fetchall():
                if not _chain_visible(dch, uid=uid, chain_id=chain_id):
                    continue
                if tn - int(opened or 0) >= cfg("profile_fallback_grace_turns"):
                    c.execute("UPDATE profile_duties SET status='fallback', resolution=?, resolved_at=? WHERE id=?", ("agent ignored it %d turns" % (tn - int(opened or 0)), _now(), did))
                    expired.append((did, dev, signal))
        if has_l2 and int(_st(c, _st_key("l2_skip_streak", uid, chain_id), 0) or 0) >= 2:
            _st_set(c, _st_key("l2_skip_streak", uid, chain_id), 0)
            expired.append(("l2", None, "profile_review skipped for 2 L2 windows"))
        if applied:
            rev_k = _st_key("profile_rev", uid, chain_id)
            rev = int(_st(c, rev_k, "0") or 0) + 1
            _st_set(c, rev_k, rev)
        c.commit()
        visible = [dict(a) for a in applied if a.get("origin") != "review"]
        for a in applied:
            a.pop("origin", None)
        for a in visible:
            a.pop("origin", None)
        ver = version(c, uid=uid, chain_id=chain_id)
        res = {"profile_applied": applied, "profile_version": ver, "profile_results": profile_results(ops, [], visible, done=True)}
        if applied:
            noop = all(a.get("result") == "ACCEPTED_NOOP" for a in applied)
            res["duty_result"] = {
                "status": "ACCEPTED_NOOP" if noop else "ACCEPTED",
                "id": "profile",
                "profile_version": ver,
            }
        if warns:
            res["profile_warnings"] = warns
        if mark:
            res["profile_mark"] = mark
        if expired:
            threading.Thread(target=_fallback_run, args=(uid, expired), daemon=True).start()
            res["profile_fallback_started"] = [d for d, _, _ in expired]
        res["profile_duties"] = duties(c, tn, uid=uid, chain_id=chain_id)
        if pf:
            res["portfolio"] = pf
    except Exception:
        try:
            c.rollback()
        except Exception:
            pass
        raise
    finally:
        c.close()
    return res


def duties(c, tn=None, uid="", chain_id=""):
    tn = int(_st(c, _st_key("turn_n", uid, chain_id), 0) or 0) if tn is None else tn
    out = []
    orphaned = []
    dcols = {r[1] for r in c.execute("PRAGMA table_info(profile_duties)").fetchall()}
    ch_expr = "chain_id" if "chain_id" in dcols else "''"
    for did, kind, ev, sig, ref, opened, dch in c.execute(f"SELECT id, kind, event_id, signal, ref_ids, opened_turn, {ch_expr} FROM profile_duties WHERE status='open' ORDER BY opened_turn").fetchall():
        if not _chain_visible(dch, uid=uid, chain_id=chain_id):
            continue
        ev_short = (ev or "").split("::")[-1] or None
        d = {"id": did, "kind": kind, "event_id": ev_short, "signal": sig}
        age = tn - int(opened or 0)
        if kind == "profile_candidate":
            if not ev_short and not (sig or "").strip():
                orphaned.append((did, "orphaned: empty candidate"))
                continue
            utext = _event_user_text(c, ev) if ev else ""
            if utext:
                d["text"] = utext[:220]
            left = cfg("candidate_resolve_turns") - age
            preview = (' "%s"' % utext[:120].replace('"', "'")) if utext else ""
            d["do"] = (
                'Profile candidate (duty_id=%s, ev=%s, signal=%s):%s lasting user rule? '
                'turn(..., profile=[{"op":"add","kind":"rule","text":"<rule>","ev":["%s"]}]) '
                'or turn(..., profile=[{"op":"dismiss","duty_id":"%s","reason":"<reason >=10 chars>"}])'
                % (did, ev_short or "?", (sig or "").strip() or "?", preview, ev_short or "", did)
            )
            if left <= 0:
                d["overdue"] = "OVERDUE: seal gets [PROFILE ✗] until resolved; server fallback after %d turns" % cfg("profile_fallback_grace_turns")
            elif left == 1:
                d["escalation"] = "last turn to resolve before [PROFILE ✗]"
        else:
            raw_ids = []
            if ref:
                try:
                    raw_ids = json.loads(ref) or []
                except Exception:
                    raw_ids = []
            rules = []
            ids = []
            for x in raw_ids:
                pid = _norm_pid(x)
                if not pid:
                    continue
                row = _row(c, pid)
                if not row or row.get("status") != "active":
                    continue
                fid = "prof:" + pid
                ids.append(fid)
                rules.append({"id": fid, "kind": row.get("kind") or "rule", "text": str(row.get("text") or "")[:220]})
            if not ids:
                orphaned.append((did, "orphaned: no active profile rows"))
                continue
            d["ids"] = ids
            d["rules"] = rules
            summary = "; ".join('%s: "%s"' % (r["id"], r["text"][:100].replace('"', "'")) for r in rules[:3])
            first_id = ids[0]
            if kind == "profile_conflict":
                d["do"] = (
                    'Profile conflict (duty_id=%s): %s — close with '
                    'turn(..., profile=[{"op":"supersede","id":"%s","text":"<resolved rule>"}]) '
                    'or turn(..., profile=[{"op":"retract","id":"%s","reason":"<reason >=5 chars>"}])'
                    % (did, summary, first_id, first_id)
                )
            else:
                d["do"] = (
                    'Profile unconfirmed (duty_id=%s): %s — close with '
                    'turn(..., profile=[{"op":"confirm","id":"%s","duty_id":"%s"}]) '
                    'or turn(..., profile=[{"op":"retract","id":"%s","duty_id":"%s","reason":"<reason >=5 chars>"}])'
                    % (did, summary, first_id, did, first_id, did)
                )
        out.append(d)
    if orphaned:
        try:
            now = _now()
            for did, why in orphaned:
                c.execute("UPDATE profile_duties SET status='resolved', resolution=?, resolved_at=? WHERE id=?", (why, now, did))
        except Exception:
            pass
    return out[:6]


# ─── server fallback (last resort) ───
_FB_PROMPT = ("You extract LASTING rules the user explicitly stated about how an AI assistant must work with them. "
              "Only explicit user-stated lasting rules, preferences, prohibitions or decisions; never one-off requests, never facts about the world, "
              "never secrets, emails or phones. Quote the user (keep their language). Return JSON {\"rows\":[{\"kind\":\"prohibition|rule|decision|preference|identity\",\"text\":\"<=200 chars\"}]} "
              "with at most 2 rows, or {\"rows\":[]} if nothing qualifies.")


def _event_user_text(c, eid):
    r = c.execute("SELECT raw_dialogue FROM event_metadata WHERE event_id=?", (eid,)).fetchone()
    if not r:
        return ""
    q = (r[0] or "").split("\nA:", 1)[0]
    return re.sub(r"^Q:\s*(\[[^\]]*\]\s*)*", "", q).strip()


def _extractive_row(text, signal):
    """One lasting statement, with no 'User said:' wrapper. A question yields nothing."""
    if is_rule_junk(text):
        return []
    parts = re.split(r"(?<=[.!?\n])\s+", text or "")
    needle = ""
    if signal and str(signal).split():
        needle = str(signal).split()[0].lower()
    sent = next((s.strip() for s in parts if needle and needle in s.lower()), "")
    if not sent:
        sent = " ".join(str(text or "").split())
    sent = sent.strip()
    if not sent or is_rule_junk(sent) or _USER_SAID.match(sent):
        return []
    low = sent.lower()
    kind = "prohibition" if _NEG.search(low) else ("preference" if re.search(r"предпочит|prefer", low) else "rule")
    if kind in ("rule", "prohibition", "decision") and is_rule_junk(sent):
        return []
    return [{"kind": kind, "text": sent[:220]}]


def _keep_fallback_rows(source, rows):
    """Drop questions, recaps, 'User said:' quotes and kind fact. No active row for those."""
    if is_rule_junk(source):
        return []
    out = []
    for r in rows or []:
        if not isinstance(r, dict):
            continue
        kind = str(r.get("kind") or "rule").lower()
        t = " ".join(str(r.get("text") or "").split())
        if kind not in KINDS or kind == "fact" or not t or secret_hit(t) or is_rule_junk(t):
            continue
        if kind in ("rule", "prohibition", "decision") and is_rule_junk(t):
            continue
        out.append({"kind": kind, "text": t[:cfg("profile_text_max")]})
    return out[:2]


def _fallback_rows(text, signal):
    if is_rule_junk(text):
        return []
    rows = []
    try:
        from app import memory_v2_llm as _llm
        out, _u = _llm._llm([{"role": "system", "content": _FB_PROMPT}, {"role": "user", "content": text[:3000]}], 300, json_mode=True)
        d = _llm._json_out(out) if hasattr(_llm, "_json_out") else json.loads(out)
        rows = [r for r in (d or {}).get("rows", []) if isinstance(r, dict)][:2]
    except Exception as e:
        print("[profile] fallback llm unavailable, extractive quote: %s" % type(e).__name__, flush=True)
        rows = _extractive_row(text, signal)
    return _keep_fallback_rows(text, rows)


def _fallback_run(uid, expired):
    """Aged candidates stay status=fallback. Do not insert a profile row or open profile_unconfirmed."""
    try:
        c = _db(uid)
        made = []
        for did, ev, _signal in expired:
            if not ev:
                continue
            st = c.execute("SELECT status FROM profile_duties WHERE id=?", (did,)).fetchone()
            if not st or st[0] != "fallback":
                continue
        c.commit(); c.close()
        with open("/var/log/skv_selfcheck.log", "a") as fh:
            fh.write(json.dumps({"t": int(time.time()), "user": uid, "profile_fallback": [d for d, _, _ in expired], "rows": made}) + "\n")
    except Exception as e:
        print("[profile] fallback failed: %s" % e, flush=True)


# ─── reads ───
_KORD = {k: i for i, k in enumerate(KINDS)}


def _line(r):
    unc = " (unconfirmed)" if r["author"] == "server_fallback" else ""
    sc = "" if r["scope"] == "global" else " (%s)" % r["scope"]
    return "[prof:%s] %s: %s%s%s" % (r["id"], r["kind"].upper(), r["text"], sc, unc)


def _scope_hit(r, words, project=""):
    if r["scope"] == "global":
        return True
    name = r["scope"].split(":", 1)[1].lower()
    ap = (project or "").strip().lower()
    if ap and name == ap:
        return True
    return any(t in words for t in _toks(name))


def relevant_rows(c, q, answer="", project="", uid="", chain_id=""):
    words = _toks((q or "") + " " + (answer or ""))
    duty_ids = set()
    dcols = {r[1] for r in c.execute("PRAGMA table_info(profile_duties)").fetchall()}
    ch_expr = "chain_id" if "chain_id" in dcols else "''"
    for ref, dch in c.execute(f"SELECT ref_ids, {ch_expr} FROM profile_duties WHERE status='open' AND ref_ids IS NOT NULL").fetchall():
        if not _chain_visible(dch, uid=uid, chain_id=chain_id):
            continue
        duty_ids |= set(json.loads(ref or "[]"))
    scored = []
    act = _active(c, project, uid=uid, chain_id=chain_id)
    sem = _sem_scores(c, act, ((q or "") + " " + (answer or "")[:300]).strip())
    best = max(sem.values()) if sem else 0.0
    sem = {i: v for i, v in sem.items() if v >= SEM_MIN and v >= best - SEM_BAND}
    for r in act:
        cs = sem.get(r["id"], 0.0)
        if not _scope_hit(r, words, project) and not cs:
            continue
        ov = len(_toks(r["text"] + " " + (r["keywords"] or "")) & words)
        s = 0.0
        if cs >= SEM_MIN:
            s += 20 * (cs - SEM_MIN) + 2   # meaning match, language-independent
        if r["kind"] == "prohibition" and (ov or r["priority"] == 1):
            s += 10
        s += 3 * ov
        if r["id"] in duty_ids:
            s += 5
        if r["scope"] != "global" and ov:
            s += 2   # narrower scope beats global
        if (r.get("scope") or "").startswith("project:") and project:
            s += 4   # active-project rules always surface
        if s <= 0 and r["priority"] != 1:
            continue
        s += (4 - r["priority"]) * 0.5
        scored.append((s, r))
    scored.sort(key=lambda x: (-x[0], _KORD.get(x[1]["kind"], 9)))
    out, size = [], 0
    for s, r in scored:
        ln = _line(r)
        if len(out) >= cfg("profile_turn_rows") or size + len(ln.encode()) > cfg("profile_turn_bytes"):
            break
        out.append({"id": "prof:" + r["id"], "line": ln, "kind": r["kind"], "text": r["text"],
                    "_m": bool(sem.get(r["id"], 0.0) >= SEM_MIN or (_toks(r["text"] + " " + (r["keywords"] or "")) & words))}); size += len(ln.encode())
    return out


def _warnings(rows, answer):
    w = []
    a = _toks(answer)
    for r in rows:
        if r["kind"] != "prohibition" or not answer:
            continue
        m = _NEG.search(r["text"])
        tail = _toks(r["text"][m.end():] if m else r["text"])
        hit = tail & a
        if len(hit) >= 2 or (tail and len(hit) == len(tail)):
            w.append("%s may be violated (answer mentions: %s): check it, say why, or supersede" % (r["id"], ", ".join(sorted(hit))[:80]))
    return w[:3]


_DIET_CFG = {"m": None, "v": {}}


def diet_cfg(k, default):
    """Shared tuning file of the MCP turn diet (/data/skv/turn_diet.json); defaults when absent."""
    p = os.environ.get("SKV_TURN_DIET_CFG", "/data/skv/turn_diet.json")
    try:
        m = os.path.getmtime(p)
        if m != _DIET_CFG["m"]:
            with open(p) as fh:
                _DIET_CFG.update(m=m, v=json.load(fh))
    except Exception:
        pass
    return _DIET_CFG["v"].get(k, default)


def digest(c, chars=320, uid="", chain_id=""):
    """~80-token capsule of the active profile: prohibitions and top-priority rows first, no ids."""
    act = sorted(_active(c, uid=uid, chain_id=chain_id), key=lambda r: (_KORD.get(r["kind"], 9), r["priority"], r["author"] == "server_fallback"))
    parts, n = [], 0
    for r in act:
        t = re.sub(r"\s+", " ", r["text"]).strip()
        t = t if len(t) <= 90 else t[:87].rstrip() + "..."
        if n + len(t) + 2 > chars:
            break
        parts.append(t); n += len(t) + 2
    if not parts:
        return ""
    more = len(act) - len(parts)
    return "; ".join(parts) + (" (+%d more)" % more if more > 0 else "")


def _active_sorted(c, active_project="", uid="", chain_id=""):
    act = _active(c, active_project, uid=uid, chain_id=chain_id)
    act.sort(key=lambda r: (_KORD.get(r["kind"], 9), r["priority"], r["author"] == "server_fallback", r["updated_at"]))
    return act


def all_active_lines(uid, active_project="", chain_id=""):
    """All active profile lines (global + optional active_project), for Turn 8 full profile cadence."""
    if not uid or not enabled(uid):
        return []
    c = _db(uid)
    try:
        return [_line(r) for r in _active_sorted(c, (active_project or "").strip().lower(), uid=uid, chain_id=chain_id)]
    finally:
        c.close()


def relevant(uid, q="", answer="", session="", compact=False, diet=False, active_project="", actor_id="", step_one=False, chain_id=""):
    """turn read path: staggered 10-turn cadence (Turn 8 = full profile, step_one = full profile,
    external-actor edit = out-of-turn push with changed_by/changed_ids, self-edit = wait for Turn 8,
    normal turns 1..7/9/10 = lean topical rows <=4)."""
    if not enabled(uid):
        return {}
    ap = (active_project or "").strip().lower()
    c = _db(uid)
    try:
        v = version(c, uid=uid, chain_id=chain_id)
        rows = relevant_rows(c, q, answer, project=ap, uid=uid, chain_id=chain_id)
        out = {"profile_version": v}
        sess_key = (session or actor_id or "").strip()
        if sess_key:
            k = _st_key("cs:" + sess_key, uid, chain_id)
            prev = json.loads(_st(c, k, "{}") or "{}")
            n = int(prev.get("n") or 0) + 1
            is_step_one = bool(step_one) or (not prev)
            base = n if is_step_one else int(prev.get("base") or 1)
            try:
                from app.turn_layer import cadence_slot
                slot = cadence_slot(n, base_turn=base, step_one=is_step_one)
            except Exception:
                slot = {"profile": is_step_one or (n % 10 == 8), "cycle_turn": n % 10}
            caller = (actor_id or session or "").strip()
            last_editor = (_st(c, _st_key("last_edited_by", uid, chain_id), "") or "").strip()
            version_changed = bool(prev) and (prev.get("v") != v)
            same_actor = bool(caller and last_editor and caller.lower() == last_editor.lower())
            external_change = version_changed and not same_actor
            proj_changed = bool(prev) and (prev.get("proj", "") != ap)

            if slot.get("profile"):
                all_rows = _active_sorted(c, ap, uid=uid, chain_id=chain_id)
                out["profile"] = [_line(r) for r in all_rows]
                out["profile_full"] = True
                seen = {r["id"] for r in all_rows}
            elif external_change:
                all_rows = _active_sorted(c, ap, uid=uid, chain_id=chain_id)
                out["profile"] = [_line(r) for r in all_rows]
                out["profile_changed_by"] = last_editor or "other"
                try:
                    cids = json.loads(_st(c, _st_key("last_changed_ids", uid, chain_id), "[]") or "[]")
                except Exception:
                    cids = []
                if cids:
                    out["profile_changed_ids"] = cids
                csum = _st(c, _st_key("last_changed_summary", uid, chain_id), "") or ""
                if csum:
                    out["profile_changed_summary"] = csum
                seen = {r["id"] for r in all_rows}
            elif compact:
                if proj_changed:
                    out["profile"] = [r["line"] for r in rows[:4]]
                    seen = {r["id"] for r in rows[:4]}
                else:
                    seen = set(prev.get("ids") or [])
                    new = [r for r in rows[:4] if r["id"] not in seen]
                    out["profile_unchanged"] = True
                    if new:
                        out["profile_new"] = [r["line"] for r in new]
                    seen |= {r["id"] for r in rows[:4]}
            else:
                out["profile"] = [r["line"] for r in rows[:4]]
                seen = {r["id"] for r in rows[:4]}
            _st_set(c, k, json.dumps({"v": v, "ids": sorted(seen)[-60:], "n": n, "base": base, "proj": ap}))
        else:
            out["profile"] = [r["line"] for r in rows[:4]]
        ds = duties(c, uid=uid, chain_id=chain_id)
        if ds:
            out["profile_duties"] = ds
        w = _warnings(rows, answer)
        if w:
            out["profile_warning"] = w
        if rows:
            out["profile_check"] = SELF_CHECK_ITEM % ", ".join(r["id"] for r in rows)
        if diet:   # extra keys for the MCP compact path only; the default response is unchanged
            out["profile_strict"] = [r["line"] for r in rows if r.get("_m")]
            dg = digest(c, int(diet_cfg("profile_digest_chars", 320)), uid=uid, chain_id=chain_id)
            if dg:
                out["profile_digest"] = dg
        c.commit()
        return out
    finally:
        c.close()


def block(uid, chain_id=""):
    """step_zero page 1: PROFILE v<hash> (N active), <=1.5 KB / <=12 rows, prohibitions first.
    The portfolio (user facts, not rules) rides with it at session start."""
    pf = ""
    if not _is_non_primary(uid, chain_id):
        try:
            import os
            from app import shelves as _sh
            path = os.path.join(_sh.BASE_DIR, _sh._name(uid) + ".db")
            if uid and os.path.isfile(path):
                c0 = _db(uid)
                try:
                    from app import t89_rules as _t89
                    pf = _t89.portfolio_text(c0)
                finally:
                    c0.close()
        except Exception:
            pf = ""
    if not enabled(uid):
        return pf
    c = _db(uid)
    try:
        act = _active(c, uid=uid, chain_id=chain_id)  # global only; project-scoped rows ride on the active project layer
        act.sort(key=lambda r: (_KORD.get(r["kind"], 9), r["priority"], r["author"] == "server_fallback", r["updated_at"]))
        head = "=== PROFILE v%s (%d active): how to work with this user; cite rows as prof:<id> ===" % (version(c, uid=uid, chain_id=chain_id), len(act))
        lines, size = [], len(head.encode())
        for r in act:
            ln = _line(r)
            if len(lines) >= cfg("profile_sz_rows") or size + len(ln.encode()) + 1 > cfg("profile_sz_bytes") - 80:
                break
            lines.append(ln); size += len(ln.encode()) + 1
        tail = []
        if len(lines) < len(act):
            tail.append("+%d more: memory_dig(focus_id=prof:list)" % (len(act) - len(lines)))
        dcols = {r[1] for r in c.execute("PRAGMA table_info(profile_duties)").fetchall()}
        dch_expr = "chain_id" if "chain_id" in dcols else "''"
        nd = sum(1 for (dch,) in c.execute(f"SELECT {dch_expr} FROM profile_duties WHERE status='open'").fetchall() if _chain_visible(dch, uid=uid, chain_id=chain_id))
        if nd:
            tail.append("%d open profile duties: resolve them in your next turn" % nd)
        if not act:
            lines = ["(empty: when the user states a lasting rule, add it with turn profile=[{op:add,...}])"]
        body = "\n".join([head] + lines + tail)
        return body + ("\n" + pf if pf else "")
    finally:
        c.close()


def project_lines(uid, project, cap=8, chain_id=""):
    """Active project-scoped profile rows for the board/project layer. Empty when project is blank."""
    ap = (project or "").strip()
    if not ap or not enabled(uid):
        return []
    c = _db(uid)
    try:
        rows = [r for r in _active(c, ap, uid=uid, chain_id=chain_id) if (r.get("scope") or "").startswith("project:")]
        rows.sort(key=lambda r: (_KORD.get(r["kind"], 9), r["priority"], r["updated_at"]))
        return [_line(r) for r in rows[:cap]]
    finally:
        c.close()


def dig(uid, q, chain_id=""):
    c = _db(uid)
    try:
        q = (q or "").strip()
        if q == "prof:list":
            rows = sorted(_active(c, uid=uid, chain_id=chain_id), key=lambda r: (_KORD.get(r["kind"], 9), r["priority"]))
            return {"id": q, "kind": "profile", "version": version(c, uid=uid, chain_id=chain_id), "n": len(rows), "rows": [_line(r) for r in rows]}
        if q == "prof:history":
            log = c.execute("SELECT seq, profile_id, op, turn_event_id, author, at FROM profile_log ORDER BY seq DESC LIMIT 100").fetchall()
            return {"id": q, "kind": "profile_history", "log": [{"seq": a, "id": "prof:" + (b or ""), "op": o, "ev": (e or "").split("::")[-1], "author": au, "at": t} for a, b, o, e, au, t in log]}
        pid = q[5:] if q.startswith("prof:") else q
        r = _row(c, pid)
        if not r or not _chain_visible(r.get("chain_id") or "", uid=uid, chain_id=chain_id):
            return {"error": "unknown id", "id": q}
        chain, p = [], r.get("supersedes_id")
        while p and len(chain) < 20:
            o = _row(c, p)
            if not o:
                break
            chain.append({"id": "prof:" + o["id"], "status": o["status"], "text": o["text"], "reason": o["reason"]}); p = o.get("supersedes_id")
        ids = [e for e in json.loads(r["source_event_ids"] or "[]") if e != "unlinked"]
        def ev(e):
            row = c.execute("SELECT time_str, substr(raw_dialogue,1,220) FROM event_metadata WHERE event_id=?", (e,)).fetchone()
            return {"event_id": e, "date": row[0] if row else None, "text": row[1] if row else None}
        log = c.execute("SELECT op, turn_event_id, author, at FROM profile_log WHERE profile_id=? ORDER BY seq", (pid,)).fetchall()
        return {"id": "prof:" + pid, "kind": "profile", "status": r["status"] if ids or r["status"] != "active" else r["status"],
                "link_status": "linked" if ids else "unlinked", "method": r["author"], "text": "%s: %s" % (r["kind"].upper(), r["text"]),
                "row": {k: r[k] for k in ("kind", "scope", "status", "author", "confidence", "priority", "superseded_by", "reason", "created_at", "updated_at")},
                "head": "prof:" + _head(c, pid), "history_chain": chain,
                "log": [{"op": o, "ev": (e or "").split("::")[-1], "author": a, "at": t} for o, e, a, t in log],
                "source_event_ids": ids, "n_sources": len(ids), "sources": [ev(e) for e in ids[:12]], "related_event_ids": []}
    finally:
        c.close()


def export(uid, chain_id=""):
    c = _db(uid)
    try:
        cur = c.execute("SELECT * FROM profile_rows ORDER BY created_at")
        cols = [d[0] for d in cur.description]
        rows = [dict(zip(cols, r)) for r in cur.fetchall() if _chain_visible(dict(zip(cols, r)).get("chain_id") or "", uid=uid, chain_id=chain_id)]
        allowed_pids = {r["id"] for r in rows}
        log = c.execute("SELECT seq, profile_id, op, turn_event_id, author, at FROM profile_log ORDER BY seq").fetchall()
        if str(chain_id or "").strip() and str(chain_id or "").strip() != "session":
            log = [x for x in log if x[1] in allowed_pids]
        return {"user_id": uid, "version": version(c, uid=uid, chain_id=chain_id), "enabled": enabled(uid), "rows": rows,
                "log": [dict(zip(("seq", "profile_id", "op", "turn_event_id", "author", "at"), x)) for x in log]}
    finally:
        c.close()


def import_ops(uid, ops, dry_run=True):
    """Batch import (author=import): ev must be given or 'unlinked'. dry_run validates and reports only."""
    c = _db(uid)
    try:
        errs, n = validate(c, uid, ops, None, author="import")
        rep = {"dry_run": bool(dry_run), "n_ops": len(ops or []), "errors": errs,
               "linked": sum(1 for x in n if x.get("ev")), "unlinked": sum(1 for x in n if x.get("op") == "add" and not x.get("ev"))}
        if errs or dry_run:
            return rep
        if any("__current__" in (x.get("ev") or []) for x in n):
            rep["errors"] = ["import ops need explicit ev ids or 'unlinked' + unlinked_reason"]
            return rep
        c.execute("BEGIN IMMEDIATE")
        rep["applied"] = _apply_ops(c, n, None, "import", "import")
        c.commit()
        rep["profile_version"] = version(c)
        return rep
    finally:
        c.close()


_NOPUB = __import__("re").compile(r"(don'?t|do not|never|no|stop)\W+(\w+\W+){0,3}publish|не\s+публик|без\s+публикац", __import__("re").I)


def publish_opted_out(uid):
    """True when the user said 'don't publish' (an active profile prohibition/rule/decision). Checked before every shared cube."""
    try:
        c = _db(uid)
        try:
            from app.cube_consent import profile_nopub as _pn
            return any(_pn(r.get("text") or "") for r in _active(c) if r.get("kind") in ("prohibition", "rule", "decision", "preference"))
        finally:
            c.close()
    except Exception:
        return None   # unknown -> callers fail closed


def retract_nopub(uid, eid="", reason="user allowed publishing again; newest explicit statement wins"):
    """Opt-in after an opt-out: retract active 'don't publish' rows (kept in profile_log history)."""
    c = _db(uid); n = 0
    try:
        for r in _active(c):
            if r.get("kind") in ("prohibition", "rule", "decision", "preference") and __import__("app.cube_consent", fromlist=["x"]).profile_nopub(r.get("text") or ""):
                old = _row(c, r["id"])
                c.execute("UPDATE profile_rows SET status='retracted', reason=?, updated_at=? WHERE id=?", (reason, _now(), r["id"]))
                _log(c, r["id"], "retract", old, _row(c, r["id"]), eid or "cube_consent", "server")
                n += 1
        c.commit()
    finally:
        c.close()
    return n
