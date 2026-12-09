"""
presentation/api/v1/account.py
-------------------------------
User-scoped dashboard, settings, payment instruments (cards & VPAs),
payouts, payment links, disputes, and frontend activity logging endpoints.
"""
from __future__ import annotations

import secrets
import uuid
from decimal import Decimal
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response, status

from core.security import create_user_token
from domain.services.fx import DEFAULT_CURRENCY, _normalize_currency, convert_amount
from presentation.api.v1.auth import (
    _convert_item_monetary,
    _set_user_session_cookie,
    build_user_dashboard,
    get_client_ip,
    get_optional_current_user,
    open_persistence,
    require_current_user,
    sanitize_user_public,
)
from presentation.api.v1.schemas import (
    AccountSettingsPatchRequest,
    ActivityLogRequest,
    AddCardRequest,
    AddVpaRequest,
    CreateDisputeRequest,
    CreatePaymentLinkRequest,
    CreatePayoutRequest,
    MerchantOnboardingRequest,
    PublicTelemetryEventRequest,
)

router = APIRouter(prefix="/account", tags=["Account v1"])
activity_router = APIRouter(tags=["Activity v1"])


def _build_settings_dict(user: dict[str, Any]) -> dict[str, Any]:
    pref_curr = user.get("preferred_currency", DEFAULT_CURRENCY)
    return {
        "preferred_currency": pref_curr,
        "currency": pref_curr,
        "theme": user.get("theme", "dark"),
        "timezone": user.get("timezone", "Asia/Kolkata"),
        "gateway_cascade": user.get(
            "gateway_cascade", "HDFC Nodal -> ICICI Acquirer -> Axis Backup"
        ),
        "payout_rail": user.get("payout_rail", "IMPS"),
        "bank_name": user.get("bank_name"),
        "ifsc": user.get("ifsc"),
        "account_number": user.get("account_number"),
        "vpa": user.get("vpa"),
        "business_name": user.get("business_name"),
        "gstin": user.get("gstin"),
        "name": user.get("name"),
        "phone": user.get("phone"),
        "email": user.get("email"),
    }


def _infer_activity_category(action: str, provided: str | None) -> str:
    if provided and provided.strip():
        return provided.strip().lower()
    lowered = action.strip().lower()
    if any(k in lowered for k in ("currency", "theme", "setting")):
        return "settings"
    if any(k in lowered for k in ("auth", "login", "logout", "register", "sign")):
        return "auth"
    if any(k in lowered for k in ("refund",)):
        return "refund"
    if any(k in lowered for k in ("payout", "disburs")):
        return "payout"
    if any(k in lowered for k in ("dispute", "claim")):
        return "dispute"
    if any(k in lowered for k in ("card", "vpa", "vault")):
        return "vault"
    if any(k in lowered for k in ("payment", "link", "checkout")):
        return "payment"
    if any(k in lowered for k in ("page", "nav", "role_switch", "timeframe", "export")):
        return "navigation"
    return "general"


# ---------------------------------------------------------------------------
# Dashboard & Settings
# ---------------------------------------------------------------------------


@router.get("/dashboard", summary="Get user-scoped dashboard with deterministic FX")
async def get_account_dashboard(
    currency: str | None = Query(
        None,
        description="Optional ISO 4217 display currency override (e.g. INR, USD, EUR).",
    ),
    current_user: dict[str, Any] = Depends(require_current_user),
) -> dict[str, Any]:
    target_currency: str | None = None
    if currency is not None:
        try:
            target_currency = _normalize_currency(currency)
        except ValueError as exc:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=str(exc),
            ) from exc

    async with open_persistence() as db:
        fresh_user = await db.get_user_by_id(current_user["id"]) or current_user
        return await build_user_dashboard(db, fresh_user, target_currency=target_currency)


@router.get("/settings", summary="Get account settings")
async def get_account_settings(
    current_user: dict[str, Any] = Depends(require_current_user),
) -> dict[str, Any]:
    return {
        "settings": _build_settings_dict(current_user),
        "user": sanitize_user_public(current_user),
    }


