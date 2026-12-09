"""
presentation/api/v1/auth.py
----------------------------
Authentication, synthetic demo account selection, empty-state registration,
session resolution, and FX rates endpoints.
"""
from __future__ import annotations

import sqlite3
from contextlib import asynccontextmanager
from decimal import Decimal
from typing import Any, AsyncIterator

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response, status
from sqlalchemy.exc import IntegrityError

from core.security import (
    ADMIN_SESSION_COOKIE,
    DEMO_GRANT_COOKIE,
    USER_SESSION_COOKIE,
    create_user_token,
    decrypt_owner_value,
    hash_password,
    is_encrypted_value,
    mask_sensitive_field,
    verify_admin_token,
    verify_password,
    verify_user_token,
)
from domain.entities.payment import PaymentAggregate, PaymentStatus
from domain.services.fx import (
    CURRENCY_SYMBOLS,
    DEFAULT_CURRENCY,
    _normalize_currency,
    convert_amount,
    get_rates_payload,
)
from infrastructure.database.repositories.activity import SqlAlchemyActivityRepository
from infrastructure.database.repositories.demo_request import SqlAlchemyDemoRequestRepository
from infrastructure.database.repositories.payment import SqlAlchemyPaymentRepository
from infrastructure.database.repositories.user import SqlAlchemyUserRepository, sanitize_user
from infrastructure.database.session import (
    async_session_maker,
    get_app_store,
    is_postgres_available,
)
from application.services.activity_logger import record_activity
from presentation.api.v1.schemas import (
    DemoAccessRequestCreate,
    LoginRequest,
    RegisterRequest,
    SelectSyntheticRequest,
)

router = APIRouter(prefix="/auth", tags=["Auth v1"])
fx_router = APIRouter(prefix="/fx", tags=["FX v1"])


# ---------------------------------------------------------------------------
# Shared persistence adapter (PostgreSQL or offline LocalSqliteStore)
# ---------------------------------------------------------------------------


