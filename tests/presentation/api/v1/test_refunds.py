"""
tests/presentation/api/v1/test_refunds.py
-----------------------------------------
HTTP tests for the refunds endpoint: POST /api/v1/payments/{payment_id}/refunds.
"""
from __future__ import annotations

import uuid
from decimal import Decimal
from unittest.mock import AsyncMock

import pytest
from fastapi import status
from fastapi.testclient import TestClient

from application.use_cases.refund_orchestrator import RefundResult
from domain.exceptions import EntityNotFoundError, InvalidRefundAmountError
from infrastructure.external.gateway_client import GatewayDeclineException
from main import app
from presentation.api.v1.refunds import get_refund_orchestrator

client = TestClient(app)


@pytest.fixture(autouse=True)
def mock_redis_for_router(monkeypatch):
    class MockRedisClient:
        async def get(self, key):
            return None
        async def set(self, key, value, expire=300):
            return True
        async def acquire_lock(self, key, expire=15):
            return "mock-token-123"
        async def release_lock(self, key, token):
            return True
    from presentation.middleware import idempotency
    monkeypatch.setattr(idempotency, "redis_client", MockRedisClient())


def test_process_refund_201_success():
    payment_id = str(uuid.uuid4())
    mock_orch = AsyncMock()
    mock_orch.process_refund.return_value = RefundResult(
        payment_id=payment_id,
        status="PARTIALLY_REFUNDED",
        amount_refunded=Decimal("50.00"),
        reconciler_needed=False,
    )
    app.dependency_overrides[get_refund_orchestrator] = lambda: mock_orch

    headers = {"Idempotency-Key": str(uuid.uuid4())}
    resp = client.post(
        f"/api/v1/payments/{payment_id}/refunds",
        json={"amount": "50.00"},
        headers=headers,
    )

    app.dependency_overrides.clear()

    assert resp.status_code == status.HTTP_201_CREATED
    data = resp.json()
    assert data["payment_id"] == payment_id
    assert data["status"] == "PARTIALLY_REFUNDED"
    assert data["amount_refunded"] == "50.00"


def test_process_refund_404_not_found():
    payment_id = str(uuid.uuid4())
    mock_orch = AsyncMock()
    mock_orch.process_refund.side_effect = EntityNotFoundError(
        "Payment", payment_id
    )
    app.dependency_overrides[get_refund_orchestrator] = lambda: mock_orch

    headers = {"Idempotency-Key": str(uuid.uuid4())}
    resp = client.post(
        f"/api/v1/payments/{payment_id}/refunds",
        json={"amount": "50.00"},
        headers=headers,
    )

    app.dependency_overrides.clear()

    assert resp.status_code == status.HTTP_404_NOT_FOUND
    assert f"'{payment_id}' not found" in resp.json()["error"]


def test_process_refund_422_invalid_amount():
    payment_id = str(uuid.uuid4())
    mock_orch = AsyncMock()
    mock_orch.process_refund.side_effect = InvalidRefundAmountError(
        "5000.00", "100.00"
    )
    app.dependency_overrides[get_refund_orchestrator] = lambda: mock_orch

    headers = {"Idempotency-Key": str(uuid.uuid4())}
    resp = client.post(
        f"/api/v1/payments/{payment_id}/refunds",
        json={"amount": "5000.00"},
        headers=headers,
    )

    app.dependency_overrides.clear()

    assert resp.status_code == status.HTTP_422_UNPROCESSABLE_ENTITY
    assert "exceeds" in resp.json()["error"]


def test_process_refund_422_gateway_decline():
    payment_id = str(uuid.uuid4())
    mock_orch = AsyncMock()
    mock_orch.process_refund.side_effect = GatewayDeclineException("Issuer declined refund.")
    app.dependency_overrides[get_refund_orchestrator] = lambda: mock_orch

    headers = {"Idempotency-Key": str(uuid.uuid4())}
    resp = client.post(
        f"/api/v1/payments/{payment_id}/refunds",
        json={"amount": "50.00"},
        headers=headers,
    )

    app.dependency_overrides.clear()

    assert resp.status_code == status.HTTP_422_UNPROCESSABLE_ENTITY
    data = resp.json()
    assert data["error"] == "Gateway Decline"
    assert "Issuer declined" in data["detail"]


def test_process_refund_202_reconciler_needed():
    payment_id = str(uuid.uuid4())
    mock_orch = AsyncMock()
    mock_orch.process_refund.return_value = RefundResult(
        payment_id=payment_id,
        status="processing",
        amount_refunded=Decimal("50.00"),
        reconciler_needed=True,
        error="Gateway timeout during refund; queued for reconciliation.",
    )
    app.dependency_overrides[get_refund_orchestrator] = lambda: mock_orch

    headers = {"Idempotency-Key": str(uuid.uuid4())}
    resp = client.post(
        f"/api/v1/payments/{payment_id}/refunds",
        json={"amount": "50.00"},
        headers=headers,
    )

    app.dependency_overrides.clear()

    assert resp.status_code == status.HTTP_202_ACCEPTED
    assert resp.headers.get("Retry-After") == "15"
    data = resp.json()
    assert data["status"] == "processing"
    assert data["payment_id"] == payment_id
    assert data["poll_url"] == f"/api/v1/payments/{payment_id}"
    assert "detail" in data


def test_process_refund_missing_idempotency_key_422():
    payment_id = str(uuid.uuid4())
    resp = client.post(
        f"/api/v1/payments/{payment_id}/refunds",
        json={"amount": "50.00"},
    )
    assert resp.status_code == status.HTTP_422_UNPROCESSABLE_ENTITY
