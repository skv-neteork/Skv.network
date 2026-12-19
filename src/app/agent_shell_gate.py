"""Gate for POST /agent/shell. Stdlib only, so tests do not load the API stack."""
import os


class ShellDenied(Exception):
    def __init__(self, status, detail):
        self.status = int(status)
        self.detail = detail
        super().__init__(detail)


def enabled():
    return os.environ.get("SKV_SHELL_ENABLED", "") == "1"


def header_token(authorization, x_api_key):
    token = ""
    if authorization and str(authorization).lower().startswith("bearer "):
        token = str(authorization)[7:].strip()
    if not token and x_api_key:
        token = str(x_api_key).strip()
    return token


def owners():
    return {u.strip().lower() for u in os.environ.get("SKV_SHELL_OWNERS", "").split(",") if u.strip()}


def check(data, authorization=None, x_api_key=None):
    """Raise ShellDenied before any command runs. Body token is ignored."""
    if not enabled():
        raise ShellDenied(403, "Shell is disabled")
    if not header_token(authorization, x_api_key):
        raise ShellDenied(401, "Token required")
    if not isinstance(data, dict):
        data = {}
    return data.get("cmd", "")
