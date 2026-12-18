"""T93 block 3: reversible profile vs project relabel. Never deletes rows."""
from __future__ import annotations

import hashlib
import json
import re
import sqlite3
import time

from app import profile as P

# SKV product / architecture / dev rules that belong on the skv project, not global profile.
_SKV = re.compile(
    r"(?i)\b(skv(?:-core|-mcp|-api|\.network)?|graphify|mcp_skv|step_zero|"
    r"agent_token|constitution_install|cube_harvest|runcore|turn_pack|"
    r"workdesk|skv architecture|deploy rules)\b"
)

_MODES = ("dry-run", "apply", "rollback")

_PERSONAL_KINDS = frozenset((
    "preference", "identity", "fact", "bio", "personal", "goal", "contact", "family", "style",
))


def _now():
    return time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime())


def is_project_rule(text, project="skv", kind="rule"):
    """True when a global non-personal row is an SKV (or named-project) engineering rule."""
    if kind and str(kind).strip().lower() in _PERSONAL_KINDS:
        return False
    t = text or ""
    if project and project.lower() != "skv":
        return bool(re.search(r"(?i)\b" + re.escape(project) + r"\b", t))
    return bool(_SKV.search(t))


def _cols(c):
    return {r[1] for r in c.execute("PRAGMA table_info(profile_rows)").fetchall()}


def ensure_split_cols(c):
    """orig_scope / split_batch keep the pre-relabel label so apply is reversible."""
    P.ensure(c)
    cols = _cols(c)
    for col in ("orig_scope", "split_batch"):
        if col not in cols:
            try:
                c.execute("ALTER TABLE profile_rows ADD COLUMN %s TEXT" % col)
            except sqlite3.OperationalError:
                pass


def snapshot(c):
    """All profile_rows as dicts, including inactive. Used for identity checks."""
    ensure_split_cols(c)
    cur = c.execute("SELECT * FROM profile_rows ORDER BY id")
    names = [d[0] for d in cur.description]
    return [dict(zip(names, r)) for r in cur.fetchall()]


def candidates(c, project="skv"):
    """Active global rows that look like project-scoped rules."""
    ensure_split_cols(c)
    out = []
    for r in snapshot(c):
        if (r.get("status") or "") != "active":
            continue
        if (r.get("scope") or "global") != "global":
            continue
        if is_project_rule(r.get("text") or "", project, kind=r.get("kind") or "rule"):
            out.append(r)
    return out


def _batch_id(c, project):
    raw = "%s|%s|%s" % (project, _now(), len(snapshot(c)))
    return "split_" + hashlib.sha1(raw.encode()).hexdigest()[:10]


def relabel(c, mode="dry-run", project="skv"):
    """dry-run (default) / apply / rollback. Never DELETE. Idempotent apply."""
    mode = (mode or "dry-run").strip().lower()
    if mode not in _MODES:
        raise ValueError("mode must be dry-run, apply, or rollback")
    project = (project or "skv").strip() or "skv"
    target = "project:" + project
    ensure_split_cols(c)
    before = snapshot(c)
    cand = candidates(c, project)
    report = {
        "mode": mode,
        "project": project,
        "target_scope": target,
        "candidates": [{"id": r["id"], "text": r["text"], "scope": r["scope"]} for r in cand],
        "changed": 0,
        "row_count_before": len(before),
        "row_count_after": len(before),
        "deleted": 0,
    }
    if mode == "dry-run":
        return report
    if mode == "apply":
        batch = _batch_id(c, project)
        n = 0
        for r in cand:
            orig = r.get("orig_scope") or r.get("scope") or "global"
            c.execute(
                "UPDATE profile_rows SET orig_scope=?, split_batch=?, scope=?, updated_at=? WHERE id=?",
                (orig, r.get("split_batch") or batch, target, _now(), r["id"]),
            )
            n += 1
        c.commit()
        after = snapshot(c)
        report["changed"] = n
        report["row_count_after"] = len(after)
        report["deleted"] = max(0, len(before) - len(after))
        report["batch"] = batch
        return report
    # rollback: restore orig_scope on rows that were split onto this project
    n = 0
    for r in before:
        orig = r.get("orig_scope")
        if not orig:
            continue
        if (r.get("scope") or "") != target:
            continue
        c.execute(
            "UPDATE profile_rows SET scope=?, orig_scope=NULL, split_batch=NULL, updated_at=? WHERE id=?",
            (orig, _now(), r["id"]),
        )
        n += 1
    c.commit()
    after = snapshot(c)
    report["changed"] = n
    report["candidates"] = [
        {"id": r["id"], "text": r["text"], "scope": r["scope"], "orig_scope": r.get("orig_scope")}
        for r in before if r.get("orig_scope") and r.get("scope") == target
    ]
    report["row_count_after"] = len(after)
    report["deleted"] = max(0, len(before) - len(after))
    return report


def dump_ids(rows):
    return json.dumps(sorted((r.get("id"), r.get("scope"), r.get("status"), r.get("text")) for r in rows), ensure_ascii=False)
