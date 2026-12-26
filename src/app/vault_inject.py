"""Server-side secret inject. The agent never sees the value."""
import base64
import ipaddress
import socket
import urllib.parse
import urllib.request
from urllib.parse import urlparse

from app import vault

ALLOWED = {"GET", "POST", "PUT", "PATCH", "DELETE"}
MAX_BODY = 8000
BLOCK = {
    "169.254.169.254", "metadata.google.internal", "fd00:ec2::254",
}


def _private(host):
    if not host or host.lower() in BLOCK:
        return True
    try:
        infos = socket.getaddrinfo(host, None)
    except Exception:
        return True
    for info in infos:
        ip = info[4][0]
        try:
            addr = ipaddress.ip_address(ip)
        except ValueError:
            return True
        if addr.is_private or addr.is_loopback or addr.is_link_local or addr.is_reserved or addr.is_multicast:
            return True
    return False


class DomainNotAllowed(Exception):
    pass


class _SafeRedirect(urllib.request.HTTPRedirectHandler):
    """Redirects must stay https:443 on a public host (no SSRF via 30x) and inside the secret's allowed domains
    (urllib forwards headers such as Authorization on redirect)."""
    allowed = None

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        p = urlparse(newurl)
        if p.scheme != "https" or not p.hostname or p.port not in (None, 443) or _private(p.hostname):
            raise urllib.error.HTTPError(newurl, code, "redirect blocked", headers, fp)
        if self.allowed is not None and not vault.host_allowed(p.hostname, self.allowed):
            raise urllib.error.HTTPError(newurl, code, "redirect to a host outside allowed_domains blocked", headers, fp)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _sub(text, name, secret):
    if not text:
        return ""
    out = text.replace("[vault:%s]" % name, secret).replace("{{vault:%s}}" % name, secret)
    b64_tok = "[vault_b64:%s]" % name
    if b64_tok in out:
        out = out.replace(b64_tok, base64.b64encode(secret.encode()).decode())
    return out


def _scrub(text, secret, name):
    if not text or not secret:
        return text or ""
    ref = "[vault:%s]" % name
    out = text.replace(secret, ref)
    out = out.replace(urllib.parse.quote(secret, safe=""), ref)
    out = out.replace(base64.b64encode(secret.encode()).decode(), ref)
    if ":" in secret:
        pwd = secret.split(":", 1)[1]
        if len(pwd) >= 4:
            out = out.replace(pwd, ref)
    return out


def inject(user_id, name, purpose, method, url, body="", headers=None, ip=""):
    name = vault.check_name(name)
    purpose = (purpose or "").strip()
    if not purpose:
        raise ValueError("purpose required")
    if len(purpose) > 200:
        raise ValueError("purpose too long")
    method = (method or "GET").upper()
    if method not in ALLOWED:
        raise ValueError("method must be GET POST PUT PATCH DELETE")
    parsed = urlparse(url or "")
    if parsed.scheme != "https" or not parsed.hostname:
        raise ValueError("https url required")
    if parsed.port not in (None, 443):
        raise ValueError("port 443 only")
    c = vault._db()
    try:
        secret = vault._get(c, user_id, name)
        if secret is None:
            vault.log(user_id, name, "inject", purpose, ip, False, c)
            c.commit()
            return {"status": "fail", "reason": "no such secret"}
        allowed = vault.allowed_domains(c, user_id, name)
        host = parsed.hostname.lower().rstrip(".")
        if not vault.host_allowed(host, allowed):
            vault.log(user_id, name, "inject_denied", purpose, ip, False, c, host=host)
            c.commit()
            if not allowed:
                raise DomainNotAllowed(
                    "Secret '%s' has no allowed domains, so inject is denied. The owner sets them in the profile "
                    "(Vault -> allowed domains) or with POST /api/v7/vault/%s/domains {\"domains\": [\"%s\"]} "
                    "using the profile session key." % (name, name, host))
            raise DomainNotAllowed("Host %s is not in the allowed domains of secret '%s' (%s). Only the owner can change them."
                                   % (host, name, ", ".join(allowed)))
        if _private(parsed.hostname):
            raise ValueError("host blocked")
        vault.log(user_id, name, "inject_intent", purpose, ip, True, c, host=host)
        c.commit()
    finally:
        c.close()
    url2 = _sub(url, name, secret)
    body2 = _sub(body or "", name, secret)
    hdrs = {"User-Agent": "skv-vault-inject"}
    for k, v in (headers or {}).items():
        if str(k).lower() in ("host", "content-length"):
            continue
        hdrs[str(k)] = _sub(str(v), name, secret)
    data = body2.encode() if method != "GET" and body2 else None
    req = urllib.request.Request(url2, data=data, headers=hdrs, method=method)
    _redir = _SafeRedirect()
    _redir.allowed = allowed
    opener = urllib.request.build_opener(urllib.request.HTTPSHandler, _redir)
    try:
        with opener.open(req, timeout=20) as resp:
            raw = resp.read(MAX_BODY + 1)
            code = resp.status
    except Exception as e:
        msg = _scrub(str(e)[:300], secret, name)
        c = vault._db()
        try:
            vault.log(user_id, name, "inject_fail", purpose, ip, False, c)
            c.commit()
        finally:
            c.close()
        return {"status": "fail", "reason": msg}
    text = raw[:MAX_BODY].decode("utf-8", "replace")
    c = vault._db()
    try:
        vault.log(user_id, name, "inject_ok", purpose, ip, True, c, host=host)
        c.execute("UPDATE vault_secrets SET last_used_at=CURRENT_TIMESTAMP, use_count=use_count+1 WHERE user_id=? AND name=?", (user_id, name))
        c.commit()
    finally:
        c.close()
    return {"status": "ok", "code": code, "body": _scrub(text, secret, name), "truncated": len(raw) > MAX_BODY}


