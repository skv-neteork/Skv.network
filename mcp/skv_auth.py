"""Agent token for one MCP call.

The HTTP header wins over the tool argument. stdio keeps the environment value.
Nothing here prints the token.
"""
import contextvars
import inspect
import os

agent_token_var: contextvars.ContextVar[str] = contextvars.ContextVar("skv_agent_token", default="")


def header_agent_token() -> str:
    """Agent key for this call. HTTP header wins; stdio uses SKV_AGENT_TOKEN."""
    hdr = (agent_token_var.get() or "").strip()
    if hdr:
        return hdr
    return (os.environ.get("SKV_AGENT_TOKEN") or "").strip()


def fn_takes_agent_token(fn) -> bool:
    try:
        return "agent_token" in inspect.signature(fn).parameters
    except (TypeError, ValueError):
        return False


def bind_agent_token(kw: dict) -> dict:
    """Header wins. No header: the tool argument is unchanged."""
    hdr = header_agent_token()
    if not hdr or kw.get("agent_token") == hdr:
        return kw
    out = dict(kw)
    out["agent_token"] = hdr
    return out


def redact_agent_token(text):
    """Drop the connection agent key from text that leaves the process."""
    token = header_agent_token()
    if not isinstance(text, str) or len(token) < 16 or token not in text:
        return text
    return text.replace(token, "[SECRET]")


def scrub_exc_agent_token(exc: BaseException) -> None:
    token = header_agent_token()
    if len(token) < 16:
        return
    args = []
    changed = False
    for item in exc.args:
        if isinstance(item, str) and token in item:
            args.append(item.replace(token, "[SECRET]"))
            changed = True
        else:
            args.append(item)
    if changed:
        exc.args = tuple(args)
