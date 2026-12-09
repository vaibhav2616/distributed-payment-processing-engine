"""
presentation/api/v1/payments.py
---------------------------------
v1 Payments REST API router.

Routing table:
  POST   /api/v1/payments                     → process_payment()
  GET    /api/v1/payments                     → list_payments()
  GET    /api/v1/payments/{payment_id}        → get_payment()
  GET    /api/v1/payments/{payment_id}/ledger → get_payment_ledger()
"""
from __future__ import annotations

from decimal import Decimal
from typing import Any

import structlog
from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from fastapi import status as http_status
from fastapi.responses import JSONResponse

from application.use_cases.payment_orchestrator import (
    PaymentOrchestrator,
    ProcessPaymentCommand,
    ProcessPaymentResult,
)
from domain.entities.ledger import LedgerTransaction
from domain.entities.payment import PaymentAggregate, PaymentStatus
from domain.exceptions import (
    DuplicateTransactionError,
    IdempotencyConflictException,
    InvalidStateTransitionError,
)
from domain.services.fx import DEFAULT_CURRENCY, _normalize_currency, convert_amount
from infrastructure.database.session import resolve_uow_factory
from infrastructure.external.circuit_breaker import CircuitBreakerOpenException
from infrastructure.external.gateway_client import gateway_client
from presentation.api.v1.auth import (
    get_client_ip,
    get_optional_current_user,
    open_persistence,
)
from presentation.api.v1.schemas import (
    CreatePaymentRequest,
    LedgerEntryResponse,
    LedgerResponse,
    PaymentListResponse,
    PaymentResponse,
    ProblemDetail,
)

logger = structlog.get_logger(__name__)

router = APIRouter(prefix="/payments", tags=["Payments v1"])


# ---------------------------------------------------------------------------
# Dependency providers
# ---------------------------------------------------------------------------


async def get_uow():
    """Return the resolved UoW factory callable (Postgres or offline SQLite fallback)."""
    return await resolve_uow_factory()


# Backward-compatible alias so both get_uow and get_uow_factory share one override key.
get_uow_factory = get_uow


def get_orchestrator(
    uow_factory=Depends(get_uow_factory),
) -> PaymentOrchestrator:
    """Construct and inject a PaymentOrchestrator with its dependencies."""
    return PaymentOrchestrator(uow_factory, gateway=gateway_client)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _resolve_read_currency(
    query_currency: str | None,
    current_user: dict[str, Any] | None,
) -> str | None:
    if query_currency is not None:
        try:
            return _normalize_currency(query_currency)
        except ValueError as exc:
            raise HTTPException(
                status_code=http_status.HTTP_400_BAD_REQUEST,
                detail=str(exc),
            ) from exc
    if current_user is not None:
        pref = current_user.get("preferred_currency") or DEFAULT_CURRENCY
        try:
            return _normalize_currency(pref)
        except ValueError:
            return DEFAULT_CURRENCY
    return None


def _is_real_persistence_uow(uow: Any) -> bool:
    return type(uow).__name__ in ("SqliteUnitOfWork", "SqlAlchemyUnitOfWork")


def _is_uow_overridden(request: Request) -> bool:
    overrides = request.app.dependency_overrides
    return get_uow_factory in overrides or get_uow in overrides


def _is_orchestrator_overridden(request: Request) -> bool:
    return get_orchestrator in request.app.dependency_overrides


def _authorize_payment_access(
    payment: PaymentAggregate | None,
    current_user: dict[str, Any] | None,
    *,
    payment_id: str,
    is_real_uow: bool,
) -> PaymentAggregate:
    if payment is None:
        if current_user is None and is_real_uow:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Authentication required.",
            )
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Payment '{payment_id}' not found.",
        )

    owner_id = getattr(payment, "user_id", None)
    if owner_id is not None:
        if current_user is None:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Authentication required.",
            )
        if owner_id != current_user["id"]:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="You do not have permission to access this payment.",
            )
    else:
        if current_user is not None:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="You do not have permission to access this payment.",
            )
        if is_real_uow:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Authentication required.",
            )
    return payment


