"""
presentation/api/v1/admin_hidden.py
-----------------------------------
Hidden operations & activity telemetry console backend.

All routes are nested strictly under ``settings.ADMIN_SECRET_PATH`` and
excluded from OpenAPI schema discovery (``include_in_schema=False``).
"""
from __future__ import annotations

import asyncio
import secrets
from collections import Counter
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Body, HTTPException, Query, Request, Response, status
from fastapi.responses import HTMLResponse, JSONResponse
from pydantic import BaseModel, Field

from core.config import settings
from core.security import (
    ADMIN_SESSION_COOKIE,
    create_admin_token,
    decrypt_owner_value,
    is_encrypted_value,
    mask_sensitive_field,
    verify_admin_credentials,
)
from domain.services.fx import DEFAULT_CURRENCY, convert_amount
from infrastructure.cache import redis as redis_mod
from infrastructure.database import session as db_session
from infrastructure.messaging import kafka_producer as kafka_mod
from presentation.api.v1.auth import (
    extract_admin_claims,
    get_client_ip,
    open_persistence,
    sanitize_user_for_admin,
)

router = APIRouter(include_in_schema=False)

_ADMIN_TEMPLATE_PATH = (
    Path(__file__).resolve().parents[2] / "templates" / "admin.html"
)
_NO_STORE_HEADERS = {
    "Cache-Control": "no-store, no-cache, must-revalidate",
    "Pragma": "no-cache",
}


class AdminLoginRequest(BaseModel):
    username: str = ""
    passkey: str = ""


class DemoReviewRequest(BaseModel):
    admin_note: str | None = Field(default=None, max_length=500)


def _resolve_admin_base() -> str:
    return settings.ADMIN_SECRET_PATH.rstrip("/")


def _require_admin_session(request: Request) -> dict[str, Any]:
    claims = extract_admin_claims(request)
    if claims is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Admin authentication required.",
        )
    return claims


async def _fetch_all_paginated(fetch_page, *, batch_size: int = 1000) -> list[Any]:
    rows: list[Any] = []
    offset = 0
    while True:
        chunk = await fetch_page(limit=batch_size, offset=offset)
        if not chunk:
            break
        rows.extend(chunk)
        if len(chunk) < batch_size:
            break
        offset += len(chunk)
    return rows


def _sanitize_demo_request_for_admin(req: dict[str, Any]) -> dict[str, Any]:
    """Never expose raw requester phone in hidden admin views; return non-reversible mask."""
    clean = dict(req)
    raw_phone = clean.get("phone")
    if isinstance(raw_phone, str) and is_encrypted_value(raw_phone) and clean.get("id"):
        owner_id = f"demo:{clean['id']}"
        try:
            raw_phone = decrypt_owner_value(owner_id, "phone", raw_phone, actor_id=owner_id)
        except PermissionError:
            raw_phone = None
    masked_phone = mask_sensitive_field("phone", raw_phone)
    clean["phone"] = masked_phone
    clean["masked_phone"] = masked_phone
    clean["vault_encrypted"] = True
    return clean


async def _probe_redis_available(timeout_seconds: float = 0.4) -> bool:
    client = getattr(redis_mod.redis_client, "client", None)
    if client is None:
        return False
    ping_fn = getattr(client, "ping", None)
    if not callable(ping_fn):
        return False
    try:
        res = await asyncio.wait_for(ping_fn(), timeout=timeout_seconds)
        return bool(res) if res is not None else True
    except Exception:
        return False


async def _probe_infrastructure_health() -> dict[str, Any]:
    pg_online, redis_online = await asyncio.gather(
        db_session.is_postgres_available(timeout_seconds=0.4),
        _probe_redis_available(timeout_seconds=0.4),
    )
    kafka_online = bool(getattr(kafka_mod.kafka_producer, "producer", None))
    return {
        "postgres": pg_online,
        "redis": redis_online,
        "kafka": kafka_online,
        "storage_mode": "postgresql" if pg_online else "sqlite_fallback",
    }


