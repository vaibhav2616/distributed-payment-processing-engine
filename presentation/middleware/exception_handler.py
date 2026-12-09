"""
presentation/middleware/exception_handler.py
---------------------------------------------
RFC 7807 Problem Details — global exception handler with Matte Obsidian Bento
HTML error rendering for browser navigation requests.
"""
from __future__ import annotations

import html
import traceback
from typing import Any

import structlog
from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import HTMLResponse, JSONResponse, Response
from pydantic import ValidationError as PydanticValidationError
from starlette import status as http_status
from starlette.exceptions import HTTPException as StarletteHTTPException

try:
    HTTP_422_UNPROCESSABLE_ENTITY: int = http_status.HTTP_422_UNPROCESSABLE_CONTENT  # type: ignore[attr-defined]
except AttributeError:
    HTTP_422_UNPROCESSABLE_ENTITY = 422

HTTP_400_BAD_REQUEST = http_status.HTTP_400_BAD_REQUEST
HTTP_404_NOT_FOUND = http_status.HTTP_404_NOT_FOUND
HTTP_409_CONFLICT = http_status.HTTP_409_CONFLICT
HTTP_500_INTERNAL_SERVER_ERROR = http_status.HTTP_500_INTERNAL_SERVER_ERROR
HTTP_502_BAD_GATEWAY = http_status.HTTP_502_BAD_GATEWAY
HTTP_503_SERVICE_UNAVAILABLE = http_status.HTTP_503_SERVICE_UNAVAILABLE

from domain.exceptions import (
    ConcurrentUpdateException,
    DomainException,
    DuplicateTransactionError,
    EntityNotFoundError,
    ExternalServiceError,
    IdempotencyConflictException,
    MessagingError,
    PaymentGatewayError,
    ValidationError as DomainValidationError,
)
from infrastructure.external.circuit_breaker import CircuitBreakerOpenException

logger = structlog.get_logger(__name__)
_TYPE_BASE = "https://api.example.com/errors"

_STATUS_TITLES: dict[int, str] = {
    400: "Bad Request",
    401: "Unauthorized",
    403: "Forbidden",
    404: "Page Not Found",
    405: "Method Not Allowed",
    409: "Conflict",
    422: "Unprocessable Entity",
    429: "Too Many Requests",
    500: "Internal Server Error",
    502: "Bad Gateway",
    503: "Service Unavailable",
}


def _prefers_html(request: Request) -> bool:
    """Return True when the caller is a browser expecting HTML on a non-API path."""
    path = request.url.path or "/"
    if path.startswith("/api/") or path == "/openapi.json":
        return False
    accept = (request.headers.get("accept") or "").lower()
    if "text/html" not in accept:
        return False
    html_pos = accept.find("text/html")
    json_pos = accept.find("application/json")
    if json_pos != -1 and json_pos < html_pos:
        return False
    return True


def _render_bento_error_html(status_code: int, title: str, message: str) -> str:
    """Render a Matte Obsidian Bento error page with Ember Orange CTA and zero path leaks."""
    safe_title = html.escape(title)
    safe_message = html.escape(message)
    return f"""<!DOCTYPE html>
<html lang="en" data-theme="dark">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0" />
  <title>{status_code} — {safe_title} | PaymentEngine</title>
  <style>
    *, *::before, *::after {{ box-sizing: border-box; }}
    html, body {{
      margin: 0;
      padding: 0;
      min-height: 100vh;
      background-color: #09090B;
      color: #FAFAFA;
      font-family: "Inter", -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
      display: flex;
      align-items: center;
      justify-content: center;
      padding: 24px;
      -webkit-font-smoothing: antialiased;
    }}
    .shell {{
      width: 100%;
      max-width: 480px;
      background: #101013;
      border: 1px solid rgba(255, 255, 255, 0.08);
      border-radius: 20px;
      padding: 16px;
      box-shadow: 0 24px 64px rgba(0, 0, 0, 0.65);
    }}
    .card {{
      background: linear-gradient(180deg, #18181B 0%, #121215 100%);
      border: 1px solid rgba(255, 255, 255, 0.08);
      border-radius: 16px;
      padding: 32px 28px;
      text-align: center;
    }}
    .badge {{
      display: inline-flex;
      align-items: center;
      gap: 8px;
      padding: 5px 12px;
      border-radius: 999px;
      background: rgba(255, 85, 26, 0.14);
      border: 1px solid rgba(255, 85, 26, 0.34);
      color: #FF7A47;
      font-family: "JetBrains Mono", ui-monospace, monospace;
      font-size: 12px;
      font-weight: 600;
      letter-spacing: 0.04em;
      margin-bottom: 18px;
    }}
    .code {{
      font-family: "JetBrains Mono", ui-monospace, monospace;
      font-size: 52px;
      font-weight: 700;
      line-height: 1;
      letter-spacing: -0.04em;
      margin: 0 0 12px;
      color: #FAFAFA;
    }}
    h1 {{
      font-size: 20px;
      font-weight: 700;
      letter-spacing: -0.02em;
      margin: 0 0 10px;
      color: #FAFAFA;
    }}
    p {{
      font-size: 14px;
      line-height: 1.55;
      color: #A1A1AA;
      margin: 0 0 24px;
    }}
    .cta {{
      display: inline-flex;
      align-items: center;
      justify-content: center;
      gap: 8px;
      height: 42px;
      padding: 0 22px;
      border-radius: 10px;
      background: #FF551A;
      color: #FFFFFF;
      font-size: 14px;
      font-weight: 600;
      text-decoration: none;
      transition: background-color 0.15s ease;
    }}
    .cta:hover {{
      background: #FF6B2C;
    }}
  </style>
</head>
<body>
  <main class="shell">
    <section class="card">
      <div class="badge">PAYMENTENGINE &bull; HTTP {status_code}</div>
      <div class="code">{status_code}</div>
      <h1>{safe_title}</h1>
      <p>{safe_message}</p>
      <a href="/" class="cta">Return to Home</a>
    </section>
  </main>
</body>
</html>"""