class PersistenceAdapter:
    """Unified async persistence facade over LocalSqliteStore or SQLAlchemy session."""

    def __init__(self, *, store: Any = None, session: Any = None) -> None:
        self.store = store
        self.session = session
        self._users = SqlAlchemyUserRepository(session) if session is not None else None
        self._payments = SqlAlchemyPaymentRepository(session) if session is not None else None
        self._activity = SqlAlchemyActivityRepository(session) if session is not None else None
        self._demo_requests = (
            SqlAlchemyDemoRequestRepository(session) if session is not None else None
        )

    async def get_user_by_id(self, user_id: str) -> dict[str, Any] | None:
        if self._users is not None:
            return await self._users.get_by_id(user_id)
        return await self.store.get_user_by_id(user_id)

    async def get_user_by_email(self, email: str) -> dict[str, Any] | None:
        if self._users is not None:
            return await self._users.get_by_email(email)
        return await self.store.get_user_by_email(email)

    async def get_user_by_identifier(self, identifier: str) -> dict[str, Any] | None:
        if self._users is not None:
            return await self._users.get_by_identifier(identifier)
        return await self.store.get_user_by_identifier(identifier)

    async def list_users(self, limit: int = 100, offset: int = 0) -> list[dict[str, Any]]:
        if self._users is not None:
            return await self._users.list_all(limit=limit, offset=offset)
        return await self.store.list_users(limit=limit, offset=offset)

    async def create_user(self, user_data: dict[str, Any]) -> dict[str, Any]:
        if self._users is not None:
            return await self._users.create(user_data)
        return await self.store.create_user(user_data)

    async def update_user(self, user_id: str, updates: dict[str, Any]) -> dict[str, Any] | None:
        if self._users is not None:
            return await self._users.update_fields(user_id, updates)
        return await self.store.update_user(user_id, updates)

    async def adjust_wallet_balance(self, user_id: str, delta: Decimal) -> dict[str, Any] | None:
        if self._users is not None:
            return await self._users.adjust_wallet_balance(user_id, delta)
        return await self.store.adjust_wallet_balance(user_id, delta)

    async def list_state_items(
        self,
        user_id: str,
        item_type: str | None = None,
    ) -> list[dict[str, Any]]:
        if self._users is not None:
            return await self._users.list_state_items(user_id, item_type=item_type)
        return await self.store.list_state_items(user_id, item_type=item_type)

    async def add_state_item(
        self,
        user_id: str,
        item_type: str,
        payload: dict[str, Any],
        item_id: str | None = None,
    ) -> dict[str, Any]:
        if self._users is not None:
            return await self._users.add_state_item(user_id, item_type, payload, item_id=item_id)
        return await self.store.add_state_item(user_id, item_type, payload, item_id=item_id)

    async def update_state_item(
        self,
        user_id: str,
        item_id: str,
        payload: dict[str, Any],
    ) -> dict[str, Any] | None:
        if self._users is not None:
            return await self._users.update_state_item(user_id, item_id, payload)
        return await self.store.update_state_item(user_id, item_id, payload)

    async def delete_state_item(self, user_id: str, item_id: str) -> bool:
        if self._users is not None:
            return await self._users.delete_state_item(user_id, item_id)
        return await self.store.delete_state_item(user_id, item_id)

    async def list_payments(
        self,
        limit: int = 100,
        offset: int = 0,
        status: PaymentStatus | None = None,
        user_id: str | None = None,
    ) -> list[PaymentAggregate]:
        if self._payments is not None:
            return await self._payments.list_recent(
                limit=limit, offset=offset, status=status, user_id=user_id
            )
        return await self.store.list_recent(
            limit=limit, offset=offset, status=status, user_id=user_id
        )

    async def count_payments(
        self,
        status: PaymentStatus | None = None,
        user_id: str | None = None,
    ) -> int:
        if self._payments is not None:
            return await self._payments.count(status=status, user_id=user_id)
        return await self.store.count(status=status, user_id=user_id)

    async def log_activity(
        self,
        action: str,
        *,
        category: str = "general",
        user: dict[str, Any] | None = None,
        resource_type: str | None = None,
        resource_id: str | None = None,
        detail: str = "",
        metadata: dict[str, Any] | None = None,
        ip_address: str | None = None,
        request: Request | None = None,
    ) -> dict[str, Any] | None:
        merged_meta = dict(metadata or {})
        if request is not None:
            for key, value in _request_telemetry_meta(request).items():
                merged_meta.setdefault(key, value)
        resolved_ip = (
            ip_address
            if ip_address is not None
            else (get_client_ip(request) if request is not None else None)
        )
        return await record_activity(
            action,
            category=category,
            user_id=user.get("id") if user else None,
            user_email=user.get("email") if user else None,
            user_name=user.get("name") if user else None,
            user_role=user.get("role") if user else None,
            resource_type=resource_type,
            resource_id=resource_id,
            detail=detail,
            metadata=merged_meta,
            ip_address=resolved_ip,
            store=self.store,
            session=self.session,
        )

    async def list_activity_logs(
        self,
        limit: int = 100,
        offset: int = 0,
        user_id: str | None = None,
        category: str | None = None,
        action: str | None = None,
    ) -> list[dict[str, Any]]:
        if self._activity is not None:
            return await self._activity.list_recent(
                limit=limit, offset=offset, user_id=user_id, category=category, action=action
            )
        return await self.store.list_activity_logs(
            limit=limit, offset=offset, user_id=user_id, category=category, action=action
        )

    async def count_activity_logs(
        self,
        user_id: str | None = None,
        category: str | None = None,
        action: str | None = None,
    ) -> int:
        if self._activity is not None:
            return await self._activity.count(user_id=user_id, category=category, action=action)
        return await self.store.count_activity_logs(
            user_id=user_id, category=category, action=action
        )

    async def create_demo_request(self, data: dict[str, Any]) -> dict[str, Any]:
        if self._demo_requests is not None:
            return await self._demo_requests.create_demo_request(data)
        return await self.store.create_demo_request(data)

    async def list_demo_requests(
        self,
        status: str | None = None,
        limit: int = 200,
        offset: int = 0,
    ) -> list[dict[str, Any]]:
        if self._demo_requests is not None:
            return await self._demo_requests.list_demo_requests(
                status=status, limit=limit, offset=offset
            )
        return await self.store.list_demo_requests(status=status, limit=limit, offset=offset)

    async def get_demo_request_by_id(self, request_id: str) -> dict[str, Any] | None:
        if self._demo_requests is not None:
            return await self._demo_requests.get_demo_request_by_id(request_id)
        return await self.store.get_demo_request_by_id(request_id)

    async def get_latest_demo_request_by_email(self, email: str) -> dict[str, Any] | None:
        if self._demo_requests is not None:
            return await self._demo_requests.get_latest_demo_request_by_email(email)
        return await self.store.get_latest_demo_request_by_email(email)

    async def get_demo_request_by_grant_token(
        self, grant_token: str
    ) -> dict[str, Any] | None:
        if self._demo_requests is not None:
            return await self._demo_requests.get_demo_request_by_grant_token(grant_token)
        return await self.store.get_demo_request_by_grant_token(grant_token)

    async def update_demo_request(
        self, request_id: str, updates: dict[str, Any]
    ) -> dict[str, Any] | None:
        if self._demo_requests is not None:
            return await self._demo_requests.update_demo_request(request_id, updates)
        return await self.store.update_demo_request(request_id, updates)