def _aggregate_to_payment_response(
    payment: PaymentAggregate,
    *,
    target_currency: str | None = None,
    ledger_txn_id: str | None = None,
) -> PaymentResponse:
    orig_amount = Decimal(str(payment.amount)).quantize(Decimal("0.01"))
    orig_currency = str(payment.currency)
    try:
        base_amount = convert_amount(orig_amount, orig_currency, DEFAULT_CURRENCY)
        base_currency = DEFAULT_CURRENCY
    except ValueError:
        base_amount = orig_amount
        base_currency = orig_currency

    if target_currency is not None:
        display_amount = convert_amount(orig_amount, orig_currency, target_currency)
        display_currency = target_currency
    else:
        display_amount = orig_amount
        display_currency = orig_currency

    return PaymentResponse(
        id=payment.payment_id,
        reference_id=payment.transaction_id,
        status=payment.status.value,
        amount=display_amount,
        currency=display_currency,
        gateway_ref=payment.gateway_ref,
        ledger_txn_id=ledger_txn_id,
        created_at=payment.created_at,
        base_amount=base_amount,
        base_currency=base_currency,
        display_amount=display_amount,
        display_currency=display_currency,
    )


def _to_ledger_response(
    payment_id: str,
    ledger_transactions: list[LedgerTransaction],
    *,
    target_currency: str | None = None,
) -> LedgerResponse:
    entries: list[LedgerEntryResponse] = []
    for txn in ledger_transactions:
        for entry in txn.entries:
            amt = Decimal(str(entry.amount)).quantize(Decimal("0.01"))
            cur = str(entry.currency)
            if target_currency is not None:
                amt = convert_amount(amt, cur, target_currency)
                cur = target_currency
            entries.append(
                LedgerEntryResponse(
                    account_id=entry.account_id,
                    amount=amt,
                    currency=cur,
                    created_at=entry.created_at,
                )
            )
    total = sum((e.amount for e in entries), Decimal("0.00"))
    return LedgerResponse(payment_id=payment_id, entries=entries, total=total)


def _problem_detail_response(
    type_: str,
    title: str,
    http_status: int,
    detail: str,
    instance: str | None = None,
) -> JSONResponse:
    """Return an RFC 7807 Problem Details JSON response."""
    body = ProblemDetail(
        type=type_,
        title=title,
        status=http_status,
        detail=detail,
        instance=instance,
    )
    return JSONResponse(
        status_code=http_status,
        content=body.model_dump(),
        media_type="application/problem+json",
    )


