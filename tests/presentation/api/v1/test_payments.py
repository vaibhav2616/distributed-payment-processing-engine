"""
tests/presentation/api/v1/test_payments.py
-------------------------------------------
Integration suite for the v1 payments router.
Covers 201 Created, 202 Accepted, and 422 Unprocessable Entity responses.
"""
import uuid
from datetime import datetime, timezone
from decimal import Decimal
from unittest.mock import AsyncMock

import pytest
from fastapi.testclient import TestClient

from application.use_cases.payment_orchestrator import ProcessPaymentResult
from domain.entities.payment import PaymentAggregate, PaymentStatus
from infrastructure.external.circuit_breaker import CircuitBreakerOpenException
from main import app
from presentation.api.v1.payments import get_orchestrator, get_uow_factory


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


# ---------------------------------------------------------------------------
# Mock Dependencies
# ---------------------------------------------------------------------------


class MockUoW:
    """A minimal mock UoW that just returns a pre-configured PaymentAggregate."""
    def __init__(
        self,
        aggregate: PaymentAggregate | None = None,
        ledger_txns: list | None = None,
        payment_list: list[PaymentAggregate] | None = None,
        total_count: int = 0,
    ):
        self.aggregate = aggregate
        self.payments = AsyncMock()
        self.payments.get_by_payment_id.return_value = self.aggregate
        self.payments.list_recent.return_value = payment_list if payment_list is not None else ([aggregate] if aggregate else [])
        self.payments.count.return_value = total_count if total_count else (1 if aggregate else 0)
        self.ledger = AsyncMock()
        self.ledger.get_by_reference.return_value = ledger_txns or []

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc_val, exc_tb):
        pass


class MockOrchestrator:
    """Mocks the PaymentOrchestrator to return specific results."""
    def __init__(self):
        self.process_payment = AsyncMock()


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------


def test_process_payment_201_captured():
    """
    Test that a fully processed payment returns 201 CAPTURED.
    """
    payment_id = str(uuid.uuid4())
    transaction_id = str(uuid.uuid4())
    
    mock_result = ProcessPaymentResult(
        payment_id=payment_id,
        transaction_id=transaction_id,
        status=PaymentStatus.CAPTURED,
        gateway_ref="gw_123",
        ledger_txn_id="ltx_456",
        reconciler_needed=False,
    )
    
    mock_aggregate = PaymentAggregate(
        payment_id=payment_id,
        transaction_id=transaction_id,
        amount=Decimal("150.00"),
        currency="USD",
        status=PaymentStatus.CAPTURED,
        gateway_ref="gw_123",
        created_at=datetime.now(timezone.utc),
        updated_at=datetime.now(timezone.utc),
    )

    mock_orch = MockOrchestrator()
    mock_orch.process_payment.return_value = mock_result
    
    app.dependency_overrides[get_orchestrator] = lambda: mock_orch
    app.dependency_overrides[get_uow_factory] = lambda: lambda: MockUoW(mock_aggregate)

    payload = {
        "amount": "150.00",
        "currency": "USD",
        "source_token": "tok_visa",
        "reference_id": "order_777"
    }
    
    headers = {"Idempotency-Key": str(uuid.uuid4())}

    response = client.post("/api/v1/payments/", json=payload, headers=headers)
    
    app.dependency_overrides.clear()

    assert response.status_code == 201
    data = response.json()
    assert data["id"] == payment_id
    assert data["status"] == "CAPTURED"
    assert data["amount"] == "150.00"
    assert data["currency"] == "USD"
    assert data["reference_id"] == transaction_id


def test_process_payment_202_accepted_pending():
    """
    Test that a gateway timeout returns 202 ACCEPTED with Retry-After header.
    """
    payment_id = str(uuid.uuid4())
    transaction_id = str(uuid.uuid4())
    
    mock_result = ProcessPaymentResult(
        payment_id=payment_id,
        transaction_id=transaction_id,
        status=PaymentStatus.PENDING,
        gateway_ref=None,
        ledger_txn_id=None,
        reconciler_needed=True,
    )

    mock_orch = MockOrchestrator()
    mock_orch.process_payment.return_value = mock_result
    
    app.dependency_overrides[get_orchestrator] = lambda: mock_orch
    
    payload = {
        "amount": "150.00",
        "currency": "USD",
        "source_token": "tok_visa",
        "reference_id": "order_777"
    }
    headers = {"Idempotency-Key": str(uuid.uuid4())}

    response = client.post("/api/v1/payments/", json=payload, headers=headers)
    
    app.dependency_overrides.clear()

    assert response.status_code == 202
    assert response.headers.get("Retry-After") == "15"
    data = response.json()
    assert data["id"] == payment_id
    assert data["status"] == "PENDING"
    assert "Poll GET" in data["message"]