def _problem_response(
    request: Request,
    *,
    status: int,
    title: str,
    detail: str,
    type_slug: str = "internal-error",
    extra: dict[str, Any] | None = None,
    headers: dict[str, str] | None = None,
) -> JSONResponse:
    correlation_id: str = getattr(request.state, "correlation_id", "")
    body: dict[str, Any] = {
        "type": f"{_TYPE_BASE}/{type_slug}",
        "title": title,
        "status": status,
        "detail": detail,
        "instance": str(request.url.path),
    }
    if correlation_id:
        body["correlation_id"] = correlation_id
    if extra:
        body.update(extra)
    return JSONResponse(
        content=body,
        status_code=status,
        media_type="application/problem+json",
        headers=headers,
    )


async def _handle_http_exception(request: Request, exc: StarletteHTTPException) -> Response:
    status_code = exc.status_code
    title = _STATUS_TITLES.get(status_code, "Request Error")
    detail = str(exc.detail) if exc.detail else title
    if _prefers_html(request):
        safe_msg = (
            "The requested page could not be found or is unavailable."
            if status_code == HTTP_404_NOT_FOUND
            else "The requested resource could not be served."
        )
        return HTMLResponse(
            content=_render_bento_error_html(status_code, title, safe_msg),
            status_code=status_code,
            headers=dict(exc.headers) if exc.headers else None,
        )
    slug = title.lower().replace(" ", "-")
    return _problem_response(
        request,
        status=status_code,
        title=title,
        detail=detail,
        type_slug=slug,
        headers=dict(exc.headers) if exc.headers else None,
    )


async def _handle_domain_validation_error(request: Request, exc: DomainValidationError) -> JSONResponse:
    logger.warning("domain_validation_error", detail=exc.detail)
    return _problem_response(request, status=HTTP_400_BAD_REQUEST, title="Domain Validation Error", detail=exc.detail, type_slug="domain-validation-error")


async def _handle_duplicate_transaction(request: Request, exc: DuplicateTransactionError) -> JSONResponse:
    logger.warning("duplicate_transaction_error", detail=exc.detail)
    return _problem_response(request, status=HTTP_409_CONFLICT, title="Duplicate Transaction", detail=exc.detail, type_slug="duplicate-transaction")


async def _handle_idempotency_conflict(request: Request, exc: IdempotencyConflictException) -> JSONResponse:
    logger.warning("idempotency_conflict_error", detail=exc.detail)
    return _problem_response(request, status=HTTP_409_CONFLICT, title="Idempotency Conflict", detail=exc.detail, type_slug="idempotency-conflict")


async def _handle_concurrent_update(request: Request, exc: ConcurrentUpdateException) -> JSONResponse:
    logger.warning("concurrent_update_error", detail=exc.detail)
    return _problem_response(request, status=HTTP_409_CONFLICT, title="Concurrent Update Conflict", detail=exc.detail, type_slug="concurrent-update-conflict")


async def _handle_entity_not_found(request: Request, exc: EntityNotFoundError) -> JSONResponse:
    logger.info("entity_not_found", entity_type=exc.entity_type, identifier=exc.identifier)
    return _problem_response(request, status=HTTP_404_NOT_FOUND, title="Entity Not Found", detail=exc.detail, type_slug="entity-not-found")


async def _handle_payment_gateway_error(request: Request, exc: PaymentGatewayError) -> JSONResponse:
    logger.error("payment_gateway_error", detail=exc.detail)
    return _problem_response(request, status=HTTP_502_BAD_GATEWAY, title="Payment Gateway Unavailable", detail=exc.detail, type_slug="payment-gateway-error")


async def _handle_external_service_error(request: Request, exc: ExternalServiceError) -> JSONResponse:
    logger.error("external_service_error", detail=exc.detail)
    return _problem_response(request, status=HTTP_503_SERVICE_UNAVAILABLE, title="External Service Unavailable", detail=exc.detail, type_slug="external-service-error")


