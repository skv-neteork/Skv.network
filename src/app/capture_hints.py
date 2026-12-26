"""Lightweight zero-LLM auto-capture hints for turn (guidance.optional only).

Principle: "Шёпот, а не надзиратель" — max 1 optional one-line hint (<=140 chars),
0 tokens on quiet turns, never mandatory/duty/seal/auto-write, fail-soft.
"""
from __future__ import annotations

import hashlib
import os
import re
import sqlite3
import urllib.parse
from typing import Any, Optional

MAX_HINT_CHARS = 140
ENTITY_TTL_TURNS = 25
ENTITY_RING_MAX = 40
COOLDOWN_NORMAL = 3
COOLDOWN_FATIGUE = 8
FATIGUE_THRESHOLD = 3
SCAN_LIMIT = 4000

_NON_INTERACTIVE_PREFIXES = ("guard2_ext", "ext", "hook", "import", "server_fallback")

_FENCED_CODE = re.compile(r"```[\s\S]*?```", re.M)
_INLINE_CODE = re.compile(r"`[^`\n]+`")
_MD_QUOTE = re.compile(r"(?m)^\s*>.*$")
_UNTRUSTED_TG = re.compile(r"<untrusted_telegram_message\b[^>]*>[\s\S]*?</untrusted_telegram_message>", re.I)

_FUTURE_MODAL = re.compile(
    r"(?i)(?:^|[\s,;(])(?:"
    r"нужно|давай(?:те)?|надо|хочу|хотим|будем|буду|планиру\w*|стоит|попробу\w*|надо\s+бы|нужно\s+бы|"
    r"plan\s+to|should|let'?s|todo|need\s+to|will\s+(?:register|create|publish|submit|deploy)|want\s+to|could|would"
    r")(?=$|[\s,.;:!?)\-])"
)
_DECISION_UNCERTAIN = re.compile(
    r"(?i)(?:^|[\s,;(])(?:"
    r"не\s+решили|пока\s+не|может(?:\s+быть)?|вариант\w*|предлага\w*|потом|если\s+мы|"
    r"maybe|draft|option|if\s+we|not\s+decided|might|perhaps"
    r")(?=$|[\s,.;:!?)\-])"
)

_VAULT_VERB = re.compile(
    r"(?i)\b(?:создал\w*|сгенерировал\w*|получил\w*|выпустил\w*|обновил\w*|сменил\w*|"
    r"created|generated|issued|rotated|obtained)\b"
)
_VAULT_NOUN = re.compile(
    r"(?i)\b(?:парол\w*|токен\w*|api[\s_-]?key|api[\s_-]?ключ\w*|ключ\w*\s+(?:api|доступа|ssh)|"
    r"secret|credentials|app[\s_-]?password|ssh[\s_-]?key|access[\s_-]?token)\b"
)
_PLACEHOLDER = re.compile(r"(?i)(?:\bxxx\b|your[_-]?key|your[_-]?token|<token>|<api[_-]?key>|changeme|example[_-]?key)")

_CONN_VERB = re.compile(
    r"(?i)\b(?:"
    r"зарегистрировал\w*|"
    r"создал\w*\s+(?:новый\s+|новую\s+)?(?:аккаунт\w*|канал\w*|профил\w*|бот\w*|страниц\w*|уч[её]тк\w*)|"
    r"подключил\w*|зав[её]л\w*|"
    r"registered|created\s+(?:an?\s+)?(?:account|channel|profile|bot|page)|"
    r"signed\s+up(?:\s+(?:on|for|at))?|connected\s+to"
    r")\b"
)
_PUBLISH_VERB = re.compile(
    r"(?i)\b(?:"
    r"опубликовал\w*|выложил\w*|подал\w*\s+(?:заявку|в\s+каталог|на)|"
    r"отправил\w*\s+на\s+модерацию|разместил\w*|задеплоил\w*|"
    r"published|submitted(?:\s+(?:to|on))?|listed\s+on|launched\s+on|deployed\s+to"
    r")\b"
)
_DECISION_MARKER = re.compile(
    r"(?i)\b(?:"
    r"(?:окончательно\s+)?(?:решили|утвердили|договорились|приняли\s+решение|отныне)|"
    r"(?:finally\s+)?(?:decided|agreed|approved|locked\s+in|standing\s+rule)"
    r")\s*(?::|что\b|that\b|to\b|—|-)"
)

