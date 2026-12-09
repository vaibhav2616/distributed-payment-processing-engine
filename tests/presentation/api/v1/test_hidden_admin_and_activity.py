"""
tests/presentation/api/v1/test_hidden_admin_and_activity.py
-------------------------------------------------------------
Acceptance & security tests for the hidden operations/activity admin console,
guessable-URL isolation, passkey auth, user & activity tracking, and PII redaction.
"""
from __future__ import annotations

import asyncio
import uuid
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from core.config import settings
from infrastructure.cache import redis as redis_mod
from infrastructure.database import session as db_session
from infrastructure.telemetry.redacter import redact_sensitive_data
from main import app
from presentation.api.v1 import auth as auth_mod
from presentation.middleware import idempotency as idempotency_mod


@pytest.fixture
def isolated_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    db_file = tmp_path / "hidden_admin_test.db"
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


def test_public_surfaces_and_openapi_have_zero_admin_leaks(isolated_env):
    client = TestClient(app)
    forbidden_markers = (
        "_ops_ctrl",
        "_internal_sre_mesh",
        "ADMIN_SECRET_PATH",
        settings.ADMIN_SECRET_PATH,
        settings.ADMIN_PASSKEY,
        "rail-btn-admin",
        "page-admin-",
        "admin-security-gate",
        "admin2026",
    )
    for route in ("/", "/dashboard", "/login", "/docs", "/redoc", "/openapi.json"):
        resp = client.get(route)
        assert resp.status_code == 200, f"{route} returned {resp.status_code}"
        for marker in forbidden_markers:
            assert marker not in resp.text, f"Leak {marker!r} found on {route}"


def test_static_admin_html_and_guessable_admin_urls_return_404(isolated_env):
    client = TestClient(app)
    assert client.get("/static/admin.html").status_code == 404

    guessable_paths = (
        "/admin",
        "/admin/users",
        "/administrator",
        "/console",
        "/admin-console",
        "/portal/admin",
        "/dev",
        "/developer",
        "/ops",
        "/sre",
    )
    for path in guessable_paths:
        json_resp = client.get(path, headers={"Accept": "application/json"})
        html_resp = client.get(path, headers={"Accept": "text/html"})
        assert json_resp.status_code == 404, f"Expected 404 (JSON) for {path}, got {json_resp.status_code}"
        assert html_resp.status_code == 404, f"Expected 404 (HTML) for {path}, got {html_resp.status_code}"


def test_hidden_admin_route_template_has_no_hardcoded_secrets(isolated_env):
    client = TestClient(app)
    resp = client.get(settings.ADMIN_SECRET_PATH)
    assert resp.status_code == 200
    assert "text/html" in resp.headers["content-type"]
    assert "Admin Console" in resp.text
    assert settings.ADMIN_PASSKEY not in resp.text
    assert "dppe-root-vault" not in resp.text
    assert "_ops_ctrl" not in resp.text
    assert "_internal_sre_mesh" not in resp.text


