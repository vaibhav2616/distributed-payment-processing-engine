"""
infrastructure/database/repositories/demo_request.py
---------------------------------------------------
SQLAlchemy repository for DemoAccessRequestModel.
"""
from __future__ import annotations

import uuid
from datetime import datetime, timezone
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from core.security import decrypt_owner_value, encrypt_owner_value
from infrastructure.database.models import DemoAccessRequestModel


def _parse_optional_dt(value: datetime | str | None) -> datetime | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=timezone.utc)
    if not value.strip():
        return None
    dt = datetime.fromisoformat(value.strip())
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


class SqlAlchemyDemoRequestRepository:
    """Async repository for persisting and reviewing demo access requests."""

    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    @staticmethod
    def _to_dict(model: DemoAccessRequestModel) -> dict[str, Any]:
        reviewed = model.reviewed_at
        created = model.created_at
        owner_id = f"demo:{model.id}"
        try:
            phone = decrypt_owner_value(owner_id, "phone", model.phone, actor_id=owner_id)
        except PermissionError:
            phone = None
        return {
            "id": model.id,
            "user_id": model.user_id,
            "name": model.name,
            "email": model.email,
            "phone": phone,
            "requested_role": model.requested_role,
            "reason": model.reason,
            "status": model.status,
            "grant_token": model.grant_token,
            "admin_note": model.admin_note,
            "reviewed_at": (
                reviewed.isoformat() if isinstance(reviewed, datetime) else reviewed
            ),
            "created_at": (
                created.isoformat() if isinstance(created, datetime) else str(created)
            ),
        }

    async def create_demo_request(self, data: dict[str, Any]) -> dict[str, Any]:
        """Insert a new demo access request record."""
        request_id = data.get("id") or f"dreq_{uuid.uuid4().hex[:12]}"
        created_at = _parse_optional_dt(data.get("created_at")) or datetime.now(timezone.utc)
        reviewed_at = _parse_optional_dt(data.get("reviewed_at"))
        raw_phone = str(data["phone"]).strip()
        encrypted_phone = encrypt_owner_value(f"demo:{request_id}", "phone", raw_phone) or raw_phone
        model = DemoAccessRequestModel(
            id=request_id,
            user_id=data.get("user_id"),
            name=str(data["name"]).strip(),
            email=str(data["email"]).strip().lower(),
            phone=encrypted_phone,
            requested_role=str(data.get("requested_role") or "walkthrough").strip().lower(),
            reason=str(data["reason"]).strip(),
            status=str(data.get("status") or "PENDING").strip().upper(),
            grant_token=data.get("grant_token"),
            admin_note=data.get("admin_note"),
            reviewed_at=reviewed_at,
            created_at=created_at,
        )
        self._session.add(model)
        await self._session.flush()
        return self._to_dict(model)

    async def list_demo_requests(
        self,
        status: str | None = None,
        limit: int = 200,
        offset: int = 0,
    ) -> list[dict[str, Any]]:
        """List demo access requests ordered newest first."""
        stmt = select(DemoAccessRequestModel)
        if status is not None and status.strip():
            stmt = stmt.where(DemoAccessRequestModel.status == status.strip().upper())
        stmt = (
            stmt.order_by(
                DemoAccessRequestModel.created_at.desc(),
                DemoAccessRequestModel.id.desc(),
            )
            .offset(offset)
            .limit(limit)
        )
        result = await self._session.execute(stmt)
        return [self._to_dict(m) for m in result.scalars().all()]

    async def get_demo_request_by_id(self, request_id: str) -> dict[str, Any] | None:
        """Fetch a single demo access request by primary key."""
        stmt = select(DemoAccessRequestModel).where(DemoAccessRequestModel.id == request_id)
        result = await self._session.execute(stmt)
        model = result.scalar_one_or_none()
        return self._to_dict(model) if model is not None else None

    async def get_latest_demo_request_by_email(self, email: str) -> dict[str, Any] | None:
        """Fetch the most recent demo access request for the given email."""
        normalized = email.strip().lower()
        if not normalized:
            return None
        stmt = (
            select(DemoAccessRequestModel)
            .where(func.lower(DemoAccessRequestModel.email) == normalized)
            .order_by(
                DemoAccessRequestModel.created_at.desc(),
                DemoAccessRequestModel.id.desc(),
            )
            .limit(1)
        )
        result = await self._session.execute(stmt)
        model = result.scalar_one_or_none()
        return self._to_dict(model) if model is not None else None

    async def get_demo_request_by_grant_token(
        self, grant_token: str
    ) -> dict[str, Any] | None:
        """Look up a demo access request by its issued grant token."""
        cleaned = grant_token.strip()
        if not cleaned:
            return None
        stmt = select(DemoAccessRequestModel).where(
            DemoAccessRequestModel.grant_token == cleaned
        )
        result = await self._session.execute(stmt)
        model = result.scalar_one_or_none()
        return self._to_dict(model) if model is not None else None

    async def update_demo_request(
        self, request_id: str, updates: dict[str, Any]
    ) -> dict[str, Any] | None:
        """Apply allowed status/review updates to an existing demo request."""
        stmt = select(DemoAccessRequestModel).where(DemoAccessRequestModel.id == request_id)
        result = await self._session.execute(stmt)
        model = result.scalar_one_or_none()
        if model is None:
            return None

        allowed = {"status", "grant_token", "admin_note", "reviewed_at", "user_id"}
        for key, value in updates.items():
            if key not in allowed:
                continue
            if key == "reviewed_at":
                setattr(model, key, _parse_optional_dt(value))
            elif key == "status" and isinstance(value, str):
                setattr(model, key, value.strip().upper())
            else:
                setattr(model, key, value)

        await self._session.flush()
        return self._to_dict(model)
