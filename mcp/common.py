"""JSON sizing helpers. Bodies moved unchanged from mcp_skv.py."""
from __future__ import annotations

import json
from typing import Any

def _shrink(o: Any, cap: int) -> Any:
    # Author-cube CORE on a cube reminder is once per episode and must survive the duty cap.
    if isinstance(o, str):
        if "AUTHOR CUBE CORE (" in o or len(o) <= cap:
            return o
        return o[:cap] + "…(trimmed)"
    if isinstance(o, list):
        return [_shrink(x, cap) for x in o]
    if isinstance(o, dict):
        return {k: _shrink(v, cap) for k, v in o.items()}
    return o


def _core_ceiling(obj, limit: int) -> int:
    """A reply that carries CORE may pass the normal cap by one block. Other replies stay put."""
    try:
        from app.cube_reminder_core import CORE_SLACK, carries_core
        if carries_core(obj):
            return limit + CORE_SLACK
    except Exception:
        pass
    return limit


RESP_LIMIT = 9000  # chars; JSON-RPC escaping inflates ~10-30% -> wire stays < ~14KB (public path stalls >15-20KB)
PAGE_CHARS = 8000


def _dumps_step_zero(obj: Any) -> str:
    """A step_zero page is already one transport page. Do not cut its text down to RESP_LIMIT."""
    return json.dumps(obj, ensure_ascii=False, separators=(",", ":"))


def _dumps_skill(obj: Any) -> str:
    """Fit a cube page. Never put a trim marker inside skill_md. Shrink the other fields first."""
    if not isinstance(obj, dict):
        return _dumps(obj)
    s = json.dumps(obj, ensure_ascii=False, separators=(",", ":"))
    if len(s) <= RESP_LIMIT:
        return s
    skill = obj.get("skill_md")
    rest = {k: v for k, v in obj.items() if k != "skill_md"}
    cap = 2000
    while cap >= 80:
        trial = dict(_shrink(rest, cap))
        if skill is not None:
            trial["skill_md"] = skill
        s = json.dumps(trial, ensure_ascii=False, separators=(",", ":"))
        if len(s) <= RESP_LIMIT:
            return s
        cap //= 2
    trial = dict(_shrink(rest, 80))
    if skill is not None:
        trial["skill_md"] = skill
    return json.dumps(trial, ensure_ascii=False, separators=(",", ":"))


def _dumps(obj: Any, limit: int = RESP_LIMIT) -> str:
    """Valid compact JSON always: over the limit, trim long strings (keeps every key).

    A cube reminder that carries AUTHOR CUBE CORE is allowed one extra block so the
    manual is not hard-cut. Strings without that marker still shrink.
    A compact turn object keeps seal as the first key, including after a shrink.
    """
    try:
        from app.turn_pack import seal_first
        obj = seal_first(obj)
    except Exception:
        seal_first = None
    limit = min(int(limit), RESP_LIMIT)
    ceiling = _core_ceiling(obj, limit)
    s = json.dumps(obj, ensure_ascii=False, separators=(",", ":"))
    cap = 3000
    while len(s) > ceiling and cap >= 100:
        obj = _shrink(obj, cap)
        if seal_first is not None:
            obj = seal_first(obj)
        s = json.dumps(obj, ensure_ascii=False, separators=(",", ":"))
        cap //= 2
    if len(s) > ceiling:
        if ceiling > limit:
            return s
        s = s[:limit] + "…(trimmed; use detail/page params)"
    return s


def _dumps_keep(out: dict, trim_keys: list) -> str:
    """Never trims ESSENTIALS: only shortens the listed (memory) fields until it fits."""
    while True:
        s = json.dumps(out, ensure_ascii=False, separators=(",", ":"))
        if len(s) <= RESP_LIMIT:
            return s
        over = len(s) - RESP_LIMIT + 50
        for k in trim_keys:
            path = k.split(".")
            o = out
            for p in path[:-1]:
                o = o.get(p) or {}
            v = o.get(path[-1])
            if isinstance(v, str) and len(v) > 200:
                cut = min(over, len(v) - 200)
                o[path[-1]] = v[: len(v) - cut] + "…"
                over -= cut
            if over <= 0:
                break
        else:
            if over > 0:
                return s  # cannot trim further; still return full essentials


def _cut_at(text: str, size: int) -> int:
    """Best cut position <= size on a cube/paragraph/sentence/word boundary (never mid-word)."""
    if len(text) <= size:
        return len(text)
    win = text[:size]
    for sep in ("\n\n", "\n", ". ", "! ", "? ", "; ", ", ", " "):
        k = win.rfind(sep)
        if k >= size * 0.5:
            return k + len(sep)
    k = win.rfind(" ")
    return k + 1 if k > 0 else size


def _chunks(text: str, size: int) -> list:
    out, t = [], text or ""
    while t:
        k = _cut_at(t, size)
        out.append(t[:k]); t = t[k:]
    return out or [""]


def _trim_words(text: str, n: int) -> str:
    """Shorten at a sentence/word boundary; marks the cut explicitly (no silent mid-word cut)."""
    text = text or ""
    if len(text) <= n:
        return text
    return text[:_cut_at(text, n)].rstrip() + " [cut]"
