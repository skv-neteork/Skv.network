"""T84 turn pack: fact diet, date window, duty close-lines, desk, next_step.

Pure helpers plus a small sidecar (ids and hashes only). finish() never raises.
The live constitution and the live profile are not written here.
"""
from __future__ import annotations

import sys
import types

from . import core as _core
from . import window as _window
from . import facts as _facts
from . import steps as _steps
from . import l1 as _l1
from . import seal as _seal

_parts = (_core, _window, _facts, _steps, _l1, _seal)


class _TurnPackModule(types.ModuleType):
    """Writes to the package also land in every part that already has the name.

    Tests and callers patch `app.turn_pack.NAME`. Moved functions look that
    name up in the module where they were defined, so the assignment has to
    follow them.
    """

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


sys.modules[__name__].__class__ = _TurnPackModule
_pkg = sys.modules[__name__]
for _alias in (
    "_core", "_window", "_facts", "_steps", "_l1", "_seal",
    "core", "window", "facts", "steps", "l1", "seal",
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
