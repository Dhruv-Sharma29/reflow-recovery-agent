import logging
from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from app.bodylimit import BodySizeLimit
from app.config import settings
from app.api import dashboard_router, webhook_router

logger = logging.getLogger(__name__)


@asynccontextmanager
async def lifespan(app: FastAPI):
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
app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.cors_origins_list,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

app.include_router(dashboard_router)
app.include_router(webhook_router)


@app.get("/health")
def health() -> dict[str, str]:
    return {"status": "ok"}

