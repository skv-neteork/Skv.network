"""T177: Zero-LLM, zero-ffmpeg local Google Drive file indexer (drive_chunks + FTS5).

- Text & code files (<= 10 MB): local UTF-8 decode + line-range chunking (L1-L40, ...).
- PDF files (<= 25 MB): local page-aware text extraction (pypdf if available, else pdf_to_text) + p.N locators.
- Images, audio, video: ZERO server-side LLM and ZERO ffmpeg. Chat agent supplies compact
  description / summary / tags on drive(action='put', ...), and the server indexes those cleanly
  into drive_chunks + drive_chunks_fts alongside file metadata.
"""
from __future__ import annotations

import io
import json
import os
import re
import sqlite3
from typing import Optional

TEXT_MAX_BYTES = 10 * 1024 * 1024   # 10 MB local text/code extraction cap
PDF_MAX_BYTES = 25 * 1024 * 1024    # 25 MB local PDF extraction cap
CHUNK_CHARS = 800
MAX_CHUNKS_PER_FILE = 120

_CODE_EXTS = {
    ".py", ".js", ".ts", ".tsx", ".jsx", ".go", ".rs", ".java", ".c", ".cpp", ".h", ".hpp",
    ".cs", ".rb", ".php", ".sh", ".bash", ".sql", ".html", ".css", ".scss", ".yaml", ".yml",
    ".toml", ".ini", ".cfg", ".json", ".xml", ".dockerfile",
}
_TEXT_EXTS = {".txt", ".md", ".rst", ".csv", ".tsv", ".log", ".env.example"}
_IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp", ".svg", ".heic"}
_AUDIO_EXTS = {".mp3", ".wav", ".m4a", ".ogg", ".oga", ".flac", ".aac", ".opus", ".webm"}
_VIDEO_EXTS = {".mp4", ".mov", ".mkv", ".avi", ".m4v"}


def detect_media_kind(name: str = "", mime: str = "") -> str:
    m = (mime or "").strip().lower()
    ext = os.path.splitext((name or "").strip().lower())[1]
    if m == "application/pdf" or ext == ".pdf":
        return "pdf"
    if m.startswith("image/") or ext in _IMAGE_EXTS:
        return "image"
    if m.startswith("audio/") or ext in _AUDIO_EXTS:
        return "audio"
    if m.startswith("video/") or ext in _VIDEO_EXTS:
        return "video"
    if ext in _CODE_EXTS or m in ("application/json", "application/xml", "application/javascript", "text/x-python"):
        return "code"
    if m.startswith("text/") or ext in _TEXT_EXTS:
        return "text"
    return "bin"


def ensure_index_schema(conn: sqlite3.Connection) -> None:
    """Idempotently add T177 columns on drive_files and create drive_chunks + drive_chunks_fts."""
    cols = {r[1] for r in conn.execute("PRAGMA table_info(drive_files)")}
    if cols:
        if "media_kind" not in cols:
            conn.execute("ALTER TABLE drive_files ADD COLUMN media_kind TEXT DEFAULT 'bin'")
        if "index_status" not in cols:
            conn.execute("ALTER TABLE drive_files ADD COLUMN index_status TEXT DEFAULT 'ready'")
        if "index_error" not in cols:
            conn.execute("ALTER TABLE drive_files ADD COLUMN index_error TEXT DEFAULT ''")
        if "chunks_count" not in cols:
            conn.execute("ALTER TABLE drive_files ADD COLUMN chunks_count INTEGER DEFAULT 0")
        if "tags" not in cols:
            conn.execute("ALTER TABLE drive_files ADD COLUMN tags TEXT DEFAULT ''")

    conn.execute("""CREATE TABLE IF NOT EXISTS drive_chunks (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        chain_id TEXT NOT NULL,
        drive_file_id TEXT NOT NULL,
        chunk_idx INTEGER NOT NULL,
        locator TEXT DEFAULT '',
        snippet TEXT NOT NULL,
        vector_json TEXT DEFAULT '[]',
        UNIQUE(chain_id, drive_file_id, chunk_idx)
    )""")
    conn.execute("""CREATE VIRTUAL TABLE IF NOT EXISTS drive_chunks_fts USING fts5(
        chain_id UNINDEXED,
        drive_file_id UNINDEXED,
        locator UNINDEXED,
        snippet
    )""")


