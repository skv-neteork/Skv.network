"""T89 project map: lightweight nodes/edges in the user DB (no ML)."""
from __future__ import annotations

import json
import re
from datetime import datetime, timezone

KINDS = ("person", "area", "asset", "process", "decision", "goal")
RELS = ("owns", "part_of", "depends_on", "uses", "decided_by", "related")
STATUSES = ("active", "archived", "merged")
MAX_ACTIVE = 40
SKELETON_CHAR_CAP = 880  # ~220 tokens
SKELETON_NODES = 15
LABEL_MAX = 30

_CMD = re.compile(r"^map\s+", re.I)
_NODE = re.compile(
    r'^map\s+\+node\s+(\w+)\s*:\s*([A-Za-z0-9_-]{1,40})\s+"([^"]{1,120})"\s*(?:\[([^\]]*)\])?\s*(?:\|\s*(.*))?$',
    re.I | re.S,
)
_EDGE = re.compile(
    r"^map\s+\+edge\s+(\S+)\s+(\w+)\s+(\S+)(?:\s*\|\s*(.{0,40}))?\s*$",
    re.I,
)
_EDIT = re.compile(r"^map\s+~node\s+(\S+)\s*\|\s*(.*)$", re.I | re.S)
_MERGE = re.compile(r"^map\s+merge\s+(\S+)\s*->\s*(\S+)\s*$", re.I)
_ARCH = re.compile(r"^map\s+archive\s+(\S+)\s*$", re.I)
_SLUG = re.compile(r"[^a-z0-9_-]+")


def _now():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _secret_re():
    from app.board import _SECRET_NOTE
    return _SECRET_NOTE


def secret_hit(text):
    if not text:
        return False
    return bool(_secret_re().search(str(text)))


def norm_alias(s):
    t = (s or "").strip().lower().replace("ё", "е").replace("Ё", "е")
    t = re.sub(r"\s+", " ", t)
    return t


def _node_id(kind, slug):
    slug = _SLUG.sub("-", (slug or "").lower().strip("-"))[:40]
    return "%s:%s" % (kind, slug)


def _pk_cols(conn, table):
    return [r[1] for r in conn.execute("PRAGMA table_info(%s)" % table).fetchall() if r[5]]


def _has_col(conn, table, col):
    return col in {r[1] for r in conn.execute("PRAGMA table_info(%s)" % table).fetchall()}


def ensure(conn):
    conn.execute(
        "CREATE TABLE IF NOT EXISTS map_nodes ("
        "id TEXT NOT NULL, project TEXT NOT NULL, kind TEXT, title TEXT, aliases_json TEXT, "
        "summary TEXT, status TEXT, merged_into TEXT, refs_json TEXT, heat REAL DEFAULT 0, "
        "created_at TEXT, updated_at TEXT, last_touched_at TEXT, PRIMARY KEY (project, id))"
    )
    conn.execute(
        "CREATE TABLE IF NOT EXISTS map_edges ("
        "project TEXT NOT NULL, src_id TEXT, dst_id TEXT, rel TEXT, label TEXT, "
        "weight REAL DEFAULT 1, updated_at TEXT, PRIMARY KEY (project, src_id, dst_id, rel))"
    )
    n_pk = _pk_cols(conn, "map_nodes")
    if n_pk and n_pk != ["project", "id"] and n_pk != ["id", "project"]:
        conn.execute(
            "CREATE TABLE map_nodes_t89 ("
            "id TEXT NOT NULL, project TEXT NOT NULL, kind TEXT, title TEXT, aliases_json TEXT, "
            "summary TEXT, status TEXT, merged_into TEXT, refs_json TEXT, heat REAL DEFAULT 0, "
            "created_at TEXT, updated_at TEXT, last_touched_at TEXT, PRIMARY KEY (project, id))"
        )
        conn.execute(
            "INSERT OR IGNORE INTO map_nodes_t89 SELECT id, project, kind, title, aliases_json, summary, "
            "status, merged_into, refs_json, heat, created_at, updated_at, last_touched_at FROM map_nodes"
        )
        conn.execute("DROP TABLE map_nodes")
        conn.execute("ALTER TABLE map_nodes_t89 RENAME TO map_nodes")
    e_pk = _pk_cols(conn, "map_edges")
    if (not _has_col(conn, "map_edges", "project")) or (e_pk and "project" not in e_pk):
        conn.execute(
            "CREATE TABLE map_edges_t89 ("
            "project TEXT NOT NULL, src_id TEXT, dst_id TEXT, rel TEXT, label TEXT, "
            "weight REAL DEFAULT 1, updated_at TEXT, PRIMARY KEY (project, src_id, dst_id, rel))"
        )
        if _has_col(conn, "map_edges", "project"):
            conn.execute(
                "INSERT OR IGNORE INTO map_edges_t89 SELECT project, src_id, dst_id, rel, label, weight, updated_at FROM map_edges"
            )
        else:
            conn.execute(
                "INSERT OR IGNORE INTO map_edges_t89 "
                "SELECT coalesce((SELECT n.project FROM map_nodes n WHERE n.id=e.src_id LIMIT 1),'inbox'), "
                "e.src_id, e.dst_id, e.rel, e.label, e.weight, e.updated_at FROM map_edges e"
            )
        conn.execute("DROP TABLE map_edges")
        conn.execute("ALTER TABLE map_edges_t89 RENAME TO map_edges")
    conn.execute("CREATE INDEX IF NOT EXISTS map_nodes_proj ON map_nodes(project, status)")


