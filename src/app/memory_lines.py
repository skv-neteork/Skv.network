"""Memory lines (2026-10-24): each agent key (sk_, its chain_id) = its own memory line.
Default reads (/memory, /memory/start, /memory/dig, /session/bootstrap) show only the caller key's line.
Explicit cross-line search: body/query field lines="all" (MCP: memory_consult(lines="all")).
Events saved before lines existed (untagged) belong to the account's "main" line.
Storage stays one DB per account; lines are tagged in shared_master.event_lines and filtered on output.
Known limit: L1/L2 summaries built across lines are not split."""
import json, re, sqlite3
MASTER = "/data/skv/metadata_store/shared_master.db"
STORE = "/data/skv/metadata_store/"
READ_PATHS = {
    "/api/v7/memory", "/api/v7/memory/start", "/api/v7/memory/dig",
    "/api/v7/session/bootstrap", "/api/v7/session/step_zero", "/api/v7/agent/step_zero",
    "/api/v7/search", "/api/v7/memory/lens", "/api/v7/memory/recall_later",
}
READ_PREFIXES = ("/api/v7/memory/recall_later/", "/api/v7/event/")

def is_read(path):
    return path in READ_PATHS or path.startswith(READ_PREFIXES)
WRITE_PATHS = {"/api/v7/remember"}


def _m():
    c = sqlite3.connect(MASTER, timeout=5)
    c.execute("CREATE TABLE IF NOT EXISTS event_lines (event_id TEXT PRIMARY KEY, user_id TEXT, chain_id TEXT, created_at TEXT DEFAULT CURRENT_TIMESTAMP)")
    c.execute("CREATE INDEX IF NOT EXISTS ix_event_lines_user ON event_lines(user_id)")
    return c


def key_info(token):
    if not token:
        return None
    from app import api_keys as _ak
    info = _ak.chain_for_token(token)
    if not info or not info[1] or info[3] != "agent":
        return None  # session/internal keys see everything
    return {"user_id": info[0], "chain_id": info[1], "main_chain": main_chain(info[0])}


def tag(user_id, chain_id, event_ids):
    c = _m()
    try:
        for e in event_ids:
            if isinstance(e, str) and "::" in e:
                c.execute("INSERT OR IGNORE INTO event_lines(event_id,user_id,chain_id) VALUES (?,?,?)", (e, user_id, chain_id))
        c.commit()
    finally:
        c.close()


def foreign(ki):
    """Return (foreign_event_ids, foreign_snippets) for the caller's line."""
    uid, me = ki["user_id"], ki["chain_id"]
    is_main = (me == ki["main_chain"])
    c = _m()
    try:
        tagged = dict(c.execute("SELECT event_id, chain_id FROM event_lines WHERE user_id=?", (uid,)).fetchall())
    finally:
        c.close()
    from app.account_ids import account_name as _an
    db = STORE + _an(uid) + ".db"
    ids, snips = set(), []
    own_tok, for_tok = set(), set()
    TOK = re.compile(r"\b[A-Za-z0-9]+(?:[-_][A-Za-z0-9]+)+\b")
    try:
        u = sqlite3.connect("file:" + db + "?mode=ro", uri=True, timeout=5)
        rows = u.execute("SELECT event_id, raw_dialogue FROM event_metadata").fetchall()
        crit = u.execute("SELECT event_id, value FROM critical_auto").fetchall() if u.execute("SELECT 1 FROM sqlite_master WHERE name='critical_auto'").fetchone() else []
        u.close()
    except Exception:
        rows, crit = [], []
    for eid, raw in rows:
        ch = tagged.get(eid)
        mine = (ch == me) if ch is not None else is_main
        toks = {t for t in TOK.findall(raw or "") if len(t) >= 6 and re.search(r"[A-Za-z]", t) and re.search(r"\d", t)}
        (own_tok if mine else for_tok).update(toks)
        if not mine:
            ids.add(eid)
            s = (raw or "").strip().splitlines()[0][:60] if raw else ""
            if len(s) >= 12:
                snips.append(s)
    for eid, val in crit:
        if eid in ids and val and len(str(val)) >= 3:
            snips.append(str(val)) if len(str(val)) >= 6 else None
    snips.extend(sorted(for_tok - own_tok))  # distinctive codes (e.g. ABC-DEF-42) only seen in other lines
    return ids, snips


