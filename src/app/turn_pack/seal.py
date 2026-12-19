"""Seal, skip-refs, and direct-keep helpers. Bodies moved unchanged from turn_pack.py."""
from __future__ import annotations


def _pull_core():
    from . import core as _core
    g = globals()
    for key, val in vars(_core).items():
        if key.startswith("__"):
            continue
        g[key] = val


_pull_core()
del _pull_core

def system_skip_refs(recap):
    """Client refs marked skip=system are not chat messages (voice-call end and the like)."""
    nums = []
    items = []
    if isinstance(recap, dict):
        items = [recap]
    elif isinstance(recap, list):
        items = [x for x in recap if isinstance(x, dict)]
    elif isinstance(recap, str) and recap.strip().startswith(("{", "[")):
        try:
            parsed = json.loads(recap)
        except Exception:
            parsed = None
        if isinstance(parsed, dict):
            items = [parsed]
        elif isinstance(parsed, list):
            items = [x for x in parsed if isinstance(x, dict)]
    for x in items:
        if str(x.get("skip") or "").strip().lower() != "system":
            continue
        ref = str(x.get("ref") or "")
        m = _REF.search(ref) or re.fullmatch(r"\s*(\d{1,7})\s*", ref)
        if m:
            nums.append(int(m.group(1)))
    return nums


def judge_keep_direct(evidence, query, missing=""):
    """A direct overlap in the top 5 stays selected even if the model says there is no event."""
    try:
        from app.turn_context import on_topic
    except Exception:
        return evidence, missing
    changed = False
    for item in list(evidence or [])[:5]:
        if not isinstance(item, dict) or item.get("selected"):
            continue
        if on_topic(query or "", item.get("text") or ""):
            item["selected"] = True
            item["why"] = "direct match"
            changed = True
    if changed and re.search(r"нет события|no event", str(missing or ""), re.I):
        missing = ""
    return evidence, missing


def seal_first(obj):
    """Compact turn JSON keeps seal as the first key. Other objects stay as they are."""
    if not isinstance(obj, dict) or obj.get("compact") is not True or "seal" not in obj:
        return obj
    if next(iter(obj), None) == "seal":
        return obj
    return {"seal": obj.get("seal"), **{k: v for k, v in obj.items() if k != "seal"}}