@router.patch("/settings", summary="Update account settings and preferences")
async def patch_account_settings(
    payload: AccountSettingsPatchRequest,
    request: Request,
    current_user: dict[str, Any] = Depends(require_current_user),
) -> dict[str, Any]:
    updates: dict[str, Any] = {}

    raw_currency = payload.preferred_currency if payload.preferred_currency is not None else payload.currency
    if raw_currency is not None:
        try:
            updates["preferred_currency"] = _normalize_currency(raw_currency)
        except ValueError as exc:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail=str(exc),
            ) from exc

    if payload.theme is not None:
        theme_norm = payload.theme.strip().lower()
        if theme_norm not in {"dark", "light"}:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail="Theme must be 'dark' or 'light'.",
            )
        updates["theme"] = theme_norm

    for field_name in (
        "timezone",
        "gateway_cascade",
        "payout_rail",
        "bank_name",
        "ifsc",
        "account_number",
        "vpa",
        "business_name",
        "gstin",
        "name",
        "phone",
    ):
        val = getattr(payload, field_name)
        if val is not None:
            cleaned = val.strip() if isinstance(val, str) else val
            if field_name in ("ifsc", "gstin", "payout_rail") and isinstance(cleaned, str):
                cleaned = cleaned.upper()
            updates[field_name] = cleaned

    # Explicitly prevent silent role promotion via settings updates (must use /merchant-onboarding)
    updates.pop("role", None)

    ip_addr = get_client_ip(request)

    async with open_persistence() as db:
        updated_user = await db.update_user(current_user["id"], updates)
        if updated_user is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Account not found.",
            )

        non_pref_keys = [k for k in updates if k not in {"preferred_currency", "theme"}]
        if "preferred_currency" in updates:
            await db.log_activity(
                "SETTINGS_CURRENCY_UPDATED",
                category="settings",
                user=updated_user,
                resource_type="user",
                resource_id=updated_user["id"],
                detail=f"Preferred currency updated to {updates['preferred_currency']}",
                metadata={"preferred_currency": updates["preferred_currency"]},
                ip_address=ip_addr,
                request=request,
            )
        if "theme" in updates:
            await db.log_activity(
                "SETTINGS_THEME_UPDATED",
                category="settings",
                user=updated_user,
                resource_type="user",
                resource_id=updated_user["id"],
                detail=f"Theme updated to {updates['theme']}",
                metadata={"theme": updates["theme"]},
                ip_address=ip_addr,
                request=request,
            )
        if non_pref_keys or not updates:
            await db.log_activity(
                "SETTINGS_UPDATED",
                category="settings",
                user=updated_user,
                resource_type="user",
                resource_id=updated_user["id"],
                detail="Updated account configuration settings",
                metadata={"updated_fields": sorted(updates.keys())},
                ip_address=ip_addr,
                request=request,
            )

        dashboard = await build_user_dashboard(db, updated_user)

    return {
        "settings": _build_settings_dict(updated_user),
        "user": sanitize_user_public(updated_user),
        "dashboard": dashboard,
    }