def parse_command(raw):
    s = (raw or "").strip()
    if not _CMD.match(s) or s.lower().startswith("map:") or s.lower() == "map_ok":
        return None
    m = _NODE.match(s)
    if m:
        kind, slug, title = m.group(1).lower(), m.group(2), m.group(3)
        raw_al = m.group(4) or ""
        aliases = [a.strip() for a in raw_al.split(",") if a.strip()] if raw_al else []
        summary = (m.group(5) or "").strip()
        return {
            "op": "pmap",
            "cmd": "+node",
            "kind": kind,
            "slug": slug,
            "title": title,
            "summary": summary,
            "aliases": aliases,
        }
    m = _EDGE.match(s)
    if m:
        return {
            "op": "pmap",
            "cmd": "+edge",
            "src": m.group(1),
            "rel": m.group(2).lower(),
            "dst": m.group(3),
            "label": (m.group(4) or "").strip()[:LABEL_MAX],
        }
    m = _EDIT.match(s)
    if m:
        return {"op": "pmap", "cmd": "~node", "id": m.group(1), "summary": (m.group(2) or "").strip()}
    m = _MERGE.match(s)
    if m:
        return {"op": "pmap", "cmd": "merge", "src": m.group(1), "dst": m.group(2)}
    m = _ARCH.match(s)
    if m:
        return {"op": "pmap", "cmd": "archive", "id": m.group(1)}
    return {"op": "pmap", "cmd": "error", "error": "unknown map command; use +node +edge ~node merge archive"}


def _load(conn, project, nid):
    row = conn.execute(
        "SELECT id, project, kind, title, aliases_json, summary, status, merged_into, refs_json, heat, "
        "created_at, updated_at, last_touched_at FROM map_nodes WHERE project=? AND id=?",
        (project or "inbox", nid),
    ).fetchone()
    if not row:
        return None
    keys = (
        "id", "project", "kind", "title", "aliases_json", "summary", "status", "merged_into",
        "refs_json", "heat", "created_at", "updated_at", "last_touched_at",
    )
    d = dict(zip(keys, row))
    try:
        d["aliases"] = json.loads(d.get("aliases_json") or "[]")
    except Exception:
        d["aliases"] = []
    try:
        d["refs"] = json.loads(d.get("refs_json") or "[]")
    except Exception:
        d["refs"] = []
    return d


def _active_count(conn, project):
    row = conn.execute(
        "SELECT COUNT(*) FROM map_nodes WHERE project=? AND status='active'", (project,),
    ).fetchone()
    return int(row[0] or 0) if row else 0