_URL_RE = re.compile(r"https://[^\s<>\"')\]]+", re.I)
_CAP_SERVICE_RE = re.compile(r"\b([A-Z][A-Za-z0-9]*(?:[ ._-][A-Z][A-Za-z0-9]*){0,2})\b")
_SAFE_LABEL_RE = re.compile(r"^[A-Za-zА-Яа-яЁё0-9][A-Za-zА-Яа-яЁё0-9 ._-]{1,36}$")
_SAFE_VAULT_REF = re.compile(r"^[A-Za-z0-9_.-]{1,48}$")
_STOP_SERVICES = {
    "SKV", "API", "URL", "HTTP", "HTTPS", "JSON", "SQL", "MCP", "CLI", "REST", "OAUTH",
    "MODE", "CONN", "VAULT", "CRITICAL", "PROFILE", "BOARD", "HTML", "CSS", "SSH",
    "I", "We", "The", "This", "That", "New", "My", "Our", "Yes", "No", "OK",
}
_AUTH_QUERY_KEYS = {"api_key", "apikey", "token", "access_token", "secret", "auth", "password", "pass", "key", "sig", "signature"}
_STATIC_EXTS = (".png", ".jpg", ".jpeg", ".gif", ".svg", ".webp", ".ico", ".css", ".js", ".woff", ".woff2", ".ttf", ".map")
_JUNK_HOST_PREFIXES = ("cdn.", "static.", "images.", "img.", "assets.")


def enabled() -> bool:
    """Instant kill-switch: env SKV_CAPTURE_HINTS=0 or memory_config.json capture_hints=false."""
    env = (os.environ.get("SKV_CAPTURE_HINTS") or "").strip().lower()
    if env in ("0", "false", "off", "no"):
        return False
    if env in ("1", "true", "on", "yes"):
        return True
    try:
        from app import memory_v2
        cfg = memory_v2.config() or {}
        if "capture_hints" in cfg:
            return bool(cfg.get("capture_hints"))
    except Exception:
        pass
    return True


def _sanitize_input(text: str, sensitive: Any = None) -> str:
    """Scrub untrusted blocks, secrets, code blocks, inline code, and markdown quotes."""
    raw = str(text or "")[:SCAN_LIMIT]
    if not raw.strip():
        return ""
    raw = _UNTRUSTED_TG.sub(" ", raw)
    try:
        from app import telegram_guard
        raw = telegram_guard.scrub_ephemeral_telegram_blocks(raw)
    except Exception:
        pass
    try:
        from app import secret_scrub
        raw = secret_scrub.scrub(raw, sensitive)
    except Exception:
        pass
    raw = _FENCED_CODE.sub(" ", raw)
    raw = _INLINE_CODE.sub(" ", raw)
    raw = _MD_QUOTE.sub(" ", raw)
    return raw


def _clauses(text: str) -> list[str]:
    out = []
    for part in re.split(r"(?<=[.!?])\s+|\n+", text or ""):
        s = part.strip()
        if s:
            out.append(s)
    return out


def _is_question(clause: str) -> bool:
    return "?" in _URL_RE.sub("", clause or "")


def _clean_service_label(raw: str) -> str:
    label = re.sub(r"\s+", " ", (raw or "").strip(" .,;:\"'()[]{}"))
    if not label or "@" in label or "://" in label:
        return ""
    if not _SAFE_LABEL_RE.match(label):
        return ""
    try:
        from app import board
        if board._SECRET_NOTE.search(label):
            return ""
    except Exception:
        pass
    try:
        from app import access_registry
        if access_registry.rejection(label):
            return ""
    except Exception:
        pass
    return label


