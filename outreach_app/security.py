"""Request guard for the login-less localhost API: Host allow-list + cross-site (CSRF) protection."""

from __future__ import annotations

from urllib.parse import urlsplit

from starlette.datastructures import Headers
from starlette.responses import JSONResponse

from .config import APP_BASE_URL, APP_HOST

SAFE_METHODS = {"GET", "HEAD", "OPTIONS"}


def _hostname(netloc: str) -> str:
    try:
        return (urlsplit(f"//{netloc}").hostname or "").lower()
    except ValueError:
        return ""


def default_allowed_hosts() -> set[str]:
    hosts = {"127.0.0.1", "localhost", "::1", (urlsplit(APP_BASE_URL).hostname or "").lower(), APP_HOST.lower()}
    return hosts - {"", "0.0.0.0", "::"}


class LocalRequestGuard:
    """
    - Unknown Host header -> 400 (stops DNS rebinding: the rebound page still sends the attacker's host name).
    - State-changing request coming from another site -> 403. Browsers always attach Origin and/or
      Sec-Fetch-Site to those; local scripts (curl) send neither and keep working.
    """

    def __init__(self, app, allowed_hosts: set[str] | None = None):
        self.app = app
        self.allowed_hosts = allowed_hosts or default_allowed_hosts()

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        headers = Headers(scope=scope)
        host = headers.get("host", "")
        if _hostname(host) not in self.allowed_hosts:
            await JSONResponse({"detail": "Geçersiz Host başlığı."}, status_code=400)(scope, receive, send)
            return
        if scope["method"] not in SAFE_METHODS:
            origin = headers.get("origin")
            site = headers.get("sec-fetch-site")
            foreign_origin = origin is not None and urlsplit(origin).netloc.lower() != host.lower()
            foreign_site = site is not None and site.lower() not in ("same-origin", "none")
            if foreign_origin or foreign_site:
                await JSONResponse(
                    {"detail": "Başka bir siteden gelen istek reddedildi."}, status_code=403
                )(scope, receive, send)
                return
        await self.app(scope, receive, send)