def _dup_id(conn, project, title, aliases, skip=""):
    want = {norm_alias(title)}
    want.update(norm_alias(a) for a in (aliases or []) if a)
    want.discard("")
    rows = conn.execute(
        "SELECT id, title, aliases_json FROM map_nodes WHERE project=? AND status!='merged'",
        (project,),
    ).fetchall()
    for nid, t, aj in rows:
        if skip and nid == skip:
            continue
        names = {norm_alias(t)}
        try:
            names.update(norm_alias(x) for x in json.loads(aj or "[]"))
        except Exception:
            pass
        if want & names:
            return nid
    return ""


def _guard_text(*parts):
    blob = " ".join(str(p or "") for p in parts)
    if secret_hit(blob):
        return "map rejects secrets, tokens, urls and addresses; use [vault:name]"
    return ""


def add_node(conn, project, kind, slug, title, summary="", aliases=None):
    ensure(conn)
    kind = (kind or "").lower()
    if kind not in KINDS:
        return {"ok": False, "error": "kind must be one of %s" % ",".join(KINDS)}
    err = _guard_text(title, summary, " ".join(aliases or []))
    if err:
        return {"ok": False, "error": err}
    project = project or "inbox"
    nid = _node_id(kind, slug)
    if _load(conn, project, nid):
        return {"ok": False, "error": "duplicate node id %s" % nid, "id": nid}
    hit = _dup_id(conn, project, title, aliases or [])
    if hit:
        return {"ok": False, "error": "duplicate of existing node %s" % hit, "id": hit}
    if _active_count(conn, project) >= MAX_ACTIVE:
        return {"ok": False, "error": "active node cap %d reached for project %s" % (MAX_ACTIVE, project)}
    ts = _now()
    conn.execute(
        "INSERT INTO map_nodes (id, project, kind, title, aliases_json, summary, status, merged_into, "
        "refs_json, heat, created_at, updated_at, last_touched_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (
            nid, project or "inbox", kind, title, json.dumps(list(aliases or []), ensure_ascii=False),
            summary or "", "active", "", "[]", 1.0, ts, ts, ts,
        ),
    )
    conn.commit()
    return {"ok": True, "op": "+node", "id": nid, "kind": kind}


def add_edge(conn, project, src, rel, dst, label=""):
    ensure(conn)
    project = project or "inbox"
    rel = (rel or "").lower()
    if rel not in RELS:
        return {"ok": False, "error": "rel must be one of %s" % ",".join(RELS)}
    if rel != "related":
        label = ""
    elif len(label or "") > LABEL_MAX:
        return {"ok": False, "error": "related label max %d chars" % LABEL_MAX}
    err = _guard_text(label)
    if err:
        return {"ok": False, "error": err}
    if not _load(conn, project, src) or not _load(conn, project, dst):
        return {"ok": False, "error": "unknown node %s or %s" % (src, dst)}
    ts = _now()
    conn.execute(
        "INSERT INTO map_edges (project, src_id, dst_id, rel, label, weight, updated_at) VALUES (?,?,?,?,?,1,?) "
        "ON CONFLICT(project, src_id, dst_id, rel) DO UPDATE SET label=excluded.label, weight=weight+1, updated_at=excluded.updated_at",
        (project, src, dst, rel, label or "", ts),
    )
    _touch(conn, project, src)
    _touch(conn, project, dst)
    conn.commit()
    return {"ok": True, "op": "+edge", "src": src, "rel": rel, "dst": dst}


def edit_node(conn, project, nid, summary):
    ensure(conn)
    project = project or "inbox"
    err = _guard_text(summary)
    if err:
        return {"ok": False, "error": err}
    row = _load(conn, project, nid)
    if not row or row["status"] == "merged":
        return {"ok": False, "error": "unknown node %s" % nid}
    ts = _now()
    conn.execute(
        "UPDATE map_nodes SET summary=?, updated_at=?, last_touched_at=?, heat=coalesce(heat,0)+0.5 WHERE project=? AND id=?",
        (summary or "", ts, ts, project, nid),
    )
    conn.commit()
    return {"ok": True, "op": "~node", "id": nid}