def create_admin_hidden_router() -> APIRouter:
    admin_router = APIRouter(include_in_schema=False)
    admin_base = _resolve_admin_base()

    @admin_router.get(admin_base, include_in_schema=False, response_class=HTMLResponse)
    async def serve_hidden_admin_console() -> HTMLResponse:
        if not _ADMIN_TEMPLATE_PATH.is_file():
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Not Found",
            )
        content = _ADMIN_TEMPLATE_PATH.read_text(encoding="utf-8")
        return HTMLResponse(content=content, headers=_NO_STORE_HEADERS)

    @admin_router.post(f"{admin_base}/login", include_in_schema=False)
    async def admin_login(payload: AdminLoginRequest, response: Response) -> JSONResponse:
        username_clean = payload.username.strip() if payload.username else None
        if not verify_admin_credentials(payload.passkey, username=username_clean):
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Invalid operator credentials.",
            )
        token = create_admin_token(username_clean or settings.ADMIN_USERNAME)
        json_resp = JSONResponse(content={"authenticated": True}, headers=_NO_STORE_HEADERS)
        json_resp.set_cookie(
            key=ADMIN_SESSION_COOKIE,
            value=token,
            httponly=True,
            samesite="lax",
            path="/",
            max_age=14400,
        )
        return json_resp

    @admin_router.post(f"{admin_base}/logout", include_in_schema=False)
    async def admin_logout() -> JSONResponse:
        json_resp = JSONResponse(content={"authenticated": False}, headers=_NO_STORE_HEADERS)
        json_resp.delete_cookie(key=ADMIN_SESSION_COOKIE, path="/")
        return json_resp

    @admin_router.get(f"{admin_base}/api/overview", include_in_schema=False)
    async def admin_overview(
        request: Request,
        user_id: str | None = Query(None),
        category: str | None = Query(None),
        search: str | None = Query(None),
        limit: int = Query(100, ge=1, le=500),
    ) -> JSONResponse:
        _require_admin_session(request)

        user_id_filter = user_id.strip() if user_id and user_id.strip() else None
        cat_filter = (
            category.strip().lower()
            if category and category.strip() and category.strip().lower() != "all"
            else None
        )
        search_filter = search.strip().lower() if search and search.strip() else None

        async with open_persistence() as db:
            users = await _fetch_all_paginated(
                lambda limit, offset: db.list_users(limit=limit, offset=offset),
                batch_size=500,
            )
            payments = await _fetch_all_paginated(
                lambda limit, offset: db.list_payments(limit=limit, offset=offset),
                batch_size=1000,
            )
            total_payments = await db.count_payments()
            all_activities = await _fetch_all_paginated(
                lambda limit, offset: db.list_activity_logs(limit=limit, offset=offset),
                batch_size=1000,
            )
            total_activities = await db.count_activity_logs()
            demo_requests = await _fetch_all_paginated(
                lambda limit, offset: db.list_demo_requests(limit=limit, offset=offset),
                batch_size=500,
            )

        activity_counts_by_user: Counter[str] = Counter()
        category_breakdown: Counter[str] = Counter()
        filtered_activities: list[dict[str, Any]] = []

        for act in all_activities:
            uid = act.get("user_id")
            if uid:
                activity_counts_by_user[str(uid)] += 1
            cat = str(act.get("category") or "general").lower()
            category_breakdown[cat] += 1

            if len(filtered_activities) >= limit:
                continue
            if user_id_filter and str(act.get("user_id") or "") != user_id_filter:
                continue
            if cat_filter and cat != cat_filter:
                continue
            if search_filter:
                meta = act.get("metadata") if isinstance(act.get("metadata"), dict) else {}
                haystack = " ".join(
                    str(v)
                    for v in (
                        act.get("user_name"),
                        act.get("user_email"),
                        act.get("user_role"),
                        act.get("category"),
                        act.get("action"),
                        act.get("resource_type"),
                        act.get("resource_id"),
                        act.get("detail"),
                        act.get("ip_address"),
                        meta.get("email"),
                        meta.get("identifier_masked"),
                    )
                    if v
                ).lower()
                if search_filter not in haystack:
                    continue
            filtered_activities.append(act)

        total_volume_inr = Decimal("0.00")
        for p in payments:
            try:
                total_volume_inr += convert_amount(p.amount, str(p.currency), DEFAULT_CURRENCY)
            except ValueError:
                total_volume_inr += Decimal(str(p.amount)).quantize(Decimal("0.01"))

        safe_users: list[dict[str, Any]] = []
        synthetic_count = 0
        registered_count = 0
        for u in users:
            clean_u = sanitize_user_for_admin(u)
            uid = str(clean_u.get("id", ""))
            clean_u["wallet_balance_inr"] = str(
                Decimal(str(clean_u.get("wallet_balance", "0.00"))).quantize(Decimal("0.01"))
            )
            clean_u["activity_count"] = activity_counts_by_user.get(uid, 0)
            if clean_u.get("is_synthetic"):
                synthetic_count += 1
            else:
                registered_count += 1
            safe_users.append(clean_u)

        safe_demo_requests = [_sanitize_demo_request_for_admin(r) for r in demo_requests]
        pending_demo_requests = sum(
            1 for r in safe_demo_requests if str(r.get("status") or "").upper() == "PENDING"
        )
        infra_health = await _probe_infrastructure_health()

        stats = {
            "total_activities": total_activities,
            "category_breakdown": dict(category_breakdown),
            "total_users": len(safe_users),
            "registered_users": registered_count,
            "synthetic_users": synthetic_count,
            "total_payments": total_payments,
            "total_volume_inr": str(total_volume_inr.quantize(Decimal("0.01"))),
            "pending_demo_requests": pending_demo_requests,
            "infrastructure": infra_health,
            "encryption_vault": {
                "algorithm": "AES-256-GCM",
                "key_derivation": "HKDF-SHA256-per-owner",
                "owner_isolated": True,
            },
        }

        return JSONResponse(
            content={
                "stats": stats,
                "users": safe_users,
                "activities": filtered_activities,
                "demo_requests": safe_demo_requests,
            },
            headers=_NO_STORE_HEADERS,
        )

    async def _review_demo_request(
        request_id: str,
        *,
        approve: bool,
        payload: DemoReviewRequest | None,
        request: Request,
    ) -> JSONResponse:
        admin_claims = _require_admin_session(request)
        note = (
            payload.admin_note.strip() or None
            if payload is not None and payload.admin_note is not None
            else None
        )
        now = datetime.now(timezone.utc)

        async with open_persistence() as db:
            existing = await db.get_demo_request_by_id(request_id)
            if existing is None:
                raise HTTPException(
                    status_code=status.HTTP_404_NOT_FOUND,
                    detail=f"Demo access request '{request_id}' not found.",
                )

            updates: dict[str, Any] = {
                "status": "APPROVED" if approve else "REJECTED",
                "grant_token": f"demo_{secrets.token_urlsafe(24)}" if approve else None,
                "reviewed_at": now,
            }
            if payload is not None and payload.admin_note is not None:
                updates["admin_note"] = note

            updated = await db.update_demo_request(request_id, updates)
            if updated is None:
                raise HTTPException(
                    status_code=status.HTTP_404_NOT_FOUND,
                    detail=f"Demo access request '{request_id}' not found.",
                )

            if not approve:
                latest_for_email = await db.get_latest_demo_request_by_email(existing["email"])
                if latest_for_email is not None and latest_for_email["id"] == request_id:
                    target_email = str(existing["email"]).strip().lower()
                    approved_rows = await _fetch_all_paginated(
                        lambda limit, offset: db.list_demo_requests(
                            status="APPROVED", limit=limit, offset=offset
                        ),
                        batch_size=500,
                    )
                    for row in approved_rows:
                        if (
                            str(row.get("email") or "").strip().lower() == target_email
                            and row.get("grant_token")
                        ):
                            await db.update_demo_request(row["id"], {"grant_token": None})

            action_name = "ADMIN_DEMO_APPROVED" if approve else "ADMIN_DEMO_REJECTED"
            verb = "approved" if approve else "rejected"
            await db.log_activity(
                action_name,
                category="admin",
                resource_type="demo_request",
                resource_id=request_id,
                detail=f"Admin {verb} demo access request {request_id} for {existing['email']}",
                metadata={
                    "request_id": request_id,
                    "email": existing["email"],
                    "requested_role": existing.get("requested_role"),
                    "admin_user": admin_claims.get("sub"),
                    "admin_note": note,
                },
                ip_address=get_client_ip(request),
                request=request,
            )

        safe_updated = _sanitize_demo_request_for_admin(updated)
        return JSONResponse(
            content={**safe_updated, "demo_request": safe_updated},
            headers=_NO_STORE_HEADERS,
        )

    @admin_router.post(
        f"{admin_base}/api/demo-requests/{{request_id}}/approve",
        include_in_schema=False,
    )
    async def approve_demo_request(
        request_id: str,
        request: Request,
        payload: DemoReviewRequest | None = Body(default=None),
    ) -> JSONResponse:
        return await _review_demo_request(
            request_id, approve=True, payload=payload, request=request
        )

    @admin_router.post(
        f"{admin_base}/api/demo-requests/{{request_id}}/reject",
        include_in_schema=False,
    )
    async def reject_demo_request(
        request_id: str,
        request: Request,
        payload: DemoReviewRequest | None = Body(default=None),
    ) -> JSONResponse:
        return await _review_demo_request(
            request_id, approve=False, payload=payload, request=request
        )

    return admin_router


router = create_admin_hidden_router()