def _chunk_text_lines(text: str, chunk_chars: int = CHUNK_CHARS) -> list[tuple[str, str]]:
    """Split text into ~chunk_chars chunks with line-range locators L<start>-L<end>."""
    lines = (text or "").splitlines()
    if not lines:
        return []
    out: list[tuple[str, str]] = []
    buf: list[str] = []
    buf_len = 0
    start_line = 1
    for idx, line in enumerate(lines, start=1):
        s = line.rstrip()
        if buf and buf_len + len(s) + 1 > chunk_chars:
            snippet = "\n".join(buf).strip()[:1000]
            if snippet:
                out.append((f"L{start_line}-L{idx - 1}", snippet))
                if len(out) >= MAX_CHUNKS_PER_FILE:
                    return out
            buf = [s]
            buf_len = len(s)
            start_line = idx
        else:
            buf.append(s)
            buf_len += len(s) + 1
    if buf:
        snippet = "\n".join(buf).strip()[:1000]
        if snippet:
            out.append((f"L{start_line}-L{len(lines)}", snippet))
    return out


def _extract_pdf_pages(data: bytes) -> list[tuple[str, str]]:
    """Local PDF text extraction (pypdf if available, else fallback to drive_files.pdf_to_text)."""
    if not data:
        return []
    pages: list[tuple[str, str]] = []
    try:
        from pypdf import PdfReader  # optional local parser
        reader = PdfReader(io.BytesIO(data))
        for pno, page in enumerate(reader.pages, start=1):
            txt = (page.extract_text() or "").strip()
            if not txt:
                continue
            for off in range(0, len(txt), CHUNK_CHARS):
                part = txt[off:off + CHUNK_CHARS].strip()[:1000]
                if part:
                    pages.append((f"p.{pno}", part))
                    if len(pages) >= MAX_CHUNKS_PER_FILE:
                        return pages
        if pages:
            return pages
    except Exception:
        pass
    # Fallback to built-in zero-dependency PDF text extractor
    try:
        from app.drive_files import pdf_to_text
        raw = (pdf_to_text(data) or "").strip()
        if raw:
            for i, off in enumerate(range(0, len(raw), CHUNK_CHARS), start=1):
                part = raw[off:off + CHUNK_CHARS].strip()[:1000]
                if part:
                    pages.append((f"p.{i}", part))
                    if len(pages) >= MAX_CHUNKS_PER_FILE:
                        break
    except Exception:
        pass
    return pages


def _media_chunks(name: str, mime: str, size: int, media_kind: str, description: str, summary: str, tags: str) -> list[tuple[str, str]]:
    """Build compact indexable chunks from chat-agent-supplied description/summary/tags + file metadata."""
    parts = [p.strip() for p in (description, summary, f"tags: {tags}" if tags else "") if p and p.strip()]
    header = f"{name} ({media_kind}, {mime}, {size} bytes)"
    body = " | ".join(parts) if parts else header
    full = f"{header}: {body}" if parts else header
    out: list[tuple[str, str]] = []
    for off in range(0, len(full), CHUNK_CHARS):
        part = full[off:off + CHUNK_CHARS].strip()[:1000]
        if part:
            out.append((media_kind, part))
            if len(out) >= 8:
                break
    return out


