import logging
from contextlib import asynccontextmanager

import os

from fastapi import FastAPI, Response
from fastapi.middleware.cors import CORSMiddleware

from app.bodylimit import BodySizeLimit
from app.observability import RequestContext, configure_logging
from app.config import settings
from app.api import dashboard_router, webhook_router

logger = logging.getLogger(__name__)


@asynccontextmanager
async def lifespan(app: FastAPI):
    configure_logging()
    missing = settings.production_config_errors()
    if missing:
        # Refuse to boot rather than serve a webhook that rejects everything
        # or a dashboard that 503s every request.
        raise RuntimeError(
            f"Production requires: {', '.join(missing)}. "
            "For local work set ENVIRONMENT=development (it defaults to production)."
        )
    # Startup: the append-only audit store is initialized (tables ensured) when
    # the dashboard module is imported; surface the resolved database on boot.
    from app.scheduler import start_background_worker
    from app.services import get_services

    services = get_services()
    logger.info("Audit store ready at %s", services.audit_logger.database_url)
    stop_scheduler = None
    if settings.scheduler_interval_seconds > 0:
        stop_scheduler = start_background_worker(
            services.state_store, services.worker_pipeline,
            settings.scheduler_interval_seconds,
        )
    yield
    if stop_scheduler is not None:
        stop_scheduler()
    # Shutdown: nothing destructive — the shared connection is reused across
    # requests for the life of the process.


_prod = settings.environment == "production"
# The schema maps every money-moving route; don't publish it unauthenticated.
app = FastAPI(
    title="Razorpay Recovery Agent",
    lifespan=lifespan,
    docs_url=None if _prod else "/docs",
    redoc_url=None if _prod else "/redoc",
    openapi_url=None if _prod else "/openapi.json",
)
app.state.settings = settings

# CORS: restrict to the configured frontend origins. A wildcard is not used
# because "*" is invalid alongside allow_credentials=True (browsers reject it),
# and it would expose the API to any origin.
# Added before CORS so CORS wraps it and a 413 still reaches the browser.
app.add_middleware(BodySizeLimit)
# Outermost, so every response (a 413 included) carries a request id.
app.add_middleware(RequestContext)
app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.cors_origins_list,
    # No cookies are used, so no credentials; only what the frontend sends.
    allow_credentials=False,
    allow_methods=["GET", "POST"],
    allow_headers=["Content-Type", "X-API-Key"],
)

app.include_router(dashboard_router)
app.include_router(webhook_router)


@app.get("/health")
@app.get("/health/live")
def health() -> dict[str, str]:
    """Liveness: the process answers. Says nothing about its dependencies."""
    return {"status": "ok"}


@app.get("/health/ready")
def ready(response: Response) -> dict[str, object]:
    """Readiness: both databases answer, the data directory is writable, and
    production has its required secrets. 503 when any check fails, so a
    platform health check stops routing to a broken instance."""
    from app.db import resolve_sqlite_path
    from app.services import get_services

    services = get_services()
    checks: dict[str, bool] = {}
    for name, store in (("audit_db", services.audit_logger), ("state_db", services.state_store)):
        try:
            checks[name] = store.ping()
        except Exception:  # noqa: BLE001
            checks[name] = False
    path = resolve_sqlite_path(settings.database_url)
    directory = os.path.dirname(os.path.abspath(path)) if path != ":memory:" else None
    checks["data_dir_writable"] = directory is None or os.access(directory, os.W_OK)
    checks["config"] = not settings.production_config_errors()
    ready_ = all(checks.values())
    response.status_code = 200 if ready_ else 503
    return {"status": "ready" if ready_ else "not_ready", "checks": checks}

