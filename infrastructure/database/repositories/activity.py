"""
infrastructure/database/repositories/activity.py
-----------------------------------------------
SQLAlchemy repository for ActivityLogModel.
"""
from __future__ import annotations

import json
import uuid
from datetime import datetime, timezone
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from infrastructure.database.models import ActivityLogModel


class SqlAlchemyActivityRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    @staticmethod
    def _to_dict(model: ActivityLogModel) -> dict[str, Any]:
        try:
            metadata = json.loads(model.metadata_json) if model.metadata_json else {}
        except Exception:
            metadata = {}
        return {
            "id": model.id,
            "user_id": model.user_id,
            "user_email": model.user_email,
            "user_name": model.user_name,
            "user_role": model.user_role,
            "action": model.action,
            "category": model.category,
            "resource_type": model.resource_type,
            "resource_id": model.resource_id,
            "detail": model.detail,
            "metadata": metadata,
            "ip_address": model.ip_address,
            "created_at": model.created_at.isoformat() if isinstance(model.created_at, datetime) else str(model.created_at),
        }

    async def add(self, entry: dict[str, Any]) -> dict[str, Any]:
        metadata = entry.get("metadata")
        if metadata is None and "metadata_json" in entry:
            metadata_json = entry["metadata_json"]
        else:
            metadata_json = json.dumps(metadata or {})

        created_at = entry.get("created_at")
        if isinstance(created_at, str):
            created_at = datetime.fromisoformat(created_at)
        elif created_at is None:
            created_at = datetime.now(timezone.utc)

        model = ActivityLogModel(
            id=entry.get("id") or f"act_{uuid.uuid4().hex[:12]}",
            user_id=entry.get("user_id"),
            user_email=entry.get("user_email"),
            user_name=entry.get("user_name"),
            user_role=entry.get("user_role"),
            action=entry["action"],
            category=entry.get("category", "general"),
            resource_type=entry.get("resource_type"),
            resource_id=entry.get("resource_id"),
            detail=entry.get("detail", ""),
            metadata_json=metadata_json,
            ip_address=entry.get("ip_address"),
            created_at=created_at,
        )
        self._session.add(model)
        await self._session.flush()
        return self._to_dict(model)

    async def list_recent(
        self,
        limit: int = 50,
        offset: int = 0,
        user_id: str | None = None,
        category: str | None = None,
        action: str | None = None,
    ) -> list[dict[str, Any]]:
        stmt = select(ActivityLogModel)
        if user_id is not None:
            stmt = stmt.where(ActivityLogModel.user_id == user_id)
        if category is not None:
            stmt = stmt.where(ActivityLogModel.category == category)
        if action is not None:
            stmt = stmt.where(ActivityLogModel.action == action)
        stmt = stmt.order_by(ActivityLogModel.created_at.desc()).offset(offset).limit(limit)
        result = await self._session.execute(stmt)
        return [self._to_dict(m) for m in result.scalars().all()]

    async def count(
        self,
        user_id: str | None = None,
        category: str | None = None,
        action: str | None = None,
    ) -> int:
        stmt = select(func.count()).select_from(ActivityLogModel)
        if user_id is not None:
            stmt = stmt.where(ActivityLogModel.user_id == user_id)
        if category is not None:
            stmt = stmt.where(ActivityLogModel.category == category)
        if action is not None:
            stmt = stmt.where(ActivityLogModel.action == action)
        result = await self._session.execute(stmt)
        return result.scalar_one() or 0
