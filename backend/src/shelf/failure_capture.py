"""Hand unhandled request exceptions to issue reporting.

A plain ASGI middleware rather than an exception handler: it sees the
exception, schedules the report, and re-raises it untouched, so the
response — the 500, the server's own log line, what a test client sees
— is exactly what it was without it. HTTPException and friends are
turned into responses further in, by Starlette's ExceptionMiddleware,
and never reach here: only real failures do.

The context recorded is the route *template* (`GET
/api/items/{item_id}`), never the concrete path, so ids and names in a
URL neither split the fingerprint nor reach the tracker.
"""

from __future__ import annotations

from starlette.routing import Match
from starlette.types import ASGIApp, Receive, Scope, Send

from .services import issue_reporting


def route_template(scope: Scope) -> str:
    method = str(scope.get("method", "")).upper()
    app = scope.get("app")
    router = getattr(app, "router", None)
    for route in getattr(router, "routes", ()):
        try:
            match, _ = route.matches(scope)
        except Exception:
            continue
        if match == Match.FULL:
            return f"{method} {getattr(route, 'path', '?')}"
    return f"{method} (unmatched route)"


class FailureCaptureMiddleware:
    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        try:
            await self.app(scope, receive, send)
        except Exception as exc:
            issue_reporting.capture(exc, kind="request", context=route_template(scope))
            raise