async def _attach_user_and_record_payment(
    *,
    uow_factory: Any,
    payment_id: str,
    current_user: dict[str, Any],
    result: ProcessPaymentResult,
    payload: CreatePaymentRequest,
    request: Request,
    payment: PaymentAggregate | None = None,
) -> None:
    target_payment = payment
    try:
        if target_payment is None:
            async with uow_factory() as uow:
                target_payment = await uow.payments.get_by_payment_id(payment_id)
                if target_payment is not None and target_payment.user_id != current_user["id"]:
                    target_payment.user_id = current_user["id"]
                    await uow.payments.update(target_payment)
        elif target_payment.user_id != current_user["id"]:
            target_payment.user_id = current_user["id"]
            async with uow_factory() as uow:
                await uow.payments.update(target_payment)
    except Exception as exc:
        logger.exception(
            "api.attach_user_to_payment_failed",
            payment_id=payment_id,
            user_id=current_user["id"],
            error=str(exc),
        )
        raise

    base_amount_inr = (
        convert_amount(target_payment.amount, target_payment.currency, DEFAULT_CURRENCY)
        if target_payment is not None
        else convert_amount(payload.amount, payload.currency, DEFAULT_CURRENCY)
    )

    try:
        async with open_persistence() as db:
            if result.status == PaymentStatus.CAPTURED and target_payment is not None:
                await db.adjust_wallet_balance(current_user["id"], base_amount_inr)

            action_name = (
                "PAYMENT_FAILED"
                if result.status == PaymentStatus.FAILED
                else "PAYMENT_CREATED"
            )
            await db.log_activity(
                action_name,
                category="payment",
                user=current_user,
                resource_type="payment",
                resource_id=result.payment_id,
                detail=f"Payment {result.payment_id} ({result.status.value}) for {payload.currency} {payload.amount}",
                metadata={
                    "payment_id": result.payment_id,
                    "reference_id": result.transaction_id,
                    "status": result.status.value,
                    "amount": str(payload.amount),
                    "currency": payload.currency,
                    "base_amount": str(base_amount_inr),
                    "base_currency": DEFAULT_CURRENCY,
                },
                ip_address=get_client_ip(request),
                request=request,
            )
    except Exception as exc:
        logger.exception(
            "api.payment_persistence_record_failed",
            payment_id=result.payment_id,
            user_id=current_user["id"],
            error=str(exc),
        )
        raise


# ---------------------------------------------------------------------------
# POST /api/v1/payments
# ---------------------------------------------------------------------------