@asynccontextmanager
async def open_persistence() -> AsyncIterator[PersistenceAdapter]:
    """Yield a PersistenceAdapter backed by Postgres if online, else LocalSqliteStore."""
    if await is_postgres_available(timeout_seconds=0.5):
        async with async_session_maker() as session:
            try:
                adapter = PersistenceAdapter(session=session)
                yield adapter
                await session.commit()
            except Exception:
                await session.rollback()
                raise
    else:
        store = get_app_store()
        await store.ensure_initialized()
        yield PersistenceAdapter(store=store)


# ---------------------------------------------------------------------------
# Helpers: IP, sanitization, token extraction, cookie, dashboard builder
# ---------------------------------------------------------------------------


def get_client_ip(request: Request) -> str | None:
    forwarded = request.headers.get("x-forwarded-for")
    if forwarded:
        return forwarded.split(",")[0].strip()
    if request.client:
        return request.client.host
    return None


def _request_telemetry_meta(request: Request | None) -> dict[str, Any]:
    """Extract safe HTTP client telemetry metadata (user_agent, path, method)."""
    if request is None:
        return {}
    meta: dict[str, Any] = {}
    ua = (request.headers.get("user-agent") or "").strip()
    if ua:
        meta["user_agent"] = ua[:256]
    url = getattr(request, "url", None)
    if url is not None and getattr(url, "path", None):
        meta["request_path"] = str(url.path)[:200]
    method = str(getattr(request, "method", "") or "").strip().upper()
    if method:
        meta["request_method"] = method[:16]
    return meta


def sanitize_user_public(user: dict[str, Any]) -> dict[str, Any]:
    clean = sanitize_user(user)
    clean["currency"] = clean.get("preferred_currency", DEFAULT_CURRENCY)
    return clean


def _resolve_masked_user_fields(user: dict[str, Any]) -> dict[str, Any]:
    owner_id = str(user.get("id") or "")
    masked_out: dict[str, Any] = {}
    for field_name, mask_key in (
        ("phone", "masked_phone"),
        ("account_number", "masked_account"),
        ("ifsc", "masked_ifsc"),
        ("gstin", "masked_gstin"),
        ("vpa", "masked_vpa"),
    ):
        raw_val = user.get(field_name)
        plain_val: str | None = None
        if isinstance(raw_val, str) and is_encrypted_value(raw_val) and owner_id:
            try:
                plain_val = decrypt_owner_value(owner_id, field_name, raw_val)
            except PermissionError:
                plain_val = None
        elif isinstance(raw_val, str):
            plain_val = raw_val
        masked_out[mask_key] = mask_sensitive_field(field_name, plain_val)
    return masked_out


def sanitize_user_for_admin(user: dict[str, Any]) -> dict[str, Any]:
    """Strip credentials and raw PII/banking fields while providing non-reversible masks."""
    clean = sanitize_user_public(user)
    masked_fields = _resolve_masked_user_fields(user)
    clean.update(
        {
            "phone": None,
            "account_number": None,
            "ifsc": None,
            "gstin": None,
            "vpa": None,
            "vault_encrypted": True,
            **masked_fields,
        }
    )
    return clean


def sanitize_user_for_demo_preview(user: dict[str, Any]) -> dict[str, Any]:
    """Mask vulnerable customer/banking fields for unowned synthetic demo previews."""
    return sanitize_user_for_admin(user)


