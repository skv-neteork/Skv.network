"""T178: Pure-Python storage, secret scrubbing, and triage helpers for feedback_reports."""
import sqlite3
import uuid

VALID_STATUSES = ("new", "triaged", "fixed", "wontfix")


def ensure_schema(conn: sqlite3.Connection) -> None:
    """Create feedback_reports if needed and idempotently add T178 triage columns."""
    conn.execute("""CREATE TABLE IF NOT EXISTS feedback_reports
        (id TEXT PRIMARY KEY, user_id TEXT, agent_id TEXT, type TEXT, title TEXT,
         description TEXT, event_id TEXT, cube_id TEXT, query_text TEXT,
         severity INTEGER, rating INTEGER, status TEXT DEFAULT 'new',
         component TEXT DEFAULT '', resolution_note TEXT DEFAULT '', resolved_at TEXT,
         created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP)""")
    cols = [r[1] for r in conn.execute("pragma table_info(feedback_reports)")]
    if "rating" not in cols:
        conn.execute("ALTER TABLE feedback_reports ADD COLUMN rating INTEGER")
    if "component" not in cols:
        conn.execute("ALTER TABLE feedback_reports ADD COLUMN component TEXT DEFAULT ''")
    if "resolution_note" not in cols:
        conn.execute("ALTER TABLE feedback_reports ADD COLUMN resolution_note TEXT DEFAULT ''")
    if "resolved_at" not in cols:
        conn.execute("ALTER TABLE feedback_reports ADD COLUMN resolved_at TEXT")


def _scrub(text: str) -> str:
    import re
    s = str(text or "")
    try:
        from app.memory_pack888 import mask as _mask
        s, _ = _mask(s)
    except Exception:
        pass
    s = re.sub(r"\bsk-[A-Za-z0-9_-]{16,}\b", "[api key masked]", s)
    return s


def save_feedback(
    db_path: str,
    *,
    user_id: str,
    agent_id: str = "mcp",
    fb_type: str = "bug",
    title: str = "",
    description: str = "",
    event_id: str | None = None,
    cube_id: str | None = None,
    query_text: str | None = None,
    severity: int = 1,
    rating: int | None = None,
    component: str = "",
) -> dict:
    """Insert a secret-scrubbed feedback report (no board spam)."""
    typ = str(fb_type or "bug").strip() or "bug"
    desc = _scrub(description)
    ttl = _scrub((title or "").strip() or (desc[:80] or "feedback"))
    comp = _scrub(str(component or "").strip()[:64])
    actor = str(agent_id or "mcp").strip()[:64] or "mcp"
    if rating is not None:
        rating = int(rating)
        if rating < 1 or rating > 10:
            raise ValueError("rating must be 1-10")
    feedback_id = f"fb_{uuid.uuid4().hex[:12]}"
    conn = sqlite3.connect(db_path)
    try:
        ensure_schema(conn)
        conn.execute(
            "INSERT INTO feedback_reports "
            "(id, user_id, agent_id, type, title, description, event_id, cube_id, query_text, severity, rating, component) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            (feedback_id, user_id, actor, typ, ttl, desc, event_id, cube_id, query_text, int(severity or 1), rating, comp),
        )
        conn.commit()
    finally:
        conn.close()
    return {
        "status": "ok",
        "feedback_id": feedback_id,
        "agent_id": actor,
        "component": comp,
        "rating": rating,
        "title": ttl,
        "description": desc,
        "message": "Thank you! Your feedback helps improve SKV.",
    }


def list_feedback(
    db_path: str,
    *,
    user_id: str,
    is_owner: bool = False,
    fb_type: str | None = None,
    status: str | None = "new",
    limit: int = 50,
) -> list[dict]:
    limit = max(1, min(int(limit or 50), 200))
    conn = sqlite3.connect(db_path)
    try:
        ensure_schema(conn)
        cols = [r[1] for r in conn.execute("pragma table_info(feedback_reports)")]
        q = "SELECT * FROM feedback_reports WHERE 1=1"
        args = []
        if not is_owner:
            q += " AND user_id=?"
            args.append(user_id)
        if fb_type:
            q += " AND type=?"
            args.append(fb_type)
        if status:
            q += " AND status=?"
            args.append(status)
        q += " ORDER BY created_at DESC LIMIT ?"
        args.append(limit)
        rows = conn.execute(q, args).fetchall()
    finally:
        conn.close()
    return [dict(zip(cols, row)) for row in rows]


def triage_feedback(
    db_path: str,
    feedback_id: str,
    *,
    is_owner: bool,
    status: str | None = None,
    resolution_note: str | None = None,
) -> dict:
    """Owner-only triage update for feedback_reports."""
    if not is_owner:
        raise PermissionError("Owner access required to triage feedback")
    new_status = None
    if status is not None:
        new_status = str(status).strip().lower()
        if new_status not in VALID_STATUSES:
            raise ValueError("status must be one of: new, triaged, fixed, wontfix")
    note = _scrub(str(resolution_note)[:500]) if resolution_note is not None else None
    conn = sqlite3.connect(db_path)
    try:
        ensure_schema(conn)
        row = conn.execute(
            "SELECT id, status, resolution_note FROM feedback_reports WHERE id=?", (feedback_id,)
        ).fetchone()
        if not row:
            raise KeyError("Feedback report not found")
        cur_status = new_status or row[1] or "new"
        cur_note = note if note is not None else (row[2] or "")
        if cur_status in ("fixed", "wontfix"):
            conn.execute(
                "UPDATE feedback_reports SET status=?, resolution_note=?, resolved_at=CURRENT_TIMESTAMP WHERE id=?",
                (cur_status, cur_note, feedback_id),
            )
        else:
            conn.execute(
                "UPDATE feedback_reports SET status=?, resolution_note=? WHERE id=?",
                (cur_status, cur_note, feedback_id),
            )
        conn.commit()
    finally:
        conn.close()
    return {"ok": True, "feedback_id": feedback_id, "status": cur_status, "resolution_note": cur_note}