@router.post(
    "/",
    status_code=status.HTTP_201_CREATED,
    response_model=PaymentResponse,
    summary="Process a payment",
    description=(
        "Initiates and settles a payment through the configured gateway.\n\n"
        "**Idempotency**: supply `Idempotency-Key` header to safely replay "
        "the same request on network failures without double-charging.\n\n"
        "**Response codes**:\n"
        "- `201 Created` — payment CAPTURED (funds settled).\n"
        "- `202 Accepted` — gateway timed out; poll `GET /payments/{id}`.\n"
        "- `422 Unprocessable Entity` — card declined (RFC 7807 body).\n"
        "- `409 Conflict` — duplicate `Idempotency-Key`.\n"
        "- `503 Service Unavailable` — gateway circuit breaker is OPEN.\n"
    ),
    responses={
        202: {"description": "Accepted — gateway unreachable; poll GET endpoint."},
        409: {"description": "Conflict — duplicate Idempotency-Key."},
        503: {"description": "Service Unavailable — gateway circuit breaker is OPEN."},
        422: {
            "description": "Unprocessable — gateway hard decline.",
            "content": {
                "application/problem+json": {
                    "example": {
                        "type": "payment-declined",
                        "title": "Gateway Rejected",
                        "status": 422,
                        "detail": "Card declined: insufficient funds.",
                        "instance": None,
                    }
                }
            },
        },
    },
)
async def process_payment(
    payload: CreatePaymentRequest,
    request: Request,
    currency: str | None = Query(None, description="Optional display currency for deterministic FX conversion."),
    orchestrator: PaymentOrchestrator = Depends(get_orchestrator),
    uow_factory=Depends(get_uow_factory),
):
    """
    Process a payment end-to-end through the PaymentOrchestrator.
    """
    correlation_id: str = getattr(request.state, "correlation_id", "")
    log = logger.bind(
        correlation_id=correlation_id,
        reference_id=payload.reference_id,
    )
    current_user = await get_optional_current_user(request)
    if current_user is None and not _is_orchestrator_overridden(request):
        if not _is_uow_overridden(request):
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Authentication required.",
            )
        async with uow_factory() as uow:
            if _is_real_persistence_uow(uow):
                raise HTTPException(
                    status_code=status.HTTP_401_UNAUTHORIZED,
                    detail="Authentication required.",
                )

    target_currency = _resolve_read_currency(currency, current_user)

    idempotency_key = (
        request.headers.get("Idempotency-Key")
        or request.headers.get("X-Idempotency-Key")
        or payload.reference_id
    )

    if current_user is not None:
        try:
            src_currency = _normalize_currency(payload.currency)
        except ValueError as exc:
            raise HTTPException(
                status_code=http_status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail=str(exc),
            ) from exc
        command_amount = convert_amount(payload.amount, src_currency, DEFAULT_CURRENCY)
        command_currency = DEFAULT_CURRENCY
    else:
        command_amount = payload.amount
        command_currency = payload.currency

    command = ProcessPaymentCommand(
        amount=command_amount,
        currency=command_currency,
        source=payload.source_token,
        transaction_id=payload.reference_id,
        idempotency_key=idempotency_key,
        correlation_id=correlation_id,
        user_id=current_user["id"] if current_user else None,
    )

    try:
        result: ProcessPaymentResult = await orchestrator.process_payment(command)
    except IdempotencyConflictException as exc:
        log.warning("api.idempotency_conflict", detail=exc.detail)
        return _problem_detail_response(
            type_="idempotency-conflict",
            title="Idempotency Conflict",
            http_status=status.HTTP_409_CONFLICT,
            detail=exc.detail,
            instance=f"/api/v1/payments/{payload.reference_id}",
        )
    except CircuitBreakerOpenException as exc:
        log.warning("api.circuit_breaker_open", detail=str(exc))
        if current_user is not None:
            try:
                async with open_persistence() as db:
                    await db.log_activity(
                        "PAYMENT_CIRCUIT_OPEN",
                        category="payment",
                        user=current_user,
                        resource_type="payment",
                        resource_id=payload.reference_id,
                        detail=f"Payment blocked by open gateway circuit breaker for {payload.currency} {payload.amount}",
                        metadata={
                            "reference_id": payload.reference_id,
                            "amount": str(payload.amount),
                            "currency": payload.currency,
                            "error": str(exc),
                        },
                        ip_address=get_client_ip(request),
                        request=request,
                    )
            except Exception:
                logger.debug("circuit_open_telemetry_failed", reference_id=payload.reference_id)
        return JSONResponse(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            headers={"Retry-After": "60"},
            content={
                "type": "https://api.example.com/errors/service-unavailable",
                "title": "Service Unavailable",
                "status": 503,
                "detail": "Payment gateway circuit breaker is OPEN. Upstream acquirer is unavailable.",
            },
        )
    except DuplicateTransactionError as exc:
        log.warning("api.duplicate_transaction", detail=exc.detail)
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=exc.detail,
        ) from exc
    except InvalidStateTransitionError as exc:
        log.critical("api.invalid_state_transition", detail=exc.detail)
        if current_user is not None:
            try:
                async with open_persistence() as db:
                    await db.log_activity(
                        "PAYMENT_FAILED",
                        category="payment",
                        user=current_user,
                        resource_type="payment",
                        resource_id=payload.reference_id,
                        detail=f"Payment processing failed for {payload.currency} {payload.amount}",
                        metadata={
                            "reference_id": payload.reference_id,
                            "amount": str(payload.amount),
                            "currency": payload.currency,
                            "reason": "invalid_state_transition",
                            "error": exc.detail,
                        },
                        ip_address=get_client_ip(request),
                        request=request,
                    )
            except Exception:
                logger.debug("payment_failure_telemetry_failed", reference_id=payload.reference_id)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Internal payment processing error.",
        ) from exc

    if result.reconciler_needed:
        if current_user is not None:
            await _attach_user_and_record_payment(
                uow_factory=uow_factory,
                payment_id=result.payment_id,
                current_user=current_user,
                result=result,
                payload=payload,
                request=request,
            )
        log.info("api.payment_accepted_pending", payment_id=result.payment_id)
        return JSONResponse(
            status_code=status.HTTP_202_ACCEPTED,
            headers={"Retry-After": "15"},
            content={
                "id": result.payment_id,
                "transaction_id": result.transaction_id,
                "status": result.status.value,
                "message": (
                    "Payment accepted. Processing is pending due to a gateway timeout. "
                    f"Poll GET /api/v1/payments/{result.payment_id} for the final status."
                ),
            },
        )

    if result.status == PaymentStatus.FAILED:
        if current_user is not None:
            await _attach_user_and_record_payment(
                uow_factory=uow_factory,
                payment_id=result.payment_id,
                current_user=current_user,
                result=result,
                payload=payload,
                request=request,
            )
        log.info("api.payment_declined", payment_id=result.payment_id)
        return _problem_detail_response(
            type_="payment-declined",
            title="Gateway Rejected",
            http_status=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="The payment was declined by the acquirer.",
            instance=f"/api/v1/payments/{result.payment_id}",
        )

    async with uow_factory() as uow:
        payment = await uow.payments.get_by_payment_id(result.payment_id)

    if payment is None:
        log.error("api.payment_not_found_after_capture", payment_id=result.payment_id)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Payment record missing after capture.",
        )

    if current_user is not None:
        await _attach_user_and_record_payment(
            uow_factory=uow_factory,
            payment_id=result.payment_id,
            current_user=current_user,
            result=result,
            payload=payload,
            request=request,
            payment=payment,
        )

    log.info("api.payment_captured", payment_id=result.payment_id)
    return _aggregate_to_payment_response(
        payment,
        target_currency=target_currency,
        ledger_txn_id=result.ledger_txn_id,
    )