async def _handle_circuit_breaker_open(request: Request, exc: CircuitBreakerOpenException) -> JSONResponse:
    logger.warning("circuit_breaker_open", detail=str(exc))
    resp = _problem_response(
        request,
        status=HTTP_503_SERVICE_UNAVAILABLE,
        title="Service Unavailable",
        detail="Payment gateway circuit breaker is OPEN. Upstream acquirer is unavailable.",
        type_slug="circuit-breaker-open",
    )
    resp.headers["Retry-After"] = str(getattr(exc, "retry_after", 60))
    return resp


async def _handle_messaging_error(request: Request, exc: MessagingError) -> JSONResponse:
    logger.error("messaging_error", detail=exc.detail)
    return _problem_response(request, status=HTTP_503_SERVICE_UNAVAILABLE, title="Messaging Service Error", detail=exc.detail, type_slug="messaging-error")


async def _handle_domain_exception(request: Request, exc: DomainException) -> JSONResponse:
    logger.error("unclassified_domain_error", detail=exc.detail)
    return _problem_response(request, status=HTTP_400_BAD_REQUEST, title="Business Rule Violation", detail=exc.detail, type_slug="business-rule-violation")


async def _handle_request_validation_error(request: Request, exc: RequestValidationError) -> JSONResponse:
    errors = exc.errors()
    safe_errors = [{k: str(v) if k == "ctx" else v for k, v in e.items() if k != "url"} for e in errors]
    detail = "; ".join(f"{' > '.join(str(loc) for loc in e['loc'])}: {e['msg']}" for e in errors)
    logger.warning("request_validation_error", detail=detail)
    request.state.skip_idempotency_cache = True
    return _problem_response(request, status=HTTP_422_UNPROCESSABLE_ENTITY, title="Request Validation Failed", detail=detail, type_slug="request-validation-error", extra={"validation_errors": safe_errors})


async def _handle_pydantic_validation_error(request: Request, exc: PydanticValidationError) -> JSONResponse:
    errors = exc.errors()
    safe_errors = [{k: str(v) if k == "ctx" else v for k, v in e.items() if k != "url"} for e in errors]
    detail = "; ".join(f"{' > '.join(str(loc) for loc in e['loc'])}: {e['msg']}" for e in errors)
    logger.warning("pydantic_validation_error", detail=detail)
    return _problem_response(request, status=HTTP_422_UNPROCESSABLE_ENTITY, title="Data Validation Failed", detail=detail, type_slug="data-validation-error", extra={"validation_errors": safe_errors})


async def _handle_unhandled_exception(request: Request, exc: Exception) -> Response:
    logger.error("unhandled_exception", exc_type=type(exc).__name__, traceback=traceback.format_exc())
    if _prefers_html(request):
        return HTMLResponse(
            content=_render_bento_error_html(
                HTTP_500_INTERNAL_SERVER_ERROR,
                "Internal Server Error",
                "An unexpected error occurred. Please try again later.",
            ),
            status_code=HTTP_500_INTERNAL_SERVER_ERROR,
        )
    return _problem_response(
        request,
        status=HTTP_500_INTERNAL_SERVER_ERROR,
        title="Internal Server Error",
        detail="An unexpected error occurred. Please try again later.",
        type_slug="internal-server-error",
    )


def register_exception_handlers(app: FastAPI) -> None:
    app.add_exception_handler(StarletteHTTPException, _handle_http_exception)                # type: ignore[arg-type]
    app.add_exception_handler(CircuitBreakerOpenException, _handle_circuit_breaker_open)   # type: ignore[arg-type]
    app.add_exception_handler(IdempotencyConflictException, _handle_idempotency_conflict) # type: ignore[arg-type]
    app.add_exception_handler(DuplicateTransactionError, _handle_duplicate_transaction)   # type: ignore[arg-type]
    app.add_exception_handler(ConcurrentUpdateException, _handle_concurrent_update)       # type: ignore[arg-type]
    app.add_exception_handler(EntityNotFoundError, _handle_entity_not_found)              # type: ignore[arg-type]
    app.add_exception_handler(DomainValidationError, _handle_domain_validation_error)     # type: ignore[arg-type]
    app.add_exception_handler(PaymentGatewayError, _handle_payment_gateway_error)         # type: ignore[arg-type]
    app.add_exception_handler(MessagingError, _handle_messaging_error)                    # type: ignore[arg-type]
    app.add_exception_handler(ExternalServiceError, _handle_external_service_error)       # type: ignore[arg-type]
    app.add_exception_handler(DomainException, _handle_domain_exception)                  # type: ignore[arg-type]
    app.add_exception_handler(RequestValidationError, _handle_request_validation_error)   # type: ignore[arg-type]
    app.add_exception_handler(PydanticValidationError, _handle_pydantic_validation_error) # type: ignore[arg-type]
    app.add_exception_handler(Exception, _handle_unhandled_exception)                     # type: ignore[arg-type]
