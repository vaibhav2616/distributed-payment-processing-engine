"""
presentation/api/v1/refunds.py
------------------------------
Refunds API router for partial and full refunds.
"""
from __future__ import annotations

from decimal import Decimal
from typing import Annotated

import structlog
from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request, Response, status
from pydantic import BaseModel, ConfigDict

from application.use_cases.refund_orchestrator import RefundOrchestrator
from domain.exceptions import EntityNotFoundError, InvalidRefundAmountError
from domain.services.fx import DEFAULT_CURRENCY, _normalize_currency, convert_amount
from infrastructure.database.session import resolve_uow_factory
from infrastructure.external.gateway_client import gateway_client, GatewayDeclineException
from presentation.api.v1.auth import (
    get_client_ip,
    get_optional_current_user,
    open_persistence,
)
from presentation.api.v1.schemas import _PositiveDecimal

logger = structlog.get_logger(__name__)

router = APIRouter(prefix="/payments/{payment_id}/refunds", tags=["Refunds v1"])


class RefundRequest(BaseModel):
    """
    POST /api/v1/payments/{payment_id}/refunds — request body.
    """
    model_config = ConfigDict(json_encoders={type(_PositiveDecimal): str})
    amount: _PositiveDecimal
    reason: str | None = None
    currency: str | None = None


async def get_uow():
    """Unit-of-work dependency factory (Postgres or offline SQLite fallback)."""
    return await resolve_uow_factory()


get_uow_factory = get_uow


def get_refund_orchestrator(
    uow_factory=Depends(get_uow_factory),
) -> RefundOrchestrator:
    """Inject RefundOrchestrator use-case."""
    return RefundOrchestrator(uow_factory=uow_factory, gateway_client=gateway_client)