def test_process_payment_422_declined():
    """
    Test that a declined payment returns 422 with RFC 7807 Problem Details.
    """
    payment_id = str(uuid.uuid4())
    transaction_id = str(uuid.uuid4())
    
    mock_result = ProcessPaymentResult(
        payment_id=payment_id,
        transaction_id=transaction_id,
        status=PaymentStatus.FAILED,
        gateway_ref=None,
        ledger_txn_id=None,
        reconciler_needed=False,
    )

    mock_orch = MockOrchestrator()
    mock_orch.process_payment.return_value = mock_result
    
    app.dependency_overrides[get_orchestrator] = lambda: mock_orch
    
    payload = {
        "amount": "150.00",
        "currency": "USD",
        "source_token": "tok_visa",
        "reference_id": "order_777"
    }
    headers = {"Idempotency-Key": str(uuid.uuid4())}

    response = client.post("/api/v1/payments/", json=payload, headers=headers)
    
    app.dependency_overrides.clear()

    assert response.status_code == 422
    assert response.headers["content-type"] == "application/problem+json"
    data = response.json()
    assert data["type"] == "payment-declined"
    assert data["title"] == "Gateway Rejected"
    assert data["status"] == 422
    assert data["instance"] == f"/api/v1/payments/{payment_id}"


def test_process_payment_503_circuit_breaker_open():
    """
    Test that an open circuit breaker returns 503 Service Unavailable with Retry-After: 60 header.
    """
    mock_orch = MockOrchestrator()
    mock_orch.process_payment.side_effect = CircuitBreakerOpenException(
        "Payment gateway circuit breaker is OPEN. Upstream acquirer is unavailable.",
        retry_after=60,
    )

    app.dependency_overrides[get_orchestrator] = lambda: mock_orch

    payload = {
        "amount": "150.00",
        "currency": "USD",
        "source_token": "tok_visa",
        "reference_id": "order_777",
    }
    headers = {"Idempotency-Key": str(uuid.uuid4())}

    response = client.post("/api/v1/payments/", json=payload, headers=headers)

    app.dependency_overrides.clear()

    assert response.status_code == 503
    assert response.headers.get("Retry-After") == "60"
    data = response.json()
    assert data["status"] == 503
    assert "circuit breaker is OPEN" in data["detail"]


@pytest.mark.asyncio
async def test_circuit_breaker_open_critical_invariant_no_pending_in_db():
    """
    Critical invariant test:
    When the gateway circuit breaker is OPEN, PaymentOrchestrator must fast-fail
    without saving the payment as PENDING in the database.
    """
    from unittest.mock import MagicMock
    from application.use_cases.payment_orchestrator import PaymentOrchestrator, ProcessPaymentCommand
    from infrastructure.external.circuit_breaker import RedisCircuitBreaker

    class MockOpenRedis:
        async def get(self, key: str) -> str | None:
            if "open" in key:
                return "1"
            return None

    mock_breaker = RedisCircuitBreaker(redis_client=MockOpenRedis(), name="test_gw")
    mock_gateway = AsyncMock()
    mock_gateway.circuit_breaker = mock_breaker

    mock_uow_instance = AsyncMock()
    mock_uow_instance.payments = AsyncMock()
    mock_uow_instance.outbox = AsyncMock()
    mock_uow_factory = MagicMock(return_value=mock_uow_instance)
    mock_uow_instance.__aenter__.return_value = mock_uow_instance

    orchestrator = PaymentOrchestrator(uow=mock_uow_factory, gateway=mock_gateway)

    command = ProcessPaymentCommand(
        amount=Decimal("150.00"),
        currency="USD",
        source="tok_visa",
        transaction_id="order_cb_test",
    )

    with pytest.raises(CircuitBreakerOpenException):
        await orchestrator.process_payment(command)

    # CRITICAL INVARIANT ASSERTIONS:
    # 1. No UoW transaction was committed to persist PENDING payment
    mock_uow_instance.payments.add.assert_not_called()
    mock_uow_instance.outbox.enqueue.assert_not_called()
    # 2. No gateway charge call was made
    mock_gateway.charge.assert_not_called()