def _bad(o, ids, snips):
    if isinstance(o, dict):
        e = o.get("event_id")
        if isinstance(e, str) and e in ids:
            return True
        mem = o.get("member_ids")
        if isinstance(mem, list) and mem and all(m in ids for m in mem):
            return True
        return False
    if isinstance(o, str):
        return any(s in o for s in snips)
    return False


def scrub(o, ids, snips):
    if isinstance(o, dict):
        out = {}
        for k, v in o.items():
            if isinstance(v, str) and k not in ("text", "context") and "\n" in v:
                out[k] = scrub_text(v, snips)
            else:
                out[k] = scrub(v, ids, snips)
        if isinstance(out.get("member_ids"), list):
            out["member_ids"] = [m for m in out["member_ids"] if m not in ids]
        return out
    if isinstance(o, list):
        return [scrub(x, ids, snips) for x in o if not _bad(x, ids, snips)]
    return o


def scrub_text(t, snips):
    if not snips:
        return t
    lines = t.split("\n"); out = []; skip = False
    for ln in lines:
        if any(s in ln for s in snips):
            skip = True; continue
        if skip and ln.startswith("A:"):
            continue
        skip = False; out.append(ln)
    return "\n".join(out)


def wants_all(query_params, body_bytes):
    v = (query_params.get("lines") or query_params.get("scope") or "").lower()
    if v == "all":
        return True
    try:
        b = json.loads(body_bytes or b"{}")
        return str(b.get("lines") or b.get("scope") or "").lower() == "all"
    except Exception:
        return False


# ---------- line-scoped DB view (2026-10-24b) ----------
# During a default (own-line) read, read-only connections to the account DB get TEMP VIEWs that shadow
# event_metadata / critical_auto / summary_l1 / summary_l1_v2 / summary_l2_blocks / summary_l2, so every layer
# (raw, L1, L2, critical, search) is built only from the caller line. Summary visibility:
#   explicit tag in summary_lines -> that line only; else rowid range must contain only the caller line's events;
#   legacy rows without a range -> main line only. lines=all -> no shadow (merged view).
import contextvars, os
LINE_CTX = contextvars.ContextVar("skv_line_ctx", default=None)
_orig_connect = getattr(sqlite3, "_skv_orig_connect", None) or sqlite3.connect
sqlite3._skv_orig_connect = _orig_connect


def _mm():
    c = _orig_connect(MASTER, timeout=5)
    c.execute("CREATE TABLE IF NOT EXISTS event_lines (event_id TEXT PRIMARY KEY, user_id TEXT, chain_id TEXT, created_at TEXT DEFAULT CURRENT_TIMESTAMP)")
    c.execute("CREATE TABLE IF NOT EXISTS summary_lines (user_id TEXT, tbl TEXT, skey TEXT, chain_id TEXT, created_at TEXT DEFAULT CURRENT_TIMESTAMP, PRIMARY KEY(user_id, tbl, skey))")
    return c


def db_file(uid):
    from app.account_ids import account_name as _an   # one mapper for the whole code base (was lower-cased and hyphen-less)
    return os.path.realpath(STORE + _an(uid) + ".db")


def line_map(uid):
    c = _mm()
    try:
        return dict(c.execute("SELECT event_id, chain_id FROM event_lines WHERE user_id=?", (uid,)).fetchall())
    finally:
        c.close()