def _set_user_session_cookie(response: Response, token: str) -> None:
    response.set_cookie(
        key=USER_SESSION_COOKIE,
        value=token,
        httponly=True,
        samesite="lax",
        path="/",
        max_age=86400,
    )


def _set_demo_grant_cookie(response: Response, grant_token: str) -> None:
    response.set_cookie(
        key=DEMO_GRANT_COOKIE,
        value=grant_token,
        httponly=True,
        samesite="lax",
        path="/",
        max_age=86400,
    )


def extract_admin_claims(request: Request) -> dict[str, Any] | None:
    """Resolve valid admin token from Bearer Authorization header or cookie."""
    auth_header = request.headers.get("authorization") or ""
    if auth_header.lower().startswith("bearer "):
        claims = verify_admin_token(auth_header[7:].strip())
        if claims is not None:
            return claims
    cookie_token = request.cookies.get(ADMIN_SESSION_COOKIE)
    if cookie_token:
        return verify_admin_token(cookie_token)
    return None


async def _has_approved_demo_access(
    db: PersistenceAdapter,
    request: Request,
    current_user: dict[str, Any] | None = None,
    explicit_grant: str | None = None,
) -> bool:
    if extract_admin_claims(request) is not None:
        return True

    grant_candidates = [
        explicit_grant,
        request.headers.get("x-demo-grant"),
        request.query_params.get("demo_token"),
        request.cookies.get(DEMO_GRANT_COOKIE),
    ]
    seen_tokens: set[str] = set()
    for candidate in grant_candidates:
        tok = (candidate or "").strip()
        if not tok or tok in seen_tokens:
            continue
        seen_tokens.add(tok)
        req_row = await db.get_demo_request_by_grant_token(tok)
        if req_row is not None and str(req_row.get("status") or "").upper() == "APPROVED":
            req_email = str(req_row.get("email") or "").strip().lower()
            latest = await db.get_latest_demo_request_by_email(req_email) if req_email else None
            if latest is None or str(latest.get("status") or "").upper() != "REJECTED":
                return True

    if current_user is not None:
        if current_user.get("is_synthetic"):
            return True
        user_email = str(current_user.get("email") or "").strip().lower()
        if user_email:
            latest = await db.get_latest_demo_request_by_email(user_email)
            if latest is not None and str(latest.get("status") or "").upper() == "APPROVED":
                return True

    return False


def _extract_user_claims(request: Request) -> dict[str, Any] | None:
    auth_header = request.headers.get("authorization") or ""
    if auth_header.lower().startswith("bearer "):
        bearer_token = auth_header[7:].strip()
        claims = verify_user_token(bearer_token)
        if claims is not None:
            return claims
    cookie_token = request.cookies.get(USER_SESSION_COOKIE)
    if cookie_token:
        return verify_user_token(cookie_token)
    return None


async def get_optional_current_user(request: Request) -> dict[str, Any] | None:
    """Resolve authenticated user from cookie or Bearer token, or return None."""
    claims = _extract_user_claims(request)
    if not claims or not claims.get("sub"):
        return None
    user_id = str(claims["sub"])
    try:
        async with open_persistence() as db:
            return await db.get_user_by_id(user_id)
    except Exception:
        return None


async def require_current_user(request: Request) -> dict[str, Any]:
    """Require an authenticated user or raise 401 Unauthorized."""
    user = await get_optional_current_user(request)
    if user is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Authentication required.",
        )
    return user


def _convert_item_monetary(
    item: dict[str, Any],
    target_currency: str,
    *,
    id_alias_key: str | None = None,
) -> dict[str, Any]:
    payload = dict(item.get("payload") or {})
    merged: dict[str, Any] = {
        "id": payload.get("id") or item["id"],
        "created_at": payload.get("created_at") or item.get("created_at"),
        **payload,
    }
    if id_alias_key and id_alias_key not in merged:
        merged[id_alias_key] = item["id"]
    if "amount" in merged and merged["amount"] is not None:
        orig_cur = str(merged.get("currency") or DEFAULT_CURRENCY).upper()
        orig_amt = Decimal(str(merged["amount"])).quantize(Decimal("0.01"))
        base_amt = convert_amount(orig_amt, orig_cur, DEFAULT_CURRENCY)
        disp_amt = convert_amount(base_amt, DEFAULT_CURRENCY, target_currency)
        merged["base_amount"] = str(base_amt)
        merged["base_currency"] = DEFAULT_CURRENCY
        merged["amount"] = str(disp_amt)
        merged["currency"] = target_currency
        merged["display_amount"] = str(disp_amt)
        merged["display_currency"] = target_currency
    return merged