def test_process_payment_409_idempotency_conflict():
    """
    Test that an IdempotencyConflictException returns 409 Conflict with Problem Details.
    """
    from domain.exceptions import IdempotencyConflictException

    mock_orch = MockOrchestrator()
    mock_orch.process_payment.side_effect = IdempotencyConflictException(
        "Payment with idempotency key 'idem_duplicate' already exists.",
        detail="Duplicate idempotency key 'idem_duplicate' detected: payment is already processed or in-flight.",
    )

    app.dependency_overrides[get_orchestrator] = lambda: mock_orch

    payload = {
        "amount": "150.00",
        "currency": "USD",
        "source_token": "tok_visa",
        "reference_id": "order_777",
    }
    headers = {"Idempotency-Key": "idem_duplicate"}

    response = client.post("/api/v1/payments/", json=payload, headers=headers)

    app.dependency_overrides.clear()

    assert response.status_code == 409
    assert response.headers["content-type"] == "application/problem+json"
    data = response.json()
    assert "idempotency-conflict" in data["type"]
    assert data["status"] == 409
    assert data["title"] == "Idempotency Conflict"
    assert "Duplicate idempotency key" in data["detail"]


def test_process_payment_extracts_idempotency_key_header():
    """
    Test that the router extracts Idempotency-Key from headers and passes it to the orchestrator command.
    """
    from application.use_cases.payment_orchestrator import ProcessPaymentCommand

    payment_id = str(uuid.uuid4())
    mock_result = ProcessPaymentResult(
        payment_id=payment_id,
        transaction_id="tx_order_999",
        status=PaymentStatus.CAPTURED,
        gateway_ref="gw_123",
        ledger_txn_id="ltx_456",
        reconciler_needed=False,
    )
    mock_aggregate = PaymentAggregate(
        payment_id=payment_id,
        transaction_id="tx_order_999",
        idempotency_key="custom-idem-header-value",
        amount=Decimal("150.00"),
        currency="USD",
        status=PaymentStatus.CAPTURED,
        gateway_ref="gw_123",
        created_at=datetime.now(timezone.utc),
        updated_at=datetime.now(timezone.utc),
    )

    captured_command = []

    async def mock_process(cmd: ProcessPaymentCommand):
        captured_command.append(cmd)
        return mock_result

    mock_orch = MockOrchestrator()
    mock_orch.process_payment = AsyncMock(side_effect=mock_process)

    app.dependency_overrides[get_orchestrator] = lambda: mock_orch
    app.dependency_overrides[get_uow_factory] = lambda: lambda: MockUoW(mock_aggregate)

    payload = {
        "amount": "150.00",
        "currency": "USD",
        "source_token": "tok_visa",
        "reference_id": "tx_order_999",
    }
    headers = {"Idempotency-Key": "custom-idem-header-value"}

    response = client.post("/api/v1/payments/", json=payload, headers=headers)

    app.dependency_overrides.clear()

    assert response.status_code == 201
    assert len(captured_command) == 1
    assert captured_command[0].idempotency_key == "custom-idem-header-value"
    assert captured_command[0].transaction_id == "tx_order_999"


@pytest.mark.asyncio
async def test_orchestrator_phase1_integrity_error_raises_idempotency_conflict():
    """
    The Safety Net test:
    When a database driver's IntegrityError (Unique Violation) occurs during Phase 1 commit,
    PaymentOrchestrator catches it and raises IdempotencyConflictException.
    """
    from unittest.mock import MagicMock
    from sqlalchemy.exc import IntegrityError
    from application.use_cases.payment_orchestrator import PaymentOrchestrator, ProcessPaymentCommand
    from domain.exceptions import IdempotencyConflictException

    mock_gateway = AsyncMock()
    mock_gateway.circuit_breaker = None

    mock_uow_instance = AsyncMock()
    mock_uow_instance.payments = AsyncMock()
    mock_uow_instance.outbox = AsyncMock()
    # Simulate DB unique constraint violation during commit
    mock_uow_instance.commit.side_effect = IntegrityError(
        "duplicate key value violates unique constraint",
        params={},
        orig=Exception("unique constraint"),
    )
    mock_uow_factory = MagicMock(return_value=mock_uow_instance)
    mock_uow_instance.__aenter__.return_value = mock_uow_instance

    orchestrator = PaymentOrchestrator(uow=mock_uow_factory, gateway=mock_gateway)

    command = ProcessPaymentCommand(
        amount=Decimal("150.00"),
        currency="USD",
        source="tok_visa",
        transaction_id="order_conflict",
        idempotency_key="idem_conflict_key",
    )

    with pytest.raises(IdempotencyConflictException) as exc_info:
        await orchestrator.process_payment(command)

    assert "idem_conflict_key" in str(exc_info.value)
    mock_uow_instance.rollback.assert_called_once()
    mock_gateway.charge.assert_not_called()


