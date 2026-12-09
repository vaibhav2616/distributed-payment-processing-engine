"""Stage 1 acceptance tests for registration rules, settings validation, and merchant onboarding."""
from __future__ import annotations

import uuid
from decimal import Decimal
from pathlib import Path
from typing import Any

import anyio
import pytest
from fastapi.testclient import TestClient

from core.config import settings
from core.security import verify_user_token
from infrastructure.cache import redis as redis_mod
from infrastructure.database import session as db_session
from main import app
from presentation.api.v1 import auth as auth_mod
from presentation.middleware import idempotency as idempotency_mod


@pytest.fixture
def isolated_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    db_file = tmp_path / "stage1_onboarding.db"
    monkeypatch.setattr(settings, "LOCAL_DB_PATH", str(db_file))
    monkeypatch.setattr(settings, "GATEWAY_MODE", "simulated")

    async def _pg_offline(*args: Any, **kwargs: Any) -> bool:
        return False

    monkeypatch.setattr(db_session, "is_postgres_available", _pg_offline)
    monkeypatch.setattr(auth_mod, "is_postgres_available", _pg_offline)
    for existing in list(db_session._app_stores.values()):
        anyio.run(existing.close)
    db_session._app_stores.clear()

    class _MemRedis:
        def __init__(self) -> None:
            self._kv: dict[str, str] = {}
            self._locks: dict[str, str] = {}

        async def get(self, key: str):
            return self._kv.get(key)

        async def set(self, key: str, value: str, expire: int = 300, nx: bool = False, ex: int | None = None):
            if nx and key in self._kv:
                return False
            self._kv[key] = value
            return True

        async def incr(self, key: str) -> int:
            self._kv[key] = str(int(self._kv.get(key, "0")) + 1)
            return int(self._kv[key])

        async def delete(self, *keys: str) -> int:
            return sum(1 for k in keys if self._kv.pop(k, None) is not None)

        async def eval(self, *args: Any, **kwargs: Any) -> int:
            return 1

        async def acquire_lock(self, key: str, expire: int = 15) -> str | None:
            if key in self._locks:
                return None
            tok = str(uuid.uuid4())
            self._locks[key] = tok
            return tok

        async def release_lock(self, key: str, token: str) -> None:
            if self._locks.get(key) == token:
                del self._locks[key]

    fake_redis = _MemRedis()
    monkeypatch.setattr(idempotency_mod, "redis_client", fake_redis)
    monkeypatch.setattr(redis_mod.redis_client, "client", fake_redis)
    app.dependency_overrides.clear()
    yield db_file
    app.dependency_overrides.clear()
    for existing in list(db_session._app_stores.values()):
        anyio.run(existing.close)
    db_session._app_stores.clear()


def test_register_blocks_merchant_role_and_validates_fields(isolated_env) -> None:
    client = TestClient(app)

    assert (
        client.post(
            "/api/v1/auth/register",
            json={"name": "Priya Nair", "email": "priya@paycorp.in", "password": "SecurePass2026!"},
        ).status_code
        == 422
    )

    merchant_reg = client.post(
        "/api/v1/auth/register",
        json={
            "name": "Priya Nair",
            "email": "priya@paycorp.in",
            "password": "SecurePass2026!",
            "phone": "9811122334",
            "role": "merchant",
        },
    )
    assert merchant_reg.status_code == 422
    assert (
        merchant_reg.json()["detail"]
        == "Users must register as a regular user first before upgrading to merchant."
    )

    assert (
        client.post(
            "/api/v1/auth/register",
            json={
                "name": "Priya Nair",
                "email": "priya@paycorp.in",
                "password": "SecurePass2026!",
                "phone": "9811122334",
                "gstin": "INVALIDGSTIN",
            },
        ).status_code
        == 422
    )

    ok_reg = client.post(
        "/api/v1/auth/register",
        json={
            "name": "Priya Nair",
            "email": "  Priya.Nair@PayCorp.in ",
            "password": "SecurePass2026!",
            "phone": "9811122334",
        },
    )
    assert ok_reg.status_code == 201
    user = ok_reg.json()["user"]
    assert user["role"] == "consumer"
    assert user["email"] == "priya.nair@paycorp.in"
    assert user["phone"] == "+919811122334"

    # Registered user can sign back in with local 10-digit phone number as identifier
    client.post("/api/v1/auth/logout")
    login_phone = client.post(
        "/api/v1/auth/login",
        json={"identifier": "9811122334", "password": "SecurePass2026!"},
    )
    assert login_phone.status_code == 200
    assert login_phone.json()["user"]["email"] == "priya.nair@paycorp.in"


