"""The deployed service: the API under /api and the built website at /, with a request limit.

Run: uvicorn tedrisk.site:app --app-dir src
"""

from __future__ import annotations

import os
import time
from collections import deque
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles

from tedrisk.api import app as api_app

ROOT = Path(__file__).resolve().parents[2]
HEADERS = {
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Referrer-Policy": "strict-origin-when-cross-origin",
}


class RateLimiter:
    """At most `limit` requests per client in a sliding window; kept in memory, one process."""

    def __init__(self, limit: int, window: float = 60.0, max_clients: int = 10_000):
        self.limit, self.window, self.max_clients = limit, window, max_clients
        self.hits: dict[str, deque] = {}

    def allow(self, client: str, now: float | None = None) -> bool:
        now = time.monotonic() if now is None else now
        if len(self.hits) >= self.max_clients and client not in self.hits:
            self.hits.clear()  # crude, but memory stays bounded
        q = self.hits.setdefault(client, deque())
        while q and now - q[0] >= self.window:
            q.popleft()
        if len(q) >= self.limit:
            return False
        q.append(now)
        return True


def client_id(request: Request) -> str:
    """The visitor's address. Behind Render the last forwarded hop is a changing proxy, so the
    front network's own header comes first; without it, the last forwarded address is used."""
    visitor = request.headers.get("cf-connecting-ip")
    if visitor:
        return visitor.strip()
    forwarded = request.headers.get("x-forwarded-for")
    if forwarded:
        return forwarded.split(",")[-1].strip()
    return request.client.host if request.client else "unknown"


def create_app(web: Path = ROOT / "web" / "dist", limit: int | None = None) -> FastAPI:
    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
    limiter = RateLimiter(limit or int(os.environ.get("TEDRISK_RATE_LIMIT", "120")))

    @app.middleware("http")
    async def guard(request: Request, call_next):
        if request.url.path.startswith("/api/") and not limiter.allow(client_id(request)):
            return JSONResponse(
                {"detail": "Too many requests. Try again in a minute."},
                status_code=429,
                headers={"Retry-After": "60"},
            )
        response = await call_next(request)
        response.headers.update(HEADERS)
        return response

    app.mount("/api", api_app)
    if web.is_dir():
        app.mount("/", StaticFiles(directory=web, html=True))
    return app


app = create_app()