# ---- 2026-11-11: line split of server-made summaries independent of existing L1s ----------------------------------------
# The fallback job took the account's uid from "an L1 that has an email in user_id"; in a fresh account there is none, the uid
# became the db name, the line map was empty and L1 chunks / L2 blocks crossed line boundaries (benchlme1: llm_l1_237_251).
# Lines now come from the events themselves: event_lines is keyed by the (full) event id, which also carries the account email.
def lines_for_events(event_ids):
    """{event_id: chain_id} for the tagged ones (untagged events belong to the account's main line)."""
    ids = [e for e in dict.fromkeys(event_ids or []) if e]
    out = {}
    if not ids:
        return out
    c = _mm()
    try:
        for i in range(0, len(ids), 500):
            part = ids[i:i + 500]
            for e, ch in c.execute("SELECT event_id, chain_id FROM event_lines WHERE event_id IN (%s)" % ",".join("?" * len(part)), part):
                out[e] = ch
    finally:
        c.close()
    return out


def rowid_lines(conn, rowids=None):
    """{rowid: chain_id or None} for events of an account db (None = untagged = main line)."""
    if rowids is None:
        rows = conn.execute("SELECT rowid, event_id FROM event_metadata").fetchall()
    else:
        rs = [r for r in dict.fromkeys(rowids) if r]
        rows = []
        for i in range(0, len(rs), 500):
            part = rs[i:i + 500]
            rows += conn.execute("SELECT rowid, event_id FROM event_metadata WHERE rowid IN (%s)" % ",".join("?" * len(part)), part).fetchall()
    lm = lines_for_events([e for _, e in rows])
    return {r: lm.get(e) for r, e in rows}


def resolve_uid(conn, acct=""):
    """Account email for a db: an L1 user_id with an email, else the email in the event ids, else the registered user whose
    storage name is acct, else acct. Never depends on an L1 already existing."""
    from app.account_ids import account_name as _an
    try:
        r = conn.execute("SELECT user_id FROM summary_l1 WHERE user_id LIKE '%@%' LIMIT 1").fetchone()
        if r and r[0]:
            return r[0]
    except Exception:
        pass
    try:
        for (e,) in conn.execute("SELECT event_id FROM event_metadata WHERE event_id LIKE '%@%::%' ORDER BY rowid LIMIT 5"):
            u = str(e).split("::", 1)[0]
            if u and (not acct or _an(u) == acct):
                return u
    except Exception:
        pass
    if acct:
        try:
            c = _orig_connect("file:" + MASTER + "?mode=ro", uri=True, timeout=5)
            try:
                hit = [r[0] for r in c.execute("SELECT email FROM users") if _an(r[0]) == acct]
            finally:
                c.close()
            if len(hit) == 1:
                return hit[0]
        except Exception:
            pass
    return acct


def main_chain(uid):
    c = _mm()
    try:
        r = c.execute(
            "SELECT chain_id FROM user_api_keys "
            "WHERE LOWER(user_id)=LOWER(?) AND kind='agent' AND name IN ('main', 'основная') AND is_active=1 LIMIT 1",
            (uid,),
        ).fetchone()
        if r and r[0]:
            return r[0]
        r = c.execute(
            "SELECT chain_id FROM user_api_keys "
            "WHERE LOWER(user_id)=LOWER(?) AND kind='agent' AND chain_id IS NOT NULL AND chain_id != '' "
            "GROUP BY chain_id HAVING MAX(is_active)=1 ORDER BY MIN(created_at) ASC LIMIT 1",
            (uid,),
        ).fetchone()
        return r[0] if r and r[0] else None
    except Exception:
        return None
    finally:
        c.close()


def range_line(rl, fr, to):
    """Line of a summary over rowids fr..to: the chain, None (all untagged = main), or "mixed" when it spans lines."""
    s = {ch for r, ch in rl.items() if (fr or to) <= r <= to}
    if len(s) == 1:
        return next(iter(s))
    return "mixed" if s else None


def tag_summary_rows(uid, rows):
    """rows: [(tbl, skey, chain_id)] -> summary_lines, so the reader's line filter does not depend on rowid ranges."""
    rows = [(uid, t, k, ch) for t, k, ch in rows if ch and ch != "mixed"]
    if not rows:
        return 0
    c = _mm()
    try:
        c.executemany("INSERT OR REPLACE INTO summary_lines(user_id,tbl,skey,chain_id) VALUES (?,?,?,?)", rows)
        c.commit()
    finally:
        c.close()
    return len(rows)