def test_consumer_blocked_from_merchant_ops_until_onboarding(isolated_env) -> None:
    client = TestClient(app)
    assert client.post("/api/v1/account/merchant-onboarding", json={}).status_code == 401

    client.post(
        "/api/v1/auth/register",
        json={
            "name": "Rohan Kulkarni",
            "email": "rohan@fintech.in",
            "password": "StrongUserPass!2026",
            "phone": "+91-9845011223",
        },
    )

    pay_resp = client.post(
        "/api/v1/payments/",
        headers={"Idempotency-Key": f"idem-{uuid.uuid4().hex[:8]}"},
        json={
            "amount": "2500.00",
            "currency": "INR",
            "source_token": "tok_rupay_4242",
            "reference_id": f"ord_{uuid.uuid4().hex[:8]}",
        },
    )
    assert pay_resp.status_code == 201

    assert client.post("/api/v1/account/payouts", json={"amount": "500.00"}).status_code == 403
    assert client.post("/api/v1/account/links", json={"amount": "500.00", "title": "Inv"}).status_code == 403

    assert client.patch("/api/v1/account/settings", json={"ifsc": "BAD"}).status_code == 422
    assert client.patch("/api/v1/account/settings", json={"gstin": "BAD"}).status_code == 422
    assert client.patch("/api/v1/account/settings", json={"phone": "1234567890"}).status_code == 422
    assert client.patch("/api/v1/account/settings", json={"account_number": "123"}).status_code == 422

    patch_ok = client.patch(
        "/api/v1/account/settings",
        json={"business_name": "Kulkarni Labs", "gstin": "27aabcn1518m1zq", "ifsc": "", "phone": "", "role": "merchant"},
    )
    assert patch_ok.status_code == 200
    assert patch_ok.json()["user"]["role"] == "consumer"
    assert patch_ok.json()["user"]["gstin"] == "27AABCN1518M1ZQ"

    onboard_resp = client.post(
        "/api/v1/account/merchant-onboarding",
        json={
            "business_name": "Kulkarni Retail Pvt Ltd",
            "bank_name": "HDFC Bank",
            "ifsc": "hdfc0000128",
            "account_number": "5020 0098 4123 51",
            "payout_rail": "neft",
        },
    )
    assert onboard_resp.status_code == 200
    onboard_data = onboard_resp.json()
    assert onboard_data["user"]["role"] == "merchant"
    assert onboard_data["user"]["ifsc"] == "HDFC0000128"
    assert onboard_data["user"]["account_number"] == "50200098412351"
    assert onboard_data["user"]["gstin"] == "27AABCN1518M1ZQ"
    assert onboard_data["user"]["payout_rail"] == "NEFT"
    claims = verify_user_token(onboard_data["access_token"])
    assert claims is not None and claims["role"] == "merchant"

    assert (
        client.post(
            "/api/v1/account/links",
            json={"amount": "750.00", "title": "Invoice #1", "currency": "INR"},
        ).status_code
        == 201
    )
    po_resp = client.post("/api/v1/account/payouts", json={"amount": "500.00", "currency": "INR"})
    assert po_resp.status_code == 201
    assert Decimal(po_resp.json()["dashboard"]["base_wallet_balance"]) == Decimal("2000.00")


def test_authenticated_approved_user_unlocks_synthetic_via_session_email(isolated_env) -> None:
    user_client = TestClient(app)
    admin_client = TestClient(app)
    admin_base = settings.ADMIN_SECRET_PATH

    user_client.post(
        "/api/v1/auth/register",
        json={
            "name": "Meera Nair",
            "email": "meera.demo@paycorp.in",
            "password": "StrongUserPass!2026",
            "phone": "9811122334",
        },
    )
    req_id = user_client.post(
        "/api/v1/auth/demo-requests",
        json={
            "name": "Meera Nair",
            "email": "meera.demo@paycorp.in",
            "phone": "9811122334",
            "requested_role": "walkthrough",
            "reason": "Need sandbox walkthrough for product integration.",
        },
    ).json()["request_id"]

    admin_client.post(
        f"{admin_base}/login",
        json={"username": settings.ADMIN_USERNAME, "passkey": settings.ADMIN_PASSKEY},
    )
    admin_client.post(f"{admin_base}/api/demo-requests/{req_id}/approve")

    assert user_client.get("/api/v1/auth/accounts").json()["demo_approved"] is True
    assert (
        user_client.post(
            "/api/v1/auth/select-synthetic",
            json={"account_id": "usr_consumer_aarav"},
        ).status_code
        == 200
    )