def test_get_payment_ledger_success():
    """
    Test GET /api/v1/payments/{payment_id}/ledger returns 200 with entries and total sum == 0.00.
    """
    from domain.entities.ledger import LedgerEntry, LedgerTransaction

    payment_id = str(uuid.uuid4())
    mock_aggregate = PaymentAggregate(
        payment_id=payment_id,
        transaction_id="tx_ledger_1",
        amount=Decimal("100.00"),
        currency="USD",
        status=PaymentStatus.CAPTURED,
        gateway_ref="gw_ledger_1",
        created_at=datetime.now(timezone.utc),
        updated_at=datetime.now(timezone.utc),
    )
    now = datetime.now(timezone.utc)
    txn_id = str(uuid.uuid4())
    entries = [
        LedgerEntry(id=str(uuid.uuid4()), transaction_id=txn_id, account_id="1100.AR", amount=Decimal("100.00"), currency="USD", created_at=now),
        LedgerEntry(id=str(uuid.uuid4()), transaction_id=txn_id, account_id="2100.REV", amount=Decimal("-100.00"), currency="USD", created_at=now),
    ]
    ledger_txns = [LedgerTransaction(id=txn_id, reference="tx_ledger_1", entries=entries, created_at=now)]

    app.dependency_overrides[get_uow_factory] = lambda: lambda: MockUoW(mock_aggregate, ledger_txns=ledger_txns)

    response = client.get(f"/api/v1/payments/{payment_id}/ledger")

    app.dependency_overrides.clear()

    assert response.status_code == 200
    data = response.json()
    assert data["payment_id"] == payment_id
    assert len(data["entries"]) == 2
    assert Decimal(str(data["total"])) == Decimal("0.00")


def test_get_payment_ledger_404_not_found():
    """
    Test GET /api/v1/payments/{payment_id}/ledger returns 404 when payment does not exist.
    """
    app.dependency_overrides[get_uow_factory] = lambda: lambda: MockUoW(None)

    response = client.get("/api/v1/payments/non_existent_id/ledger")

    app.dependency_overrides.clear()

    assert response.status_code == 404
    assert "not found" in response.json()["detail"].lower()


