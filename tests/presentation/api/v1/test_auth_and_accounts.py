"""
tests/presentation/api/v1/test_auth_and_accounts.py
---------------------------------------------------
Black-box acceptance & end-to-end tests for R1/R3/R5 authentication,
synthetic demo personas, strict empty-state registration, and user-scoped persistence.
"""
from __future__ import annotations

import asyncio
import uuid
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from core.config import settings
from infrastructure.cache import redis as redis_mod
from infrastructure.database import session as db_session
from main import app
from presentation.api.v1 import auth as auth_mod
from presentation.middleware import idempotency as idempotency_mod


@pytest.fixture
def isolated_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Isolate LocalSqliteStore to a fresh per-test SQLite DB and offline Redis."""
    db_file = tmp_path / "auth_accounts_test.db"
    monkeypatch.setattr(settings, "LOCAL_DB_PATH", str(db_file))
    monkeypatch.setattr(settings, "GATEWAY_MODE", "simulated")

    async def _pg_offline(*args: Any, **kwargs: Any) -> bool:
        return False

    monkeypatch.setattr(db_session, "is_postgres_available", _pg_offline)
    monkeypatch.setattr(auth_mod, "is_postgres_available", _pg_offline)

    for existing in list(db_session._app_stores.values()):
        try:
            asyncio.run(existing.close())
        except Exception:
            pass
    db_session._app_stores.clear()

    class _FastInMemoryRedis:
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
            val = int(self._kv.get(key, "0")) + 1
            self._kv[key] = str(val)
            return val

        async def delete(self, *keys: str) -> int:
            removed = 0
            for k in keys:
                if k in self._kv:
                    del self._kv[k]
                    removed += 1
            return removed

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

    fake_redis = _FastInMemoryRedis()
    monkeypatch.setattr(idempotency_mod, "redis_client", fake_redis)
    monkeypatch.setattr(redis_mod.redis_client, "client", fake_redis)
    app.dependency_overrides.clear()

    yield db_file

    app.dependency_overrides.clear()
    for existing in list(db_session._app_stores.values()):
        try:
            asyncio.run(existing.close())
        except Exception:
            pass
    db_session._app_stores.clear()


def test_root_renders_home_page_directly(isolated_env):
    client = TestClient(app)
    resp = client.get("/")
    assert resp.status_code == 200
    assert 'data-portal="auth"' in resp.text
    assert '<section class="page active" id="page-auth-hub">' in resp.text

    home_resp = client.get("/portal/home")
    assert home_resp.status_code == 200
    assert 'data-portal="home"' in home_resp.text


def test_list_synthetic_accounts_india_first(isolated_env):
    admin_base = settings.ADMIN_SECRET_PATH
    client = TestClient(app)
    admin_client = TestClient(app)

    # Unapproved callers see zero synthetic accounts and must request admin approval
    unapproved_resp = client.get("/api/v1/auth/accounts")
    assert unapproved_resp.status_code == 200
    assert unapproved_resp.json() == {
        "accounts": [],
        "demo_approved": False,
        "requires_admin_approval": True,
        "current_user": None,
    }

    # Submit demo access request and approve via hidden admin session
    req_resp = client.post(
        "/api/v1/auth/demo-requests",
        json={
            "name": "Ananya Demo",
            "email": "ananya.demo@paycorp.in",
            "phone": "+919811122334",
            "requested_role": "walkthrough",
            "reason": "Evaluate India-first synthetic demo accounts.",
        },
    )
    assert req_resp.status_code == 201, req_resp.text
    req_id = req_resp.json()["request_id"]

    assert (
        admin_client.post(
            f"{admin_base}/login",
            json={"username": settings.ADMIN_USERNAME, "passkey": settings.ADMIN_PASSKEY},
        ).status_code
        == 200
    )
    approve_resp = admin_client.post(f"{admin_base}/api/demo-requests/{req_id}/approve")
    assert approve_resp.status_code == 200, approve_resp.text
    grant_token = approve_resp.json()["grant_token"]
    assert grant_token

    resp = client.get("/api/v1/auth/accounts", params={"demo_token": grant_token})
    assert resp.status_code == 200
    data = resp.json()
    assert data["demo_approved"] is True
    assert data["requires_admin_approval"] is False
    assert data["current_user"] is None
    accounts = {acc["id"]: acc for acc in data["accounts"]}
    assert "usr_merchant_bharat" in accounts
    assert "usr_consumer_aarav" in accounts

    merchant = accounts["usr_merchant_bharat"]
    consumer = accounts["usr_consumer_aarav"]
    assert merchant["bank_name"] in {"HDFC Bank", "ICICI Bank"}
    assert merchant["preferred_currency"] == "INR"
    assert merchant["currency"] == "INR"
    assert consumer["bank_name"] in {"HDFC Bank", "ICICI Bank"}
    assert consumer["preferred_currency"] == "INR"
    assert "password_hash" not in merchant
    assert "password_hash" not in consumer


def test_select_synthetic_sets_cookie_and_returns_populated_dashboard(isolated_env):
    admin_base = settings.ADMIN_SECRET_PATH
    client = TestClient(app)
    admin_client = TestClient(app)

    # Unapproved select-synthetic must be blocked with 403
    blocked_resp = client.post(
        "/api/v1/auth/select-synthetic",
        json={"account_id": "usr_merchant_bharat"},
    )
    assert blocked_resp.status_code == 403

    # Request demo access and approve via admin
    req_resp = client.post(
        "/api/v1/auth/demo-requests",
        json={
            "name": "Rohan Evaluator",
            "email": "rohan.eval@paycorp.in",
            "phone": "9811122334",
            "requested_role": "merchant",
            "reason": "Inspect synthetic merchant dashboard.",
        },
    )
    assert req_resp.status_code == 201, req_resp.text
    req_id = req_resp.json()["request_id"]

    assert (
        admin_client.post(
            f"{admin_base}/login",
            json={"username": settings.ADMIN_USERNAME, "passkey": settings.ADMIN_PASSKEY},
        ).status_code
        == 200
    )
    approve_resp = admin_client.post(f"{admin_base}/api/demo-requests/{req_id}/approve")
    assert approve_resp.status_code == 200, approve_resp.text
    grant_token = approve_resp.json()["grant_token"]

    resp = client.post(
        "/api/v1/auth/select-synthetic",
        json={"account_id": "usr_merchant_bharat", "demo_token": grant_token},
    )
    assert resp.status_code == 200, resp.text
    assert "dppe_session" in resp.cookies
    body = resp.json()
    assert body["user"]["id"] == "usr_merchant_bharat"
    assert body["user"]["preferred_currency"] == "INR"

    dash = body["dashboard"]
    assert dash["currency"] == "INR"
    assert dash["is_empty_state"] is False
    assert len(dash["payments"]) >= 6
    assert len(dash["cards"]) >= 2
    assert len(dash["vpas"]) >= 2
    assert len(dash["payouts"]) >= 2
    assert len(dash["payment_links"]) >= 1
    assert len(dash["disputes"]) >= 1


def test_register_creates_strictly_empty_starting_state(isolated_env):
    client = TestClient(app)

    # Direct merchant registration must be rejected with 422
    rejected_merchant = client.post(
        "/api/v1/auth/register",
        json={
            "name": "Priya Nair",
            "email": "priya.nair@paycorp.in",
            "password": "StrongPass!2026",
            "phone": "+919811122334",
            "role": "merchant",
            "business_name": "Nair Digital Ventures Pvt Ltd",
            "bank_name": "HDFC Bank",
            "gstin": "27AABCN1518M1ZQ",
        },
    )
    assert rejected_merchant.status_code == 422
    assert (
        rejected_merchant.json()["detail"]
        == "Users must register as a regular user first before upgrading to merchant."
    )

    # Valid consumer registration succeeds with strictly empty starting state
    resp = client.post(
        "/api/v1/auth/register",
        json={
            "name": "Priya Nair",
            "email": "priya.nair@paycorp.in",
            "password": "StrongPass!2026",
            "phone": "+919811122334",
            "role": "consumer",
            "bank_name": "HDFC Bank",
        },
    )
    assert resp.status_code == 201, resp.text
    assert "dppe_session" in resp.cookies
    body = resp.json()
    assert body["user"]["role"] == "consumer"
    assert body["user"]["preferred_currency"] == "INR"
    assert body["user"]["is_synthetic"] is False

    dash = body["dashboard"]
    assert dash["wallet_balance"] == "0.00"
    assert dash["payments"] == []
    assert dash["cards"] == []
    assert dash["vpas"] == []
    assert dash["payouts"] == []
    assert dash["payment_links"] == []
    assert dash["disputes"] == []
    assert dash["is_empty_state"] is True


def test_unauthenticated_protected_account_and_activity_routes_return_401(isolated_env):
    client = TestClient(app)
    assert client.get("/api/v1/account/dashboard").status_code == 401
    assert client.get("/api/v1/account/settings").status_code == 401
    assert (
        client.post(
            "/api/v1/activity",
            json={"action": "page_view", "category": "navigation", "detail": "home"},
        ).status_code
        == 401
    )


def test_end_to_end_unmocked_user_flow_and_isolation(isolated_env):
    client = TestClient(app)
    other_client = TestClient(app)
    email = "ananya.iyer@kaverifintech.in"
    password = "StrongUserPass!2026"

    # 1. Register new consumer user
    reg_resp = client.post(
        "/api/v1/auth/register",
        json={
            "name": "Ananya Iyer",
            "email": email,
            "password": password,
            "phone": "+919845011223",
            "role": "consumer",
            "bank_name": "HDFC Bank",
        },
    )
    assert reg_resp.status_code == 201, reg_resp.text
    reg_data = reg_resp.json()
    user_id = reg_data["user"]["id"]
    assert reg_data["user"]["role"] == "consumer"
    assert reg_data["dashboard"]["is_empty_state"] is True

    # Merchant-only endpoints must be forbidden (403) before merchant onboarding
    assert (
        client.post(
            "/api/v1/account/links",
            json={"amount": "750.00", "title": "Blocked Pre-Onboarding", "currency": "INR"},
        ).status_code
        == 403
    )
    assert (
        client.post(
            "/api/v1/account/payouts",
            json={"amount": "500.00", "rail": "IMPS", "currency": "INR"},
        ).status_code
        == 403
    )

    # Complete merchant onboarding to unlock merchant operations
    onboard_resp = client.post(
        "/api/v1/account/merchant-onboarding",
        json={
            "business_name": "Kaveri Fintech Pvt Ltd",
            "bank_name": "HDFC Bank",
            "ifsc": "HDFC0000128",
            "account_number": "50200098412351",
            "payout_rail": "IMPS",
        },
    )
    assert onboard_resp.status_code == 200, onboard_resp.text
    assert onboard_resp.json()["user"]["role"] == "merchant"

    # 2. Create payment (INR default -> 201 CAPTURED)
    pay_idem = f"idem-pay-{uuid.uuid4().hex[:10]}"
    pay_resp = client.post(
        "/api/v1/payments/",
        headers={"Idempotency-Key": pay_idem},
        json={
            "amount": "1500.00",
            "source_token": "tok_rupay_4821",
            "reference_id": f"ord_in_{uuid.uuid4().hex[:8]}",
        },
    )
    assert pay_resp.status_code == 201, pay_resp.text
    pay_data = pay_resp.json()
    payment_id = pay_data["id"]
    assert pay_data["status"] == "CAPTURED"
    assert pay_data["currency"] == "INR"
    assert Decimal(str(pay_data["amount"])) == Decimal("1500.00")

    # Verify double-entry ledger total == 0.00
    ledger_resp = client.get(f"/api/v1/payments/{payment_id}/ledger")
    assert ledger_resp.status_code == 200
    ledger_data = ledger_resp.json()
    assert len(ledger_data["entries"]) == 2
    assert Decimal(str(ledger_data["total"])) == Decimal("0.00")

    # 3. Issue partial refund
    refund_resp = client.post(
        f"/api/v1/payments/{payment_id}/refunds",
        headers={"Idempotency-Key": f"idem-ref-{uuid.uuid4().hex[:10]}"},
        json={"amount": "250.00", "reason": "requested_by_customer"},
    )
    assert refund_resp.status_code == 201, refund_resp.text
    refund_data = refund_resp.json()
    assert refund_data["status"] == "PARTIALLY_REFUNDED"
    assert Decimal(str(refund_data["amount_refunded"])) == Decimal("250.00")

    # 4. Create card, VPA, link, dispute, and payout
    card_resp = client.post(
        "/api/v1/account/cards",
        json={
            "network": "RuPay",
            "last4": "6712",
            "expiry": "09/29",
            "holder": "Ananya Iyer",
            "bank": "ICICI Bank",
        },
    )
    assert card_resp.status_code == 201
    card_id = card_resp.json()["card"]["id"]

    vpa_resp = client.post(
        "/api/v1/account/vpas",
        json={"vpa": "ananya@icici", "bank": "ICICI Bank", "primary": True},
    )
    assert vpa_resp.status_code == 201
    vpa_id = vpa_resp.json()["vpa"]["id"]

    link_resp = client.post(
        "/api/v1/account/links",
        json={"amount": "750.00", "title": "SaaS Settlement #IN-101", "currency": "INR"},
    )
    assert link_resp.status_code == 201
    link_id = link_resp.json()["link"]["id"]

    dispute_resp = client.post(
        "/api/v1/account/disputes",
        json={
            "payment_id": payment_id,
            "amount": "250.00",
            "reason": "Partial billing adjustment",
            "currency": "INR",
        },
    )
    assert dispute_resp.status_code == 201
    dispute_id = dispute_resp.json()["dispute"]["id"]

    payout_resp = client.post(
        "/api/v1/account/payouts",
        json={
            "amount": "500.00",
            "rail": "IMPS",
            "bank": "ICICI Bank",
            "ifsc": "ICIC0000047",
            "account_number": "004705009911",
            "currency": "INR",
        },
    )
    assert payout_resp.status_code == 201, payout_resp.text
    payout_id = payout_resp.json()["payout"]["id"]

    # 5. Verify persistence in GET /api/v1/account/dashboard
    dash_resp = client.get("/api/v1/account/dashboard")
    assert dash_resp.status_code == 200
    dash = dash_resp.json()
    assert dash["user"]["id"] == user_id
    assert dash["is_empty_state"] is False
    # 1500.00 captured - 250.00 partial refund - 500.00 payout = 750.00
    assert Decimal(str(dash["wallet_balance"])) == Decimal("750.00")
    assert [p["id"] for p in dash["payments"]] == [payment_id]
    assert [c["id"] for c in dash["cards"]] == [card_id]
    assert [v["id"] for v in dash["vpas"]] == [vpa_id]
    assert [l["id"] for l in dash["payment_links"]] == [link_id]
    assert [d["id"] for d in dash["disputes"]] == [dispute_id]
    assert [po["id"] for po in dash["payouts"]] == [payout_id]

    # 6. Logout and verify session cleared
    logout_resp = client.post("/api/v1/auth/logout")
    assert logout_resp.status_code == 200
    assert client.get("/api/v1/account/dashboard").status_code == 401

    # 7. Log back in with registered credentials -> state persists and NO synthetic data mixed in
    login_resp = client.post(
        "/api/v1/auth/login",
        json={"email": email, "password": password},
    )
    assert login_resp.status_code == 200
    assert "dppe_session" in login_resp.cookies

    dash_after_login = client.get("/api/v1/account/dashboard").json()
    assert dash_after_login["user"]["id"] == user_id
    assert Decimal(str(dash_after_login["wallet_balance"])) == Decimal("750.00")
    payment_ids = [p["id"] for p in dash_after_login["payments"]]
    assert payment_ids == [payment_id]
    assert not any(pid.startswith(("pmt_bharat_", "pmt_aarav_")) for pid in payment_ids)
    assert [c["id"] for c in dash_after_login["cards"]] == [card_id]
    assert [v["id"] for v in dash_after_login["vpas"]] == [vpa_id]
    assert [l["id"] for l in dash_after_login["payment_links"]] == [link_id]
    assert [d["id"] for d in dash_after_login["disputes"]] == [dispute_id]
    assert [po["id"] for po in dash_after_login["payouts"]] == [payout_id]

    # 8. Cross-user isolation: another registered user cannot view/mutate Ananya's resources
    other_reg = other_client.post(
        "/api/v1/auth/register",
        json={
            "name": "Kabir Verma",
            "email": "kabir.verma@isolatedpay.in",
            "password": "OtherStrongPass!2026",
            "phone": "9811122339",
            "role": "consumer",
        },
    )
    assert other_reg.status_code == 201, other_reg.text
    assert other_client.get(f"/api/v1/payments/{payment_id}").status_code == 403
    assert other_client.get(f"/api/v1/payments/{payment_id}/ledger").status_code == 403
    assert (
        other_client.post(
            f"/api/v1/payments/{payment_id}/refunds",
            headers={"Idempotency-Key": f"idem-other-ref-{uuid.uuid4().hex[:10]}"},
            json={"amount": "100.00"},
        ).status_code
        == 403
    )
    other_dash = other_client.get("/api/v1/account/dashboard").json()
    assert other_dash["is_empty_state"] is True
    assert other_dash["payments"] == []
    assert other_dash["cards"] == []
    assert other_dash["vpas"] == []
    assert other_dash["payment_links"] == []
    assert other_dash["disputes"] == []
    assert other_dash["payouts"] == []