def _host_from_url(url: str) -> tuple[str, str, bool]:
    """Return (clean_host, norm_host_path, is_valid_public_url)."""
    u = (url or "").strip().rstrip(".,;:!?")
    if not u.lower().startswith("https://"):
        return "", "", False
    try:
        p = urllib.parse.urlparse(u)
    except Exception:
        return "", "", False
    if p.username or p.password:
        return "", "", False
    host = (p.hostname or "").strip().lower()
    if not host or "." not in host:
        return "", "", False
    if host in ("localhost", "127.0.0.1", "0.0.0.0") or host.endswith(".local"):
        return "", "", False
    if any(host.startswith(pref) for pref in _JUNK_HOST_PREFIXES):
        return "", "", False
    path = (p.path or "").strip()
    low_path = path.lower()
    if any(low_path.endswith(ext) for ext in _STATIC_EXTS):
        return "", "", False
    clean_host = host[4:] if host.startswith("www.") else host
    if clean_host == "skv.network" and (low_path.startswith("/s/") or low_path.startswith("/v/setup/")):
        return "", "", False
    # Reject query auth tokens
    if p.query:
        for k, _v in urllib.parse.parse_qsl(p.query, keep_blank_values=True):
            if k.strip().lower() in _AUTH_QUERY_KEYS:
                return "", "", False
    try:
        from app import critical_auto
        if critical_auto.is_junk("link", u):
            return "", "", False
    except Exception:
        pass
    norm_hp = clean_host + (path.rstrip("/").lower() if path and path != "/" else "")
    return clean_host, norm_hp, True


def _detect_vault(text: str, vaulted_names: list[str], sensitive_sent: bool) -> Optional[tuple[str, str, str, bool]]:
    """Return (kind, norm_entity, hint, bypass_cooldown) or None."""
    if sensitive_sent:
        return None
    for raw_name in vaulted_names or []:
        nm = str(raw_name or "").strip()
        if nm and _SAFE_VAULT_REF.match(nm):
            hint = f"capture: secret auto-vaulted as [vault:{nm}]; rename in Vault or register API via vault_inject (never paste in chat/CONN)."
            if len(hint) > MAX_HINT_CHARS:
                hint = f"capture: secret auto-vaulted as [vault:{nm[:32]}]; rename in Vault or use vault_inject (never chat/CONN)."
            return ("vault", f"1a:{nm.lower()}", hint, True)
    if "[vault:" in text:
        return None
    for clause in _clauses(text):
        if _is_question(clause) or _FUTURE_MODAL.search(clause):
            continue
        for vm in _VAULT_VERB.finditer(clause):
            a = max(0, vm.start() - 60)
            b = min(len(clause), vm.end() + 60)
            win = clause[a:b]
            if _VAULT_NOUN.search(win) and not _PLACEHOLDER.search(win):
                hint = "capture: new credential mentioned; keep secret in Vault ([vault:name] or vault_inject Mode A), never in CONN or critical."
                return ("vault", "1b:credential", hint, False)
    return None


def _active_proj_tag(resp: dict) -> str:
    ap = resp.get("active_project")
    slug = ""
    if isinstance(ap, dict):
        slug = str(ap.get("slug") or "")
    elif isinstance(ap, str):
        slug = ap
    if not slug:
        brd = resp.get("board")
        if isinstance(brd, dict):
            slug = str(brd.get("project") or "")
    slug = re.sub(r"[^A-Za-z0-9_]", "", slug.strip()).upper()[:12]
    return slug or "SKV"


def _detect_conn(text: str, note_is_conn: bool, proj_tag: str) -> Optional[tuple[str, str, str]]:
    if note_is_conn:
        return None
    for clause in _clauses(text):
        if _is_question(clause) or _FUTURE_MODAL.search(clause):
            continue
        m = _CONN_VERB.search(clause)
        if not m:
            continue
        a = max(0, m.start() - 60)
        b = min(len(clause), m.end() + 60)
        win = clause[a:b]
        service = ""
        # 1) Platform host from URL in window
        um = _URL_RE.search(win)
        if um:
            host, _hp, ok = _host_from_url(um.group(0))
            if ok and host:
                service = _clean_service_label(host)
        # 2) Capitalized service name in window
        if not service:
            for cm in _CAP_SERVICE_RE.finditer(win):
                cand = cm.group(1).strip()
                if cand.upper() in _STOP_SERVICES or cand in _STOP_SERVICES:
                    continue
                if len(cand) < 2:
                    continue
                cleaned = _clean_service_label(cand)
                if cleaned:
                    service = cleaned
                    break
        if not service:
            # Check if there is an unsafe token/email-like thing next to verb -> fall back only if clear service cue
            continue
        norm = re.sub(r"[^a-z0-9а-яё]+", "", service.lower())
        if not norm:
            continue
        hint = f'capture: new service "{service}"? Update CONN_{proj_tag} via turn(note="conn: {service} (SKV)") — names/owners only, no URLs/emails/secrets.'
        if len(hint) > MAX_HINT_CHARS:
            s_short = service[:24].strip()
            hint = f'capture: new service "{s_short}"? Update CONN_{proj_tag} via turn(note="conn: {s_short}") — names/owners only, no URLs/emails/secrets.'
        return ("conn", norm, hint)
    return None


