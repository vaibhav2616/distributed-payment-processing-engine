"""Stage 1 acceptance tests for hidden demo accounts, demo access requests, and admin review."""
from __future__ import annotations

import uuid
from pathlib import Path
from typing import Any

import anyio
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
    db_file = tmp_path / "stage1_demo_access.db"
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


def test_unapproved_caller_sees_zero_synthetic_accounts_and_is_blocked(isolated_env) -> None:
    client = TestClient(app)

    acct_resp = client.get("/api/v1/auth/accounts")
    assert acct_resp.status_code == 200
    assert acct_resp.json() == {
        "accounts": [],
        "demo_approved": False,
        "requires_admin_approval": True,
        "current_user": None,
    }

    sel_resp = client.post("/api/v1/auth/select-synthetic", json={"account_id": "usr_merchant_bharat"})
    assert sel_resp.status_code == 403
    assert "admin approval" in sel_resp.json()["detail"].lower()

    assert (
        client.post(
            "/api/v1/auth/login",
            json={"email": "merchant@bharatretail.in", "password": "wrongPassword1!"},
        ).status_code
        == 401
    )

    login_syn = client.post(
        "/api/v1/auth/login",
        json={"email": "merchant@bharatretail.in", "password": "merchantPass2026"},
    )
    assert login_syn.status_code == 403
    assert "admin approval" in login_syn.json()["detail"].lower()


def test_demo_request_approval_and_rejection_lifecycle(isolated_env) -> None:
    admin_base = settings.ADMIN_SECRET_PATH
    requester = TestClient(app)
    admin = TestClient(app)

    none_status = requester.get("/api/v1/auth/demo-requests/status", params={"email": "eva@paycorp.in"})
    assert none_status.status_code == 200
    assert none_status.json() == {"status": "NONE", "approved": False, "request_id": None, "grant_token": None}

    assert (
        requester.post(
            "/api/v1/auth/demo-requests",
            json={
                "name": "E",
                "email": "bad..email@pay.in",
                "phone": "9999999999",
                "requested_role": "superadmin",
                "reason": "hi",
            },
        ).status_code
        == 422
    )

    create_resp = requester.post(
        "/api/v1/auth/demo-requests",
        json={
            "name": "Eva Deshmukh",
            "email": "Eva@PayCorp.in",
            "phone": "9811122334",
            "requested_role": "merchant",
            "reason": "Reviewing double-entry ledger and payout flows.",
        },
    )
    assert create_resp.status_code == 201
    req_body = create_resp.json()
    req_id = req_body["request_id"]
    assert req_id.startswith("dreq_")
    assert req_body["status"] == "PENDING"
    assert req_body["email"] == "eva@paycorp.in"

    pending_status = requester.get("/api/v1/auth/demo-requests/status", params={"email": "eva@paycorp.in"}).json()
    assert pending_status["status"] == "PENDING"
    assert pending_status["approved"] is False
    assert pending_status["grant_token"] is None

    assert requester.post(f"{admin_base}/api/demo-requests/{req_id}/approve").status_code == 401
    assert requester.post(f"{admin_base}/api/demo-requests/{req_id}/reject").status_code == 401

    assert (
        admin.post(
            f"{admin_base}/login",
            json={"username": settings.ADMIN_USERNAME, "passkey": settings.ADMIN_PASSKEY},
        ).status_code
        == 200
    )
    assert admin.post(f"{admin_base}/api/demo-requests/dreq_missing/approve").status_code == 404

    overview = admin.get(f"{admin_base}/api/overview").json()
    assert overview["stats"]["pending_demo_requests"] == 1
    assert overview["demo_requests"][0]["id"] == req_id
    assert admin.get("/api/v1/auth/accounts").json()["demo_approved"] is True

    approve_resp = admin.post(
        f"{admin_base}/api/demo-requests/{req_id}/approve",
        json={"admin_note": "Approved for walkthrough"},
    )
    assert approve_resp.status_code == 200
    grant_token = approve_resp.json()["grant_token"]
    assert grant_token.startswith("demo_")

    status_resp = requester.get("/api/v1/auth/demo-requests/status", params={"email": "eva@paycorp.in"})
    assert status_resp.json()["approved"] is True
    assert status_resp.json()["grant_token"] == grant_token
    assert status_resp.cookies.get("dppe_demo_grant") == grant_token

    accts_cookie = requester.get("/api/v1/auth/accounts").json()
    assert accts_cookie["demo_approved"] is True
    assert {a["id"] for a in accts_cookie["accounts"]} >= {"usr_merchant_bharat", "usr_consumer_aarav"}

    anon = TestClient(app)
    assert anon.get("/api/v1/auth/accounts", params={"demo_token": grant_token}).json()["demo_approved"] is True
    assert (
        anon.post(
            "/api/v1/auth/select-synthetic",
            json={"account_id": "usr_merchant_bharat", "demo_token": grant_token},
        ).status_code
        == 200
    )

    anon_login = TestClient(app)
    assert (
        anon_login.post(
            "/api/v1/auth/login",
            headers={"X-Demo-Grant": grant_token},
            json={"email": "merchant@bharatretail.in", "password": "merchantPass2026"},
        ).status_code
        == 200
    )

    reject_resp = admin.post(f"{admin_base}/api/demo-requests/{req_id}/reject")
    assert reject_resp.status_code == 200
    assert reject_resp.json()["status"] == "REJECTED"
    assert reject_resp.json()["grant_token"] is None

    revoked = requester.get("/api/v1/auth/demo-requests/status", params={"email": "eva@paycorp.in"}).json()
    assert revoked == {"status": "REJECTED", "approved": False, "request_id": req_id, "grant_token": None}

    fresh = TestClient(app)
    assert fresh.get("/api/v1/auth/accounts", params={"demo_token": grant_token}).json()["accounts"] == []
    assert (
        fresh.post(
            "/api/v1/auth/select-synthetic",
            headers={"X-Demo-Grant": grant_token},
            json={"account_id": "usr_merchant_bharat"},
        ).status_code
        == 403
    )

    after_overview = admin.get(f"{admin_base}/api/overview").json()
    assert after_overview["stats"]["pending_demo_requests"] == 0
    actions = {a["action"] for a in after_overview["activities"]}
    assert {"DEMO_ACCESS_REQUESTED", "ADMIN_DEMO_APPROVED", "ADMIN_DEMO_REJECTED"}.issubset(actions)