def make_ctx(ki):
    uid, me = ki["user_id"], ki["chain_id"]
    is_main = (me == ki["main_chain"])
    c = _mm()
    try:
        tags = c.execute("SELECT event_id, chain_id FROM event_lines WHERE user_id=?", (uid,)).fetchall()
        stags = c.execute("SELECT tbl, skey, chain_id FROM summary_lines WHERE user_id=?", (uid,)).fetchall()
    finally:
        c.close()
    if is_main:
        ids = [e for e, ch in tags if ch != me]
        if not ids and all(ch == me for _, _, ch in stags):
            return None
        mode = "deny"
    else:
        ids = [e for e, ch in tags if ch == me]
        mode = "allow"
    return {"db": db_file(uid), "chain_id": me, "is_main": is_main, "mode": mode, "ids": ids,
            "stags": [(t, k, 1 if ch == me else 0) for t, k, ch in stags]}


def tag_summaries(uid, chain_id, since_utc):
    """After /remember: agent-written L1/L2 rows from this request belong to the writer's line."""
    try:
        u = _orig_connect("file:" + db_file(uid) + "?mode=ro", uri=True, timeout=5)
        l1 = l2 = []
        try:
            l1 = [r[0] for r in u.execute("SELECT session_id FROM summary_l1 WHERE created_at >= ? AND session_id NOT LIKE 'llm_l1_%'", (since_utc,)).fetchall()]
        except Exception:
            pass
        try:
            l2 = [f"{r[0]}:{r[1]}" for r in u.execute("SELECT source, period_key FROM summary_l2_blocks WHERE created_at >= ? AND source='agent'", (since_utc,)).fetchall()]
        except Exception:
            pass
        u.close()
        c = _mm()
        try:
            c.executemany("INSERT OR REPLACE INTO summary_lines(user_id,tbl,skey,chain_id) VALUES (?,?,?,?)",
                          [(uid, "l1", k, chain_id) for k in l1 if k] + [(uid, "l2", k, chain_id) for k in l2])
            c.commit()
        finally:
            c.close()
    except Exception as e:
        print(f"[lines] tag_summaries error: {e}", flush=True)


def _range_ok(fr, to, tbl, key):
    tagged = f"EXISTS (SELECT 1 FROM temp._ln_stag g WHERE g.tbl='{tbl}' AND g.skey={key})"
    mine = f"EXISTS (SELECT 1 FROM temp._ln_stag g WHERE g.tbl='{tbl}' AND g.skey={key} AND g.mine=1)"
    lo = f"COALESCE({fr},{to})"
    rng = (f"({to} IS NOT NULL AND EXISTS (SELECT 1 FROM temp._ln_vis v WHERE v.r BETWEEN {lo} AND {to}) "
           f"AND NOT EXISTS (SELECT 1 FROM main.event_metadata e WHERE e.rowid BETWEEN {lo} AND {to} "
           f"AND e.rowid NOT IN (SELECT r FROM temp._ln_vis)))")
    return f"(CASE WHEN {tagged} THEN {mine} ELSE ({rng} OR ({to} IS NULL AND _ln_main())) END)"


