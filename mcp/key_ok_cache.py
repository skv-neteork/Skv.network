"""Positive-only cache for the MCP path-key check.

A 401 or 403 is not stored. The next request asks the API again, so a key
that was just rotated is accepted on the following call.
"""
import time

TTL_S = 60
KEY_OK_CACHE = {}


def cached_ok(key, now=None):
    now = time.time() if now is None else now
    hit = KEY_OK_CACHE.get(key)
    if hit and hit[0] is True and (now - hit[1]) < TTL_S:
        return True
    return False


def remember_ok(key, now=None):
    now = time.time() if now is None else now
    KEY_OK_CACHE[key] = (True, now)


def check_key(key, probe):
    """probe() is True, False, or None when the API did not answer.

    None fails open and is not cached. False is not cached. True is cached
    for TTL_S seconds.
    """
    if cached_ok(key):
        return True
    result = probe()
    if result is None:
        return True
    if result:
        remember_ok(key)
        return True
    return False
