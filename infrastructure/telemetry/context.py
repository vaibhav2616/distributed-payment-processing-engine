"""
infrastructure/telemetry/context.py
-----------------------------------
OpenTelemetry trace context propagation and structlog binding.
"""
from __future__ import annotations

import uuid

import structlog
from fastapi import Request, Response
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.types import ASGIApp

from core.logging import correlation_id_ctx

logger = structlog.get_logger(__name__)

TRACE_ID_HEADER = "X-Trace-Id"
CORRELATION_ID_HEADER = "X-Correlation-ID"


class TraceIdMiddleware(BaseHTTPMiddleware):
    """
    Middleware to intercept incoming requests and ensure trace & correlation IDs exist.
    Binds both IDs to request.state and structlog contextvars for the duration of the request.
    """
    def __init__(self, app: ASGIApp) -> None:
        super().__init__(app)

    async def dispatch(self, request: Request, call_next) -> Response:
        correlation_id: str = (
            request.headers.get(CORRELATION_ID_HEADER)
            or request.headers.get(TRACE_ID_HEADER)
            or str(uuid.uuid4())
        )
        trace_id: str = request.headers.get(TRACE_ID_HEADER) or correlation_id

        # Save on request state so handlers and exception_handler can inspect them
        request.state.trace_id = trace_id
        request.state.correlation_id = correlation_id

        # Bind to contextvar and structlog context variables for log propagation
        token = correlation_id_ctx.set(correlation_id)
        structlog.contextvars.bind_contextvars(
            trace_id=trace_id,
            correlation_id=correlation_id,
        )

        try:
            response: Response = await call_next(request)
        finally:
            correlation_id_ctx.reset(token)
            structlog.contextvars.clear_contextvars()

        response.headers[TRACE_ID_HEADER] = trace_id
        response.headers[CORRELATION_ID_HEADER] = correlation_id
        return response


def get_current_trace_id() -> str:
    """
    Helper to extract the current trace_id from structlog contextvars.
    Returns a new UUID4 if not found (e.g. running outside request context).
    """
    ctx = structlog.contextvars.get_contextvars()
    return ctx.get("trace_id") or str(uuid.uuid4())
