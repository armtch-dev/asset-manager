import logging
import sys
from contextlib import AsyncExitStack, asynccontextmanager
from pathlib import Path

from fastapi import FastAPI
from fastapi.staticfiles import StaticFiles
from sqlalchemy import inspect
from starlette.middleware.trustedhost import TrustedHostMiddleware
from starlette.responses import Response

from app.api import api_router
from app.config import get_settings
from app.db import get_engine, get_session_factory
from app.errors import register_error_handlers
from app.models import Base
from app.scheduler import start_scheduler, stop_scheduler
from app.seed import seed_defaults
from app.version import app_version
from app.web.routes import web_router


def _dev_bootstrap() -> None:
    """In non-production environments create missing tables directly.

    Production relies on `alembic upgrade head` in the container entrypoint.
    """
    engine = get_engine()
    if not inspect(engine).has_table("asset"):
        Base.metadata.create_all(engine)


@asynccontextmanager
async def lifespan(app: FastAPI):
    settings = get_settings()
    logging.basicConfig(level=settings.log_level.upper(), stream=sys.stdout)
    if settings.storage_backend == "s3":
        logging.getLogger(__name__).info(
            "Attachment storage: S3 bucket=%s endpoint=%s prefix=%s",
            settings.s3_bucket,
            settings.s3_endpoint_url or "(aws default)",
            settings.s3_prefix or "(none)",
        )
    async with AsyncExitStack() as stack:
        # Set by mount_mcp() when MCP_ENABLED; the streamable-HTTP session
        # manager needs a task group alive for as long as the endpoint serves.
        # Read off app.state so a disabled deployment never imports the MCP SDK.
        session_manager = getattr(app.state, "mcp_session_manager", None)
        if session_manager is not None:
            await stack.enter_async_context(session_manager.run())

        if settings.environment == "test":
            # Test fixtures manage their own engine, schema, and seed data.
            yield
            return
        if not settings.is_production:
            _dev_bootstrap()
        with get_session_factory()() as db:
            seed_defaults(db)
        start_scheduler()
        yield
        stop_scheduler()


HEALTHZ_PATH = "/api/v1/healthz"


class HealthzTrustedHostMiddleware(TrustedHostMiddleware):
    """TrustedHostMiddleware that lets the container's own liveness probe through.

    Docker's HEALTHCHECK hits http://127.0.0.1:8080/api/v1/healthz from inside
    the container, so the Host header is "127.0.0.1:8080" — a value nobody puts
    in ALLOWED_HOSTS. Plain TrustedHostMiddleware answers that with a 400
    "Invalid host header" and the container is reported unhealthy forever even
    though the app is fine. /api/v1/healthz is unauthenticated and returns a
    constant {"status": "ok"}, so skipping the host check for exactly this path
    (nothing else) exposes nothing a Host-header attack could use.
    """

    async def __call__(self, scope, receive, send) -> None:
        if scope["type"] == "http" and scope.get("path") == HEALTHZ_PATH:
            await self.app(scope, receive, send)
            return
        await super().__call__(scope, receive, send)


class CachedStaticFiles(StaticFiles):
    """StaticFiles with a Cache-Control header on successful responses.

    Assets (app.css, htmx.min.js, alpine.min.js, the Inter woff2 fonts) only
    change between image builds, so a day of caching is safe: StaticFiles
    already sends ETag/Last-Modified, so the browser still revalidates once
    max-age expires and gets a cheap 304 in the meantime.
    """

    async def get_response(self, path: str, scope) -> Response:
        response = await super().get_response(path, scope)
        if response.status_code in (200, 304):
            response.headers["Cache-Control"] = "public, max-age=86400"
        return response


def create_app() -> FastAPI:
    app = FastAPI(
        title="Asset Manager",
        version=app_version(),
        docs_url="/api/docs",
        openapi_url="/api/openapi.json",
        lifespan=lifespan,
    )

    settings = get_settings()
    allowed_hosts = settings.parsed_allowed_hosts()
    if allowed_hosts:
        # Starlette's TrustedHostMiddleware strips the port from the incoming
        # Host header before matching (host.split(":")[0]), so the configured
        # entries are hostname-only; wildcards like "*.example.com" are honored
        # and a mismatched Host gets a 400 "Invalid host header" response.
        app.add_middleware(HealthzTrustedHostMiddleware, allowed_hosts=allowed_hosts)

    register_error_handlers(app)
    app.include_router(api_router)
    app.include_router(web_router)
    app.mount(
        "/static",
        CachedStaticFiles(directory=str(Path(__file__).resolve().parent.parent / "static")),
        name="static",
    )

    @app.get(HEALTHZ_PATH, include_in_schema=False)
    def healthz() -> dict:
        return {"status": "ok"}

    if settings.mcp_enabled:
        # Imported here, not at module scope: with MCP_ENABLED off the MCP SDK
        # is never imported and /mcp simply does not exist (404).
        from app.mcp_server import mount_mcp
        from app.web.oauth import router as oauth_router

        # The OAuth authorization server exists to let claude.ai / Claude Desktop
        # attach the connector, so it lives and dies with /mcp: same gate, same
        # 404 when off. Included before mount_mcp so /mcp's 401 can point at the
        # discovery document that is now actually served.
        app.include_router(oauth_router, include_in_schema=False)
        mount_mcp(app, settings)

    return app


app = create_app()
