"""A surface that is off does not show that it exists: every request under its prefix but OPTIONS gets an absent path's
404 before routing, body parsing and authentication, so no 405 (wrong method) or 400 (bad body) gives it away. Pure ASGI;
OPTIONS passes, as in RegistryDarkMiddleware (main.py's outer CORS function answers it for every path alike). It reads no body and writes nothing."""

from __future__ import annotations

from typing import Callable

from fastapi.responses import JSONResponse


class DarkPrefixMiddleware:
    prefix: str
    enabled: Callable[[], bool]

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope.get("type") == "http" and scope.get("method") != "OPTIONS":
            path = scope.get("path") or ""
            if (path == self.prefix or path.startswith(self.prefix + "/")) and not type(self).enabled():
                await JSONResponse({"detail": "Not Found"}, status_code=404)(scope, receive, send)
                return
        await self.app(scope, receive, send)