def _detect_publish(text: str, critical_sent: bool, note_substantive: bool) -> Optional[tuple[str, str, str]]:
    if critical_sent or note_substantive:
        return None
    for clause in _clauses(text):
        if _is_question(clause) or _FUTURE_MODAL.search(clause):
            continue
        if not _PUBLISH_VERB.search(clause):
            continue
        for um in _URL_RE.finditer(clause):
            host, norm_hp, ok = _host_from_url(um.group(0))
            if not ok or not host:
                continue
            hint = f'capture: published on {host}? Save lasting fact via turn(critical="{host}: published, <status>") or board note (no URLs in CONN).'
            if len(hint) > MAX_HINT_CHARS:
                h_short = host[:30]
                hint = f'capture: published on {h_short}? Save via turn(critical="{h_short}: published") or board note (no URLs in CONN).'
            return ("publish", norm_hp, hint)
    return None


def _decision_tokens(text: str) -> set[str]:
    return {w for w in re.findall(r"[a-zа-яё0-9]{3,}", (text or "").lower())}


def _jaccard(a: set[str], b: set[str]) -> float:
    if not a or not b:
        return 0.0
    inter = len(a & b)
    if not inter:
        return 0.0
    return inter / len(a | b)


def _detect_decision(text: str, critical_sent: bool, profile_sent: bool, note_substantive: bool,
                     duty_rules_active: bool, fatigue_paused: bool) -> Optional[tuple[str, str, str, str]]:
    if critical_sent or profile_sent or note_substantive or duty_rules_active or fatigue_paused:
        return None
    for clause in _clauses(text):
        if _is_question(clause) or _DECISION_UNCERTAIN.search(clause):
            continue
        m = _DECISION_MARKER.search(clause)
        if not m:
            continue
        tail = clause[m.end():].strip(" .,:;-—")
        if len(tail) < 25:
            continue
        toks = sorted(_decision_tokens(tail))
        if len(toks) < 3:
            continue
        norm = " ".join(toks[:12])
        hint = 'capture: lasting decision? Save via turn(critical="...") or standing rule via turn(profile=...) — skip if temporary.'
        return ("decision", norm, hint, tail)
    return None


def _user_db_path(user_id: str) -> str:
    try:
        from app import memory_lines as ml
        return ml.db_file(user_id)
    except Exception:
        name = "".join(c for c in (user_id or "") if c.isalnum() or c in ("_", "-")) or "anon"
        return os.path.join("/data/skv/metadata_store", name + ".db")


def _open_ro(path: str) -> Optional[sqlite3.Connection]:
    if not path or not os.path.isfile(path):
        return None
    try:
        return sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=5)
    except Exception:
        return None


def _table_exists(conn: sqlite3.Connection, name: str) -> bool:
    try:
        return bool(conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)).fetchone())
    except Exception:
        return False


def _visible_event_ids(user_id: str, chain_id: str, conn: sqlite3.Connection) -> Optional[set[str]]:
    """Return allowed event_ids for chain_id if line_events scoping applies, else None."""
    if not chain_id:
        return None
    try:
        from app import memory_lines as ml
        lm = ml.line_map(user_id)
        if not lm:
            return None
        primary = ml.main_chain_on(conn, user_id) if hasattr(ml, "main_chain_on") else ""
        # Events tagged to chain_id; if chain_id == primary, untagged events also belong to it.
        return {eid for eid, cid in lm.items() if cid == chain_id} if chain_id != primary else None
    except Exception:
        return None


