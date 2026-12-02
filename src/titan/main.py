import time
import uuid
from collections import defaultdict, deque
from contextlib import asynccontextmanager
from typing import Any

import uvicorn
from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse
from starlette.middleware.base import BaseHTTPMiddleware

from titan.api.router import protected_router, public_router
from titan.core.config import Settings, get_settings
from titan.core.logging import configure_logging, get_logger
from titan.db.session import Database
from titan.exchange.toobit.client import ToobitPublicClient


class RequestContextMiddleware(BaseHTTPMiddleware):
    async def dispatch(self, request: Request, call_next):
        request_id = request.headers.get("x-request-id") or str(uuid.uuid4())
        request.state.request_id = request_id
        started = time.perf_counter()
        response = await call_next(request)
        response.headers["X-Request-ID"] = request_id
        response.headers["X-Process-Time-Ms"] = str(round((time.perf_counter() - started) * 1000, 3))
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["X-Frame-Options"] = "DENY"
        response.headers["Referrer-Policy"] = "no-referrer"
        return response


class InMemoryRateLimitMiddleware(BaseHTTPMiddleware):
    """Development safeguard. Production multi-process limiting belongs in Redis."""

    def __init__(self, app: Any, requests_per_minute: int = 120):
        super().__init__(app)
        self.requests_per_minute = requests_per_minute
        self.hits: dict[str, deque[float]] = defaultdict(deque)

    async def dispatch(self, request: Request, call_next):
        if request.url.path.endswith("/health"):
            return await call_next(request)
        key = request.client.host if request.client else "unknown"
        now = time.monotonic()
        hits = self.hits[key]
        while hits and now - hits[0] > 60:
            hits.popleft()
        if len(hits) >= self.requests_per_minute:
            return JSONResponse(
                {"detail": "Rate limit exceeded"}, status_code=429, headers={"Retry-After": "60"}
            )
        hits.append(now)
        return await call_next(request)


@asynccontextmanager
async def lifespan(app: FastAPI):
    settings: Settings = app.state.settings
    owns_database = not hasattr(app.state, "database")
    owns_toobit = not hasattr(app.state, "toobit")
    if owns_database:
        app.state.database = Database(settings)
    if owns_toobit:
        app.state.toobit = ToobitPublicClient(settings)
    app.state.logger.info("titan_starting", environment=settings.environment, mode="signal-only")
    try:
        yield
    finally:
        if owns_toobit:
            await app.state.toobit.close()
        if owns_database:
            await app.state.database.dispose()
        app.state.logger.info("titan_stopped")


def create_app(
    settings: Settings | None = None,
    *,
    database: Database | None = None,
    toobit: ToobitPublicClient | None = None,
) -> FastAPI:
    settings = settings or get_settings()
    configure_logging(settings.log_level, json_output=settings.environment == "production")
    app = FastAPI(
        title="TITAN — Autonomous Futures Intelligence",
        version="0.1.0",
        description="Signal-only Toobit futures research, validation, and market intelligence API.",
        lifespan=lifespan,
        docs_url=None if settings.environment == "production" else "/docs",
        redoc_url=None,
    )
    app.state.settings = settings
    app.state.logger = get_logger("titan")
    if database is not None:
        app.state.database = database
    if toobit is not None:
        app.state.toobit = toobit

    app.add_middleware(
        CORSMiddleware,
        allow_origins=settings.cors_origins,
        allow_credentials=True,
        allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE"],
        allow_headers=["Authorization", "Content-Type", "X-API-Key", "X-Request-ID"],
    )
    app.add_middleware(InMemoryRateLimitMiddleware, requests_per_minute=120)
    app.add_middleware(RequestContextMiddleware)
    app.include_router(public_router, prefix=settings.api_prefix)
    app.include_router(protected_router, prefix=settings.api_prefix)

    from pathlib import Path

    dashboard = Path(__file__).parent / "dashboard" / "index.html"

    @app.get("/", include_in_schema=False)
    @app.get("/dashboard", include_in_schema=False)
    async def dashboard_page() -> FileResponse:
        return FileResponse(dashboard, media_type="text/html")

    @app.exception_handler(Exception)
    async def unhandled_exception(request: Request, exc: Exception):
        app.state.logger.error(
            "unhandled_exception",
            path=request.url.path,
            request_id=getattr(request.state, "request_id", None),
            error=str(exc),
        )
        return JSONResponse({"detail": "Internal server error"}, status_code=500)

    return app


app = create_app()


def run() -> None:
    settings = get_settings()
    uvicorn.run(
        "titan.main:app",
        host=settings.api_host,
        port=settings.api_port,
        reload=settings.environment == "development",
        log_level=settings.log_level.lower(),
    )


if __name__ == "__main__":
    run()
