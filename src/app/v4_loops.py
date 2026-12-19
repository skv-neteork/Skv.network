"""Background v4 cycles started from the API lifespan.

Off unless SKV_V4_LOOPS_ENABLED=1. Live v7/v8 turn does not call these loops.
"""
import os

LOOP_NAMES = ("neuro_loop", "consolidation_cycle", "session_evolver", "sleep_cycle")


def enabled():
    return os.environ.get("SKV_V4_LOOPS_ENABLED", "0").strip() == "1"


def loops_to_start():
    if not enabled():
        return ()
    return LOOP_NAMES