def test_frontend_dashboard_served():
    """
    Test that public frontend/portal routes serve HTML cleanly without admin leaks,
    while legacy/guessable admin/dev routes (/dev, /developer, /portal/admin) return 404.
    """
    response = client.get("/dashboard")
    assert response.status_code == 200
    assert "text/html" in response.headers["content-type"]
    assert "PaymentEngine" in response.text

    root_resp = client.get("/")
    assert root_resp.status_code == 200
    assert "text/html" in root_resp.headers["content-type"]
    assert "PaymentEngine" in root_resp.text
    assert 'data-portal="auth"' in root_resp.text
    assert '<section class="page active" id="page-auth-hub">' in root_resp.text

    # Legacy dev/admin routes must return 404 (R5 hidden admin isolation)
    for forbidden_route in ("/dev", "/developer", "/portal/admin"):
        forbidden_resp = client.get(forbidden_route)
        assert forbidden_resp.status_code == 404, f"Expected 404 for {forbidden_route}, got {forbidden_resp.status_code}"

    # Zero admin leaks in root /
    for leak in (
        "_ops_ctrl",
        "_internal_sre_mesh",
        "ADMIN_SECRET_PATH",
        "rail-btn-admin",
        "page-admin-",
        "admin-security-gate",
        "admin2026",
        "dppe-root-vault",
    ):
        assert leak not in root_resp.text, f"Admin leak {leak!r} found in /"

    home_resp = client.get("/portal/home")
    assert home_resp.status_code == 200
    assert 'data-portal="home"' in home_resp.text

    customer_resp = client.get("/portal/customer")
    assert customer_resp.status_code == 200
    assert "text/html" in customer_resp.headers["content-type"]
    assert "PaymentEngine" in customer_resp.text
    assert 'data-portal="customer"' in customer_resp.text

    checkout_resp = client.get("/checkout")
    assert checkout_resp.status_code == 200
    assert 'data-portal="customer"' in checkout_resp.text

    checkout_sess_resp = client.get("/checkout/sess_123456")
    assert checkout_sess_resp.status_code == 200
    assert 'data-portal="customer"' in checkout_sess_resp.text

    merchant_resp = client.get("/portal/merchant")
    assert merchant_resp.status_code == 200
    assert 'data-portal="merchant"' in merchant_resp.text

    login_resp = client.get("/login")
    assert login_resp.status_code == 200
    assert "text/html" in login_resp.headers["content-type"]
    assert "PaymentEngine" in login_resp.text
    assert 'data-portal="auth"' in login_resp.text

    auth_resp = client.get("/auth")
    assert auth_resp.status_code == 200
    assert "text/html" in auth_resp.headers["content-type"]
    assert "PaymentEngine" in auth_resp.text
    assert 'data-portal="auth"' in auth_resp.text

    # Verify DOM balance and navigation labels
    import re
    tags = re.findall(r'<\s*(/)?\s*div(\s+[^>]*)?>', response.text, re.IGNORECASE)
    stack_depth = 0
    excess_closes = 0
    for is_closing, _ in tags:
        if not is_closing:
            stack_depth += 1
        else:
            if stack_depth == 0:
                excess_closes += 1
            else:
                stack_depth -= 1
    assert stack_depth == 0, f"Unclosed <div> tags: {stack_depth}"
    assert excess_closes == 0, f"Excess </div> tags: {excess_closes}"

    assert "Distributed Payment Processing Engine" in response.text
    assert "Executive Dashboard" in response.text
    assert "UPI Terminals &amp; Smart BharatQR" in response.text
    assert "Master Double-Entry Ledger" in response.text


def test_cors_headers_present():
    """
    Test that CORS preflight requests receive the correct access-control headers.
    """
    response = client.options(
        "/api/v1/payments/",
        headers={
            "Origin": "http://localhost:3000",
            "Access-Control-Request-Method": "POST",
            "Access-Control-Request-Headers": "Content-Type,Idempotency-Key",
        },
    )
    assert response.status_code == 200
    assert response.headers.get("access-control-allow-origin") == "http://localhost:3000"


def test_health_check():
    """
    Test GET /health returns 200 with service status.
    """
    response = client.get("/health")
    assert response.status_code == 200
    assert response.json()["status"] == "healthy"


# ---------------------------------------------------------------------------
# Tests for GET /api/v1/payments (List Payments) & Home Portal
# ---------------------------------------------------------------------------


def test_list_payments_default_pagination():
    """
    Test GET /api/v1/payments returns 200 with list of payments, default pagination.
    """
    p1 = PaymentAggregate(
        payment_id=str(uuid.uuid4()),
        transaction_id="ord_101",
        amount=Decimal("150.00"),
        currency="INR",
        status=PaymentStatus.CAPTURED,
        created_at=datetime.now(timezone.utc),
        updated_at=datetime.now(timezone.utc),
    )
    p2 = PaymentAggregate(
        payment_id=str(uuid.uuid4()),
        transaction_id="ord_102",
        amount=Decimal("250.00"),
        currency="INR",
        status=PaymentStatus.AUTHORIZED,
        created_at=datetime.now(timezone.utc),
        updated_at=datetime.now(timezone.utc),
    )

    app.dependency_overrides[get_uow_factory] = lambda: lambda: MockUoW(
        payment_list=[p1, p2], total_count=2
    )

    response = client.get("/api/v1/payments")
    app.dependency_overrides.clear()

    assert response.status_code == 200
    data = response.json()
    assert "payments" in data
    assert len(data["payments"]) == 2
    assert data["total"] == 2
    assert data["limit"] == 50
    assert data["offset"] == 0
    assert data["payments"][0]["id"] == p1.payment_id
    assert data["payments"][0]["amount"] == "150.00"
    assert data["payments"][1]["id"] == p2.payment_id