def _is_already_recorded(
    kind: str,
    norm_entity: str,
    raw_tail: str,
    user_id: str,
    chain_id: str,
    own_event_id: str = "",
    user_db: str = "",
) -> bool:
    """Read-only, chain-scoped dedup against existing board/connections/critical/profile."""
    if not user_id or kind == "vault":
        return False
    path = user_db or _user_db_path(user_id)
    conn = _open_ro(path)
    try:
        if kind == "conn":
            # 1) service_connections (scoped to chain_id)
            try:
                from app import connections
                for c in connections.list_connections(user_id, chain_id or "main") or []:
                    blob = " ".join(str(c.get(k) or "") for k in ("name", "service", "host", "base_url", "title"))
                    if norm_entity in re.sub(r"[^a-z0-9а-яё]+", "", blob.lower()):
                        return True
            except Exception:
                pass
            if conn is None:
                return False
            # 2) CONN_* in board_items (scoped to chain_id via board.for_line)
            if _table_exists(conn, "board_items"):
                cols = {r[1] for r in conn.execute("PRAGMA table_info(board_items)").fetchall()}
                ch_col = "chain_id" if "chain_id" in cols else "'' as chain_id"
                rows = conn.execute(
                    f"SELECT item_id, title, body, status, {ch_col} FROM board_items "
                    "WHERE (upper(item_id) LIKE 'CONN_%' OR lower(title) LIKE '%подключени%') LIMIT 50"
                ).fetchall()
                row_dicts = [{"item_id": r[0], "title": r[1], "body": r[2], "status": r[3], "chain_id": r[4] or ""} for r in rows]
                if chain_id:
                    try:
                        from app import board
                        row_dicts = board.for_line(row_dicts, chain_id, uid=user_id)
                    except Exception:
                        row_dicts = [d for d in row_dicts if (d.get("chain_id") or "") == chain_id]
                for d in row_dicts:
                    blob = f"{d.get('title') or ''} {d.get('body') or ''}"
                    if norm_entity in re.sub(r"[^a-z0-9а-яё]+", "", blob.lower()):
                        return True
            # 3) access_registry (scoped to chain_id if column exists)
            if _table_exists(conn, "access_registry"):
                cols = {r[1] for r in conn.execute("PRAGMA table_info(access_registry)").fetchall()}
                if "chain_id" in cols and chain_id:
                    arows = conn.execute(
                        "SELECT * FROM access_registry WHERE chain_id=? LIMIT 50", (chain_id,)
                    ).fetchall()
                else:
                    arows = conn.execute("SELECT * FROM access_registry LIMIT 50").fetchall()
                for r in arows:
                    blob = " ".join(str(x or "") for x in r)
                    if norm_entity in re.sub(r"[^a-z0-9а-яё]+", "", blob.lower()):
                        return True
            return False

        if conn is None:
            return False

        if kind == "publish":
            # 1) Explicit CRITICAL: / >>> in event_metadata (excluding own_event_id and NOT critical_auto)
            if _table_exists(conn, "event_metadata"):
                allowed = _visible_event_ids(user_id, chain_id, conn)
                rows = conn.execute(
                    "SELECT event_id, raw_dialogue FROM event_metadata "
                    "WHERE (raw_dialogue LIKE '%CRITICAL:%' OR raw_dialogue LIKE '%>>>%') "
                    "ORDER BY rowid DESC LIMIT 50"
                ).fetchall()
                for eid, raw in rows:
                    if own_event_id and str(eid) == str(own_event_id):
                        continue
                    if allowed is not None and str(eid) not in allowed:
                        continue
                    if norm_entity in str(raw or "").lower():
                        return True
            # 2) Open board_items (scoped to chain_id)
            if _table_exists(conn, "board_items"):
                cols = {r[1] for r in conn.execute("PRAGMA table_info(board_items)").fetchall()}
                ch_col = "chain_id" if "chain_id" in cols else "'' as chain_id"
                rows = conn.execute(
                    f"SELECT item_id, title, body, status, {ch_col} FROM board_items "
                    "WHERE status NOT IN ('done','parked','cancelled','expired') LIMIT 50"
                ).fetchall()
                row_dicts = [{"item_id": r[0], "title": r[1], "body": r[2], "status": r[3], "chain_id": r[4] or ""} for r in rows]
                if chain_id:
                    try:
                        from app import board
                        row_dicts = board.for_line(row_dicts, chain_id, uid=user_id)
                    except Exception:
                        row_dicts = [d for d in row_dicts if (d.get("chain_id") or "") == chain_id]
                for d in row_dicts:
                    blob = f"{d.get('title') or ''} {d.get('body') or ''}".lower()
                    if norm_entity in blob:
                        return True
            return False

        if kind == "decision":
            dtoks = _decision_tokens(raw_tail or norm_entity)
            if not dtoks:
                return False
            # 1) Explicit CRITICAL: / >>> in event_metadata (excluding own_event_id)
            if _table_exists(conn, "event_metadata"):
                allowed = _visible_event_ids(user_id, chain_id, conn)
                rows = conn.execute(
                    "SELECT event_id, raw_dialogue FROM event_metadata "
                    "WHERE (raw_dialogue LIKE '%CRITICAL:%' OR raw_dialogue LIKE '%>>>%') "
                    "ORDER BY rowid DESC LIMIT 50"
                ).fetchall()
                for eid, raw in rows:
                    if own_event_id and str(eid) == str(own_event_id):
                        continue
                    if allowed is not None and str(eid) not in allowed:
                        continue
                    if _jaccard(dtoks, _decision_tokens(str(raw or ""))) >= 0.55:
                        return True
            # 2) Active profile_rows (scoped to chain_id)
            if _table_exists(conn, "profile_rows"):
                cols = {r[1] for r in conn.execute("PRAGMA table_info(profile_rows)").fetchall()}
                if "chain_id" in cols and chain_id:
                    prows = conn.execute(
                        "SELECT text FROM profile_rows WHERE status='active' AND (chain_id=? OR chain_id='') LIMIT 50",
                        (chain_id,),
                    ).fetchall()
                else:
                    prows = conn.execute(
                        "SELECT text FROM profile_rows WHERE status='active' LIMIT 50"
                    ).fetchall()
                for (ptext,) in prows:
                    if _jaccard(dtoks, _decision_tokens(str(ptext or ""))) >= 0.55:
                        return True
            return False
    except Exception:
        return False
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass
    return False


