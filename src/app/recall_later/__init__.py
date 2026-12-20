"""Delayed recall ('вспомнилось позже' / deep_search).

POST /memory/recall_later {user_id, query} queues a background job:
  cheap LLM agent on the server runs 5–30 lens/search/focus steps,
  writes a report WITH sources (ids, dates, notes), stores it,
  delivers once later in /memory as 'remembered' (after recall_later_delay),
  and is always available via GET /memory/recall_later/{job_id}.

Trigger: agent requests deep_search, or fast /search returns no_confident_match.

Config: recall_later_enabled, recall_later_tokens (400), recall_later_delay (3),
recall_later_model (falls back to llm_model), recall_later_max_cost_rub (3.0),
recall_later_max_steps (15, clamped 5..30), recall_later_min_steps (5),
recall_later_format ('substrate' default: report = ranked evidence events with verbatim
text, ids, dates, neighbour turns, why/missing notes, no answer; 'answer' = legacy _run_answer),
recall_later_plan / recall_later_q2s_seed / recall_later_agent_steps (6) / recall_later_min_agent_steps (1) /
recall_later_evidence_k (8) / recall_later_context_radius (1) for substrate mode,
recall_later_reasoning ('retry' default: on empty LLM content retry once with
reasoning disabled; 'off': always disable reasoning; 'legacy': no handling).
"""
import sys
import types

import json, re, secrets, threading, time
from app import shelves as _sh
from app.memory_v2 import clip, config, est_tokens, mask_text, norm_date

from . import store as _store
from . import answer as _answer
from . import substrate as _substrate
from . import queue as _queue

_parts = (_store, _answer, _substrate, _queue)


class _RecallLaterModule(types.ModuleType):
    """A patch of app.recall_later.NAME also lands in the part that already has that name."""

    def __setattr__(self, name, value):
        super().__setattr__(name, value)
        if name.startswith("__"):
            return
        parts = globals().get("_parts")
        if not parts:
            return
        if any(name in mod.__dict__ for mod in parts):
            for mod in parts:
                mod.__dict__[name] = value


sys.modules[__name__].__class__ = _RecallLaterModule
_pkg = sys.modules[__name__]
for _alias in (
    "_store", "_answer", "_substrate", "_queue",
    "store", "answer", "substrate", "queue",
):
    _pkg.__dict__.pop(_alias, None)

_vals = {}
for _mod in _parts:
    for _key, _val in vars(_mod).items():
        if _key.startswith("__"):
            continue
        _vals[_key] = _val
for _key, _val in _vals.items():
    _pkg.__dict__[_key] = _val
    for _mod in _parts:
        _mod.__dict__[_key] = _val
for _mod in _parts:
    for _val in vars(_mod).values():
        if isinstance(_val, types.FunctionType) and _val.__globals__ is _mod.__dict__:
            _val.__module__ = __name__