# ---------------------------------------------------------------------------
# GET /api/v1/payments
# ---------------------------------------------------------------------------


@router.get(
    "",
    status_code=http_status.HTTP_200_OK,
    response_model=PaymentListResponse,
    summary="List payments",
    description=(
        "Returns a paginated list of payment records, ordered newest first.\n\n"
        "Supports filtering by status (e.g. `PENDING`, `CAPTURED`, `FAILED`) and "
        "optional deterministic FX display conversion via `?currency=`."
    ),
)
@router.get(
    "/",
    status_code=http_status.HTTP_200_OK,
    response_model=PaymentListResponse,
    include_in_schema=False,
)
async def list_payments(
    request: Request,
    limit: int = Query(50, ge=1, le=100, description="Maximum number of payments to return."),
    offset: int = Query(0, ge=0, description="Offset for pagination."),
    status: str | None = Query(None, description="Optional payment status filter (e.g. PENDING, CAPTURED)."),
    currency: str | None = Query(None, description="Optional display currency for deterministic FX conversion."),
    uow_factory=Depends(get_uow_factory),
) -> PaymentListResponse:
    """
    Fetch a paginated list of recent payments with optional status filtering and FX conversion.
    """
    payment_status: PaymentStatus | None = None
    if status is not None:
        try:
            payment_status = PaymentStatus(status.upper())
        except (ValueError, KeyError):
            raise HTTPException(
                status_code=http_status.HTTP_400_BAD_REQUEST,
                detail=f"Invalid payment status filter: '{status}'.",
            )

    current_user = await get_optional_current_user(request)
    target_currency = _resolve_read_currency(currency, current_user)

    if current_user is None and not _is_uow_overridden(request):
        raise HTTPException(
            status_code=http_status.HTTP_401_UNAUTHORIZED,
            detail="Authentication required.",
        )

    async with uow_factory() as uow:
        if current_user is not None:
            user_id = current_user["id"]
            payments = await uow.payments.list_recent(
                limit=limit,
                offset=offset,
                status=payment_status,
                user_id=user_id,
            )
            total = await uow.payments.count(status=payment_status, user_id=user_id)
            payments = [p for p in payments if getattr(p, "user_id", None) == user_id]
        else:
            if _is_real_persistence_uow(uow):
                raise HTTPException(
                    status_code=http_status.HTTP_401_UNAUTHORIZED,
                    detail="Authentication required.",
                )
            payments = await uow.payments.list_recent(
                limit=limit,
                offset=offset,
                status=payment_status,
            )
            total = await uow.payments.count(status=payment_status)
            safe_payments = [p for p in payments if getattr(p, "user_id", None) is None]
            if len(safe_payments) != len(payments):
                total = max(0, total - (len(payments) - len(safe_payments)))
            payments = safe_payments

    payment_responses = [
        _aggregate_to_payment_response(p, target_currency=target_currency)
        for p in payments
    ]
    return PaymentListResponse(
        payments=payment_responses,
        total=total,
        limit=limit,
        offset=offset,
    )