def _safe_hint_line(hint: str, sensitive: Any = None) -> str:
    line = re.sub(r"\s+", " ", (hint or "").strip())
    if not line:
        return ""
    try:
        from app import secret_scrub
        line = secret_scrub.scrub(line, sensitive)
    except Exception:
        pass
    if "@" in line or "http://" in line.lower() or "https://" in line.lower():
        return ""
    try:
        from app import board
        if board._SECRET_NOTE.search(line):
            return ""
    except Exception:
        pass
    if len(line) > MAX_HINT_CHARS:
        line = line[:MAX_HINT_CHARS - 1].rstrip() + "…"
    return line


def _duty_rules_fired_critical_or_profile(resp: dict) -> bool:
    for d in resp.get("duties") or []:
        if isinstance(d, dict) and d.get("id") == "duty_rules":
            for r in d.get("rules") or []:
                rk = str(r.get("kind") or r.get("rule") or r if isinstance(r, dict) else r).lower()
                if "critical" in rk or "profile" in rk:
                    return True
    return False


def suggest(
    resp: dict,
    ctx: dict,
    st: dict,
    turn_no: int = 0,
    is_step_one: bool = False,
    mandatory_count: int = 0,
) -> str:
    """Compute at most 1 optional capture hint (<=140 chars), updating st in-place. Never raises."""
    try:
        if not enabled():
            return ""
        if not isinstance(resp, dict) or not isinstance(ctx, dict) or not isinstance(st, dict):
            return ""

        turn_no = int(turn_no or 0)
        critical_sent = bool(str(ctx.get("critical") or "").strip())
        profile_sent = bool(ctx.get("profile_sent"))
        sensitive_sent = bool(ctx.get("sensitive_sent"))
        note_str = str(ctx.get("note") or "").strip()
        note_is_conn = note_str.lower().startswith("conn:")
        note_substantive = bool(note_str) and note_str != "-" and not note_str.lower().startswith(("remind ", "map:"))
        wrote_capture = critical_sent or profile_sent or sensitive_sent or note_is_conn or note_substantive

        # Fatigue streak bookkeeping
        if wrote_capture:
            st["cap_streak"] = 0
            st["cap_pending"] = False
        elif st.get("cap_pending") and turn_no > int(st.get("cap_last_turn") or 0):
            st["cap_streak"] = int(st.get("cap_streak") or 0) + 1
            st["cap_pending"] = False

        # Busy / noisy turn skip
        if str(resp.get("verdict") or "").lower() == "revise":
            return ""
        if is_step_one or bool(resp.get("step_one")):
            return ""
        if int(mandatory_count or 0) >= 2:
            return ""
        source = str(ctx.get("source") or "").strip().lower()
        if source and any(source.startswith(p) for p in _NON_INTERACTIVE_PREFIXES):
            return ""
        if str(ctx.get("topic_mode") or "").lower() == "chat":
            return ""
        try:
            from app import topics
            card = topics.current_card() or {}
            if str(card.get("mode") or "").lower() == "chat":
                return ""
        except Exception:
            pass

        # Step 1 vs Step 2 text selection
        answer = str(ctx.get("answer") or "").strip()
        raw_text = answer if answer else str(ctx.get("message") or "")
        vaulted_names = list(ctx.get("_vaulted") or []) if answer else []
        clean_text = _sanitize_input(raw_text, sensitive=ctx.get("sensitive"))
        if not clean_text and not vaulted_names:
            return ""

        # Prune cap_seen ring buffer (TTL 25 turns)
        raw_seen = st.get("cap_seen") or []
        active_seen: list[list[Any]] = []
        seen_fps: set[str] = set()
        for item in raw_seen:
            if isinstance(item, (list, tuple)) and len(item) >= 2 and item[0]:
                try:
                    t_emitted = int(item[1])
                except (TypeError, ValueError):
                    continue
                if turn_no - t_emitted < ENTITY_TTL_TURNS:
                    fp = str(item[0])
                    active_seen.append([fp, t_emitted])
                    seen_fps.add(fp)
        st["cap_seen"] = active_seen[-ENTITY_RING_MAX:]

        cap_last_turn = int(st.get("cap_last_turn") or 0)
        cap_streak = int(st.get("cap_streak") or 0)
        cooldown = COOLDOWN_FATIGUE if cap_streak >= FATIGUE_THRESHOLD else COOLDOWN_NORMAL
        in_cooldown = cap_last_turn > 0 and (turn_no - cap_last_turn) < cooldown

        # Run detectors in priority order: vault > conn > publish > decision
        proj_tag = _active_proj_tag(resp)
        candidates: list[tuple[str, str, str, str, bool]] = []

        v = _detect_vault(clean_text, vaulted_names, sensitive_sent)
        if v:
            candidates.append((v[0], v[1], v[2], "", v[3]))
        if not in_cooldown:
            c = _detect_conn(clean_text, note_is_conn, proj_tag)
            if c:
                candidates.append((c[0], c[1], c[2], "", False))
            p = _detect_publish(clean_text, critical_sent, note_substantive)
            if p:
                candidates.append((p[0], p[1], p[2], "", False))
            d = _detect_decision(
                clean_text, critical_sent, profile_sent, note_substantive,
                duty_rules_active=_duty_rules_fired_critical_or_profile(resp),
                fatigue_paused=(cap_streak >= FATIGUE_THRESHOLD),
            )
            if d:
                candidates.append((d[0], d[1], d[2], d[3], False))

        user_id = str(ctx.get("user") or "")
        chain_id = str(ctx.get("chain") or "")
        own_event_id = str(resp.get("event_id") or "")
        user_db = str(ctx.get("user_db") or "")

        for kind, norm_entity, hint, raw_tail, bypass_cd in candidates:
            if in_cooldown and not bypass_cd:
                continue
            fp = hashlib.sha1(f"{kind}:{norm_entity}".encode("utf-8")).hexdigest()[:10]
            if fp in seen_fps:
                continue
            if _is_already_recorded(kind, norm_entity, raw_tail, user_id, chain_id, own_event_id, user_db=user_db):
                continue
            safe = _safe_hint_line(hint, sensitive=ctx.get("sensitive"))
            if not safe:
                continue
            # Record emission in session state
            st["cap_seen"] = (active_seen + [[fp, turn_no]])[-ENTITY_RING_MAX:]
            st["cap_last_turn"] = turn_no
            st["cap_pending"] = True
            return safe
        return ""
    except Exception:
        return ""