def index_file(
    conn: sqlite3.Connection,
    chain_id: str,
    drive_file_id: str,
    *,
    name: str,
    mime: str = "application/octet-stream",
    size: int = 0,
    content: Optional[bytes] = None,
    description: str = "",
    summary: str = "",
    tags: str = "",
) -> dict:
    """Index a Drive file locally into drive_chunks + drive_chunks_fts (zero LLM, zero ffmpeg)."""
    from app import drive_files as df
    ensure_index_schema(conn)
    kind = detect_media_kind(name, mime)
    desc = (description or "").strip()
    summ = (summary or "").strip()
    tag_s = (tags or "").strip()[:300]

    chunks: list[tuple[str, str]] = []
    note_err = ""
    if kind in ("text", "code") and content is not None and len(content) <= TEXT_MAX_BYTES:
        text = content.decode("utf-8", "replace")
        chunks = _chunk_text_lines(text)
        if not desc and text.strip():
            desc = re.sub(r"\s+", " ", text.strip())[:240]
    elif kind == "pdf" and content is not None and len(content) <= PDF_MAX_BYTES:
        chunks = _extract_pdf_pages(content)
        if not desc and chunks:
            desc = re.sub(r"\s+", " ", chunks[0][1])[:240]
    elif kind in ("image", "audio", "video"):
        chunks = _media_chunks(name, mime, size or len(content or b""), kind, desc, summ, tag_s)
        if not desc and summ:
            desc = summ[:240]
    else:
        chunks = _media_chunks(name, mime, size or len(content or b""), kind, desc, summ, tag_s)

    if not chunks:
        chunks = _media_chunks(name, mime, size or len(content or b""), kind, desc, summ, tag_s)

    # Prepend agent-supplied summary/tags chunk for text/pdf too if provided
    if kind in ("text", "code", "pdf") and (summ or tag_s):
        meta_txt = " | ".join(p for p in (desc, summ, f"tags: {tag_s}" if tag_s else "") if p)[:1000]
        if meta_txt:
            chunks = [("meta", meta_txt)] + chunks[: MAX_CHUNKS_PER_FILE - 1]

    # Replace existing chunks cleanly
    conn.execute("DELETE FROM drive_chunks WHERE chain_id=? AND drive_file_id=?", (chain_id, drive_file_id))
    conn.execute("DELETE FROM drive_chunks_fts WHERE chain_id=? AND drive_file_id=?", (chain_id, drive_file_id))

    for idx, (loc, snip) in enumerate(chunks):
        vec = json.dumps(df._hash_vec(snip))
        conn.execute(
            "INSERT INTO drive_chunks (chain_id, drive_file_id, chunk_idx, locator, snippet, vector_json) "
            "VALUES (?,?,?,?,?,?)",
            (chain_id, drive_file_id, idx, loc, snip, vec),
        )
        conn.execute(
            "INSERT INTO drive_chunks_fts (chain_id, drive_file_id, locator, snippet) VALUES (?,?,?,?)",
            (chain_id, drive_file_id, loc, snip),
        )

    # Update drive_files metadata columns if the row exists
    eff_desc = desc or summ or f"{name} ({kind})"
    if tag_s and tag_s.lower() not in eff_desc.lower():
        eff_desc = f"{eff_desc} [tags: {tag_s}]"
    conn.execute(
        "UPDATE drive_files SET media_kind=?, index_status='ready', index_error=?, chunks_count=?, tags=?, "
        "description=CASE WHEN ifnull(description,'')='' THEN ? ELSE description END "
        "WHERE chain_id=? AND drive_file_id=?",
        (kind, note_err, len(chunks), tag_s, eff_desc[:500], chain_id, drive_file_id),
    )
    return {
        "ok": True,
        "drive_file_id": drive_file_id,
        "media_kind": kind,
        "chunks_count": len(chunks),
        "index_status": "ready",
    }


def _fts_query(query: str) -> str:
    toks = [t for t in re.findall(r"[A-Za-zА-Яа-яЁё0-9_]{2,}", query or "")]
    if not toks:
        return ""
    return " OR ".join(f'"{t}"' for t in toks[:8])


