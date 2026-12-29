"""Request checks that keep a local Glowfin server usable only by its owner.

A server on ``localhost`` is still reachable from every web page the user visits: a page can
``fetch`` it, submit forms to it, or rebind its own domain to ``127.0.0.1`` (DNS rebinding).
:class:`AccessGuard` closes those doors without getting in the way of the bundled web app:

* **Host allowlist.** Only ``localhost``-style names, the address the server was bound to and
  configured ``[server] allowed_hosts`` are accepted, which defeats DNS rebinding.
* **Cross-site requests to ``/api`` are refused.** A request whose ``Origin`` is neither the
  server's own origin nor a configured one, or that the browser labels ``Sec-Fetch-Site:
  cross-site``, is rejected before it can index, delete or spend LLM tokens.
* **Optional API token.** With ``GLOWFIN_API_TOKEN`` set (recommended whenever the server listens
  on a network interface), ``/api`` requires ``Authorization: Bearer <token>`` or the
  ``glowfin_token`` cookie, which the browser receives by opening ``/?token=<token>`` once or
  by sending the token to ``POST /api/session`` (the web app asks for it when it gets a 401).
"""

from __future__ import annotations

import asyncio
import hmac
import ipaddress
import json
import re
from http.cookies import CookieError, SimpleCookie
from typing import TYPE_CHECKING
from urllib.parse import parse_qs, unquote, urlencode

from starlette.datastructures import Headers
from starlette.responses import JSONResponse, PlainTextResponse, RedirectResponse, Response

if TYPE_CHECKING:
    from starlette.types import ASGIApp, Receive, Scope, Send

LOOPBACK_HOSTS = frozenset({"localhost", "127.0.0.1", "::1"})
# The Vite dev server (scripts/dev.sh) proxies /api from these origins.
DEV_ORIGINS = frozenset({"http://localhost:5173", "http://127.0.0.1:5173"})
TOKEN_COOKIE = "glowfin_token"
SESSION_PATH = "/api/session"
# How long the browser keeps the token cookie, so it isn't asked for again every time it starts.
TOKEN_COOKIE_MAX_AGE = 30 * 24 * 3600

# Clone sources the API accepts. Anything else (file://, ext::, a leading "-") could make git
# read local files or run commands, so it is refused before git ever sees it.
_CLONE_URL = re.compile(r"^(?:https://|ssh://(?:[\w.-]+@)?|git@)[\w.-]+(?::\d+)?[:/][\w./~+-]+$")


def is_loopback(host: str) -> bool:
    """``True`` for ``localhost`` and loopback IP literals (127.0.0.0/8, ::1).

    Host *names* that merely start with "127." (``127.attacker.example``) are not loopback:
    they can be pointed at 127.0.0.1 by an attacker, which is exactly DNS rebinding.
    """
    name = host.strip().strip("[]").lower()
    if name == "localhost":
        return True
    try:
        return ipaddress.ip_address(name).is_loopback
    except ValueError:
        return False


def _same_secret(supplied: str, expected: str) -> bool:
    """Constant-time comparison that also accepts non-ASCII input (as bytes)."""
    return hmac.compare_digest(supplied.encode("utf-8"), expected.encode("utf-8"))


def is_safe_clone_url(url: str) -> bool:
    """Accept https, ssh and ``git@host:path`` URLs only."""
    return bool(_CLONE_URL.match(url.strip())) and ".." not in url


def _hostname(host_header: str) -> str:
    """``localhost:8000`` → ``localhost``; ``[::1]:8000`` → ``::1``."""
    host = host_header.strip().lower()
    if host.startswith("["):
        return host[1 : host.find("]")] if "]" in host else host
    return host.rsplit(":", 1)[0] if host.count(":") == 1 else host


