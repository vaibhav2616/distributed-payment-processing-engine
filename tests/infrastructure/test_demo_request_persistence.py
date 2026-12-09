"""Tests for DemoAccessRequestModel schema, SqlAlchemyDemoRequestRepository, and LocalSqliteStore CRUD."""
from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from core.security import hash_password
from infrastructure.database.models import Base, DemoAccessRequestModel
from infrastructure.database.repositories.demo_request import SqlAlchemyDemoRequestRepository
from infrastructure.database.repositories.user import SqlAlchemyUserRepository
from infrastructure.database.sqlite_store import LocalSqliteStore


class _SyncSessionAsyncBridge:
    """Thin async adapter over a real SQLAlchemy Session for relational query verification."""

    def __init__(self, sync_session: Session) -> None:
        self._sync = sync_session

    def add(self, instance: object) -> None:  # noqa: OBJECT_OK
        self._sync.add(instance)

    async def execute(self, statement: Any, *args: Any, **kwargs: Any) -> Any:
        return self._sync.execute(statement, *args, **kwargs)

    async def flush(self) -> None:
        self._sync.flush()

    async def refresh(self, instance: object) -> None:  # noqa: OBJECT_OK
        self._sync.refresh(instance)


@pytest.mark.asyncio
async def test_sqlite_store_demo_request_crud_and_filtering(tmp_path: Path) -> None:
    store = LocalSqliteStore(db_path=str(tmp_path / "demo_crud.db"), auto_seed=False)
    try:
        first = await store.create_demo_request(
            {
                "name": "Ananya",
                "email": "Ananya@Pay.in",
                "phone": "+919811122334",
                "requested_role": "walkthrough",
                "reason": "Initial exploration",
            }
        )
        second = await store.create_demo_request(
            {
                "name": "Ananya",
                "email": "ananya@pay.in",
                "phone": "+919811122334",
                "requested_role": "merchant",
                "reason": "Merchant walkthrough",
            }
        )
        assert first["id"].startswith("dreq_")
        assert len(await store.list_demo_requests()) == 2
        assert len(await store.list_demo_requests(status="PENDING")) == 2

        latest = await store.get_latest_demo_request_by_email("ANANYA@pay.in")
        assert latest is not None and latest["id"] == second["id"]

        updated = await store.update_demo_request(
            second["id"],
            {
                "status": "APPROVED",
                "grant_token": "demo_tok_abc",
                "admin_note": "OK",
                "reviewed_at": datetime.now(timezone.utc),
            },
        )
        assert updated is not None and updated["status"] == "APPROVED"
        fetched_by_token = await store.get_demo_request_by_grant_token("demo_tok_abc")
        assert fetched_by_token is not None and fetched_by_token["id"] == second["id"]
        assert len(await store.list_demo_requests(status="APPROVED")) == 1

        rejected = await store.update_demo_request(
            second["id"], {"status": "REJECTED", "grant_token": None}
        )
        assert rejected is not None and rejected["grant_token"] is None
        assert await store.get_demo_request_by_grant_token("demo_tok_abc") is None
    finally:
        await store.close()


@pytest.mark.asyncio
async def test_demo_request_orm_model_and_real_sqlalchemy_repository_crud() -> None:
    cols = DemoAccessRequestModel.__table__.c
    assert set(cols.keys()) >= {
        "id",
        "user_id",
        "name",
        "email",
        "phone",
        "requested_role",
        "reason",
        "status",
        "grant_token",
        "admin_note",
        "reviewed_at",
        "created_at",
    }

    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    try:
        with Session(engine) as sync_session:
            bridge: Any = _SyncSessionAsyncBridge(sync_session)
            repo = SqlAlchemyDemoRequestRepository(bridge)
            user_repo = SqlAlchemyUserRepository(bridge)

            first = await repo.create_demo_request(
                {
                    "id": "dreq_test000001",
                    "name": "Test User",
                    "email": "TEST@PayCorp.in",
                    "phone": "+919811122334",
                    "requested_role": "walkthrough",
                    "reason": "Audit demo walkthrough",
                    "reviewed_at": "",
                    "created_at": datetime(2026, 12, 9, 6, 0, 0, tzinfo=timezone.utc),
                }
            )
            second = await repo.create_demo_request(
                {
                    "id": "dreq_test000002",
                    "name": "Test User",
                    "email": "test@paycorp.in",
                    "phone": "+919811122334",
                    "requested_role": "merchant",
                    "reason": "Second merchant walkthrough",
                    "created_at": datetime(2026, 12, 9, 6, 1, 0, tzinfo=timezone.utc),
                }
            )
            sync_session.commit()

            assert first["email"] == "test@paycorp.in"
            assert first["reviewed_at"] is None
            assert second["status"] == "PENDING"

            latest = await repo.get_latest_demo_request_by_email("  TEST@PayCorp.in ")
            assert latest is not None and latest["id"] == "dreq_test000002"

            by_id = await repo.get_demo_request_by_id("dreq_test000001")
            assert by_id is not None and by_id["requested_role"] == "walkthrough"
            assert await repo.get_demo_request_by_id("dreq_missing") is None

            approved = await repo.update_demo_request(
                "dreq_test000002",
                {
                    "status": "approved",
                    "grant_token": "demo_tok_123",
                    "admin_note": "Approved",
                    "reviewed_at": datetime(2026, 12, 9, 6, 2, 0, tzinfo=timezone.utc),
                },
            )
            sync_session.commit()
            assert approved is not None and approved["status"] == "APPROVED"

            by_token = await repo.get_demo_request_by_grant_token("demo_tok_123")
            assert by_token is not None and by_token["id"] == "dreq_test000002"
            assert len(await repo.list_demo_requests(status="APPROVED")) == 1
            assert len(await repo.list_demo_requests(status="PENDING")) == 1

            rejected = await repo.update_demo_request(
                "dreq_test000002",
                {"status": "REJECTED", "grant_token": None, "reviewed_at": ""},
            )
            sync_session.commit()
            assert rejected is not None and rejected["grant_token"] is None
            assert await repo.get_demo_request_by_grant_token("demo_tok_123") is None

            await user_repo.create(
                {
                    "id": "usr_sql_phone_1",
                    "name": "SQL Phone User",
                    "email": "sqlphone@paycorp.in",
                    "phone": "+919811122334",
                    "password_hash": hash_password("StrongPass!2026"),
                    "role": "consumer",
                }
            )
            sync_session.commit()
            found_by_local = await user_repo.get_by_identifier("9811122334")
            assert found_by_local is not None and found_by_local["id"] == "usr_sql_phone_1"
    finally:
        engine.dispose()
