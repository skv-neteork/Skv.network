"""JSON sizing helpers. Bodies moved unchanged from mcp_skv.py."""
from __future__ import annotations

import json
from typing import Any

L1_L2_MIN_CAP = 240
_L1_L2_KEYS = frozenset({
    "l1", "l2", "recent_l1", "recent_l2",
    "l1_draft", "l2_draft", "l1_summary", "l2_summary", "l1_map", "l2_map",
})


def _is_l1_l2_text(text: str) -> bool:
    s = (text or "").lstrip().lower()
    return s.startswith(("[l1]", "[l2]", "l1 [ev:", "l2 [ev:", "l1:", "l2:", "l1 ", "l2 "))


def _is_l1_l2_dict(d: dict) -> bool:
    for fld in ("layer", "topic", "kind"):
        if str(d.get(fld) or "").strip().lower() in ("l1", "l2"):
            return True
    for fld in ("fact", "summary", "text", "content"):
        v = d.get(fld)
        if isinstance(v, str) and _is_l1_l2_text(v):
            return True
    return False


def _shrink(o: Any, cap: int, _protect_l1_l2: bool = False) -> Any:
    # Author-cube CORE on a cube reminder is once per episode and must survive the duty cap.
    # L1/L2 summary texts never shrink below L1_L2_MIN_CAP (240 chars); other verbose fields shrink first.
    if isinstance(o, str):
        eff_cap = max(int(cap), L1_L2_MIN_CAP) if (_protect_l1_l2 or _is_l1_l2_text(o)) else int(cap)
        if "AUTHOR CUBE CORE (" in o or len(o) <= eff_cap:
            return o
        return o[:eff_cap] + "…(trimmed)"
    if isinstance(o, list):
        return [_shrink(x, cap, _protect_l1_l2=_protect_l1_l2) for x in o]
    if isinstance(o, dict):
        in_l12 = _protect_l1_l2 or _is_l1_l2_dict(o)
        return {
            k: _shrink(v, cap, _protect_l1_l2=(in_l12 or str(k).lower() in _L1_L2_KEYS))
            for k, v in o.items()
        }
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


_KEEP_KEYS = frozenset({
    "seal", "ok", "error", "status", "verdict", "mode", "turn_mode",
    "duty", "duties", "duty_now", "event_id", "saved", "updated",
    "next_step", "hint", "_trimmed", "_dropped_keys",
})


def _hard_shrink(o: Any, cap: int) -> Any:
    """Last-resort string shrink (ignores L1_L2_MIN_CAP) to guarantee valid JSON <= limit."""
    if isinstance(o, str):
        if len(o) <= cap:
            return o
        return o[: max(1, cap - 1)] + "…"
    if isinstance(o, list):
        return [_hard_shrink(x, cap) for x in o]
    if isinstance(o, dict):
        return {k: _hard_shrink(v, cap) for k, v in o.items()}
    return o


def _fit_valid_json(obj: Any, limit: int, seal_first=None) -> str:
    """Always returns valid JSON <= limit (or minimal valid JSON envelope if limit is tiny)."""
    def _ser(x):
        if seal_first is not None and isinstance(x, dict):
            x = seal_first(x)
        return json.dumps(x, ensure_ascii=False, separators=(",", ":"))

    if isinstance(obj, dict):
        work = dict(obj)
        dropped: list[str] = []
        # 1. Drop heaviest non-essential top-level keys first.
        droppable = [k for k in work.keys() if k not in _KEEP_KEYS]
        droppable.sort(key=lambda k: len(json.dumps(work[k], ensure_ascii=False, separators=(",", ":"))), reverse=True)
        for k in droppable:
            work.pop(k, None)
            dropped.append(k)
            work["_trimmed"] = True
            work["_dropped_keys"] = dropped
            s = _ser(work)
            if len(s) <= limit:
                return s
        # 2. Trim any remaining large list values from the tail.
        for k, v in list(work.items()):
            if isinstance(v, list) and len(v) > 1 and k != "_dropped_keys":
                lo, hi = 0, len(v)
                while lo < hi:
                    mid = (lo + hi + 1) // 2
                    work[k] = v[:mid]
                    if len(_ser(work)) <= limit:
                        lo = mid
                    else:
                        hi = mid - 1
                work[k] = v[:lo]
                work["_trimmed"] = True
                s = _ser(work)
                if len(s) <= limit:
                    return s
        # 3. Last-resort string shrink ignoring L1_L2_MIN_CAP.
        for cap in (60, 30, 16, 8):
            work = _hard_shrink(work, cap)
            s = _ser(work)
            if len(s) <= limit:
                return s
        # 4. Minimal valid JSON envelope preserving seal if present.
        env: dict[str, Any] = {}
        if "seal" in obj:
            env["seal"] = obj["seal"]
        env["_trimmed"] = True
        env["hint"] = "narrow with status/project/query filters"
        return _ser(env)
    return _ser({"_trimmed": True, "hint": "narrow with status/project/query filters"})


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
        return _fit_valid_json(obj, limit, seal_first=seal_first)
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