def _shadow(conn, ctx):
    have = {r[0] for r in conn.execute("SELECT name FROM main.sqlite_master WHERE type='table'")}
    if "event_metadata" not in have:
        return
    me = str(ctx.get("chain_id") or "")
    conn.create_function("_ln_main", 0, lambda: 1 if ctx["is_main"] else 0, deterministic=True)
    conn.create_function("_ln_me", 0, lambda: me, deterministic=True)
    conn.execute("CREATE TEMP TABLE _ln_ids(id TEXT PRIMARY KEY)")
    conn.executemany("INSERT OR IGNORE INTO temp._ln_ids VALUES (?)", [(i,) for i in ctx["ids"]])
    conn.execute("CREATE TEMP TABLE _ln_stag(tbl TEXT, skey TEXT, mine INTEGER)")
    conn.executemany("INSERT INTO temp._ln_stag VALUES (?,?,?)", ctx["stags"])
    conn.execute("CREATE TEMP TABLE _ln_vis(r INTEGER PRIMARY KEY, eid TEXT)")
    ev_cols = {r[1] for r in conn.execute("PRAGMA main.table_info(event_metadata)")}
    has_ev_ch = "chain_id" in ev_cols and bool(me)
    if ctx["mode"] == "deny":
        if has_ev_ch:
            conn.execute(
                "INSERT INTO temp._ln_vis SELECT rowid, event_id FROM main.event_metadata "
                "WHERE (COALESCE(chain_id,'') = '' OR chain_id = _ln_me()) "
                "AND event_id NOT IN (SELECT id FROM temp._ln_ids)"
            )
        else:
            conn.execute("INSERT INTO temp._ln_vis SELECT rowid, event_id FROM main.event_metadata WHERE event_id NOT IN (SELECT id FROM temp._ln_ids)")
    else:
        if has_ev_ch:
            conn.execute(
                "INSERT INTO temp._ln_vis SELECT rowid, event_id FROM main.event_metadata "
                "WHERE chain_id = _ln_me() OR (COALESCE(chain_id,'') = '' AND event_id IN (SELECT id FROM temp._ln_ids))"
            )
        else:
            conn.execute("INSERT INTO temp._ln_vis SELECT rowid, event_id FROM main.event_metadata WHERE event_id IN (SELECT id FROM temp._ln_ids)")
    conn.execute("CREATE INDEX temp._ln_vis_e ON _ln_vis(eid)")
    conn.execute("CREATE TEMP VIEW event_metadata AS SELECT rowid AS rowid, * FROM main.event_metadata WHERE rowid IN (SELECT r FROM temp._ln_vis)")
    if "critical_auto" in have:
        _cca = {r[1] for r in conn.execute("PRAGMA main.table_info(critical_auto)")}
        if "chain_id" in _cca and me:
            conn.execute(
                "CREATE TEMP VIEW critical_auto AS SELECT rowid AS rowid, * FROM main.critical_auto c "
                "WHERE (CASE WHEN COALESCE(c.chain_id,'') != '' THEN (c.chain_id = _ln_me()) "
                "ELSE (c.event_id IN (SELECT eid FROM temp._ln_vis) OR (c.event_id IS NULL AND _ln_main())) END)"
            )
        else:
            conn.execute("CREATE TEMP VIEW critical_auto AS SELECT rowid AS rowid, * FROM main.critical_auto c "
                         "WHERE c.event_id IN (SELECT eid FROM temp._ln_vis) OR (c.event_id IS NULL AND _ln_main())")
    if "summary_l1" in have:
        _c1 = {r[1] for r in conn.execute("PRAGMA main.table_info(summary_l1)")}
        if {"from_rowid", "to_rowid"} <= _c1:
            if "chain_id" in _c1 and me:
                _p1 = "(CASE WHEN COALESCE(s.chain_id,'') != '' THEN (s.chain_id = _ln_me()) ELSE " + _range_ok("s.from_rowid", "s.to_rowid", "l1", "s.session_id") + " END)"
            else:
                _p1 = _range_ok("s.from_rowid", "s.to_rowid", "l1", "s.session_id")
            conn.execute("CREATE TEMP VIEW summary_l1 AS SELECT rowid AS rowid, * FROM main.summary_l1 s WHERE " + _p1)
        else:   # base schema of a fresh account (range columns not migrated yet): main line only
            conn.execute("CREATE TEMP VIEW summary_l1 AS SELECT rowid AS rowid, * FROM main.summary_l1 WHERE _ln_main()")
    if "summary_l1_v2" in have:
        conn.execute("CREATE TEMP VIEW summary_l1_v2 AS SELECT rowid AS rowid, * FROM main.summary_l1_v2 WHERE session_id IN (SELECT session_id FROM temp.summary_l1)")
    if "summary_l2_blocks" in have:
        _c2 = {r[1] for r in conn.execute("PRAGMA main.table_info(summary_l2_blocks)")}
        if "chain_id" in _c2 and me:
            _p2 = "(CASE WHEN COALESCE(b.chain_id,'') != '' THEN (b.chain_id = _ln_me()) ELSE " + _range_ok("b.from_rowid", "b.to_rowid", "l2", "(b.source || ':' || b.period_key)") + " END)"
        else:
            _p2 = _range_ok("b.from_rowid", "b.to_rowid", "l2", "(b.source || ':' || b.period_key)")
        conn.execute("CREATE TEMP VIEW summary_l2_blocks AS SELECT * FROM main.summary_l2_blocks b WHERE " + _p2)
    if "summary_l2" in have:
        conn.execute("CREATE TEMP VIEW summary_l2 AS SELECT rowid AS rowid, * FROM main.summary_l2 WHERE _ln_main()")