@router.post(
    "/merchant-onboarding",
    summary="Complete merchant KYC/settlement onboarding and upgrade consumer role to merchant",
)
async def complete_merchant_onboarding(
    payload: MerchantOnboardingRequest,
    request: Request,
    response: Response,
    current_user: dict[str, Any] = Depends(require_current_user),
) -> dict[str, Any]:
    updates: dict[str, Any] = {
        "role": "merchant",
        "business_name": payload.business_name,
        "bank_name": payload.bank_name,
        "ifsc": payload.ifsc,
        "account_number": payload.account_number,
        "payout_rail": payload.payout_rail,
    }
    if "gstin" in payload.model_fields_set or current_user.get("gstin") is None:
        updates["gstin"] = payload.gstin

    async with open_persistence() as db:
        updated_user = await db.update_user(current_user["id"], updates)
        if updated_user is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Account not found.",
            )

        access_token = create_user_token(updated_user["id"], role="merchant")
        _set_user_session_cookie(response, access_token)

        await db.log_activity(
            "MERCHANT_ONBOARDING_COMPLETED",
            category="auth",
            user=updated_user,
            resource_type="user",
            resource_id=updated_user["id"],
            detail=f"Completed merchant onboarding for {updates['business_name']}",
            metadata={
                "business_name": updates["business_name"],
                "bank_name": updates["bank_name"],
                "payout_rail": updates["payout_rail"],
                "has_gstin": bool(updated_user.get("gstin")),
            },
            ip_address=get_client_ip(request),
            request=request,
        )
        dashboard = await build_user_dashboard(db, updated_user)

    return {
        "user": sanitize_user_public(updated_user),
        "dashboard": dashboard,
        "access_token": access_token,
    }


# ---------------------------------------------------------------------------
# Cards & VPAs
# ---------------------------------------------------------------------------


@router.post("/cards", status_code=status.HTTP_201_CREATED, summary="Add tokenized card")
async def add_card(
    payload: AddCardRequest,
    request: Request,
    current_user: dict[str, Any] = Depends(require_current_user),
) -> dict[str, Any]:
    last4 = "".join(ch for ch in payload.last4 if ch.isdigit())[-4:]
    if len(last4) != 4:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="Card last4 must contain 4 digits.",
        )

    card_payload = {
        "network": payload.network.strip(),
        "brand": (payload.brand or f"{payload.bank or 'HDFC Bank'} {payload.network} Card").strip(),
        "bank": (payload.bank or "HDFC Bank").strip(),
        "last4": last4,
        "expiry": payload.expiry.strip(),
        "holder": (payload.holder or current_user.get("name") or "Account Holder").strip(),
        "token": f"tok_{payload.network.strip().lower()}_{last4}_{secrets.token_hex(3)}",
        "status": "ACTIVE",
    }

    async with open_persistence() as db:
        item = await db.add_state_item(current_user["id"], "card", card_payload)
        card_out = {"id": item["id"], "created_at": item["created_at"], **item["payload"]}
        await db.log_activity(
            "CARD_ADDED",
            category="vault",
            user=current_user,
            resource_type="card",
            resource_id=item["id"],
            detail=f"Added {card_payload['network']} card ending in {last4}",
            metadata={"network": card_payload["network"], "last4": last4},
            ip_address=get_client_ip(request),
            request=request,
        )
        dashboard = await build_user_dashboard(db, current_user)

    return {"card": card_out, "dashboard": dashboard}


@router.post("/cards/{card_id}/toggle-lock", summary="Lock or unlock a saved card")
async def toggle_card_lock(
    card_id: str,
    request: Request,
    current_user: dict[str, Any] = Depends(require_current_user),
) -> dict[str, Any]:
    async with open_persistence() as db:
        cards = await db.list_state_items(current_user["id"], item_type="card")
        target = next((c for c in cards if c["id"] == card_id), None)
        if target is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Card '{card_id}' not found.",
            )

        updated_payload = dict(target["payload"])
        prev_status = str(updated_payload.get("status", "ACTIVE")).upper()
        next_status = "LOCKED" if prev_status != "LOCKED" else "ACTIVE"
        updated_payload["status"] = next_status

        updated_item = await db.update_state_item(current_user["id"], card_id, updated_payload)
        if updated_item is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Card '{card_id}' not found.",
            )

        card_out = {
            "id": updated_item["id"],
            "created_at": updated_item["created_at"],
            **updated_item["payload"],
        }
        await db.log_activity(
            "CARD_LOCK_TOGGLED",
            category="vault",
            user=current_user,
            resource_type="card",
            resource_id=card_id,
            detail=f"Card {card_id} status changed to {next_status}",
            metadata={"card_id": card_id, "status": next_status},
            ip_address=get_client_ip(request),
            request=request,
        )
        dashboard = await build_user_dashboard(db, current_user)

    return {"card": card_out, "dashboard": dashboard}


