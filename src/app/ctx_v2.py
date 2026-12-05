"""GB-36 C8 context block. Everything here is off unless SKV_CTX_V2 is on.

Flag off: index_text and maybe_attach return their input unchanged and do not
open a database. No embedding call lives in this module.
"""
import hashlib
import os
import re
import sqlite3
from concurrent.futures import ThreadPoolExecutor

_ON = {"1", "on", "true", "yes"}

# Agent overlay. Shown only inside the ctx block when the flag is on.
# Source of truth is the Google text in prompt_template_C8.md.
# prompt_template_C8_gemini.md is a backup and is not read.
_PROMPT_PATH = "/root/gb35/prompt_template_C8.md"
_PROTOCOL_FALLBACK = """## ИНСТРУКЦИЯ ПО РАБОТЕ С КОНТЕКСТОМ И ПАМЯТЬЮ (SKV)

### 1. Отбор фактов из списка кандидатов (0–3 шт.)
На входе в блоке `[MEMORY CANDIDATES]` тебе переданы 12–15 коротких однострочных записей из базы памяти.
* **Презумпция пустоты:** Используй в ответе и возвращай в поле `used_ids` **только** те записи (от 0 до 3 штук), которые **прямо** помогают ответить на текущую реплику пользователя или содержат критически важный фоновый контекст.
* **Запрет на притягивание за уши:** Если ни один кандидат не связан с репликой по смыслу, оставь `used_ids: []`. Лучше промолчать о факте, чем ответить с опорой на шум.
* **Флаг `[LOW_CONFIDENCE]`:** Если весь пул помечен этим флагом (сигнал сервера о том, что релевантных записей в базе, скорее всего, нет), повысь строгость отбора вдвое — бери факт только при 100% уверенности в его полезности.

### 2. Формирование запроса для поиска (`search_as` и ассоциации)
При закрытии хода сформируй поле `search_as` (строго 12–20 слов, без вводных фраз) по **двухтезисной формуле**:
1. **Тезис 1 (Прямой интент):** конкретная суть текущей ситуации или вопроса пользователя.
2. **Тезис 2 (Доменный / ролевой якорь):** 3–5 ключевых слов, описывающих сферу деятельности, профессию, проект или постоянный контекст пользователя, к которому относится эта реплика.
*Пример:* Если пользователь пишет «пойду гляну консультацию гинеколога в приёмном», `search_as` должен выглядеть так: `Консультация гинеколога в приёмном отделении; врач, медицина, хирургия, онкология, работа и профессия пользователя.`
*Если реплика пустая («ок», «понял», «дальше»):* передай в `search_as` прочерк `-`.

### 3. Обработка напоминаний (`[PENDING REMINDERS]`)
Если сервер передал активные напоминания в статусе `PENDING_REVIEW`:
* **Оцени уместность:** Покажи напоминание пользователю только если оно логично вписывается в текущий контекст разговора или не требует отвлечения от срочной задачи.
* **Верни детерминированный статус** для каждого переданного ID напоминания в конце хода:
  * `DONE` — задача выполнена, обсуждена или потеряла актуальность по смыслу диалога (больше не показывать).
  * `SNOOZE(N)` — напомнить снова через `N` ходов (используй, если сейчас не вовремя, например: `SNOOZE(5)`).
  * `KEEP` — оставить в очереди без изменений (если напоминание не было показано и условие для него не наступило).
"""


def protocol_text():
    """Google overlay. The file wins; the fallback is that same text."""
    path = os.environ.get("SKV_CTX_PROMPT") or _PROMPT_PATH
    try:
        with open(path, encoding="utf-8") as fh:
            text = fh.read().strip()
        if text:
            return text
    except OSError:
        pass
    return _PROTOCOL_FALLBACK.strip()

_SEAL_INLINE = re.compile(r"🔐\s*SKV\s*\|[^\n]*")
_BOILER = re.compile(
    r"(?im)^[ \t]*(?:recap\s*:|tool recap\b|duty\s*=|duty_reason\b|reminder_status\b|"
    r"PENDING_REVIEW\b|\[LOW_CONFIDENCE\]|instructions to build\b|BUILD_PROGRESS\b).*$"
)
_STATUS = re.compile(r"(?im)^[ \t]*(?:verdict|status)\s*[:=].*$")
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


def _as_item(raw):
    if not isinstance(raw, dict):
        return None
    eid = str(raw.get("event_id") or "").strip()
    if not eid:
        return None
    item = {
        "event_id": eid,
        "text": str(raw.get("text") or ""),
        "cos": raw.get("cos"),
        "vec": raw.get("vec"),
    }
    return item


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
                zcut=None, z=None, z_low_value=None, dup=None, cap=15, words=25):
    """Two lists, not one blended rank. A is baseline top-8 with no cosine floor.

    B is top-8 after its own floor: fixed cos, or z-score when zcut is on.
    Union keeps A then new B rows. Near-duplicates need a vec; without one the
    row stays. Facts that are not already in the block are f1.. and share the cap.
    """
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


def parse_short_ids(raw):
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
    out = []
    for one in items or []:
        sid = str(one or "").strip()
        if sid and sid not in out:
            out.append(sid)
    return out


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
                 facts=None, b_scores=None, exclude=None):
    """Add reply['ctx'] only when the flag is on. Otherwise return the same object."""
    if not enabled() or not isinstance(reply, dict):
        return reply
    try:
        query = strip_meta(" ".join(x for x in (str(message or ""), str(search_as or ""), str(associations or "")) if x))
        block = build_block(list_a or [], list_b or [], facts=facts or [], exclude=exclude or [], b_scores=b_scores)
        block["query"] = query
        block["protocol"] = protocol_text()
        if conn is not None or used_ids:
            block["used_resolved"] = resolve_used(session_id, used_ids, conn)
        save_map(session_id, block["map"], conn)
        if conn is not None:
            block["reminder_applied"] = apply_reminder_status(conn, user or session_id, turn_n, reminder_status)
            block["reminders"] = due_reminders(conn, user or session_id, turn_n)
        reply["ctx"] = block
    except Exception:
        return reply
    return reply