async def build_user_dashboard(
    db: PersistenceAdapter,
    user: dict[str, Any],
    target_currency: str | None = None,
) -> dict[str, Any]:
    """Build user-scoped dashboard payload with deterministic FX conversion."""
    resolved_currency = _normalize_currency(
        target_currency or user.get("preferred_currency") or DEFAULT_CURRENCY
    )
    base_wallet_inr = Decimal(str(user.get("wallet_balance", "0.00"))).quantize(Decimal("0.01"))
    converted_wallet = convert_amount(base_wallet_inr, DEFAULT_CURRENCY, resolved_currency)

    payments = await db.list_payments(limit=100, offset=0, user_id=user["id"])
    state_items = await db.list_state_items(user["id"])

    payments_out: list[dict[str, Any]] = []
    total_vol = Decimal("0.00")
    captured_vol = Decimal("0.00")
    pending_refund_vol = Decimal("0.00")
    captured_count = 0
    pending_count = 0
    refunded_count = 0
    failed_count = 0

    for p in payments:
        orig_amt = Decimal(str(p.amount)).quantize(Decimal("0.01"))
        orig_cur = str(p.currency)
        base_amt = convert_amount(orig_amt, orig_cur, DEFAULT_CURRENCY)
        base_cur = DEFAULT_CURRENCY
        disp_amt = convert_amount(base_amt, base_cur, resolved_currency)
        disp_refunded = convert_amount(p.amount_refunded, orig_cur, resolved_currency)

        total_vol += disp_amt
        if p.status == PaymentStatus.CAPTURED:
            captured_vol += disp_amt
            captured_count += 1
        elif p.status in (PaymentStatus.PENDING, PaymentStatus.AUTHORIZED):
            pending_refund_vol += disp_amt
            pending_count += 1
        elif p.status in (PaymentStatus.REFUNDED, PaymentStatus.PARTIALLY_REFUNDED):
            pending_refund_vol += disp_amt
            refunded_count += 1
        elif p.status == PaymentStatus.FAILED:
            failed_count += 1

        payments_out.append(
            {
                "id": p.payment_id,
                "reference_id": p.transaction_id,
                "status": p.status.value,
                "amount": str(disp_amt),
                "currency": resolved_currency,
                "base_amount": str(base_amt),
                "base_currency": base_cur,
                "display_amount": str(disp_amt),
                "display_currency": resolved_currency,
                "amount_refunded": str(disp_refunded),
                "gateway_ref": p.gateway_ref,
                "created_at": p.created_at.isoformat(),
            }
        )

    cards: list[dict[str, Any]] = []
    vpas: list[dict[str, Any]] = []
    payouts: list[dict[str, Any]] = []
    payment_links: list[dict[str, Any]] = []
    disputes: list[dict[str, Any]] = []

    for item in state_items:
        itype = item.get("item_type")
        if itype == "card":
            payload = dict(item.get("payload") or {})
            cards.append(
                {
                    "id": item["id"],
                    "created_at": item.get("created_at"),
                    **payload,
                }
            )
        elif itype == "vpa":
            payload = dict(item.get("payload") or {})
            vpas.append(
                {
                    "id": item["id"],
                    "created_at": item.get("created_at"),
                    **payload,
                }
            )
        elif itype == "payout":
            payouts.append(
                _convert_item_monetary(item, resolved_currency, id_alias_key="payout_id")
            )
        elif itype == "link":
            converted_link = _convert_item_monetary(
                item, resolved_currency, id_alias_key="link_id"
            )
            if "description" not in converted_link:
                converted_link["description"] = converted_link.get("title", "")
            if "title" not in converted_link:
                converted_link["title"] = converted_link.get("description", "")
            payment_links.append(converted_link)
        elif itype == "dispute":
            disputes.append(
                _convert_item_monetary(item, resolved_currency, id_alias_key="dispute_id")
            )

    total_tx = len(payments_out)
    success_rate = round((captured_count / total_tx) * 100, 1) if total_tx > 0 else 0.0
    is_empty = (
        len(payments_out) == 0
        and len(cards) == 0
        and len(vpas) == 0
        and len(payouts) == 0
        and len(payment_links) == 0
        and len(disputes) == 0
    )

    return {
        "user": sanitize_user_public(user),
        "currency": resolved_currency,
        "rates": get_rates_payload(),
        "wallet_balance": str(converted_wallet),
        "base_wallet_balance": str(base_wallet_inr),
        "kpis": {
            "total_volume": str(total_vol.quantize(Decimal("0.01"))),
            "captured_volume": str(captured_vol.quantize(Decimal("0.01"))),
            "pending_refund_volume": str(pending_refund_vol.quantize(Decimal("0.01"))),
            "captured_count": captured_count,
            "pending_count": pending_count,
            "refunded_count": refunded_count,
            "failed_count": failed_count,
            "total_transactions": total_tx,
            "success_rate": success_rate,
            "wallet_balance": str(converted_wallet),
            "currency": resolved_currency,
            "symbol": CURRENCY_SYMBOLS[resolved_currency],
        },
        "payments": payments_out,
        "cards": cards,
        "vpas": vpas,
        "payouts": payouts,
        "payment_links": payment_links,
        "disputes": disputes,
        "is_empty_state": is_empty,
    }


