"""
application/services/activity_logger.py
---------------------------------------
Structured activity logging helper with automatic PII/credential redaction.
Never raises to callers so telemetry failures cannot crash business requests.
"""
from __future__ import annotations

from typing import Any

import structlog

from infrastructure.telemetry.redacter import redact_sensitive_data

logger = structlog.get_logger(__name__)


async def record_activity(
    action: str,
    *,
    category: str = "general",
    user_id: str | None = None,
    user_email: str | None = None,
    user_name: str | None = None,
    user_role: str | None = None,
    resource_type: str | None = None,
    resource_id: str | None = None,
    detail: str = "",
    metadata: dict[str, Any] | None = None,
    ip_address: str | None = None,
    store: Any = None,
    session: Any = None,
) -> dict[str, Any] | None:
    """
    Redact sensitive metadata and persist an activity log record into `activity_logs`.
    """
    try:
        safe_metadata = redact_sensitive_data(metadata or {})
        entry: dict[str, Any] = {
            "user_id": user_id,
            "user_email": user_email,
            "user_name": user_name,
            "user_role": user_role,
            "action": action,
            "category": category,
            "resource_type": resource_type,
            "resource_id": resource_id,
            "detail": detail,
            "metadata": safe_metadata,
            "ip_address": ip_address,
        }

        if session is not None:
            from infrastructure.database.repositories.activity import SqlAlchemyActivityRepository

            repo = SqlAlchemyActivityRepository(session)
            return await repo.add(entry)

        target_store = store
        if target_store is None:
            from infrastructure.database.session import get_app_store

            target_store = get_app_store()

        return await target_store.add_activity_log(entry)
    except Exception as exc:
        logger.debug("activity_logger_failed", action=action, error=str(exc))
        return None
