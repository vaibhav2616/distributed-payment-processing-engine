"""Stage 1 regression tests for demo grant revocation and admin bearer auth precedence."""
from __future__ import annotations

from fastapi.testclient import TestClient

from core.config import settings
from core.security import create_admin_token
from main import app
from tests.presentation.api.v1.test_stage1_demo_access import isolated_env  # noqa: F401


def test_newer_rejection_revokes_prior_grant_and_stale_admin_cookie_does_not_block_bearer(
    isolated_env,
) -> None:
    admin_base = settings.ADMIN_SECRET_PATH
    requester = TestClient(app)
    admin = TestClient(app)
    admin.post(
        f"{admin_base}/login",
        json={"username": settings.ADMIN_USERNAME, "passkey": settings.ADMIN_PASSKEY},
    )

    req_1 = requester.post(
        "/api/v1/auth/demo-requests",
        json={
            "name": "Karan Mehta",
            "email": "karan.demo@paycorp.in",
            "phone": "9811122334",
            "requested_role": "walkthrough",
            "reason": "Initial demo walkthrough request.",
        },
    ).json()["request_id"]
    grant_1 = admin.post(f"{admin_base}/api/demo-requests/{req_1}/approve").json()["grant_token"]
    assert requester.get("/api/v1/auth/accounts", params={"demo_token": grant_1}).json()["demo_approved"] is True

    req_2 = requester.post(
        "/api/v1/auth/demo-requests",
        json={
            "name": "Karan Mehta",
            "email": "karan.demo@paycorp.in",
            "phone": "9811122334",
            "requested_role": "merchant",
            "reason": "Requesting merchant sandbox role.",
        },
    ).json()["request_id"]
    admin.post(f"{admin_base}/api/demo-requests/{req_2}/reject")

    assert requester.get("/api/v1/auth/accounts", params={"demo_token": grant_1}).json()["accounts"] == []
    assert (
        requester.post(
            "/api/v1/auth/select-synthetic",
            json={"account_id": "usr_merchant_bharat", "demo_token": grant_1},
        ).status_code
        == 403
    )
    assert (
        requester.post(
            "/api/v1/auth/login",
            headers={"X-Demo-Grant": grant_1},
            json={"email": "merchant@bharatretail.in", "password": "merchantPass2026"},
        ).status_code
        == 403
    )

    bearer_client = TestClient(app)
    bearer_client.cookies.set("dppe_admin_session", "stale.invalid.cookie")
    bearer_token = create_admin_token()
    assert (
        bearer_client.get(
            f"{admin_base}/api/overview",
            headers={"Authorization": f"Bearer {bearer_token}"},
        ).status_code
        == 200
    )
    assert (
        bearer_client.get(
            "/api/v1/auth/accounts",
            headers={"Authorization": f"Bearer {bearer_token}"},
        ).json()["demo_approved"]
        is True
    )


def test_rejecting_older_pending_request_preserves_newer_approved_grant(isolated_env) -> None:
    admin_base = settings.ADMIN_SECRET_PATH
    requester = TestClient(app)
    admin = TestClient(app)
    admin.post(
        f"{admin_base}/login",
        json={"username": settings.ADMIN_USERNAME, "passkey": settings.ADMIN_PASSKEY},
    )

    old_req = requester.post(
        "/api/v1/auth/demo-requests",
        json={
            "name": "Neha Rao",
            "email": "neha.demo@paycorp.in",
            "phone": "9811122334",
            "requested_role": "walkthrough",
            "reason": "First pending request.",
        },
    ).json()["request_id"]
    new_req = requester.post(
        "/api/v1/auth/demo-requests",
        json={
            "name": "Neha Rao",
            "email": "neha.demo@paycorp.in",
            "phone": "9811122334",
            "requested_role": "merchant",
            "reason": "Updated request to approve.",
        },
    ).json()["request_id"]

    new_grant = admin.post(f"{admin_base}/api/demo-requests/{new_req}/approve").json()["grant_token"]
    admin.post(f"{admin_base}/api/demo-requests/{old_req}/reject")

    assert requester.get("/api/v1/auth/accounts", params={"demo_token": new_grant}).json()["demo_approved"] is True