@router.delete("/cards/{card_id}", summary="Delete a saved card")
async def delete_card(
    card_id: str,
    request: Request,
    current_user: dict[str, Any] = Depends(require_current_user),
) -> dict[str, Any]:
    async with open_persistence() as db:
        deleted = await db.delete_state_item(current_user["id"], card_id)
        if not deleted:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Card '{card_id}' not found.",
            )
        await db.log_activity(
            "CARD_REMOVED",
            category="vault",
            user=current_user,
            resource_type="card",
            resource_id=card_id,
            detail=f"Removed saved card {card_id}",
            metadata={"card_id": card_id},
            ip_address=get_client_ip(request),
            request=request,
        )
        dashboard = await build_user_dashboard(db, current_user)

    return {"deleted": True, "card_id": card_id, "dashboard": dashboard}


@router.post("/vpas", status_code=status.HTTP_201_CREATED, summary="Link a UPI VPA handle")
async def add_vpa(
    payload: AddVpaRequest,
    request: Request,
    current_user: dict[str, Any] = Depends(require_current_user),
) -> dict[str, Any]:
    vpa_clean = payload.vpa.strip().lower()
    if "@" not in vpa_clean:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="A valid UPI VPA handle (e.g. name@okhdfcbank) is required.",
        )

    vpa_payload = {
        "vpa": vpa_clean,
        "bank": payload.bank.strip(),
        "primary": bool(payload.primary),
        "status": "VERIFIED",
    }

    async with open_persistence() as db:
        item = await db.add_state_item(current_user["id"], "vpa", vpa_payload)
        vpa_out = {"id": item["id"], "created_at": item["created_at"], **item["payload"]}
        await db.log_activity(
            "VPA_LINKED",
            category="vault",
            user=current_user,
            resource_type="vpa",
            resource_id=item["id"],
            detail=f"Linked UPI VPA {vpa_clean}",
            metadata={"vpa": vpa_clean, "bank": vpa_payload["bank"]},
            ip_address=get_client_ip(request),
            request=request,
        )
        dashboard = await build_user_dashboard(db, current_user)

    return {"vpa_entry": vpa_out, "vpa": vpa_out, "dashboard": dashboard}


# ---------------------------------------------------------------------------
# Payouts, Payment Links, Disputes
# ---------------------------------------------------------------------------