def shadow_conn(conn, user_id, chain_id):
    """Apply chain-scoped TEMP VIEW shadowing on an already-open ro connection (e.g. MCP process)."""
    ch = str(chain_id or "").strip()
    uid = str(user_id or "").strip()
    if conn is None or not uid or not ch or ch == "session":
        return conn
    try:
        mc = main_chain(uid) or ""
        ctx = make_ctx({"user_id": uid, "chain_id": ch, "main_chain": mc})
        if ctx is not None:
            _shadow(conn, ctx)
    except Exception as e:
        print(f"[lines] shadow_conn error: {e}", flush=True)
    return conn


def _connect(database, *a, **k):
    conn = _orig_connect(database, *a, **k)
    ctx = LINE_CTX.get()
    if ctx is not None:
        try:
            p = str(database)
            ro = "mode=ro" in p
            if p.startswith("file:"):
                p = p[5:].split("?", 1)[0]
            if os.path.realpath(p) == ctx["db"]:
                if ro:
                    _shadow(conn, ctx)
                else:
                    ctx.setdefault("rw_hits", 0)
                    ctx["rw_hits"] += 1
        except Exception as e:
            print(f"[lines] shadow error: {e}", flush=True)
    return conn


sqlite3.connect = _connect


def main_chain_on(conn, uid):
    """Resolve the active primary agent chain_id for uid on an existing shared_master connection."""
    if conn is None or not uid:
        return None
    try:
        have = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if "user_api_keys" not in have:
            return None
        r = conn.execute(
            "SELECT chain_id FROM user_api_keys "
            "WHERE LOWER(user_id)=LOWER(?) AND kind='agent' AND name IN ('main', 'основная') AND is_active=1 LIMIT 1",
            (uid,),
        ).fetchone()
        if r and r[0]:
            return str(r[0]).strip()
        r = conn.execute(
            "SELECT chain_id FROM user_api_keys "
            "WHERE LOWER(user_id)=LOWER(?) AND kind='agent' AND chain_id IS NOT NULL AND chain_id != '' "
            "GROUP BY chain_id HAVING MAX(is_active)=1 ORDER BY MIN(created_at) ASC LIMIT 1",
            (uid,),
        ).fetchone()
        return str(r[0]).strip() if r and r[0] else None
    except Exception:
        return None