def archive_node(conn, project, nid):
    ensure(conn)
    project = project or "inbox"
    row = _load(conn, project, nid)
    if not row:
        return {"ok": False, "error": "unknown node %s" % nid}
    ts = _now()
    conn.execute(
        "UPDATE map_nodes SET status='archived', updated_at=? WHERE project=? AND id=? AND status='active'",
        (ts, project, nid),
    )
    conn.commit()
    return {"ok": True, "op": "archive", "id": nid}


def _touch(conn, project, nid):
    ts = _now()
    conn.execute(
        "UPDATE map_nodes SET last_touched_at=?, heat=coalesce(heat,0)+0.2, updated_at=? WHERE project=? AND id=?",
        (ts, ts, project or "inbox", nid),
    )


def _merge_json_list(a, b):
    out, seen = [], set()
    for src in (a, b):
        if isinstance(src, str):
            try:
                src = json.loads(src or "[]")
            except Exception:
                src = []
        for x in src or []:
            key = json.dumps(x, sort_keys=True, ensure_ascii=False) if not isinstance(x, str) else x
            if key in seen:
                continue
            seen.add(key)
            out.append(x)
    return out


def merge_nodes(conn, project, src_id, dst_id):
    ensure(conn)
    project = project or "inbox"
    src, dst = _load(conn, project, src_id), _load(conn, project, dst_id)
    if not src or not dst:
        return {"ok": False, "error": "unknown node for merge"}
    if src_id == dst_id:
        return {"ok": False, "error": "merge src and dst must differ"}
    aliases = _merge_json_list(src.get("aliases"), dst.get("aliases"))
    if src.get("title") and norm_alias(src["title"]) not in {norm_alias(x) for x in aliases}:
        aliases.append(src["title"])
    refs = _merge_json_list(src.get("refs"), dst.get("refs"))
    ts = _now()
    edges = conn.execute(
        "SELECT src_id, dst_id, rel, label, weight FROM map_edges WHERE project=? AND (src_id=? OR dst_id=?)",
        (project, src_id, src_id),
    ).fetchall()
    for e_src, e_dst, rel, label, weight in edges:
        nsrc = dst_id if e_src == src_id else e_src
        ndst = dst_id if e_dst == src_id else e_dst
        if nsrc == ndst:
            conn.execute(
                "DELETE FROM map_edges WHERE project=? AND src_id=? AND dst_id=? AND rel=?",
                (project, e_src, e_dst, rel),
            )
            continue
        exist = conn.execute(
            "SELECT weight, label FROM map_edges WHERE project=? AND src_id=? AND dst_id=? AND rel=?",
            (project, nsrc, ndst, rel),
        ).fetchone()
        if exist:
            conn.execute(
                "UPDATE map_edges SET weight=?, label=?, updated_at=? WHERE project=? AND src_id=? AND dst_id=? AND rel=?",
                (float(exist[0] or 0) + float(weight or 1), exist[1] or label or "", ts, project, nsrc, ndst, rel),
            )
            conn.execute(
                "DELETE FROM map_edges WHERE project=? AND src_id=? AND dst_id=? AND rel=?",
                (project, e_src, e_dst, rel),
            )
        else:
            conn.execute(
                "UPDATE map_edges SET src_id=?, dst_id=?, updated_at=? WHERE project=? AND src_id=? AND dst_id=? AND rel=?",
                (nsrc, ndst, ts, project, e_src, e_dst, rel),
            )
    conn.execute(
        "UPDATE map_nodes SET aliases_json=?, refs_json=?, updated_at=?, last_touched_at=?, "
        "heat=coalesce(heat,0)+? WHERE project=? AND id=?",
        (
            json.dumps(aliases, ensure_ascii=False),
            json.dumps(refs, ensure_ascii=False),
            ts, ts, float(src.get("heat") or 0), project, dst_id,
        ),
    )
    conn.execute(
        "UPDATE map_nodes SET status='merged', merged_into=?, updated_at=? WHERE project=? AND id=?",
        (dst_id, ts, project, src_id),
    )
    conn.commit()
    return {"ok": True, "op": "merge", "src": src_id, "dst": dst_id, "aliases": aliases, "refs": refs}


