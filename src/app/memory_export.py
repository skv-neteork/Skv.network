"""T180: Full account memory export (1 ZIP with per-memory-line folders, JSON + Markdown)
and scheduled/on-demand backup to Google Drive (SKV/Backups/, default retention_count=12).

Zero secret leakage: every exported string is scrubbed via memory_pack888.mask(), Vault values
are never read or included, and verify_zip_no_leaks() checks every archive entry with leak_names().
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import secrets
import sqlite3
import tempfile
import time
import zipfile
from datetime import datetime, timezone

from app import archive_store, memory_pack888

TMP_EXPORT_DIR = os.environ.get("SKV_TMP_EXPORT_DIR", "/data/skv/tmp_exports")
DOWNLOAD_TTL_S = 900  # 15 minutes
DEFAULT_RETENTION = 12
VALID_CADENCES = ("off", "weekly", "monthly")
_DOWNLOAD_TOKENS: dict[str, dict] = {}


def _scrub(val) -> str:
    s = str(val if val is not None else "")
    if not s:
        return ""
    s, _ = memory_pack888.mask(s)
    s = re.sub(r"\bsk-[A-Za-z0-9_-]{16,}\b", "[api key masked]", s)
    return s


def _scrub_obj(obj):
    if isinstance(obj, str):
        return _scrub(obj)
    if isinstance(obj, list):
        return [_scrub_obj(x) for x in obj]
    if isinstance(obj, dict):
        return {k: _scrub_obj(v) for k, v in obj.items()}
    return obj


def _safe_slug(name: str) -> str:
    s = re.sub(r"[^A-Za-z0-9_.-]+", "_", str(name or "").strip()).strip("._")
    return s[:64] or "main"


def _tables(conn: sqlite3.Connection) -> set[str]:
    return {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}


def _cols(conn: sqlite3.Connection, table: str) -> set[str]:
    try:
        return {r[1] for r in conn.execute(f"PRAGMA table_info({table})")}
    except sqlite3.Error:
        return set()


def _ensure_backup_config(conn: sqlite3.Connection) -> None:
    conn.execute("""CREATE TABLE IF NOT EXISTS backup_config (
        user_id TEXT PRIMARY KEY,
        cadence TEXT DEFAULT 'off',
        retention_count INTEGER DEFAULT 12,
        last_backup_at TEXT DEFAULT '',
        last_backup_drive_id TEXT DEFAULT '',
        last_backup_link TEXT DEFAULT '',
        last_error TEXT DEFAULT '',
        updated_at TEXT DEFAULT CURRENT_TIMESTAMP
    )""")


def get_backup_config(db_path: str, user_id: str) -> dict:
    conn = sqlite3.connect(db_path, timeout=20)
    try:
        _ensure_backup_config(conn)
        row = conn.execute(
            "SELECT user_id, cadence, retention_count, last_backup_at, last_backup_drive_id, last_backup_link, last_error, updated_at "
            "FROM backup_config WHERE user_id=?",
            (user_id,),
        ).fetchone()
    finally:
        conn.close()
    if not row:
        return {
            "user_id": user_id,
            "cadence": "off",
            "retention_count": DEFAULT_RETENTION,
            "last_backup_at": "",
            "last_backup_drive_id": "",
            "last_backup_link": "",
            "last_error": "",
            "updated_at": "",
        }
    return {
        "user_id": row[0],
        "cadence": row[1] or "off",
        "retention_count": int(row[2] or DEFAULT_RETENTION),
        "last_backup_at": row[3] or "",
        "last_backup_drive_id": row[4] or "",
        "last_backup_link": row[5] or "",
        "last_error": row[6] or "",
        "updated_at": row[7] or "",
    }


def set_backup_config(db_path: str, user_id: str, cadence: str = "off", retention_count: int = DEFAULT_RETENTION) -> dict:
    cad = (cadence or "off").strip().lower()
    if cad not in VALID_CADENCES:
        raise ValueError(f"cadence must be one of: {', '.join(VALID_CADENCES)}")
    ret = max(1, min(int(retention_count or DEFAULT_RETENTION), 52))
    conn = sqlite3.connect(db_path, timeout=20)
    try:
        _ensure_backup_config(conn)
        conn.execute(
            "INSERT INTO backup_config (user_id, cadence, retention_count, updated_at) "
            "VALUES (?, ?, ?, CURRENT_TIMESTAMP) "
            "ON CONFLICT(user_id) DO UPDATE SET cadence=excluded.cadence, "
            "retention_count=excluded.retention_count, updated_at=CURRENT_TIMESTAMP",
            (user_id, cad, ret),
        )
        conn.commit()
    finally:
        conn.close()
    return get_backup_config(db_path, user_id)


def _record_backup_result(db_path: str, user_id: str, *, drive_id: str = "", link: str = "", error: str = "") -> None:
    now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    conn = sqlite3.connect(db_path, timeout=20)
    try:
        _ensure_backup_config(conn)
        cur = conn.execute("SELECT cadence, retention_count FROM backup_config WHERE user_id=?", (user_id,)).fetchone()
        cad = cur[0] if cur else "off"
        ret = int(cur[1]) if cur and cur[1] else DEFAULT_RETENTION
        if error:
            conn.execute(
                "INSERT INTO backup_config (user_id, cadence, retention_count, last_error, updated_at) "
                "VALUES (?, ?, ?, ?, CURRENT_TIMESTAMP) "
                "ON CONFLICT(user_id) DO UPDATE SET last_error=excluded.last_error, updated_at=CURRENT_TIMESTAMP",
                (user_id, cad, ret, error[:300]),
            )
        else:
            conn.execute(
                "INSERT INTO backup_config (user_id, cadence, retention_count, last_backup_at, last_backup_drive_id, last_backup_link, last_error, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?, '', CURRENT_TIMESTAMP) "
                "ON CONFLICT(user_id) DO UPDATE SET last_backup_at=excluded.last_backup_at, "
                "last_backup_drive_id=excluded.last_backup_drive_id, last_backup_link=excluded.last_backup_link, "
                "last_error='', updated_at=CURRENT_TIMESTAMP",
                (user_id, cad, ret, now_iso, drive_id, link),
            )
        conn.commit()
    finally:
        conn.close()


def _discover_lines(conn: sqlite3.Connection, scoped_chain_id: str = "") -> list[str]:
    if scoped_chain_id:
        return [scoped_chain_id]
    tabs = _tables(conn)
    found: set[str] = set()
    for tbl in ("event_metadata", "board_items", "drive_files", "summary_l1", "summary_l2"):
        if tbl in tabs and "chain_id" in _cols(conn, tbl):
            for (ch,) in conn.execute(f"SELECT DISTINCT chain_id FROM {tbl}"):
                found.add((ch or "").strip() or "main")
    if not found:
        found.add("main")
    return sorted(found)


def _chain_match(row_chain: str, target_line: str) -> bool:
    rc = (row_chain or "").strip() or "main"
    return rc == target_line


def _extract_profile(conn: sqlite3.Connection, scoped_chain_id: str = "") -> dict:
    tabs = _tables(conn)
    rows_out = []
    log_out = []
    if "profile_rows" in tabs:
        cols = [r[1] for r in conn.execute("PRAGMA table_info(profile_rows)")]
        has_ch = "chain_id" in cols
        for r in conn.execute("SELECT * FROM profile_rows ORDER BY rowid ASC"):
            d = dict(zip(cols, r))
            if scoped_chain_id and has_ch and (d.get("chain_id") or "") not in ("", scoped_chain_id):
                continue
            rows_out.append(_scrub_obj(d))
    if "profile_log" in tabs:
        cols = [r[1] for r in conn.execute("PRAGMA table_info(profile_log)")]
        for r in conn.execute("SELECT * FROM profile_log ORDER BY rowid ASC"):
            log_out.append(_scrub_obj(dict(zip(cols, r))))
    return {"rows": rows_out, "log": log_out}


def _extract_line_data(conn: sqlite3.Connection, user_id: str, line_id: str, include_connections: bool = True) -> dict:
    tabs = _tables(conn)

    # Load cold archive map first (>90d compressed body_z, excluding purged=1)
    archive_map: dict[str, dict] = {}
    if "event_archive" in tabs:
        acols = _cols(conn, "event_archive")
        has_bz = "body_z" in acols
        has_purged = "purged" in acols
        sel = "event_id, raw_dialogue, archived_at" + (", body_z" if has_bz else ", NULL") + (", purged" if has_purged else ", 0")
        for eid, raw_d, arch_at, bz, purged in conn.execute(f"SELECT {sel} FROM event_archive"):
            if purged:
                continue
            try:
                text = archive_store.text_of(raw_d, bz)
            except Exception:
                text = raw_d or ""
            archive_map[eid] = {"event_id": eid, "text": _scrub(text), "archived_at": arch_at or ""}

    events_active = []
    events_cold = []
    critical = []
    seen_arch_ids: set[str] = set()

    if "event_metadata" in tabs:
        ecols = [r[1] for r in conn.execute("PRAGMA table_info(event_metadata)")]
        has_ch = "chain_id" in ecols
        for r in conn.execute("SELECT * FROM event_metadata ORDER BY rowid ASC"):
            d = dict(zip(ecols, r))
            if not _chain_match(d.get("chain_id") if has_ch else "", line_id):
                continue
            eid = d.get("event_id") or ""
            raw_txt = str(d.get("raw_dialogue") or d.get("essence") or "")
            if eid in archive_map or raw_txt.startswith(archive_store.MARK):
                if eid in archive_map:
                    seen_arch_ids.add(eid)
                    rec = _scrub_obj({
                        "event_id": eid,
                        "timestamp": d.get("timestamp") or d.get("created_at") or archive_map[eid]["archived_at"],
                        "chain_id": line_id,
                        "topic": d.get("topic") or "",
                        "essence": d.get("essence") or "",
                        "raw_dialogue": archive_map[eid]["text"],
                        "archived_at": archive_map[eid]["archived_at"],
                    })
                    events_cold.append(rec)
                # purged archive entries are skipped cleanly
                continue
            clean_ev = _scrub_obj({
                "event_id": eid,
                "timestamp": d.get("timestamp") or d.get("created_at") or "",
                "chain_id": line_id,
                "topic": d.get("topic") or "",
                "essence": d.get("essence") or "",
                "raw_dialogue": raw_txt,
            })
            events_active.append(clean_ev)
            if ">>>" in raw_txt or "CRITICAL:" in raw_txt:
                critical.append({
                    "event_id": eid,
                    "timestamp": clean_ev["timestamp"],
                    "text": clean_ev["raw_dialogue"],
                })

    # Include any unreferenced cold-archive rows on main line (when event_metadata row was pruned)
    if line_id == "main":
        for eid, arec in archive_map.items():
            if eid not in seen_arch_ids:
                events_cold.append({
                    "event_id": eid,
                    "timestamp": arec["archived_at"],
                    "chain_id": "main",
                    "topic": "",
                    "essence": "",
                    "raw_dialogue": arec["text"],
                    "archived_at": arec["archived_at"],
                })

    l1_rows = []
    if "summary_l1" in tabs:
        cols = [r[1] for r in conn.execute("PRAGMA table_info(summary_l1)")]
        has_ch = "chain_id" in cols
        for r in conn.execute("SELECT * FROM summary_l1 ORDER BY rowid ASC"):
            d = dict(zip(cols, r))
            if has_ch and not _chain_match(d.get("chain_id") or "", line_id):
                continue
            l1_rows.append(_scrub_obj(d))

    l2_rows = []
    if "summary_l2" in tabs:
        cols = [r[1] for r in conn.execute("PRAGMA table_info(summary_l2)")]
        has_ch = "chain_id" in cols
        for r in conn.execute("SELECT * FROM summary_l2 ORDER BY rowid ASC"):
            d = dict(zip(cols, r))
            if has_ch and not _chain_match(d.get("chain_id") or "", line_id):
                continue
            l2_rows.append(_scrub_obj(d))

    board_rows = []
    if "board_items" in tabs:
        cols = [r[1] for r in conn.execute("PRAGMA table_info(board_items)")]
        has_ch = "chain_id" in cols
        for r in conn.execute("SELECT * FROM board_items ORDER BY rowid ASC"):
            d = dict(zip(cols, r))
            if has_ch and not _chain_match(d.get("chain_id") or "", line_id):
                continue
            board_rows.append(_scrub_obj(d))

    drive_rows = []
    if "drive_files" in tabs:
        cols = [r[1] for r in conn.execute("PRAGMA table_info(drive_files)")]
        has_ch = "chain_id" in cols
        for r in conn.execute("SELECT * FROM drive_files ORDER BY rowid ASC"):
            d = dict(zip(cols, r))
            if has_ch and not _chain_match(d.get("chain_id") or "", line_id):
                continue
            # Never export raw vectors or blobs, only metadata + links
            d.pop("vector_json", None)
            drive_rows.append(_scrub_obj(d))

    connections_meta = []
    if include_connections:
        try:
            from app import connections as _conn_mod
            ch_arg = "" if line_id == "main" else line_id
            connections_meta = _scrub_obj(_conn_mod.list_connections(user_id, ch_arg))
        except Exception:
            connections_meta = []

    return {
        "events_active": events_active,
        "events_cold_archive": events_cold,
        "l1_summaries": l1_rows,
        "l2_maps": l2_rows,
        "critical": critical,
        "board": board_rows,
        "drive_index": drive_rows,
        "connections_meta": connections_meta,
    }


def _month_of(ts: str) -> str:
    m = re.search(r"(\d{4}-\d{2})", str(ts or ""))
    if m:
        return m.group(1)
    m2 = re.search(r"(\d{2})\.(\d{2})\.(\d{4})", str(ts or ""))
    if m2:
        return f"{m2.group(3)}-{m2.group(2)}"
    return "undated"


def _render_profile_md(prof: dict) -> str:
    lines = ["# Profile", ""]
    for r in prof.get("rows") or []:
        lines.append(f"- [{r.get('status', 'active')}] **{r.get('kind', '')}**: {r.get('text', '')}")
    if len(lines) == 2:
        lines.append("*(no profile rows)*")
    return "\n".join(lines) + "\n"


def _render_critical_md(items: list[dict]) -> str:
    lines = ["# Critical Marks", ""]
    for c in items:
        lines.append(f"## {c.get('timestamp', '')} ({c.get('event_id', '')})\n{c.get('text', '')}\n")
    if len(lines) == 2:
        lines.append("*(none)*")
    return "\n".join(lines) + "\n"


def _render_board_md(items: list[dict]) -> str:
    lines = ["# Board Items", ""]
    for b in items:
        lines.append(f"- **{b.get('id', '')}** [{b.get('status', '')}] ({b.get('kind', '')}) {b.get('title', '')}")
        if b.get("text"):
            lines.append(f"  {b['text']}")
    if len(lines) == 2:
        lines.append("*(none)*")
    return "\n".join(lines) + "\n"


def _render_summaries_md(title: str, items: list[dict]) -> str:
    lines = [f"# {title}", ""]
    for it in items:
        ts = it.get("created_at") or it.get("updated_at") or ""
        txt = it.get("summary") or it.get("text") or it.get("map_text") or ""
        lines.append(f"## {it.get('id', '')} {ts}\n{txt}\n")
    if len(lines) == 2:
        lines.append("*(none)*")
    return "\n".join(lines) + "\n"


def build_export_zip(
    user_id: str,
    db_path: str,
    *,
    chain_id: str = "",
    out_dir: str | None = None,
    include_connections: bool = True,
) -> dict:
    """Build 1 account-wide (or chain-scoped) secret-scrubbed ZIP with per-memory-line folders."""
    target_dir = out_dir or TMP_EXPORT_DIR
    os.makedirs(target_dir, exist_ok=True)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
    filename = f"skv_export_{stamp}_{secrets.token_hex(3)}.zip"
    zip_path = os.path.join(target_dir, filename)

    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=20)
    try:
        lines = _discover_lines(conn, scoped_chain_id=chain_id)
        prof = _extract_profile(conn, scoped_chain_id=chain_id)
        per_line = {lid: _extract_line_data(conn, user_id, lid, include_connections=include_connections) for lid in lines}
    finally:
        conn.close()

    totals = {
        "lines": len(lines),
        "events_active": 0,
        "events_cold_archive": 0,
        "l1_summaries": 0,
        "l2_maps": 0,
        "critical": 0,
        "board": 0,
        "drive_index": 0,
        "connections_meta": 0,
        "profile_rows": len(prof["rows"]),
    }
    for data in per_line.values():
        for k in ("events_active", "events_cold_archive", "l1_summaries", "l2_maps", "critical", "board", "drive_index", "connections_meta"):
            totals[k] += len(data[k])

    scope = f"chain:{chain_id}" if chain_id else "full"
    manifest = {
        "version": "1.0",
        "user_id": user_id,
        "scope": scope,
        "created_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "lines": lines,
        "counts": totals,
        "scrubbed": True,
    }
    readme = (
        f"# SKV Network Memory Export\n\n"
        f"- **Account:** `{user_id}`\n"
        f"- **Scope:** `{scope}`\n"
        f"- **Created (UTC):** `{manifest['created_at']}`\n"
        f"- **Memory lines:** {', '.join(lines)}\n"
        f"- **Secrets:** Scrubbed (`vault_secrets` values are never included; only `[vault:<name>]` references appear).\n\n"
        f"## Structure\n"
        f"- `manifest.json` — export metadata and counts\n"
        f"- `account/profile.json`, `account/PROFILE.md` — account profile rules and history\n"
        f"- `lines/<line>/json/` — structured JSON (active events, >90d cold archive, L1, L2, critical, board, Drive index, connections metadata)\n"
        f"- `lines/<line>/markdown/` — human-readable Markdown + monthly timeline transcripts\n"
    )

    with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("manifest.json", json.dumps(manifest, ensure_ascii=False, indent=2))
        zf.writestr("README.md", readme)
        zf.writestr("account/profile.json", json.dumps(prof, ensure_ascii=False, indent=2))
        zf.writestr("account/PROFILE.md", _render_profile_md(prof))

        for lid, data in per_line.items():
            prefix = f"lines/{_safe_slug(lid)}"
            for key in ("events_active", "events_cold_archive", "l1_summaries", "l2_maps", "critical", "board", "drive_index", "connections_meta"):
                zf.writestr(f"{prefix}/json/{key}.json", json.dumps(data[key], ensure_ascii=False, indent=2))
            zf.writestr(f"{prefix}/markdown/CRITICAL.md", _render_critical_md(data["critical"]))
            zf.writestr(f"{prefix}/markdown/BOARD.md", _render_board_md(data["board"]))
            zf.writestr(f"{prefix}/markdown/L2_MAPS.md", _render_summaries_md("L2 Maps", data["l2_maps"]))
            zf.writestr(f"{prefix}/markdown/L1_SUMMARIES.md", _render_summaries_md("L1 Summaries", data["l1_summaries"]))

            # Group active + cold archive events into chronological monthly Markdown transcripts
            by_month: dict[str, list[dict]] = {}
            for ev in data["events_cold_archive"] + data["events_active"]:
                by_month.setdefault(_month_of(ev.get("timestamp") or ""), []).append(ev)
            for month, evs in sorted(by_month.items()):
                md_lines = [f"# Timeline {month} ({lid})", ""]
                for ev in evs:
                    tag = " [cold-archive]" if ev.get("archived_at") else ""
                    md_lines.append(f"### {ev.get('timestamp', '')} · `{ev.get('event_id', '')}`{tag}")
                    md_lines.append(ev.get("raw_dialogue") or ev.get("essence") or "")
                    md_lines.append("")
                zf.writestr(f"{prefix}/markdown/timeline/{month}.md", "\n".join(md_lines))

    sha = hashlib.sha256()
    with open(zip_path, "rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            sha.update(chunk)
    size_bytes = os.path.getsize(zip_path)

    return {
        "ok": True,
        "zip_path": zip_path,
        "filename": filename,
        "size_bytes": size_bytes,
        "sha256": sha.hexdigest(),
        "scope": scope,
        "lines": lines,
        "counts": totals,
        "scrubbed": True,
    }


def verify_zip_no_leaks(zip_path: str) -> list[tuple[str, list[str]]]:
    """Run memory_pack888.leak_names() on every file in the ZIP. Returns list of (member, leaks)."""
    leaks = []
    with zipfile.ZipFile(zip_path, "r") as zf:
        for name in zf.namelist():
            text = zf.read(name).decode("utf-8", "replace")
            found = memory_pack888.leak_names(text)
            if found:
                leaks.append((name, found))
    return leaks


def create_export_download(user_id: str, db_path: str, *, chain_id: str = "", out_dir: str | None = None) -> dict:
    cleanup_expired_exports()
    built = build_export_zip(user_id, db_path, chain_id=chain_id, out_dir=out_dir)
    token = secrets.token_urlsafe(24)
    _DOWNLOAD_TOKENS[token] = {
        "user_id": user_id,
        "zip_path": built["zip_path"],
        "filename": built["filename"],
        "expires_at": time.time() + DOWNLOAD_TTL_S,
    }
    base = (os.environ.get("SKV_PUBLIC_URL") or "https://skv.network").rstrip("/")
    return {
        "ok": True,
        "token": token,
        "download_url": f"{base}/api/v7/memory/export/{token}",
        "filename": built["filename"],
        "size_bytes": built["size_bytes"],
        "sha256": built["sha256"],
        "scope": built["scope"],
        "lines": built["lines"],
        "counts": built["counts"],
        "expires_in_s": DOWNLOAD_TTL_S,
    }


def resolve_export_download(token: str, user_id: str | None = None) -> dict | None:
    cleanup_expired_exports()
    rec = _DOWNLOAD_TOKENS.get(token)
    if not rec or time.time() > rec["expires_at"] or not os.path.exists(rec["zip_path"]):
        _DOWNLOAD_TOKENS.pop(token, None)
        return None
    if user_id is not None and (rec.get("user_id") or "").strip().lower() != str(user_id).strip().lower():
        return None
    return rec


def cleanup_expired_exports() -> int:
    now = time.time()
    removed = 0
    for tok in list(_DOWNLOAD_TOKENS.keys()):
        rec = _DOWNLOAD_TOKENS[tok]
        if now > rec["expires_at"]:
            _DOWNLOAD_TOKENS.pop(tok, None)
            try:
                if os.path.exists(rec["zip_path"]):
                    os.unlink(rec["zip_path"])
                removed += 1
            except OSError:
                pass
    return removed


def backup_to_drive(
    user_id: str,
    db_path: str,
    *,
    drive_client=None,
    chain_id: str = "",
    retention_count: int | None = None,
    out_dir: str | None = None,
) -> dict:
    """Build account-wide ZIP, upload to SKV/Backups/ on Google Drive, prune old backups > retention_count."""
    cfg = get_backup_config(db_path, user_id)
    keep = max(1, min(int(retention_count if retention_count is not None else cfg["retention_count"]), 52))

    if drive_client is None:
        from app import drive_files as df
        tok = df.VaultTokens().get(user_id)
        if not tok:
            raise ValueError("Google Drive is not connected for this account. Call drive(action='connect') first.")
        access = df.refresh_access_token_if_needed(user_id, tok) if hasattr(df, "refresh_access_token_if_needed") else (tok.get("access_token") or "")
        drive_client = df.GoogleDrive(access)

    built = build_export_zip(user_id, db_path, chain_id=chain_id, out_dir=out_dir)
    zip_path = built["zip_path"]
    try:
        with open(zip_path, "rb") as fh:
            data = fh.read()
        skv_id = drive_client.ensure_folder("SKV", None)
        backups_id = drive_client.ensure_folder("Backups", skv_id)
        bname = f"skv_backup_{datetime.now(timezone.utc).strftime('%Y-%m-%d_%H%M%S')}.zip"
        uploaded = drive_client.put(backups_id, bname, data, "application/zip")

        # Retention pruning: keep newest `keep` skv_backup_*.zip files in SKV/Backups/
        existing = [
            f for f in drive_client.list_folder(backups_id)
            if f.get("kind") == "file" and str(f.get("name") or "").startswith("skv_backup_") and str(f.get("name") or "").endswith(".zip")
        ]
        existing.sort(key=lambda x: (str(x.get("modified") or ""), str(x.get("name") or "")))
        pruned = 0
        while len(existing) > keep:
            oldest = existing.pop(0)
            if oldest.get("id") == uploaded.get("id"):
                continue
            try:
                drive_client.remove(oldest["id"])
                pruned += 1
            except Exception:
                break

        _record_backup_result(db_path, user_id, drive_id=uploaded.get("id") or "", link=uploaded.get("web_link") or "")
        return {
            "ok": True,
            "drive_file_id": uploaded.get("id") or "",
            "name": uploaded.get("name") or bname,
            "web_link": uploaded.get("web_link") or "",
            "size_bytes": built["size_bytes"],
            "sha256": built["sha256"],
            "lines": built["lines"],
            "counts": built["counts"],
            "retention_count": keep,
            "pruned": pruned,
        }
    except Exception as exc:
        _record_backup_result(db_path, user_id, error=str(exc))
        raise
    finally:
        try:
            if os.path.exists(zip_path):
                os.unlink(zip_path)
        except OSError:
            pass


def run_due_backups(base_dir: str = "/data/skv/metadata_store") -> list[dict]:
    """Daily scheduler hook: back up accounts whose weekly/monthly backup is due."""
    results = []
    if not os.path.isdir(base_dir):
        return results
    now = datetime.now(timezone.utc)
    for fn in sorted(os.listdir(base_dir)):
        if not fn.endswith(".db") or fn in archive_store.SKIP:
            continue
        db_path = os.path.join(base_dir, fn)
        try:
            conn = sqlite3.connect(db_path, timeout=10)
            try:
                if "backup_config" not in _tables(conn):
                    continue
                rows = conn.execute(
                    "SELECT user_id, cadence, retention_count, last_backup_at FROM backup_config WHERE cadence IN ('weekly', 'monthly')"
                ).fetchall()
            finally:
                conn.close()
        except Exception:
            continue
        for uid, cadence, ret, last_at in rows:
            days = 7 if cadence == "weekly" else 30
            due = True
            if last_at:
                try:
                    dt = datetime.fromisoformat(last_at.replace("Z", "+00:00"))
                    due = (now - dt).total_seconds() >= days * 86400
                except Exception:
                    due = True
            if not due:
                continue
            try:
                res = backup_to_drive(uid, db_path, retention_count=ret)
                results.append({"user_id": uid, "ok": True, "drive_file_id": res.get("drive_file_id")})
            except Exception as exc:
                results.append({"user_id": uid, "ok": False, "error": str(exc)[:160]})
    return results
