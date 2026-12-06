"""Context candidate labels and lightweight recent/status retrieval.

All functions are defensive: public helpers never raise and return safe
defaults (empty string/list or the original input) on error.  This module
uses only the stdlib plus app.digest_check.
"""
import json
import os
import re
import sqlite3
from datetime import datetime

from app import digest_check


# ---------------------------------------------------------------------------
# private helpers
# ---------------------------------------------------------------------------

def _collapse(text):
    return " ".join(str(text or "").split())


def _as_text(value):
    if isinstance(value, (list, tuple)):
        return " ".join(str(x) for x in value if x is not None)
    return str(value or "")


def _env_flag(name, default="1"):
    val = (os.environ.get(name) if os.environ.get(name) is not None else default).strip().lower()
    return val in ("1", "on", "true", "yes")


# ---------------------------------------------------------------------------
# public API
# ---------------------------------------------------------------------------

def age_label(time_str, now=None):
    """Return a short Russian age label for a local ``YYYY-MM-DD HH:MM[:SS]``.

    ``now`` defaults to :func:`datetime.now`.  Unparseable input returns ``""``.
    """
    try:
        if not time_str:
            return ""
        if now is None:
            now = datetime.now()
        time_str = str(time_str).strip()
        parsed = None
        for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M"):
            try:
                parsed = datetime.strptime(time_str, fmt)
                break
            except ValueError:
                continue
        if parsed is None:
            return ""
        seconds = (now - parsed).total_seconds()
        if seconds < 0:
            seconds = 0
        minutes = seconds / 60.0
        hours = seconds / 3600.0
        days = seconds / 86400.0
        if days < 1:
            return "%dч" % max(1, int(hours))
        if days < 31:
            return "%dд" % max(1, int(days))
        if days < 365:
            return "%dмес" % max(1, int(days) // 30)
        return "%dг" % max(1, int(days) // 365)
    except Exception:
        return ""


def digest_for(essence, raw, draft=""):
    """Outcome line (→) first, then the retelling (»), then the first answer line, then the raw start. Max 160 chars."""
    try:
        if _collapse(draft):
            return _collapse(draft)[:160]
        lines = [ln.strip() for ln in str(essence or "").split("\n")]
        for mark in ("→ ", "» "):
            for ln in lines:
                if ln.startswith(mark) and _collapse(ln[2:]):
                    return _collapse(ln[2:])[:160]
        raw_s = str(raw or "")
        pos = raw_s.find("\nA:")
        part = raw_s[pos + 3:] if pos != -1 else (raw_s[2:] if raw_s.startswith("A:") else "")
        for ln in part.split("\n"):
            if ln.strip():
                return _collapse(ln)[:160]
        return _collapse(raw_s)[:60]
    except Exception:
        return ""


def l1_title(conn, rowid):
    """Return L1 title for an event rowid, using JSON title if valid else summary text."""
    try:
        row = conn.execute(
            "SELECT rowid, summary_text, summary_json FROM summary_l1 "
            "WHERE from_rowid <= ? AND to_rowid >= ? "
            "ORDER BY rowid DESC LIMIT 1",
            (rowid, rowid),
        ).fetchone()
        if not row:
            return ""
        _summary_rowid, summary_text, summary_json = row
        if summary_json:
            try:
                data = json.loads(str(summary_json))
                title = data.get("title") if isinstance(data, dict) else None
                if title:
                    title = _collapse(title)
                    ok, _reason = digest_check.check_l1_title(title)
                    if ok:
                        return title[:160]
            except Exception:
                pass
        return digest_check.title_from_l1(summary_text or "")[:160]
    except Exception:
        return ""


def label_rows(db_path, rows, now=None):
    """Relabel each row's text with ``[age | L1: title] digest (+raw)``.

    Flag ``SKV_CTX_LABEL`` defaults to on.  Missing database or disabled flag
    returns the original rows unchanged.  Found rows are copied; original lists
    and dicts are never mutated.
    """
    try:
        if not _env_flag("SKV_CTX_LABEL", "1"):
            return rows
        if not rows or not isinstance(rows, (list, tuple)):
            return rows
        rows = list(rows)
        if not rows:
            return []
        ids = []
        for row in rows:
            if isinstance(row, dict) and row.get("event_id"):
                ids.append(str(row.get("event_id")))
        if not ids:
            return [dict(r) for r in rows]
        if not os.path.isfile(db_path):
            return rows
        conn = sqlite3.connect("file:%s?mode=ro" % db_path, uri=True, timeout=3)
        try:
            marks = ",".join("?" * len(ids))
            has_draft = any(r[1] == "draft_summary" for r in conn.execute("PRAGMA table_info(event_metadata)"))
            q = "SELECT rowid, event_id, time_str, essence, raw_dialogue, %s FROM event_metadata WHERE event_id IN (%s)" % (
                "draft_summary" if has_draft else "NULL", marks)
            found = {}
            for rowid, event_id, time_str, essence, raw_dialogue, draft in conn.execute(q, ids).fetchall():
                try:
                    title = l1_title(conn, rowid)
                except Exception:
                    title = ""
                found[str(event_id)] = {
                    "rowid": rowid, "time_str": time_str or "", "essence": essence or "",
                    "raw_dialogue": raw_dialogue or "", "draft": draft or "", "title": title,
                }
        finally:
            conn.close()

        out = []
        for row in rows:
            item = dict(row)
            orig_text = row.get("text") or ""
            item["raw_text"] = orig_text
            event_id = str(row.get("event_id") or "")
            rec = found.get(event_id)
            if not rec:
                out.append(item)
                continue
            try:
                digest = digest_for(rec.get("essence") or "", rec.get("raw_dialogue") or "", rec.get("draft") or "")
            except Exception:
                digest = ""
            title = rec.get("title") or ""
            try:
                age = age_label(rec.get("time_str") or "", now)
            except Exception:
                age = ""
            prefix = []
            if age:
                prefix.append(age)
            if title:
                prefix.append("L1: " + title)
            head = ""
            if prefix:
                head = "[" + " | ".join(prefix) + "] "
            text = head + digest
            raw_collapsed = _collapse(rec.get("raw_dialogue") or "")
            if raw_collapsed and len(raw_collapsed) > len(digest) + 40:
                text += " (+raw)"
            item["text"] = text
            out.append(item)
        return out
    except Exception:
        return rows


def _l1_line(summary_text, summary_json, created_at, now=None):
    """'[L1 | <age>] <title>: <first stage>'"""
    try:
        title = _l1_title_from_summary(summary_text, summary_json)
        age = age_label(created_at or "", now)
        lines = [ln.strip() for ln in str(summary_text or "").splitlines() if ln.strip()]
        stage = _collapse(lines[1])[:90] if len(lines) > 1 else ""
        text = "[%s]" % ("L1 | " + age if age else "L1")
        if title:
            text += " " + title
        if stage:
            text += ": " + stage
        return text
    except Exception:
        return ""


def l1_row_by_id(db_path, eid, cos=1.0, now=None):
    """Candidate row for an 'l1:<rowid>' id (vector hit on the L1 index), or None."""
    try:
        if not str(eid).startswith("l1:") or not os.path.isfile(db_path):
            return None
        n = int(str(eid).split(":", 1)[1])
        conn = sqlite3.connect("file:%s?mode=ro" % db_path, uri=True, timeout=3)
        try:
            r = conn.execute("SELECT summary_text, summary_json, created_at FROM summary_l1 WHERE rowid=?", (n,)).fetchone()
        finally:
            conn.close()
        if not r or not r[0]:
            return None
        return {"event_id": "l1:%d" % n, "cos": cos, "text": _l1_line(r[0], r[1], r[2], now)}
    except Exception:
        return None


def l2_candidates(db_path, query, k=1, now=None):
    """L2 blocks that share >= 2 rare tokens with the query: '[L2 | <age>] <first line>'. Flag SKV_CTX_L2 (default on)."""
    try:
        if not _env_flag("SKV_CTX_L2", "1"):
            return []
        q = digest_check.rare_tokens(query or "")
        if len(q) < 2 or not os.path.isfile(db_path):
            return []
        conn = sqlite3.connect("file:%s?mode=ro" % db_path, uri=True, timeout=3)
        try:
            rows = conn.execute("SELECT id, text, created_at FROM summary_l2_blocks ORDER BY id DESC LIMIT 200").fetchall()
        finally:
            conn.close()
        scored = []
        for rid, text, created in rows:
            score = len(q & digest_check.rare_tokens(text or ""))
            if text and score >= 2:
                scored.append((score, rid, text, created))
        scored.sort(key=lambda x: (-x[0], -x[1]))
        out = []
        for score, rid, text, created in scored[:k]:
            first = next((ln for ln in str(text).splitlines() if ln.strip()), "")
            age = age_label(created or "", now)
            out.append({"event_id": "l2:%d" % rid, "cos": 1.0, "text": "[%s] %s" % ("L2 | " + age if age else "L2", _collapse(first)[:120])})
        return out
    except Exception:
        return []


def l1_candidates(db_path, query, k=2, now=None):
    """Return up to ``k`` L1 candidate rows matching query tokens.

    Flag ``SKV_CTX_L1`` defaults to on.  Read-only scan of last 500 summary rows.
    """
    try:
        if not _env_flag("SKV_CTX_L1", "1"):
            return []
        q = digest_check.rare_tokens(query or "")
        if len(q) < 2:
            return []
        if not os.path.isfile(db_path):
            return []
        conn = sqlite3.connect("file:%s?mode=ro" % db_path, uri=True, timeout=3)
        try:
            rows = conn.execute(
                "SELECT rowid, summary_text, summary_json, created_at "
                "FROM summary_l1 ORDER BY rowid DESC LIMIT 500"
            ).fetchall()
        finally:
            conn.close()

        scored = []
        for row in rows:
            rowid, summary_text, summary_json, created_at = row
            if not summary_text:
                continue
            tokens = digest_check.rare_tokens(summary_text)
            score = len(q.intersection(tokens))
            if score < 2:
                continue
            scored.append((score, rowid, summary_text, summary_json, created_at))
        if not scored:
            return []

        # best by score, then newest (larger rowid first)
        scored.sort(key=lambda x: (-x[0], -x[1]))
        out = []
        for score, rowid, summary_text, summary_json, created_at in scored[:k]:
            out.append({"event_id": "l1:%d" % rowid, "cos": 1.0, "text": _l1_line(summary_text, summary_json, created_at, now)})
        return out
    except Exception:
        return []


def _l1_title_from_summary(summary_text, summary_json):
    """Return an L1 title without a database connection."""
    try:
        if summary_json:
            try:
                data = json.loads(str(summary_json))
                title = data.get("title") if isinstance(data, dict) else None
                if title:
                    title = _collapse(title)
                    ok, _reason = digest_check.check_l1_title(title)
                    if ok:
                        return title[:160]
            except Exception:
                pass
        return digest_check.title_from_l1(summary_text or "")[:160]
    except Exception:
        return ""


def l1_title_for_summary(conn, summary_text, summary_json):
    """Compatibility wrapper; ignores conn."""
    return _l1_title_from_summary(summary_text, summary_json)


def recent_rows(db_path, n=5):
    """Return newest ``n`` dialogue rows as low-confidence candidates."""
    try:
        if not n or n < 1 or not os.path.isfile(db_path):
            return []
        conn = sqlite3.connect("file:%s?mode=ro" % db_path, uri=True, timeout=3)
        try:
            rows = conn.execute(
                "SELECT event_id, essence, raw_dialogue FROM event_metadata "
                "WHERE kind IS NULL OR kind = 'dialogue' "
                "ORDER BY rowid DESC LIMIT ?",
                (int(n),)
            ).fetchall()
        finally:
            conn.close()
        out = []
        for event_id, essence, raw_dialogue in rows:
            out.append({
                "event_id": str(event_id or ""),
                "text": digest_for(essence, raw_dialogue),
                "cos": None,
            })
        return out
    except Exception:
        return []


def is_status(message, search_as):
    """Return True for a short status-style turn when there is no real search."""
    try:
        sa = _as_text(search_as).strip()
        if sa and sa != "-":
            return False
        msg = _collapse(message).lower().strip()
        msg = msg.rstrip("?!. ")
        if len(msg) <= 25:
            return True
        pattern = r"^(ну\s+)?(что\s+там|как\s+дела|как\s+там|статус|status|ну|и|ок|ok|го|да|нет|дальше|продолжай)$"
        return re.fullmatch(pattern, msg) is not None
    except Exception:
        return False