def search_chunks(conn: sqlite3.Connection, chain_id: str, query: str, limit: int = 3) -> list[dict]:
    """Search drive_chunks_fts + hash-vector cosine, returning top-1 chunk per live file on chain_id."""
    from app import drive_files as df
    if not query or not chain_id:
        return []
    tabs = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    if "drive_chunks" not in tabs or "drive_files" not in tabs:
        return []

    qtoks = df._toks(query)
    qvec = df._hash_vec(query)
    candidates: dict[str, tuple[float, dict]] = {}

    # 1. FTS5 search
    fq = _fts_query(query)
    if fq and "drive_chunks_fts" in tabs:
        try:
            rows = conn.execute(
                """SELECT f.drive_file_id, f.locator, f.snippet, bm25(drive_chunks_fts) AS rank,
                          d.name, d.size, d.mime, d.web_link, d.event_id, d.scanned_at,
                          ifnull(d.media_kind, 'bin'), d.description
                   FROM drive_chunks_fts f
                   JOIN drive_files d ON d.chain_id = f.chain_id AND d.drive_file_id = f.drive_file_id
                   WHERE f.chain_id = ? AND d.status = 'live' AND drive_chunks_fts MATCH ?
                   ORDER BY rank ASC LIMIT ?""",
                (chain_id, fq, max(10, int(limit or 3) * 5)),
            ).fetchall()
            for r in rows:
                fid, loc, snip, rank, name, size, mime, link, ev_id, scanned, mkind, desc = r
                toks = df._toks(f"{name} {snip}")
                overlap = (len(qtoks & toks) / len(qtoks)) if (qtoks and toks) else 0.0
                if query.lower() in snip.lower() or query.lower() in (name or "").lower():
                    overlap = 1.0
                bm25_boost = 1.0 / (1.0 + abs(float(rank or 0.0)))
                score = round(min(1.0, overlap * 0.75 + bm25_boost * 0.25), 4)
                prev = candidates.get(fid)
                if prev is None or score > prev[0]:
                    candidates[fid] = (score, {
                        "drive_file_id": fid, "name": name, "size": size, "mime": mime,
                        "media_kind": mkind, "locator": loc or "", "snippet": snip,
                        "description": desc or "", "web_link": link or "", "event_id": ev_id or "",
                        "scanned_at": scanned or "", "score": score,
                    })
        except sqlite3.Error:
            pass

    # 2. Fallback scan over drive_chunks if FTS returned fewer than limit
    if len(candidates) < limit:
        try:
            rows = conn.execute(
                """SELECT c.drive_file_id, c.locator, c.snippet, c.vector_json,
                          d.name, d.size, d.mime, d.web_link, d.event_id, d.scanned_at,
                          ifnull(d.media_kind, 'bin'), d.description
                   FROM drive_chunks c
                   JOIN drive_files d ON d.chain_id = c.chain_id AND d.drive_file_id = c.drive_file_id
                   WHERE c.chain_id = ? AND d.status = 'live' LIMIT 400""",
                (chain_id,),
            ).fetchall()
            for r in rows:
                fid, loc, snip, vjson, name, size, mime, link, ev_id, scanned, mkind, desc = r
                toks = df._toks(f"{name} {snip}")
                overlap = (len(qtoks & toks) / len(qtoks)) if (qtoks and toks) else 0.0
                if query.lower() in snip.lower():
                    overlap = 1.0
                try:
                    vec = json.loads(vjson or "[]")
                except Exception:
                    vec = []
                cos = df._cosine(qvec, vec) if len(vec) == len(qvec) else 0.0
                score = round(overlap * 0.75 + cos * 0.25, 4)
                if score <= 0:
                    continue
                prev = candidates.get(fid)
                if prev is None or score > prev[0]:
                    candidates[fid] = (score, {
                        "drive_file_id": fid, "name": name, "size": size, "mime": mime,
                        "media_kind": mkind, "locator": loc or "", "snippet": snip,
                        "description": desc or "", "web_link": link or "", "event_id": ev_id or "",
                        "scanned_at": scanned or "", "score": score,
                    })
        except sqlite3.Error:
            pass

    ranked = sorted(candidates.values(), key=lambda x: -x[0])
    return [item[1] for item in ranked[: max(1, int(limit or 3))]]


def status_summary(conn: sqlite3.Connection, chain_id: str) -> dict:
    ensure_index_schema(conn)
    row = conn.execute(
        "SELECT count(*), sum(case when index_status='ready' then 1 else 0 end), "
        "sum(case when index_status='failed' then 1 else 0 end), sum(ifnull(chunks_count,0)) "
        "FROM drive_files WHERE chain_id=? AND status='live'",
        (chain_id,),
    ).fetchone()
    return {
        "ok": True,
        "chain_id": chain_id,
        "files_live": int(row[0] or 0),
        "indexed_ready": int(row[1] or 0),
        "indexed_failed": int(row[2] or 0),
        "total_chunks": int(row[3] or 0),
    }