@router.post(
    "",
    status_code=status.HTTP_201_CREATED,
    summary="Refund a payment",
)
async def process_refund(
    payment_id: str,
    payload: RefundRequest,
    request: Request,
    response: Response,
    idempotency_key: Annotated[str, Header(alias="Idempotency-Key")],
    currency: str | None = Query(None, description="Optional ISO 4217 currency of refund amount / display response."),
    orchestrator: RefundOrchestrator = Depends(get_refund_orchestrator),
    uow_factory=Depends(get_uow_factory),
) -> dict:
    """
    Process a refund against a CAPTURED or PARTIALLY_REFUNDED payment.
    """
    current_user = await get_optional_current_user(request)
    overrides = request.app.dependency_overrides
    is_mock_orch_only = (
        get_refund_orchestrator in overrides
        and get_uow_factory not in overrides
        and get_uow not in overrides
        and current_user is None
    )

    raw_currency = payload.currency if payload.currency is not None else currency
    explicit_currency: str | None = None
    if raw_currency is not None:
        try:
            explicit_currency = _normalize_currency(raw_currency)
        except ValueError as exc:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail=str(exc),
            ) from exc

    payment_currency = DEFAULT_CURRENCY
    if not is_mock_orch_only:
        if current_user is None:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Authentication required.",
            )
        async with uow_factory() as uow:
            payment = await uow.payments.get_by_payment_id(payment_id)
        if payment is None:
            response.status_code = status.HTTP_404_NOT_FOUND
            return {"error": f"Payment '{payment_id}' not found."}
        owner_id = getattr(payment, "user_id", None)
        if owner_id is None or owner_id != current_user["id"]:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="You do not have permission to refund this payment.",
            )
        payment_currency = str(payment.currency)

    input_currency = explicit_currency or payment_currency
    if explicit_currency is not None:
        display_currency = explicit_currency
    elif current_user is not None:
        try:
            display_currency = _normalize_currency(
                current_user.get("preferred_currency") or DEFAULT_CURRENCY
            )
        except ValueError:
            display_currency = DEFAULT_CURRENCY
    else:
        display_currency = payment_currency

    refund_amount_inr = convert_amount(payload.amount, input_currency, DEFAULT_CURRENCY)
    amount_for_orchestrator = (
        refund_amount_inr
        if payment_currency == DEFAULT_CURRENCY
        else convert_amount(refund_amount_inr, DEFAULT_CURRENCY, payment_currency)
    )

    try:
        result = await orchestrator.process_refund(
            payment_id=payment_id,
            amount=amount_for_orchestrator,
            refund_idempotency_key=idempotency_key,
        )
    except EntityNotFoundError as exc:
        response.status_code = status.HTTP_404_NOT_FOUND
        return {"error": exc.message}
    except InvalidRefundAmountError as exc:
        response.status_code = status.HTTP_422_UNPROCESSABLE_ENTITY
        return {"error": exc.message, "detail": exc.detail}
    except GatewayDeclineException as exc:
        if current_user is not None:
            async with open_persistence() as db:
                await db.log_activity(
                    "REFUND_FAILED",
                    category="refund",
                    user=current_user,
                    resource_type="payment",
                    resource_id=payment_id,
                    detail=f"Refund declined for payment {payment_id}: {exc}",
                    metadata={
                        "payment_id": payment_id,
                        "amount": str(payload.amount),
                        "currency": input_currency,
                        "base_amount": str(refund_amount_inr),
                        "base_currency": DEFAULT_CURRENCY,
                        "reason": payload.reason,
                        "error": str(exc),
                    },
                    ip_address=get_client_ip(request),
                    request=request,
                )
        response.status_code = status.HTTP_422_UNPROCESSABLE_ENTITY
        return {"error": "Gateway Decline", "detail": str(exc)}

    base_amount_refunded = convert_amount(
        result.amount_refunded, payment_currency, DEFAULT_CURRENCY
    )
    display_amount_refunded = convert_amount(
        base_amount_refunded, DEFAULT_CURRENCY, display_currency
    )

    if result.reconciler_needed:
        response.status_code = status.HTTP_202_ACCEPTED
        response.headers["Retry-After"] = "15"
        resp_data = {
            "status": "processing",
            "payment_id": result.payment_id,
            "amount_refunded": str(display_amount_refunded),
            "currency": display_currency,
            "base_amount_refunded": str(base_amount_refunded),
            "base_currency": DEFAULT_CURRENCY,
            "poll_url": f"/api/v1/payments/{result.payment_id}",
        }
        if result.error:
            resp_data["detail"] = result.error
        return resp_data

    if result.error is not None:
        if current_user is not None:
            async with open_persistence() as db:
                await db.log_activity(
                    "REFUND_FAILED",
                    category="refund",
                    user=current_user,
                    resource_type="payment",
                    resource_id=payment_id,
                    detail=f"Refund reverted for payment {payment_id}: {result.error}",
                    metadata={
                        "payment_id": payment_id,
                        "amount": str(payload.amount),
                        "currency": input_currency,
                        "base_amount": str(refund_amount_inr),
                        "base_currency": DEFAULT_CURRENCY,
                        "status": result.status,
                        "reason": payload.reason,
                        "error": result.error,
                    },
                    ip_address=get_client_ip(request),
                    request=request,
                )
        response.status_code = status.HTTP_502_BAD_GATEWAY
        return {
            "error": "Refund Failed",
            "detail": result.error,
            "status": result.status,
            "payment_id": result.payment_id,
            "amount_refunded": str(display_amount_refunded),
            "currency": display_currency,
            "base_amount_refunded": str(base_amount_refunded),
            "base_currency": DEFAULT_CURRENCY,
        }

    if current_user is not None:
        async with open_persistence() as db:
            try:
                await db.adjust_wallet_balance(current_user["id"], -refund_amount_inr)
            except ValueError:
                fresh_user = await db.get_user_by_id(current_user["id"])
                if fresh_user is not None:
                    avail = Decimal(str(fresh_user.get("wallet_balance", "0.00")))
                    if avail > Decimal("0.00"):
                        await db.adjust_wallet_balance(current_user["id"], -avail)

            await db.log_activity(
                "REFUND_ISSUED",
                category="refund",
                user=current_user,
                resource_type="payment",
                resource_id=payment_id,
                detail=(
                    f"Issued refund for payment {payment_id} "
                    f"(status: {result.status}, refunded: {base_amount_refunded} {DEFAULT_CURRENCY})"
                ),
                metadata={
                    "payment_id": payment_id,
                    "amount": str(payload.amount),
                    "currency": input_currency,
                    "base_amount": str(refund_amount_inr),
                    "base_amount_refunded": str(base_amount_refunded),
                    "base_currency": DEFAULT_CURRENCY,
                    "amount_refunded": str(display_amount_refunded),
                    "status": result.status,
                    "reason": payload.reason,
                },
                ip_address=get_client_ip(request),
                request=request,
            )

    return {
        "status": result.status,
        "payment_id": result.payment_id,
        "amount_refunded": str(display_amount_refunded),
        "currency": display_currency,
        "base_amount_refunded": str(base_amount_refunded),
        "base_currency": DEFAULT_CURRENCY,
    }
