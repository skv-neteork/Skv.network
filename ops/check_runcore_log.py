"""Fail the deploy gate when runcore grows a new failure.

The five names below already failed on the 2026-12-11 host run. A module
outside that list must print OK. A known name may still fail.
"""
import sys
from pathlib import Path

KNOWN_FAIL = {
    "test_rest_turn_watch",
    "test_memory_v2",
    "test_t73v2",
    "test_t85_chain",
    "test_cube_reminder_core",
}


def evaluate(text, modules):
    if "ALLDONE" not in text:
        return ["runcore log has no ALLDONE"]
    lines = {ln.split(" :: ", 1)[0].strip(): ln for ln in text.splitlines() if " :: " in ln}
    errors = []
    for name in modules:
        line = lines.get(name)
        if line is None:
            errors.append("missing module %s" % name)
            continue
        ok = " OK" in line and "FAILED" not in line
        if not ok and name not in KNOWN_FAIL:
            errors.append("new failure %s" % line.strip()[:240])
    return errors


def main(argv):
    if len(argv) != 2:
        print("usage: check_runcore_log.py LOG", file=sys.stderr)
        return 2
    log = Path(argv[1]).read_text(encoding="utf-8", errors="replace")
    mods_path = Path("/root/gb35/core_mods.txt")
    modules = mods_path.read_text(encoding="utf-8").split()
    errors = evaluate(log, modules)
    if errors:
        for err in errors:
            print(err, file=sys.stderr)
        return 1
    print("runcore gate ok")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