def chain_scope(user_conn, shared_conn, user_id, chain_id, primary_chain=None):
    """Single source of truth for per-chain visibility across events, L1, L2, critical, board, profile.

    Returns None when no chain scoping is requested (empty or 'session').
    Otherwise returns a dict with:
      chain_id, primary_chain, is_primary,
      allowed_rowids (set[int]), disallowed_rowids (set[int]), allowed_event_ids (set[str]),
      summary_tags (dict[(tbl, skey), chain_id]),
      summary_visible(tbl, skey, fr, to, row_chain='') -> bool,
      row_visible(row_chain='') -> bool
    """
    ch = str(chain_id or "").strip()
    if not ch or ch == "session":
        return None
    prim = str(primary_chain or "").strip()
    opened_shared = None
    sc = shared_conn
    if sc is None and MASTER and os.path.isfile(MASTER):
        try:
            opened_shared = _orig_connect("file:" + MASTER + "?mode=ro", uri=True, timeout=5)
            sc = opened_shared
        except Exception:
            sc = None
    try:
        if not prim and user_id:
            prim = (main_chain_on(sc, user_id) if sc is not None else None) or main_chain(user_id) or ""
        is_primary = bool((prim and ch == prim) or (not prim and ch in ("main", "основная")))
        ev_tags = {}
        sum_tags = {}
        if sc is not None and user_id:
            try:
                tabs = {r[0] for r in sc.execute("SELECT name FROM sqlite_master WHERE type='table'")}
                if "event_lines" in tabs:
                    ev_tags = dict(sc.execute("SELECT event_id, chain_id FROM event_lines WHERE LOWER(user_id)=LOWER(?)", (user_id,)).fetchall())
                if "summary_lines" in tabs:
                    for t, k, c in sc.execute("SELECT tbl, skey, chain_id FROM summary_lines WHERE LOWER(user_id)=LOWER(?)", (user_id,)):
                        sum_tags[(str(t), str(k))] = str(c or "").strip()
            except Exception:
                pass
    finally:
        if opened_shared is not None:
            try:
                opened_shared.close()
            except Exception:
                pass

    allowed_rowids = set()
    disallowed_rowids = set()
    allowed_event_ids = set()
    if user_conn is not None:
        try:
            utabs = {r[0] for r in user_conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            if "event_metadata" in utabs:
                ev_cols = {r[1] for r in user_conn.execute("PRAGMA table_info(event_metadata)")}
                if "chain_id" in ev_cols:
                    q = "SELECT rowid, event_id, chain_id FROM event_metadata"
                else:
                    q = "SELECT rowid, event_id, '' FROM event_metadata"
                for rid, eid, rch in user_conn.execute(q):
                    auth_ch = str(rch or "").strip() or str(ev_tags.get(eid) or "").strip()
                    mine = (auth_ch == ch) if auth_ch else is_primary
                    if mine:
                        allowed_rowids.add(int(rid))
                        if eid:
                            allowed_event_ids.add(str(eid))
                    else:
                        disallowed_rowids.add(int(rid))
        except Exception:
            pass

    def row_visible(row_chain=""):
        rc = str(row_chain or "").strip()
        return (rc == ch) if rc else is_primary

    def summary_visible(tbl, skey, fr, to, row_chain=""):
        rc = str(row_chain or "").strip()
        if rc:
            return rc == ch
        tag_ch = sum_tags.get((str(tbl), str(skey)))
        if tag_ch:
            return tag_ch == ch
        if to is not None:
            try:
                hi = int(to)
                lo = int(fr) if fr is not None else hi
            except (TypeError, ValueError):
                return is_primary
            has_mine = any(lo <= r <= hi for r in allowed_rowids)
            if not has_mine:
                return False
            has_other = any(lo <= r <= hi for r in disallowed_rowids)
            return not has_other
        return is_primary

    return {
        "chain_id": ch,
        "primary_chain": prim,
        "is_primary": is_primary,
        "allowed_rowids": allowed_rowids,
        "disallowed_rowids": disallowed_rowids,
        "allowed_event_ids": allowed_event_ids,
        "summary_tags": sum_tags,
        "row_visible": row_visible,
        "summary_visible": summary_visible,
    }


def label_all(ki, d):
    """lines=all: tag each hit that carries an event_id with its source line (chain_id) + own/other."""
    uid, me, main = ki["user_id"], ki["chain_id"], ki["main_chain"]
    c = _m()
    try:
        tagged = dict(c.execute("SELECT event_id, chain_id FROM event_lines WHERE user_id=?", (uid,)).fetchall())
    finally:
        c.close()
    def walk(x):
        if isinstance(x, dict):
            eid = x.get("event_id") or (x.get("id") if isinstance(x.get("id"), str) and "::" in x.get("id") else None)
            if isinstance(eid, str) and "::" in eid:
                ch = tagged.get(eid, main)
                x["source_line"] = {"chain_id": ch, "own": ch == me}
            for v in x.values(): walk(v)
        elif isinstance(x, list):
            for v in x: walk(v)
    walk(d)
    return d