def apply(conn, parsed, project):
    cmd = (parsed or {}).get("cmd")
    project = project or "inbox"
    if cmd == "+node":
        return add_node(conn, project, parsed.get("kind"), parsed.get("slug"), parsed.get("title"),
                        parsed.get("summary") or "", parsed.get("aliases") or [])
    if cmd == "+edge":
        return add_edge(conn, project, parsed.get("src"), parsed.get("rel"), parsed.get("dst"), parsed.get("label") or "")
    if cmd == "~node":
        return edit_node(conn, project, parsed.get("id"), parsed.get("summary") or "")
    if cmd == "merge":
        return merge_nodes(conn, project, parsed.get("src"), parsed.get("dst"))
    if cmd == "archive":
        return archive_node(conn, project, parsed.get("id"))
    return {"ok": False, "error": (parsed or {}).get("error") or "unknown map command"}


def apply_uid(uid, parsed, project, actor_id="", chain_id=""):
    from app import shelves as _sh
    c = _sh.connect(uid)
    try:
        ensure(c)
        res = apply(c, parsed, project or "inbox")
    finally:
        c.close()
    if isinstance(res, dict) and res.get("ok"):
        try:
            from app import board as _bd
            nid = str(res.get("id") or res.get("dst") or res.get("src") or "")
            summary = ("%s %s" % (res.get("op") or (parsed or {}).get("cmd") or "map", nid)).strip()
            _bd.record_project_edit(uid, project or "inbox", editor=actor_id, item_id=nid, summary=summary, chain_id=chain_id)
        except Exception:
            pass
    return res


def _hot(conn, project, n=3, include_archived=False):
    if include_archived:
        q = "SELECT id, title, heat FROM map_nodes WHERE project=? AND status!='merged' ORDER BY heat DESC, last_touched_at DESC LIMIT ?"
    else:
        q = "SELECT id, title, heat FROM map_nodes WHERE project=? AND status='active' ORDER BY heat DESC, last_touched_at DESC LIMIT ?"
    return conn.execute(q, (project, n)).fetchall()


def turn_indicator(conn, project):
    ensure(conn)
    n = _active_count(conn, project)
    if n < 1:
        return ""
    hot = [r[1] or r[0] for r in _hot(conn, project, 3)]
    hot_s = ", ".join(hot) if hot else "-"
    return "map: %d nodes (hot: %s) | map_query(...)" % (n, hot_s)


def turn_indicator_uid(uid, project):
    try:
        from app import shelves as _sh
        c = _sh.connect(uid)
        try:
            return turn_indicator(c, project or "inbox")
        finally:
            c.close()
    except Exception:
        return ""


def skeleton(conn, project, include_archived=False):
    ensure(conn)
    st = "status!='merged'" if include_archived else "status='active'"
    nodes = conn.execute(
        "SELECT id, kind, title, heat FROM map_nodes WHERE project=? AND %s "
        "ORDER BY heat DESC, last_touched_at DESC LIMIT ?" % st,
        (project, SKELETON_NODES),
    ).fetchall()
    if not nodes:
        return ""
    ids = [r[0] for r in nodes]
    ph = ",".join("?" * len(ids))
    edges = conn.execute(
        "SELECT src_id, rel, dst_id FROM map_edges WHERE project=? AND (src_id IN (%s) OR dst_id IN (%s)) LIMIT 40" % (ph, ph),
        [project] + ids + ids,
    ).fetchall()
    ntxt = "; ".join("%s %s %s" % (r[1], r[0], r[2]) for r in nodes)
    etxt = "; ".join("%s-%s-%s" % (a, b, c) for a, b, c in edges[:20])
    raw = "map %s | %s | edges: %s" % (project, ntxt, etxt)
    if len(raw) > SKELETON_CHAR_CAP:
        raw = raw[: SKELETON_CHAR_CAP - 1] + "…"
    return raw


