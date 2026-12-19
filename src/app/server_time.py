"""Stamp server_time onto a JSON object. Used by the HTTP middleware."""


def stamp_body(data, stamp):
    """Return data with server_time set when the body is an object and has none."""
    if isinstance(data, dict) and "server_time" not in data:
        out = dict(data)
        out["server_time"] = stamp
        return out
    return data