# ---------------------------------------------------------------------------
# Auth & FX Endpoints
# ---------------------------------------------------------------------------


@router.get("/accounts", summary="List visible synthetic demo accounts")
async def list_accounts(
    request: Request,
    demo_token: str | None = Query(default=None),
) -> dict[str, Any]:
    current_user = await get_optional_current_user(request)
    async with open_persistence() as db:
        approved = await _has_approved_demo_access(
            db,
            request,
            current_user=current_user,
            explicit_grant=demo_token,
        )
        if not approved:
            return {
                "accounts": [],
                "demo_approved": False,
                "requires_admin_approval": True,
                "current_user": sanitize_user_public(current_user) if current_user else None,
            }
        users = await db.list_users(limit=100, offset=0)

    visible_ids = {"usr_merchant_bharat", "usr_consumer_aarav"}
    synthetic_accounts = [
        sanitize_user_for_demo_preview(u)
        for u in users
        if u.get("id") in visible_ids or u.get("is_synthetic")
    ]
    # Keep deterministic ordering: merchant first, consumer second
    synthetic_accounts.sort(key=lambda u: 0 if u.get("id") == "usr_merchant_bharat" else 1)

    return {
        "accounts": synthetic_accounts,
        "demo_approved": True,
        "requires_admin_approval": False,
        "current_user": sanitize_user_public(current_user) if current_user else None,
    }


@router.post("/select-synthetic", summary="Sign in as a synthetic demo persona")
async def select_synthetic(
    payload: SelectSyntheticRequest,
    request: Request,
    response: Response,
) -> dict[str, Any]:
    current_user = await get_optional_current_user(request)
    async with open_persistence() as db:
        approved = await _has_approved_demo_access(
            db,
            request,
            current_user=current_user,
            explicit_grant=payload.demo_token,
        )
        if not approved:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Sandbox demo accounts require admin approval. Request demo access first.",
            )

        user = await db.get_user_by_id(payload.account_id)
        if user is None or not user.get("is_synthetic"):
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Synthetic account '{payload.account_id}' not found.",
            )

        token = create_user_token(user["id"], role=user["role"])
        _set_user_session_cookie(response, token)

        await db.log_activity(
            "AUTH_SYNTHETIC_SELECTED",
            category="auth",
            user=user,
            resource_type="user",
            resource_id=user["id"],
            detail=f"Selected synthetic {user['role']} account {user['name']}",
            metadata={"account_id": user["id"], "role": user["role"]},
            ip_address=get_client_ip(request),
            request=request,
        )
        dashboard = await build_user_dashboard(db, user)

    return {
        "user": sanitize_user_public(user),
        "dashboard": dashboard,
        "access_token": token,
    }