def test_list_payments_trailing_slash_and_pagination():
    """
    Test GET /api/v1/payments/ supports limit and offset parameters.
    """
    p1 = PaymentAggregate(
        payment_id=str(uuid.uuid4()),
        transaction_id="ord_301",
        amount=Decimal("500.00"),
        currency="USD",
        status=PaymentStatus.CAPTURED,
        created_at=datetime.now(timezone.utc),
        updated_at=datetime.now(timezone.utc),
    )

    app.dependency_overrides[get_uow_factory] = lambda: lambda: MockUoW(
        payment_list=[p1], total_count=10
    )

    response = client.get("/api/v1/payments/?limit=10&offset=5")
    app.dependency_overrides.clear()

    assert response.status_code == 200
    data = response.json()
    assert len(data["payments"]) == 1
    assert data["total"] == 10
    assert data["limit"] == 10
    assert data["offset"] == 5


def test_list_payments_filter_by_status():
    """
    Test GET /api/v1/payments with status filter passes status to repository.
    """
    mock_uow = MockUoW(payment_list=[], total_count=0)
    app.dependency_overrides[get_uow_factory] = lambda: lambda: mock_uow

    response = client.get("/api/v1/payments?status=CAPTURED")
    app.dependency_overrides.clear()

    assert response.status_code == 200
    data = response.json()
    assert data["payments"] == []
    assert data["total"] == 0
    mock_uow.payments.list_recent.assert_called_once_with(
        limit=50, offset=0, status=PaymentStatus.CAPTURED
    )
    mock_uow.payments.count.assert_called_once_with(status=PaymentStatus.CAPTURED)


def test_list_payments_invalid_status():
    """
    Test GET /api/v1/payments with invalid status returns 400 Bad Request.
    """
    response = client.get("/api/v1/payments?status=INVALID_STATUS_XYZ")
    assert response.status_code == 400
    assert "Invalid payment status filter" in response.json()["detail"]


def test_list_payments_validation_bounds():
    """
    Test validation errors on limit (< 1, > 100) and offset (< 0).
    """
    resp_zero_limit = client.get("/api/v1/payments?limit=0")
    assert resp_zero_limit.status_code == 422

    resp_excess_limit = client.get("/api/v1/payments?limit=101")
    assert resp_excess_limit.status_code == 422

    resp_neg_offset = client.get("/api/v1/payments?offset=-1")
    assert resp_neg_offset.status_code == 422


def test_home_portal_routing():
    """
    Test that GET / serves the auth portal entry while /portal/home, /portal/merchant,
    /login, and /checkout serve their dedicated portals.
    """
    root_resp = client.get("/")
    assert root_resp.status_code == 200
    assert 'data-portal="auth"' in root_resp.text

    home_resp = client.get("/portal/home")
    assert home_resp.status_code == 200
    assert 'data-portal="home"' in home_resp.text

    merchant_resp = client.get("/portal/merchant")
    assert merchant_resp.status_code == 200
    assert 'data-portal="merchant"' in merchant_resp.text

    login_resp = client.get("/login")
    assert login_resp.status_code == 200
    assert 'data-portal="auth"' in login_resp.text

    checkout_resp = client.get("/checkout")
    assert checkout_resp.status_code == 200
    assert 'data-portal="customer"' in checkout_resp.text


@pytest.mark.asyncio
async def test_redis_fallback_lock_mutual_exclusion():
    """
    Test that when Redis is unreachable, acquire_lock falls back to process-level
    lock so concurrent callers attempting the same key do NOT both succeed simultaneously.
    """
    from infrastructure.cache.redis import RedisClient
    from unittest.mock import AsyncMock

    rc = RedisClient()
    # Force Redis client to raise an exception simulating Redis offline
    rc.client.set = AsyncMock(side_effect=Exception("Redis Connection Refused"))

    lock_key = "lock:idempotency:test-key-99"

    # First acquire should succeed via fallback
    token1 = await rc.acquire_lock(lock_key, expire=5)
    assert token1 is not None

    # Second concurrent acquire for the SAME key must fail (return None)
    token2 = await rc.acquire_lock(lock_key, expire=5)
    assert token2 is None

    # A different key should still be acquirable
    token3 = await rc.acquire_lock("lock:idempotency:another-key", expire=5)
    assert token3 is not None

    # Release the first lock
    await rc.release_lock(lock_key, token1)

    # Now the original key can be acquired again
    token4 = await rc.acquire_lock(lock_key, expire=5)
    assert token4 is not None




