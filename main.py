"""
main.py
--------
FastAPI application factory.

Middleware registration order (outermost → innermost):
  CorrelationIdMiddleware   ← sets X-Correlation-ID on every request first
  IdempotencyMiddleware     ← uses Redis; benefits from correlation tracing
"""
from __future__ import annotations

import asyncio
import os
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import HTMLResponse
from fastapi.staticfiles import StaticFiles

from core.config import settings
from core.logging import configure_logging
from presentation.api.v1.payments import router as payments_v1_router
from presentation.api.v1.webhooks import router as webhooks_v1_router
from presentation.api.v1.refunds import router as refunds_v1_router
from infrastructure.telemetry.context import TraceIdMiddleware
from presentation.middleware import (
    IdempotencyMiddleware,
    register_exception_handlers,
)
from infrastructure.messaging.kafka_producer import kafka_producer
from application.workers.outbox_relay import poll_outbox_events


def create_app() -> FastAPI:
    configure_logging(log_level=settings.LOG_LEVEL, log_format=settings.LOG_FORMAT)

    import structlog
    logger = structlog.get_logger(__name__)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        try:
            await kafka_producer.start()
            if os.getenv("RUN_OUTBOX_IN_PROCESS", "false").lower() == "true":
                asyncio.create_task(poll_outbox_events())
            logger.info("application_started", service=settings.PROJECT_NAME)
        except Exception as exc:
            logger.warning("infrastructure_startup_warning", error=str(exc))
        yield
        try:
            await kafka_producer.stop()
        except Exception as exc:
            logger.warning("infrastructure_shutdown_warning", error=str(exc))
        logger.info("application_stopped", service=settings.PROJECT_NAME)

    app = FastAPI(
        title=settings.PROJECT_NAME,
        version="1.0.0",
        docs_url="/docs",
        redoc_url="/redoc",
        responses={422: {"description": "Validation Error"}},
        lifespan=lifespan,
    )

    register_exception_handlers(app)

    # Middleware registration order (outermost → innermost):
    # CORSMiddleware -> TraceIdMiddleware -> IdempotencyMiddleware
    app.add_middleware(IdempotencyMiddleware)
    app.add_middleware(TraceIdMiddleware)
    app.add_middleware(
        CORSMiddleware,
        allow_origins=["*"],
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )

    app.include_router(payments_v1_router, prefix="/api/v1")
    app.include_router(webhooks_v1_router, prefix="/api/v1")
    app.include_router(refunds_v1_router, prefix="/api/v1")

    # Serve the Command Centre frontend
    frontend_dir = Path(__file__).resolve().parent / "frontend"
    frontend_index = frontend_dir / "index.html"
    ADMIN_SECRET_PATH = os.getenv("ADMIN_SECRET_PATH", "/_internal_sre_mesh_94k")
    if not ADMIN_SECRET_PATH.startswith("/"):
        ADMIN_SECRET_PATH = "/" + ADMIN_SECRET_PATH

    if frontend_index.is_file():
        app.mount("/static", StaticFiles(directory=str(frontend_dir)), name="static")

        def _get_portal_html(portal: str) -> str:
            import re
            content = frontend_index.read_text(encoding="utf-8")
            if 'data-portal="default"' in content:
                content = content.replace('data-portal="default"', f'data-portal="{portal}" data-admin-path="{ADMIN_SECRET_PATH}"')
            else:
                content = re.sub(r'data-portal="[^"]*"', f'data-portal="{portal}" data-admin-path="{ADMIN_SECRET_PATH}"', content, count=1)
            content = content.replace('__ADMIN_SECRET_PATH__', ADMIN_SECRET_PATH)
            return content

        @app.get("/portal/customer", include_in_schema=False, response_class=HTMLResponse)
        @app.get("/checkout", include_in_schema=False, response_class=HTMLResponse)
        @app.get("/checkout/{session_id}", include_in_schema=False, response_class=HTMLResponse)
        async def serve_customer_portal(session_id: str | None = None) -> HTMLResponse:
            return HTMLResponse(content=_get_portal_html("customer"))

        @app.get("/", include_in_schema=False, response_class=HTMLResponse)
        @app.get("/portal/home", include_in_schema=False, response_class=HTMLResponse)
        async def serve_home_portal() -> HTMLResponse:
            return HTMLResponse(content=_get_portal_html("home"))

        @app.get("/portal/merchant", include_in_schema=False, response_class=HTMLResponse)
        @app.get("/dashboard", include_in_schema=False, response_class=HTMLResponse)
        async def serve_merchant_portal() -> HTMLResponse:
            return HTMLResponse(content=_get_portal_html("merchant"))

        @app.get("/portal/admin", include_in_schema=False, response_class=HTMLResponse)
        @app.get(ADMIN_SECRET_PATH, include_in_schema=False, response_class=HTMLResponse)
        @app.get("/dev", include_in_schema=False, response_class=HTMLResponse)
        @app.get("/developer", include_in_schema=False, response_class=HTMLResponse)
        async def serve_admin_portal() -> HTMLResponse:
            return HTMLResponse(content=_get_portal_html("admin"))

        @app.get("/login", include_in_schema=False, response_class=HTMLResponse)
        @app.get("/auth", include_in_schema=False, response_class=HTMLResponse)
        async def serve_auth_portal() -> HTMLResponse:
            return HTMLResponse(content=_get_portal_html("auth"))

    @app.get("/health", tags=["Health"], include_in_schema=False)
    async def health_check() -> dict:
        return {"status": "healthy", "service": settings.PROJECT_NAME}

    return app


app = create_app()
