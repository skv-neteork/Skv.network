"""SKV v7 API router (assembler).
The v7 code is split by domain; this file glues the parts back into one router with the same routes, in the same order:
  v7_core.py     shared imports, state (memory buffer, caches), request models and helpers
  v7_memory.py   memory: /memory, /remember, events, shelves, search, recall, forget, calendar
  v7_cubes.py    experience cubes, votes, court, help/solutions, projects, feedback, skills
  v7_guards.py   constitution, Second Look, Guard 2 download, agent prompt / OpenAPI
  v7_import.py   chat import
  v7_agent.py    site chat, agent run/step/pack/start, owner shell
  v7_account.py  profile, keys, auth
Vault (vault_router.py) and system-file permissions (sysperm_router.py) are separate routers.
Parts import v7_core themselves. The two names v7_agent calls from v7_memory are imported there.
This module re-exports the combined namespace for existing callers, and setting an attribute on this
module (tests patch e.g. SHARED_DB) is passed on to the parts that use it."""
import gc as _gc
import importlib as _il
import json as _json
import os as _os
import sys as _sys
import types as _types

_PART_NAMES = ("v7_core", "v7_memory", "v7_cubes", "v7_guards", "v7_import", "v7_agent", "v7_account")
_parts = [_il.import_module("app.routers." + _n) for _n in _PART_NAMES]

_merged = {}
for _m in _parts:
    _merged.update({_k: _v for _k, _v in vars(_m).items() if not _k.startswith("__")})
globals().update(_merged)

# Moved v7_memory pieces read SHARED_DB and the other patched names from their own
# module dict. Append them so _V7Module.__setattr__ updates those dicts too.
# After the merge, so their copy of the v7_core namespace does not cover later parts.
for _n in (
    "app.routers.v7.memory_guardian_l1",
    "app.routers.v7.memory_remember",
    "app.routers.v7.memory_search_ep",
    "app.routers.v7.memory_events",
):
    _mod = _il.import_module(_n)
    if _mod not in _parts:
        _parts.append(_mod)

# Names moved into app.routers.v7 stay importable from this facade.
# Bind them after the parts load so startup order is unchanged.
# _V7Module.__setattr__ below is unchanged.
from app.routers.v7.buffer import GLOBAL_MEMORY_BUFFER
from app.routers.v7.memory_map import build_memory_map
from app.routers.v7.forget import (
    FORGET_TTL_S, FORGET_RETENTION_S, FORGET_PURGE_INTERVAL_S, FORGET_WARNING,
    _forget_db, _l1_archive_table, _forget_l1, _restore_l1, _purge_at,
    purge_forgotten, purge_forgotten_all, _purge_loop, _forget_apply,
    _DEEP_JOBS, _DEEP_LOCK, _DEEP_TTL_S, _ts_key, _deep_scan,
)
from app.routers.v7.models import (
    SearchRequest, ChatRequest, FeedbackRequest, MemoryRequest,
    SearchResultItem, SearchResponse, ExperienceCreateRequest, EventWriteRequest,
    RegisterRequest, LoginRequest, ConfirmRequest, VoteRequest,
    SummarizeRequest, MapUpdateRequest, BatchFlushRequest,
    MemorySettingsRequest, MemoryLensRequest, MemoryProfileRequest,
    RememberRequest, ForgetPreviewRequest, ForgetConfirmRequest,
    ShelfIngestRequest, ShelfRenameRequest, DigRequest,
    TechnicalRequest, CalendarRequest, CubeLinkRequest, AgentRunRequest,
    SecondLookRequest, FeedbackIn, DeleteAccountRequest, DeepRecallRequest,
    HelpCreateRequest, HelpAnswerRequest, HelpVerifyRequest,
    SolutionConfirmRequest, ProjectCreateRequest, ProjectNodeRequest,
    ProjectNodeStatusRequest, ProjectMemberRequest, ProjectHelpRequest,
    CourtVerdictRequest,
)
from app.routers.v7.memory_guardian_l1 import _guardian_l1_memory_impl
from app.routers.v7.memory_remember import (
    _REM_IDEM, _REM_IDEM_TTL, _fallback_mask, remember, remember_route,
)
from app.routers.v7.memory_search_ep import _search_endpoint_impl, search_by_date
from app.routers.v7.memory_events import (
    get_event_detail, shelf_ingest, shelf_rename, list_shelves, add_calendar, list_calendar,
)

# keep the original route order (matters for overlapping paths)
try:
    with open(_os.path.join(_os.path.dirname(__file__), "v7_route_order.json")) as _f:
        _ref = _json.load(_f)
    def _keys(items):
        seen, out = {}, []
        for it in items:
            k = (it[0], tuple(it[1]), it[2])
            seen[k] = seen.get(k, 0) + 1
            out.append(k + (seen[k],))
        return out
    _order = {k: i for i, k in enumerate(_keys(_ref))}
    _cur = _keys([(r.path, sorted(getattr(r, "methods", None) or []), r.name) for r in router.routes])
    _pairs = sorted(zip(_cur, router.routes), key=lambda kr: _order.get(kr[0], 10 ** 6))
    router.routes[:] = [r for _, r in _pairs]
except FileNotFoundError:
    pass


class _V7Module(_types.ModuleType):
    def __setattr__(self, key, value):
        super().__setattr__(key, value)
        for _p in _parts:
            if key in _p.__dict__:
                _p.__dict__[key] = value


_self = _sys.modules.get(__name__)
if _self is None or getattr(_self, "__dict__", None) is not globals():
    _self = next((o for o in _gc.get_referrers(globals()) if isinstance(o, _types.ModuleType) and o.__dict__ is globals()), None)
if _self is not None:
    _self.__class__ = _V7Module
