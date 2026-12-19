#!/usr/bin/env python3
"""Exact-essence duplicate merge for cubes_new. Dry-run by default.

Never deletes rows. --apply sets older clones to status='superseded'.
Pass --db PATH. Do not point --apply at the live shared_master.db.
"""
from __future__ import annotations

import argparse
import json
import os
import sqlite3
import sys
from collections import defaultdict

LIVE_AUTHOR = "cube_8ca30802c689"
HIDDEN = ("deprecated", "archived", "removed", "quarantine", "superseded")


def groups(conn):
    ph = ",".join("?" * len(HIDDEN))
    q = (
        "SELECT cube_id, essence, created_at, COALESCE(status,''), "
        "COALESCE(upvotes,0), COALESCE(shown,0) FROM cubes_new "
        "WHERE cube_id NOT LIKE 'cube_const_%' AND cube_id NOT LIKE 'cube_skill_const%' "
        "AND COALESCE(status,'') NOT IN (" + ph + ")"
    )
    rows = conn.execute(q, HIDDEN).fetchall()
    by = defaultdict(list)
    for cid, ess, created, status, up, shown in rows:
        key = " ".join((ess or "").split()).strip().lower()
        if not key:
            continue
        by[key].append({
            "cube_id": cid, "essence": ess or "", "created_at": created or "",
            "status": status, "upvotes": int(up or 0), "shown": int(shown or 0),
        })
    return {k: v for k, v in by.items() if len(v) > 1}


def pick_keep(items):
    for it in items:
        if it["cube_id"] == LIVE_AUTHOR:
            return it
    def key(it):
        return (it["upvotes"], it["shown"], it["created_at"], it["cube_id"])
    return max(items, key=key)


def plan(conn):
    out = []
    for ess_key, items in sorted(groups(conn).items(), key=lambda x: -len(x[1])):
        keep = pick_keep(items)
        older = [it for it in items if it["cube_id"] != keep["cube_id"]]
        out.append({"keep": keep["cube_id"], "essence": keep["essence"][:80], "supersede": [x["cube_id"] for x in older]})
    return out


def apply_plan(conn, rows):
    n = 0
    for g in rows:
        keep = g["keep"]
        for cid in g["supersede"]:
            conn.execute(
                "UPDATE cubes_new SET status='superseded', updated_at=CURRENT_TIMESTAMP WHERE cube_id=? AND COALESCE(status,'')!='superseded'",
                (cid,),
            )
            links = conn.execute("SELECT links_json FROM cubes_new WHERE cube_id=?", (cid,)).fetchone()
            blob = {}
            if links and (links[0] or "").startswith("{"):
                try:
                    blob = json.loads(links[0] or "{}") or {}
                except Exception:
                    blob = {}
            blob["superseded_by"] = keep
            conn.execute("UPDATE cubes_new SET links_json=? WHERE cube_id=?", (json.dumps(blob, ensure_ascii=False), cid))
            n += 1
    conn.commit()
    return n


def main(argv=None):
    p = argparse.ArgumentParser(description="Exact essence cube dups; dry-run default")
    p.add_argument("--db", required=True, help="sqlite path (use a copy, never live shared_master with --apply)")
    p.add_argument("--apply", action="store_true", help="mark older clones superseded")
    args = p.parse_args(argv)
    live = os.path.abspath("/data/skv/metadata_store/shared_master.db")
    path = os.path.abspath(args.db)
    if args.apply and path == live:
        print("refuse: --apply on live shared_master.db", file=sys.stderr)
        return 2
    conn = sqlite3.connect(path, timeout=30)
    try:
        rows = plan(conn)
        print("dup_groups", len(rows))
        n_old = sum(len(g["supersede"]) for g in rows)
        print("older_clones", n_old)
        for g in rows:
            print("keep", g["keep"], "supersede", ",".join(g["supersede"]), "ess", g["essence"])
        if args.apply:
            n = apply_plan(conn, rows)
            print("applied", n)
        else:
            print("dry-run")
    finally:
        conn.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