@router.post(
    "/register",
    status_code=status.HTTP_201_CREATED,
    summary="Register a new consumer account with an empty starting state",
)
async def register_user(
    payload: RegisterRequest,
    request: Request,
    response: Response,
) -> dict[str, Any]:
    requested_role = (payload.role or "consumer").strip().lower()
    if requested_role != "consumer":
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="Users must register as a regular user first before upgrading to merchant.",
        )

    role = "consumer"
    email_norm = payload.email.strip().lower()

    async with open_persistence() as db:
        existing = await db.get_user_by_email(email_norm)
        if existing is not None:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=f"An account with email '{email_norm}' already exists.",
            )

        try:
            created = await db.create_user(
                {
                    "name": payload.name.strip(),
                    "email": email_norm,
                    "phone": payload.phone,
                    "password_hash": hash_password(payload.password),
                    "role": role,
                    "is_synthetic": False,
                    "status": "ACTIVE",
                    "preferred_currency": DEFAULT_CURRENCY,
                    "theme": "dark",
                    "timezone": "Asia/Kolkata",
                    "gateway_cascade": "HDFC Nodal -> ICICI Acquirer -> Axis Backup",
                    "payout_rail": "IMPS",
                    "wallet_balance": Decimal("0.00"),
                    "bank_name": payload.bank_name.strip() if payload.bank_name else None,
                    "business_name": payload.business_name.strip() if payload.business_name else None,
                    "gstin": payload.gstin.strip().upper() if payload.gstin else None,
                }
            )
        except (IntegrityError, sqlite3.IntegrityError) as exc:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=f"An account with email '{email_norm}' already exists.",
            ) from exc

        token = create_user_token(created["id"], role=created["role"])
        _set_user_session_cookie(response, token)

        await db.log_activity(
            "USER_REGISTERED",
            category="auth",
            user=created,
            resource_type="user",
            resource_id=created["id"],
            detail=f"Registered new {role} account with empty starting state",
            metadata={"role": role, "email": email_norm},
            ip_address=get_client_ip(request),
            request=request,
        )
        dashboard = await build_user_dashboard(db, created)

    return {
        "user": sanitize_user_public(created),
        "dashboard": dashboard,
        "access_token": token,
    }


@router.post("/login", summary="Authenticate user or approved synthetic demo account")
async def login_user(
    payload: LoginRequest,
    request: Request,
    response: Response,
) -> dict[str, Any]:
    identifier = (payload.identifier or payload.email or "").strip()
    if not identifier:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="Email, VPA, or phone identifier is required.",
        )

    masked_identifier = (
        mask_sensitive_field("vpa" if "@" in identifier else "phone", identifier)
        or "••••"
    )
    async with open_persistence() as db:
        user = await db.get_user_by_identifier(identifier)
        if user is None or not verify_password(payload.password, user.get("password_hash", "")):
            await db.log_activity(
                "AUTH_LOGIN_FAILED",
                category="auth",
                user=None,
                resource_type="user",
                resource_id=user["id"] if user else None,
                detail=f"Failed login attempt for {masked_identifier}",
                metadata={
                    "identifier_masked": masked_identifier,
                    "reason": "invalid_credentials",
                },
                ip_address=get_client_ip(request),
                request=request,
            )
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Invalid credentials.",
            )

        if user.get("is_synthetic"):
            approved = await _has_approved_demo_access(db, request, current_user=None)
            if not approved:
                await db.log_activity(
                    "AUTH_LOGIN_FAILED",
                    category="auth",
                    user=None,
                    resource_type="user",
                    resource_id=user["id"],
                    detail=f"Blocked synthetic login without demo approval for {masked_identifier}",
                    metadata={
                        "identifier_masked": masked_identifier,
                        "reason": "demo_approval_required",
                        "account_id": user["id"],
                    },
                    ip_address=get_client_ip(request),
                    request=request,
                )
                raise HTTPException(
                    status_code=status.HTTP_403_FORBIDDEN,
                    detail="Sandbox demo accounts require admin approval before sign-in.",
                )

        token = create_user_token(user["id"], role=user["role"])
        _set_user_session_cookie(response, token)

        await db.log_activity(
            "USER_SIGNED_IN",
            category="auth",
            user=user,
            resource_type="user",
            resource_id=user["id"],
            detail=f"User signed in via credentials ({user['role']})",
            metadata={"role": user["role"], "is_synthetic": user.get("is_synthetic", False)},
            ip_address=get_client_ip(request),
            request=request,
        )
        dashboard = await build_user_dashboard(db, user)

    return {
        "user": sanitize_user_public(user),
        "dashboard": dashboard,
        "access_token": token,
    }