def skeleton_uid(uid, project):
    try:
        from app import shelves as _sh
        c = _sh.connect(uid)
        try:
            return skeleton(c, project or "inbox")
        finally:
            c.close()
    except Exception:
        return ""


def _match_q(conn, project, q, include_archived=False):
    nq = norm_alias(q)
    st = "status!='merged'" if include_archived else "status='active'"
    rows = conn.execute(
        "SELECT id, title, aliases_json FROM map_nodes WHERE project=? AND %s" % st, (project,),
    ).fetchall()
    hits = []
    for nid, title, aj in rows:
        if nq == (nid or "").lower() or nq == norm_alias(title):
            hits.append(nid)
            continue
        aliases = []
        try:
            aliases = json.loads(aj or "[]")
        except Exception:
            pass
        if any(nq == norm_alias(a) or nq in norm_alias(a) for a in aliases):
            hits.append(nid)
            continue
        if nq and (nq in (nid or "").lower() or nq in norm_alias(title)):
            hits.append(nid)
    return hits


def _neighbors(conn, project, nids, hops):
    seen = set(nids)
    frontier = set(nids)
    links = []
    for _ in range(max(1, min(int(hops), 2))):
        nxt = set()
        for nid in frontier:
            rows = conn.execute(
                "SELECT src_id, dst_id, rel, label FROM map_edges WHERE project=? AND (src_id=? OR dst_id=?)",
                (project or "inbox", nid, nid),
            ).fetchall()
            for src, dst, rel, label in rows:
                links.append({"src": src, "dst": dst, "rel": rel, "label": label or ""})
                other = dst if src == nid else src
                if other not in seen:
                    seen.add(other)
                    nxt.add(other)
        frontier = nxt
        if not frontier:
            break
    return seen, links


def query(conn, project, q="", depth=1, include_archived=False):
    ensure(conn)
    project = project or "inbox"
    if not (q or "").strip():
        nodes = conn.execute(
            "SELECT id, kind, title, summary, status, heat, aliases_json, refs_json FROM map_nodes "
            "WHERE project=? AND status='active' ORDER BY heat DESC LIMIT 40",
            (project,),
        ).fetchall()
        out = []
        for r in nodes:
            try:
                al = json.loads(r[6] or "[]")
            except Exception:
                al = []
            try:
                refs = json.loads(r[7] or "[]")
            except Exception:
                refs = []
            out.append({"id": r[0], "kind": r[1], "title": r[2], "summary": r[3], "status": r[4], "heat": r[5], "aliases": al, "refs": refs, "project": project})
        return {"ok": True, "project": project, "nodes": out, "n": len(out)}
    hits = _match_q(conn, project, q, include_archived=include_archived)
    if not hits:
        return {"ok": True, "project": project, "nodes": [], "n": 0, "q": q}
    seen, links = _neighbors(conn, project, hits, depth or 1)
    if not include_archived:
        keep = set()
        for nid in seen:
            row = _load(conn, project, nid)
            if row and row["status"] == "active":
                keep.add(nid)
            elif row and nid in hits:
                keep.add(nid)
        seen = keep
        links = [e for e in links if e["src"] in seen and e["dst"] in seen]
    nodes = []
    for nid in seen:
        row = _load(conn, project, nid)
        if not row:
            continue
        if not include_archived and row["status"] == "archived" and nid not in hits:
            continue
        nodes.append({
            "id": row["id"], "kind": row["kind"], "title": row["title"], "summary": row["summary"],
            "status": row["status"], "aliases": row["aliases"], "refs": row["refs"], "heat": row["heat"],
            "hit": nid in hits, "project": project,
        })
    return {"ok": True, "project": project, "q": q, "nodes": nodes, "edges": links, "n": len(nodes)}


def query_uid(uid, project, q="", depth=1, include_archived=False):
    from app import shelves as _sh
    c = _sh.connect(uid)
    try:
        return query(c, project, q=q, depth=depth, include_archived=include_archived)
    finally:
        c.close()