@router.post("/payouts", status_code=status.HTTP_201_CREATED, summary="Initiate IMPS/NEFT/RTGS payout")
async def create_payout(
    payload: CreatePayoutRequest,
    request: Request,
    current_user: dict[str, Any] = Depends(require_current_user),
) -> dict[str, Any]:
    if (current_user.get("role") or "").lower() != "merchant":
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Merchant onboarding required to perform merchant operations.",
        )

    try:
        src_currency = _normalize_currency(payload.currency)
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=str(exc),
        ) from exc

    amount_inr = convert_amount(payload.amount, src_currency, DEFAULT_CURRENCY)
    rail = (payload.rail or current_user.get("payout_rail") or "IMPS").strip().upper()
    payout_id = f"po_{rail.lower()}_{uuid.uuid4().hex[:8]}"
    utr = f"HDFCR5{secrets.randbelow(900000000000) + 100000000000}"

    async with open_persistence() as db:
        fresh_user = await db.get_user_by_id(current_user["id"]) or current_user
        current_bal = Decimal(str(fresh_user.get("wallet_balance", "0.00")))
        if current_bal < amount_inr:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail="Insufficient wallet balance for payout.",
            )

        try:
            updated_user = await db.adjust_wallet_balance(current_user["id"], -amount_inr)
        except ValueError as exc:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail=str(exc) or "Insufficient wallet balance for payout.",
            ) from exc
        if updated_user is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Account not found.",
            )
        payout_payload = {
            "payout_id": payout_id,
            "amount": str(amount_inr),
            "currency": DEFAULT_CURRENCY,
            "requested_amount": str(Decimal(str(payload.amount)).quantize(Decimal("0.01"))),
            "requested_currency": src_currency,
            "rail": rail,
            "bank": (payload.bank or fresh_user.get("bank_name") or "HDFC Bank").strip(),
            "ifsc": (payload.ifsc or fresh_user.get("ifsc") or "HDFC0000128").strip().upper(),
            "account_number": payload.account_number or fresh_user.get("account_number") or "",
            "utr": utr,
            "status": "SETTLED",
        }
        item = await db.add_state_item(current_user["id"], "payout", payout_payload)
        user_curr = _normalize_currency(
            (updated_user or fresh_user).get("preferred_currency") or DEFAULT_CURRENCY
        )
        payout_out = _convert_item_monetary(item, user_curr, id_alias_key="payout_id")

        await db.log_activity(
            "PAYOUT_INITIATED",
            category="payout",
            user=updated_user or fresh_user,
            resource_type="payout",
            resource_id=item["id"],
            detail=f"Settled {rail} payout of ₹{amount_inr} (UTR: {utr})",
            metadata={
                "payout_id": payout_id,
                "amount_inr": str(amount_inr),
                "base_amount": str(amount_inr),
                "base_currency": DEFAULT_CURRENCY,
                "requested_currency": src_currency,
                "rail": rail,
            },
            ip_address=get_client_ip(request),
            request=request,
        )
        dashboard = await build_user_dashboard(db, updated_user or fresh_user)

    return {"payout": payout_out, "dashboard": dashboard}


@router.post("/links", status_code=status.HTTP_201_CREATED, summary="Create a hosted payment link")
async def create_payment_link(
    payload: CreatePaymentLinkRequest,
    request: Request,
    current_user: dict[str, Any] = Depends(require_current_user),
) -> dict[str, Any]:
    if (current_user.get("role") or "").lower() != "merchant":
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Merchant onboarding required to perform merchant operations.",
        )

    try:
        src_currency = _normalize_currency(payload.currency)
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=str(exc),
        ) from exc

    link_id = payload.reference_id or f"lnk_{uuid.uuid4().hex[:8]}"
    amount_str = str(Decimal(str(payload.amount)).quantize(Decimal("0.01")))
    amount_inr = convert_amount(payload.amount, src_currency, DEFAULT_CURRENCY)
    title = (payload.title or payload.description or f"Invoice {link_id}").strip()
    url = payload.url or f"/checkout?ref={link_id}&amount={amount_str}&cur={src_currency}"

    link_payload = {
        "link_id": link_id,
        "title": title,
        "description": payload.description or title,
        "amount": str(amount_inr),
        "currency": DEFAULT_CURRENCY,
        "requested_amount": amount_str,
        "requested_currency": src_currency,
        "expiry": payload.expiry or "7d",
        "url": url,
        "status": "ACTIVE",
    }

    async with open_persistence() as db:
        item = await db.add_state_item(current_user["id"], "link", link_payload)
        user_curr = _normalize_currency(current_user.get("preferred_currency") or DEFAULT_CURRENCY)
        link_out = _convert_item_monetary(item, user_curr, id_alias_key="link_id")

        await db.log_activity(
            "PAYMENT_LINK_CREATED",
            category="payment",
            user=current_user,
            resource_type="link",
            resource_id=item["id"],
            detail=f"Created payment link {link_id} for {src_currency} {amount_str}",
            metadata={
                "link_id": link_id,
                "amount": amount_str,
                "currency": src_currency,
                "base_amount": str(amount_inr),
                "base_currency": DEFAULT_CURRENCY,
            },
            ip_address=get_client_ip(request),
            request=request,
        )
        dashboard = await build_user_dashboard(db, current_user)

    return {"link": link_out, "dashboard": dashboard}