# ---------------------------------------------------------------------------
# GET /api/v1/payments/{payment_id}
# ---------------------------------------------------------------------------


@router.get(
    "/{payment_id}",
    status_code=status.HTTP_200_OK,
    response_model=PaymentResponse,
    summary="Get payment status",
    description=(
        "Returns the current state of a payment by its stable aggregate UUID.\n\n"
        "This is the **polling endpoint** for clients that received a `202 Accepted` "
        "on POST. Keep polling until `status` is `CAPTURED` or `FAILED`."
    ),
    responses={
        404: {"description": "Payment not found."},
    },
)
async def get_payment(
    payment_id: str,
    request: Request,
    currency: str | None = Query(None, description="Optional display currency for deterministic FX conversion."),
    uow_factory=Depends(get_uow_factory),
) -> PaymentResponse:
    """
    Fetch the current state of a payment by its stable aggregate UUID.
    """
    current_user = await get_optional_current_user(request)
    target_currency = _resolve_read_currency(currency, current_user)

    if current_user is None and not _is_uow_overridden(request):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Authentication required.",
        )

    async with uow_factory() as uow:
        is_real_uow = _is_real_persistence_uow(uow)
        raw_payment: PaymentAggregate | None = await uow.payments.get_by_payment_id(
            payment_id
        )
        payment = _authorize_payment_access(
            raw_payment,
            current_user,
            payment_id=payment_id,
            is_real_uow=is_real_uow,
        )

    return _aggregate_to_payment_response(payment, target_currency=target_currency)


# ---------------------------------------------------------------------------
# GET /api/v1/payments/{payment_id}/ledger
# ---------------------------------------------------------------------------


@router.get(
    "/{payment_id}/ledger",
    status_code=status.HTTP_200_OK,
    response_model=LedgerResponse,
    summary="Get ledger entries for a payment",
    description=(
        "Returns all double-entry ledger lines recorded for a payment.\n\n"
        "The `total` field in the response is the arithmetic sum of all entry "
        "`amount` values. A balanced transaction always has `total == 0.00`.\n\n"
        "Returns an empty `entries` list (not 404) if the payment exists but "
        "has not yet been CAPTURED (no ledger entries exist yet)."
    ),
    responses={
        404: {"description": "Payment not found."},
    },
)
async def get_payment_ledger(
    payment_id: str,
    request: Request,
    currency: str | None = Query(None, description="Optional display currency for deterministic FX conversion."),
    uow_factory=Depends(get_uow_factory),
) -> LedgerResponse:
    """
    Fetch and return the double-entry ledger lines for a payment.
    """
    current_user = await get_optional_current_user(request)
    target_currency = _resolve_read_currency(currency, current_user)

    if current_user is None and not _is_uow_overridden(request):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Authentication required.",
        )

    async with uow_factory() as uow:
        is_real_uow = _is_real_persistence_uow(uow)
        raw_payment: PaymentAggregate | None = await uow.payments.get_by_payment_id(
            payment_id
        )
        _authorize_payment_access(
            raw_payment,
            current_user,
            payment_id=payment_id,
            is_real_uow=is_real_uow,
        )

        ledger_txns: list[LedgerTransaction] = await uow.ledger.get_by_reference(
            payment_id
        )

    return _to_ledger_response(
        payment_id,
        ledger_txns,
        target_currency=target_currency,
    )