class AccessGuard:
    """ASGI middleware enforcing the checks described in the module docstring.

    Args:
        app: The wrapped ASGI app.
        extra_hosts: Additional accepted ``Host`` names (``[server] allowed_hosts``).
        extra_origins: Additional browser origins allowed to call ``/api``.
        token: API token to require on ``/api``; ``None`` disables token checks.
    """

    def __init__(
        self,
        app: ASGIApp,
        *,
        extra_hosts: frozenset[str] = frozenset(),
        extra_origins: frozenset[str] = frozenset(),
        token: str | None = None,
    ) -> None:
        self.app = app
        self.hosts = LOOPBACK_HOSTS | {h.lower() for h in extra_hosts}
        self.origins = DEV_ORIGINS | {o.rstrip("/").lower() for o in extra_origins}
        self.token = token or None

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] not in ("http", "websocket"):
            await self.app(scope, receive, send)
            return
        headers = Headers(scope=scope)
        host_header = headers.get("host", "")
        if not self._host_allowed(_hostname(host_header)):
            response = PlainTextResponse(
                "Glowfin: unexpected Host header. Open the app via http://localhost, add the "
                "host name to [server] allowed_hosts, or set GLOWFIN_API_TOKEN.",
                status_code=400,
            )
            await response(scope, receive, send)
            return

        path: str = scope.get("path", "")
        if path == SESSION_PATH and scope.get("method") == "POST":
            reason = self._reject_api(headers, host_header, need_token=False)
            if reason is not None:
                status, message = reason
                await JSONResponse({"detail": message}, status_code=status)(scope, receive, send)
                return
            await (await self._session(scope, receive))(scope, receive, send)
            return
        if path.startswith("/api/") or path == "/api":
            reason = self._reject_api(headers, host_header)
            if reason is not None:
                status, message = reason
                await JSONResponse({"detail": message}, status_code=status)(scope, receive, send)
                return
        elif self.token is not None:
            redirect = self._token_login(scope)
            if redirect is not None:
                await redirect(scope, receive, send)
                return
        await self.app(scope, receive, send)

    def _host_allowed(self, hostname: str) -> bool:
        # With a token, a rebinding attacker still can't authenticate, so any Host is fine
        # (this is what lets a token-protected server answer on its LAN address).
        return self.token is not None or hostname in self.hosts or is_loopback(hostname)

    def _reject_api(
        self, headers: Headers, host_header: str, *, need_token: bool = True
    ) -> tuple[int, str] | None:
        origin = (headers.get("origin") or "").rstrip("/").lower()
        own_origins = {f"{scheme}://{host_header.lower()}" for scheme in ("http", "https")}
        if origin and origin not in own_origins and origin not in self.origins:
            return 403, "Cross-origin requests to the Glowfin API are not allowed."
        if headers.get("sec-fetch-site") == "cross-site":
            return 403, "Cross-site requests to the Glowfin API are not allowed."
        if need_token and self.token is not None and not self._has_token(headers):
            return 401, "This Glowfin server requires an API token."
        return None

    def _has_token(self, headers: Headers) -> bool:
        assert self.token is not None
        auth = headers.get("authorization", "")
        if auth.lower().startswith("bearer ") and _same_secret(auth[7:].strip(), self.token):
            return True
        cookie_header = headers.get("cookie", "")
        if cookie_header:
            cookie = SimpleCookie()
            try:
                cookie.load(cookie_header)
            except CookieError:
                pass
            else:
                morsel = cookie.get(TOKEN_COOKIE)
                if morsel is not None and _same_secret(morsel.value, self.token):
                    return True
        return False

    def _token_login(self, scope: Scope) -> RedirectResponse | None:
        """``/?token=<token>`` stores the token in a cookie and drops it from the URL."""
        raw_query = scope.get("query_string", b"").decode("latin-1")
        supplied: str | None = None
        for part in raw_query.split("&"):
            key, sep, value = part.partition("=")
            if sep and unquote(key) == "token":
                supplied = unquote(value)
                break
        if supplied is None or self.token is None or not _same_secret(supplied, self.token):
            return None
        query = parse_qs(raw_query)
        query.pop("token", None)
        target = scope.get("path", "/") + (f"?{urlencode(query, doseq=True)}" if query else "")
        response = RedirectResponse(target, status_code=303)
        self._set_token_cookie(response, scope)
        return response

    async def _session(self, scope: Scope, receive: Receive) -> Response:
        """``POST /api/session`` with ``{"token": ...}``: the token cookie, if the token is right."""
        if self.token is None:
            return Response(status_code=204)  # nothing to sign in to
        body = b""
        while True:
            message = await receive()
            body += message.get("body", b"")
            if len(body) > 4096:
                return JSONResponse({"detail": "The request is too large."}, status_code=413)
            if not message.get("more_body"):
                break
        try:
            supplied = json.loads(body or b"{}").get("token")
        except (ValueError, AttributeError):
            supplied = None
        if not isinstance(supplied, str) or not _same_secret(supplied.strip(), self.token):
            await asyncio.sleep(0.5)  # slows down guessing
            return JSONResponse({"detail": "That isn't this server's token."}, status_code=401)
        response = Response(status_code=204)
        self._set_token_cookie(response, scope)
        return response

    def _set_token_cookie(self, response: Response, scope: Scope) -> None:
        assert self.token is not None
        response.set_cookie(
            TOKEN_COOKIE,
            self.token,
            max_age=TOKEN_COOKIE_MAX_AGE,
            httponly=True,
            samesite="strict",
            # Behind an HTTPS proxy (with uvicorn's --proxy-headers) the scheme is https: the
            # cookie then never travels over plain HTTP.
            secure=scope.get("scheme") == "https",
        )