@router.post("/disputes", status_code=status.HTTP_201_CREATED, summary="Raise a payment dispute or claim")
async def create_dispute(
    payload: CreateDisputeRequest,
    request: Request,
    current_user: dict[str, Any] = Depends(require_current_user),
) -> dict[str, Any]:
    try:
        src_currency = _normalize_currency(payload.currency)
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=str(exc),
        ) from exc

    dispute_id = f"dsp_{uuid.uuid4().hex[:8]}"
    amount_str = str(Decimal(str(payload.amount)).quantize(Decimal("0.01")))
    amount_inr = convert_amount(payload.amount, src_currency, DEFAULT_CURRENCY)

    dispute_payload = {
        "dispute_id": dispute_id,
        "payment_id": payload.payment_id.strip(),
        "amount": str(amount_inr),
        "currency": DEFAULT_CURRENCY,
        "requested_amount": amount_str,
        "requested_currency": src_currency,
        "reason": payload.reason.strip(),
        "bank": (payload.bank or current_user.get("bank_name") or "HDFC Bank").strip(),
        "status": "OPEN",
    }

    async with open_persistence() as db:
        item = await db.add_state_item(current_user["id"], "dispute", dispute_payload)
        user_curr = _normalize_currency(current_user.get("preferred_currency") or DEFAULT_CURRENCY)
        dispute_out = _convert_item_monetary(item, user_curr, id_alias_key="dispute_id")

        await db.log_activity(
            "DISPUTE_RAISED",
            category="dispute",
            user=current_user,
            resource_type="dispute",
            resource_id=item["id"],
            detail=f"Raised dispute {dispute_id} on payment {payload.payment_id}",
            metadata={
                "dispute_id": dispute_id,
                "payment_id": payload.payment_id,
                "amount": amount_str,
            },
            ip_address=get_client_ip(request),
            request=request,
        )
        dashboard = await build_user_dashboard(db, current_user)

    return {"dispute": dispute_out, "dashboard": dashboard}


# ---------------------------------------------------------------------------
# Client Telemetry / Activity Ingestion
# ---------------------------------------------------------------------------


@activity_router.post(
    "/activity",
    status_code=status.HTTP_201_CREATED,
    summary="Record authenticated user activity event",
)
async def log_client_activity(
    payload: ActivityLogRequest,
    request: Request,
    current_user: dict[str, Any] = Depends(require_current_user),
) -> dict[str, Any]:
    extra_meta = dict(payload.model_extra or {})
    merged_meta = {**extra_meta, **(payload.metadata or {})}
    category = _infer_activity_category(payload.action, payload.category)

    async with open_persistence() as db:
        entry = await db.log_activity(
            payload.action.strip(),
            category=category,
            user=current_user,
            resource_type=payload.resource_type,
            resource_id=payload.resource_id,
            detail=payload.detail or f"User action: {payload.action}",
            metadata=merged_meta,
            ip_address=get_client_ip(request),
            request=request,
        )

    return {"recorded": True, "activity": entry}


@activity_router.post(
    "/telemetry/event",
    status_code=status.HTTP_201_CREATED,
    summary="Record pre-auth or guest frontend telemetry event",
)
async def log_public_telemetry_event(
    payload: PublicTelemetryEventRequest,
    request: Request,
) -> dict[str, Any]:
    current_user = await get_optional_current_user(request)
    category = _infer_activity_category(payload.action, payload.category)
    if category not in {"navigation", "auth", "settings", "general"}:
        category = "general"

    merged_meta = {
        **(payload.metadata or {}),
        "guest": current_user is None,
    }

    async with open_persistence() as db:
        entry = await db.log_activity(
            payload.action,
            category=category,
            user=current_user,
            resource_type=payload.resource_type,
            resource_id=payload.resource_id,
            detail=payload.detail or f"Telemetry event: {payload.action}",
            metadata=merged_meta,
            ip_address=get_client_ip(request),
            request=request,
        )

    return {"recorded": True, "activity": entry}