def inject_connection(user_id, chain_id, conn_id, purpose, path="", method="", body="", headers=None, ip=""):
    """T179: Call a registered service_connection by conn_id with automatic auth injection and pinned host check."""
    from app import connections as _conn
    row = _conn.get_connection(user_id, chain_id, conn_id)
    if not row:
        raise KeyError(f"Connection '{conn_id}' not found on this memory line")
    if row["status"] != "active":
        raise ValueError(f"Connection '{conn_id}' is {row['status']} (complete setup or re-enable first)")

    if row["protocol"] == "telegram":
        from app import telegram_worker
        return telegram_worker.dispatch_connection_call(
            user_id,
            chain_id,
            conn_id,
            purpose,
            path=path,
            method=method,
            body=body,
            headers=headers,
            ip=ip,
        )

    base = row["base_url"].rstrip("/")
    rel = (path or "").strip()
    if "://" in rel or rel.startswith("//") or rel.startswith("@"):
        raise DomainNotAllowed("path must be a relative path on the pinned host, not a full URL or host override")
    if rel and not rel.startswith("/") and not rel.startswith("?"):
        rel = "/" + rel
    full_url = base + rel
    parsed = urlparse(full_url)
    if parsed.scheme != "https" or not parsed.hostname or parsed.port not in (None, 443):
        raise ValueError("Resolved connection URL must be https:443")
    if parsed.hostname.lower().rstrip(".") != row["host"]:
        raise DomainNotAllowed(f"Resolved host '{parsed.hostname}' does not match pinned connection host '{row['host']}'")

    eff_method = (method or ("POST" if row["protocol"] == "mcp" else "GET")).upper()
    hdrs = dict(headers or {})
    if row["protocol"] == "mcp":
        if not any(k.lower() == "content-type" for k in hdrs):
            hdrs["Content-Type"] = "application/json"

    atype = row["auth_type"]
    afield = row.get("auth_field") or ""
    vref = row.get("vault_ref") or ""
    vname = vref[len("[vault:"):-1] if vref.startswith("[vault:") and vref.endswith("]") else ""

    if atype == "none":
        # Unauthenticated HTTPS call (still enforces SSRF private-IP & https:443 check)
        if _private(parsed.hostname):
            raise ValueError("host blocked")
        req_hdrs = {"User-Agent": "skv-vault-inject"}
        for k, v in hdrs.items():
            if str(k).lower() not in ("host", "content-length"):
                req_hdrs[str(k)] = str(v)
        data = (body or "").encode() if eff_method != "GET" and body else None
        req = urllib.request.Request(full_url, data=data, headers=req_hdrs, method=eff_method)
        _redir = _SafeRedirect()
        _redir.allowed = [row["host"]]
        opener = urllib.request.build_opener(urllib.request.HTTPSHandler, _redir)
        try:
            with opener.open(req, timeout=20) as resp:
                raw = resp.read(MAX_BODY + 1)
                code = resp.status
        except Exception as e:
            return {"status": "fail", "reason": str(e)[:300]}
        text = raw[:MAX_BODY].decode("utf-8", "replace")
        return {"status": "ok", "code": code, "body": text, "truncated": len(raw) > MAX_BODY}

    if not vname:
        raise ValueError(f"Connection '{conn_id}' has no vault_ref configured")

    if atype in ("bearer", "oauth"):
        hdrs[afield or "Authorization"] = f"Bearer [vault:{vname}]"
    elif atype == "api_key_header":
        hdrs[afield or "X-API-Key"] = f"[vault:{vname}]"
    elif atype == "basic":
        hdrs[afield or "Authorization"] = f"Basic [vault_b64:{vname}]"
    elif atype == "api_key_query":
        qkey = afield or "api_key"
        sep = "&" if "?" in full_url else "?"
        full_url = f"{full_url}{sep}{urllib.parse.quote(qkey, safe='')}=[vault:{vname}]"

    return inject(user_id, vname, purpose, eff_method, full_url, body=body or "", headers=hdrs, ip=ip)