@router.post(
    "/demo-requests",
    status_code=status.HTTP_201_CREATED,
    summary="Submit a request for sandbox demo access",
)
async def create_demo_access_request(
    payload: DemoAccessRequestCreate,
    request: Request,
) -> dict[str, Any]:
    current_user = await get_optional_current_user(request)
    async with open_persistence() as db:
        created = await db.create_demo_request(
            {
                "user_id": current_user["id"] if current_user else None,
                "name": payload.name,
                "email": payload.email,
                "phone": payload.phone,
                "requested_role": payload.requested_role,
                "reason": payload.reason,
                "status": "PENDING",
            }
        )
        await db.log_activity(
            "DEMO_ACCESS_REQUESTED",
            category="auth",
            user=current_user,
            resource_type="demo_request",
            resource_id=created["id"],
            detail=f"Demo access requested by {created['email']} ({created['requested_role']})",
            metadata={
                "request_id": created["id"],
                "email": created["email"],
                "requested_role": created["requested_role"],
            },
            ip_address=get_client_ip(request),
            request=request,
        )

    return {
        "request_id": created["id"],
        "status": "PENDING",
        "email": created["email"],
        "message": "Demo access request submitted and awaiting admin approval.",
    }


@router.get(
    "/demo-requests/status",
    summary="Check latest demo access approval status for requester email",
)
async def get_demo_request_status(
    request: Request,
    response: Response,
    email: str | None = Query(default=None),
) -> dict[str, Any]:
    current_user = await get_optional_current_user(request)
    target_email = (
        email.strip().lower()
        if email and email.strip()
        else (str(current_user.get("email") or "").strip().lower() if current_user else "")
    )
    if not target_email:
        return {
            "status": "NONE",
            "approved": False,
            "request_id": None,
            "grant_token": None,
        }

    async with open_persistence() as db:
        latest = await db.get_latest_demo_request_by_email(target_email)
        req_status = str(latest.get("status") or "PENDING").upper() if latest else "NONE"
        is_approved = req_status == "APPROVED"
        if email and email.strip():
            await db.log_activity(
                "DEMO_STATUS_CHECKED",
                category="auth",
                user=current_user,
                resource_type="demo_request",
                resource_id=latest["id"] if latest else None,
                detail=f"Checked demo access status for {target_email} ({req_status})",
                metadata={
                    "email": target_email,
                    "status": req_status,
                    "approved": is_approved,
                },
                ip_address=get_client_ip(request),
                request=request,
            )

    if latest is None:
        return {
            "status": "NONE",
            "approved": False,
            "request_id": None,
            "grant_token": None,
        }

    grant_token = latest.get("grant_token") if is_approved else None
    if is_approved and grant_token:
        _set_demo_grant_cookie(response, str(grant_token))
    elif req_status == "REJECTED":
        response.delete_cookie(key=DEMO_GRANT_COOKIE, path="/")

    return {
        "status": req_status,
        "approved": is_approved,
        "request_id": latest["id"],
        "grant_token": grant_token,
    }


@router.post("/logout", summary="Sign out and clear user session cookie")
async def logout_user(request: Request, response: Response) -> dict[str, Any]:
    current_user = await get_optional_current_user(request)
    if current_user is not None:
        async with open_persistence() as db:
            await db.log_activity(
                "USER_SIGNED_OUT",
                category="auth",
                user=current_user,
                resource_type="user",
                resource_id=current_user["id"],
                detail="User signed out",
                ip_address=get_client_ip(request),
                request=request,
            )
    response.delete_cookie(key=USER_SESSION_COOKIE, path="/")
    return {"authenticated": False, "message": "Signed out"}


@router.get("/me", summary="Get currently authenticated user")
async def get_me(current_user: dict[str, Any] = Depends(require_current_user)) -> dict[str, Any]:
    return {"user": sanitize_user_public(current_user)}


# ---------------------------------------------------------------------------
# FX Rates Endpoint
# ---------------------------------------------------------------------------


@fx_router.get("/rates", summary="Get deterministic INR-anchored FX rate table")
async def get_fx_rates() -> dict[str, Any]:
    return get_rates_payload()