def test_hidden_admin_overview_rejects_unauthenticated_and_regular_user_cookie(isolated_env):
    admin_base = settings.ADMIN_SECRET_PATH
    client = TestClient(app)
    demo_client = TestClient(app)
    admin_client = TestClient(app)
    overview_url = f"{admin_base}/api/overview"

    # Unauthenticated
    assert client.get(overview_url).status_code == 401

    # Regular registered user dppe_session must NOT unlock admin overview
    reg_resp = client.post(
        "/api/v1/auth/register",
        json={
            "name": "Neha Sharma",
            "email": "neha.sharma@paycorp.in",
            "password": "StrongUserPass!2026",
            "phone": "9811122334",
            "role": "consumer",
        },
    )
    assert reg_resp.status_code == 201, reg_resp.text
    assert "dppe_session" in client.cookies
    assert client.get(overview_url).status_code == 401

    # Approved synthetic session dppe_session must also NOT unlock admin overview
    req_resp = demo_client.post(
        "/api/v1/auth/demo-requests",
        json={
            "name": "Neha Demo",
            "email": "neha.demo@paycorp.in",
            "phone": "9811122334",
            "requested_role": "merchant",
            "reason": "Testing synthetic session isolation from admin overview.",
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

    user_resp = demo_client.post(
        "/api/v1/auth/select-synthetic",
        json={"account_id": "usr_merchant_bharat", "demo_token": grant_token},
    )
    assert user_resp.status_code == 200, user_resp.text
    assert "dppe_session" in demo_client.cookies
    assert demo_client.get(overview_url).status_code == 401


def test_hidden_admin_login_and_full_activity_audit_with_filters(isolated_env):
    admin_base = settings.ADMIN_SECRET_PATH
    demo_client = TestClient(app)
    user_client = TestClient(app)
    admin_client = TestClient(app)

    # 1. Invalid passkey rejected
    bad_login = admin_client.post(
        f"{admin_base}/login",
        json={"username": settings.ADMIN_USERNAME, "passkey": "wrong-passkey"},
    )
    assert bad_login.status_code == 401

    # 2. Valid passkey issues dppe_admin_session cookie
    good_login = admin_client.post(
        f"{admin_base}/login",
        json={"username": settings.ADMIN_USERNAME, "passkey": settings.ADMIN_PASSKEY},
    )
    assert good_login.status_code == 200
    assert good_login.json()["authenticated"] is True
    assert "dppe_admin_session" in admin_client.cookies

    # 3. Generate full spectrum of tracked user activities
    # 3a) Request demo access, approve via admin, and select synthetic account
    demo_req = demo_client.post(
        "/api/v1/auth/demo-requests",
        json={
            "name": "Demo Auditor",
            "email": "demo.auditor@paycorp.in",
            "phone": "9811122334",
            "requested_role": "consumer",
            "reason": "Audit synthetic account selection activity logging.",
        },
    )
    assert demo_req.status_code == 201, demo_req.text
    approve_demo = admin_client.post(
        f"{admin_base}/api/demo-requests/{demo_req.json()['request_id']}/approve"
    )
    assert approve_demo.status_code == 200, approve_demo.text
    sel_resp = demo_client.post(
        "/api/v1/auth/select-synthetic",
        json={
            "account_id": "usr_consumer_aarav",
            "demo_token": approve_demo.json()["grant_token"],
        },
    )
    assert sel_resp.status_code == 200, sel_resp.text

    # 3b) Register a brand-new consumer user and complete merchant onboarding
    reg_email = "vikram.menon@malabarpay.in"
    reg_pass = "VikramPass!2026"
    reg_resp = user_client.post(
        "/api/v1/auth/register",
        json={
            "name": "Vikram Menon",
            "email": reg_email,
            "password": reg_pass,
            "phone": "+919811122334",
            "role": "consumer",
            "bank_name": "Axis Bank",
        },
    )
    assert reg_resp.status_code == 201, reg_resp.text
    new_user_id = reg_resp.json()["user"]["id"]

    onboard_resp = user_client.post(
        "/api/v1/account/merchant-onboarding",
        json={
            "business_name": "Malabar Pay Pvt Ltd",
            "bank_name": "Axis Bank",
            "ifsc": "UTIB0000054",
            "account_number": "914020012345678",
            "payout_rail": "IMPS",
        },
    )
    assert onboard_resp.status_code == 200, onboard_resp.text
    assert onboard_resp.json()["user"]["role"] == "merchant"

    # 3c) Logout & Sign In
    assert user_client.post("/api/v1/auth/logout").status_code == 200
    assert (
        user_client.post(
            "/api/v1/auth/login",
            json={"email": reg_email, "password": reg_pass},
        ).status_code
        == 200
    )

    # 3d) Currency update
    assert (
        user_client.patch(
            "/api/v1/account/settings",
            json={"preferred_currency": "USD"},
        ).status_code
        == 200
    )

    # 3e) Payment created (INR 2000.00)
    pay_resp = user_client.post(
        "/api/v1/payments/",
        headers={"Idempotency-Key": f"idem-adm-{uuid.uuid4().hex[:10]}"},
        json={
            "amount": "2000.00",
            "currency": "INR",
            "source_token": "tok_rupay_9911",
            "reference_id": f"ord_adm_{uuid.uuid4().hex[:8]}",
        },
    )
    assert pay_resp.status_code == 201, pay_resp.text
    payment_id = pay_resp.json()["id"]

    # 3f) Refund issued
    ref_resp = user_client.post(
        f"/api/v1/payments/{payment_id}/refunds",
        headers={"Idempotency-Key": f"idem-adm-ref-{uuid.uuid4().hex[:10]}"},
        json={"amount": "400.00", "reason": "requested_by_customer"},
    )
    assert ref_resp.status_code == 201, ref_resp.text

    # 3g) Card add, VPA add, payment link, and payout initiated
    card_resp = user_client.post(
        "/api/v1/account/cards",
        json={"network": "RuPay", "last4": "4242", "expiry": "11/29", "bank": "Axis Bank"},
    )
    assert card_resp.status_code == 201, card_resp.text

    vpa_resp = user_client.post(
        "/api/v1/account/vpas",
        json={"vpa": "vikram@axisbank", "bank": "Axis Bank", "primary": True},
    )
    assert vpa_resp.status_code == 201, vpa_resp.text

    link_resp = user_client.post(
        "/api/v1/account/links",
        json={"amount": "750.00", "currency": "INR", "title": "Malabar Settlement Link"},
    )
    assert link_resp.status_code == 201, link_resp.text

    po_resp = user_client.post(
        "/api/v1/account/payouts",
        json={"amount": "500.00", "rail": "IMPS", "currency": "INR"},
    )
    assert po_resp.status_code == 201, po_resp.text

    # 3h) Client activity log
    act_resp = user_client.post(
        "/api/v1/activity",
        json={
            "action": "page_view",
            "category": "navigation",
            "detail": "Viewed Master Double-Entry Ledger",
            "resource_type": "page",
            "resource_id": "page-ledger",
        },
    )
    assert act_resp.status_code == 201, act_resp.text

    # 4. Query admin overview -> verify both synthetic and registered users + all activity events
    overview = admin_client.get(f"{admin_base}/api/overview", params={"limit": 200}).json()
    user_ids = {u["id"] for u in overview["users"]}
    assert {"usr_merchant_bharat", "usr_consumer_aarav", new_user_id}.issubset(user_ids)
    assert all("password_hash" not in u for u in overview["users"])

    actions = {a["action"] for a in overview["activities"]}
    expected_actions = {
        "AUTH_SYNTHETIC_SELECTED",
        "USER_REGISTERED",
        "MERCHANT_ONBOARDING_COMPLETED",
        "USER_SIGNED_OUT",
        "USER_SIGNED_IN",
        "SETTINGS_CURRENCY_UPDATED",
        "PAYMENT_CREATED",
        "REFUND_ISSUED",
        "CARD_ADDED",
        "VPA_LINKED",
        "PAYMENT_LINK_CREATED",
        "PAYOUT_INITIATED",
        "page_view",
    }
    assert expected_actions.issubset(actions), f"Missing actions: {expected_actions - actions}"

    # 5. Verify filtering by user_id, category, and search
    by_user = admin_client.get(
        f"{admin_base}/api/overview", params={"user_id": new_user_id}
    ).json()
    assert len(by_user["activities"]) >= 11
    assert all(a["user_id"] == new_user_id for a in by_user["activities"])
    assert any(a["action"] == "MERCHANT_ONBOARDING_COMPLETED" for a in by_user["activities"])

    by_category = admin_client.get(
        f"{admin_base}/api/overview", params={"category": "payout"}
    ).json()
    assert len(by_category["activities"]) >= 1
    assert all(a["category"] == "payout" for a in by_category["activities"])
    assert any(a["action"] == "PAYOUT_INITIATED" for a in by_category["activities"])

    by_search = admin_client.get(
        f"{admin_base}/api/overview", params={"search": "Master Double-Entry Ledger"}
    ).json()
    assert len(by_search["activities"]) >= 1
    assert any(a["action"] == "page_view" for a in by_search["activities"])


def test_redact_sensitive_data_masks_credentials_and_tokens():
    sample = {
        "user": "ops_admin",
        "passkey": "dppe-root-vault-94k",
        "admin_passkey": "secret-pass",
        "password_hash": "scrypt$16384$8$1$abc$def",
        "token": "signed.jwt.token",
        "secret": "webhook-hmac-secret",
        "nested": [
            {"PASSKEY": "upper-case-key", "safe_field": "ok"},
            {"secret": "nested-secret"},
        ],
    }
    redacted = redact_sensitive_data(sample)
    assert redacted["user"] == "ops_admin"
    assert redacted["passkey"] == "[REDACTED]"
    assert redacted["admin_passkey"] == "[REDACTED]"
    assert redacted["password_hash"] == "[REDACTED]"
    assert redacted["token"] == "[REDACTED]"
    assert redacted["secret"] == "[REDACTED]"
    assert redacted["nested"][0]["PASSKEY"] == "[REDACTED]"
    assert redacted["nested"][0]["safe_field"] == "ok"
    assert redacted["nested"][1]["secret"] == "[REDACTED]"
