"""Stage A security & telemetry tests: encryption at rest, admin isolation, telemetry & infra health."""
from __future__ import annotations

import json
import sqlite3
import uuid
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import anyio
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from application.use_cases.payment_orchestrator import ProcessPaymentResult
from core.config import settings
from core.security import hash_password, is_encrypted_value
from domain.entities.payment import PaymentStatus
from infrastructure.cache import redis as redis_mod
from infrastructure.database import session as db_session
from infrastructure.database.models import Base, DemoAccessRequestModel, UserModel, UserStateItemModel
from infrastructure.database.repositories.demo_request import SqlAlchemyDemoRequestRepository
from infrastructure.database.repositories.user import SqlAlchemyUserRepository
from infrastructure.database.sqlite_store import LocalSqliteStore
from infrastructure.external.circuit_breaker import CircuitBreakerOpenException
from infrastructure.messaging import kafka_producer as kafka_mod
from infrastructure.telemetry.redacter import redact_sensitive_data
from main import app
from presentation.api.v1 import auth as auth_mod
from presentation.api.v1.payments import get_orchestrator
from presentation.middleware import idempotency as idempotency_mod


@pytest.fixture
def isolated_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    db_file = tmp_path / "stage_a_security.db"
    monkeypatch.setattr(settings, "LOCAL_DB_PATH", str(db_file))
    monkeypatch.setattr(settings, "GATEWAY_MODE", "simulated")
    monkeypatch.setattr(settings, "DATA_ENCRYPTION_KEY", "stage-a-test-master-key")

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


def test_encryption_at_rest_and_admin_non_owner_isolation(isolated_env: Path) -> None:
    admin_base = settings.ADMIN_SECRET_PATH
    user_client = TestClient(app)
    admin_client = TestClient(app)

    # 1. Register + merchant onboarding + vault instruments + payout + dispute
    reg_resp = user_client.post(
        "/api/v1/auth/register",
        json={
            "name": "Kavya Nair",
            "email": "kavya.nair@fintech.in",
            "password": "StrongUserPass!2026",
            "phone": "9811122334",
            "gstin": "27AABCN1518M1ZQ",
        },
    )
    assert reg_resp.status_code == 201, reg_resp.text
    user_id = reg_resp.json()["user"]["id"]
    assert reg_resp.json()["user"]["phone"] == "+919811122334"
    assert reg_resp.json()["user"]["gstin"] == "27AABCN1518M1ZQ"

    onboard_resp = user_client.post(
        "/api/v1/account/merchant-onboarding",
        json={
            "business_name": "Kavya Ventures Pvt Ltd",
            "bank_name": "HDFC Bank",
            "ifsc": "HDFC0000128",
            "account_number": "50200098412351",
            "payout_rail": "IMPS",
        },
    )
    assert onboard_resp.status_code == 200, onboard_resp.text
    assert onboard_resp.json()["user"]["account_number"] == "50200098412351"
    assert onboard_resp.json()["user"]["ifsc"] == "HDFC0000128"

    assert (
        user_client.patch(
            "/api/v1/account/settings",
            json={"vpa": "kavyanair@okhdfcbank"},
        ).status_code
        == 200
    )

    pay_resp = user_client.post(
        "/api/v1/payments/",
        headers={"Idempotency-Key": f"idem-enc-{uuid.uuid4().hex[:8]}"},
        json={
            "amount": "1500.00",
            "currency": "INR",
            "source_token": "tok_rupay_4242",
            "reference_id": f"ord_enc_{uuid.uuid4().hex[:8]}",
        },
    )
    assert pay_resp.status_code == 201, pay_resp.text
    payment_id = pay_resp.json()["id"]

    assert (
        user_client.post(
            "/api/v1/account/cards",
            json={
                "network": "RuPay",
                "last4": "4821",
                "expiry": "08/29",
                "holder": "Kavya Nair",
                "bank": "HDFC Bank",
            },
        ).status_code
        == 201
    )
    assert (
        user_client.post(
            "/api/v1/account/vpas",
            json={"vpa": "kavya@okhdfcbank", "bank": "HDFC Bank", "primary": True},
        ).status_code
        == 201
    )
    assert (
        user_client.post(
            "/api/v1/account/payouts",
            json={"amount": "500.00", "rail": "IMPS", "currency": "INR"},
        ).status_code
        == 201
    )
    assert (
        user_client.post(
            "/api/v1/account/disputes",
            json={
                "payment_id": payment_id,
                "amount": "100.00",
                "reason": "Secret chargeback dispute note",
                "currency": "INR",
            },
        ).status_code
        == 201
    )

    demo_req = user_client.post(
        "/api/v1/auth/demo-requests",
        json={
            "name": "Kavya Demo",
            "email": "kavya.demo@fintech.in",
            "phone": "9811123445",
            "requested_role": "merchant",
            "reason": "Testing encrypted phone at rest in demo requests.",
        },
    )
    assert demo_req.status_code == 201, demo_req.text
    req_id = demo_req.json()["request_id"]

    # 2. Verify raw SQLite storage is encrypted (zero plaintext secrets in DB)
    conn = sqlite3.connect(str(isolated_env))
    conn.row_factory = sqlite3.Row
    try:
        u_row = conn.execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone()
        assert u_row is not None
        for col in ("phone", "account_number", "ifsc", "gstin", "vpa"):
            assert is_encrypted_value(u_row[col]), f"Expected {col} encrypted at rest"
        for secret in ("9811122334", "50200098412351", "HDFC0000128", "27AABCN1518M1ZQ", "kavyanair@okhdfcbank"):
            assert secret not in str(dict(u_row))

        syn_row = conn.execute("SELECT * FROM users WHERE id = 'usr_merchant_bharat'").fetchone()
        assert syn_row is not None
        assert is_encrypted_value(syn_row["account_number"])
        assert is_encrypted_value(syn_row["phone"])

        state_rows = conn.execute(
            "SELECT item_type, payload_json FROM user_state_items WHERE user_id = ?",
            (user_id,),
        ).fetchall()
        assert len(state_rows) == 4
        combined_state_raw = "\n".join(r["payload_json"] for r in state_rows)
        for plain in ("4821", "08/29", "Kavya Nair", "kavya@okhdfcbank", "50200098412351", "Secret chargeback dispute note"):
            assert plain not in combined_state_raw

        demo_row = conn.execute("SELECT phone FROM demo_access_requests WHERE id = ?", (req_id,)).fetchone()
        assert demo_row is not None
        assert is_encrypted_value(demo_row["phone"])
        assert "9811123445" not in demo_row["phone"]
    finally:
        conn.close()

    # 3. Verified owner still sees decrypted fields via /me, /settings, /dashboard
    assert user_client.get("/api/v1/account/settings").json()["settings"]["account_number"] == "50200098412351"
    dash = user_client.get("/api/v1/account/dashboard").json()
    assert dash["cards"][0]["last4"] == "4821"
    assert dash["vpas"][0]["vpa"] == "kavya@okhdfcbank"
    assert dash["disputes"][0]["reason"] == "Secret chargeback dispute note"

    # 4. Admin overview & approve response MUST NEVER expose plaintext customer secrets
    assert (
        admin_client.post(
            f"{admin_base}/login",
            json={"username": settings.ADMIN_USERNAME, "passkey": settings.ADMIN_PASSKEY},
        ).status_code
        == 200
    )
    overview = admin_client.get(f"{admin_base}/api/overview").json()
    overview_dump = json.dumps(overview)
    for raw_secret in (
        "9811122334",
        "50200098412351",
        "HDFC0000128",
        "27AABCN1518M1ZQ",
        "kavyanair@okhdfcbank",
        "9811123445",
        "50200098412351",
        "27AABCB1518M1ZQ",
    ):
        assert raw_secret not in overview_dump, f"Raw secret {raw_secret!r} leaked in admin overview"

    kavya_admin = next(u for u in overview["users"] if u["id"] == user_id)
    assert kavya_admin["phone"] is None
    assert kavya_admin["account_number"] is None
    assert kavya_admin["ifsc"] is None
    assert kavya_admin["gstin"] is None
    assert kavya_admin["vpa"] is None
    assert kavya_admin["vault_encrypted"] is True
    assert kavya_admin["masked_account"].endswith("2351")
    assert kavya_admin["masked_ifsc"] == "HDFC••••128"
    assert kavya_admin["masked_gstin"] == "27••••••••••1ZQ"
    assert kavya_admin["masked_phone"].endswith("2334")
    assert kavya_admin["masked_vpa"].endswith("@okhdfcbank")

    demo_entry = next(r for r in overview["demo_requests"] if r["id"] == req_id)
    assert demo_entry["phone"].endswith("3445")
    assert demo_entry["masked_phone"].endswith("3445")
    assert "981112" not in demo_entry["phone"]

    # 5. Approve demo request & verify /api/v1/auth/accounts also masks vulnerable fields
    approve_resp = admin_client.post(f"{admin_base}/api/demo-requests/{req_id}/approve")
    assert approve_resp.status_code == 200
    assert "9811123445" not in approve_resp.text
    grant_token = approve_resp.json()["grant_token"]

    preview = TestClient(app).get("/api/v1/auth/accounts", params={"demo_token": grant_token}).json()
    preview_dump = json.dumps(preview)
    for raw_syn_secret in ("50200098412351", "HDFC0000128", "27AABCB1518M1ZQ", "98200", "98765"):
        assert raw_syn_secret not in preview_dump
    for acc in preview["accounts"]:
        assert acc["account_number"] is None
        assert acc["ifsc"] is None
        assert acc["gstin"] is None
        assert acc["phone"] is None
        assert acc["vault_encrypted"] is True
        assert acc["masked_account"] is not None

    # 6. Verify stats.infrastructure and stats.encryption_vault
    infra = overview["stats"]["infrastructure"]
    assert infra["postgres"] is False
    assert infra["redis"] is False
    assert infra["kafka"] is False
    assert infra["storage_mode"] == "sqlite_fallback"
    assert overview["stats"]["encryption_vault"] == {
        "algorithm": "AES-256-GCM",
        "key_derivation": "HKDF-SHA256-per-owner",
        "owner_isolated": True,
    }


def test_legacy_unencrypted_sqlite_rows_are_upgraded_on_init(tmp_path: Path) -> None:
    db_file = tmp_path / "legacy_upgrade.db"
    conn = sqlite3.connect(str(db_file))
    conn.executescript(
        """
        CREATE TABLE users (
            id TEXT PRIMARY KEY, name TEXT NOT NULL, email TEXT NOT NULL UNIQUE,
            phone TEXT, password_hash TEXT NOT NULL, role TEXT NOT NULL DEFAULT 'consumer',
            is_synthetic INTEGER NOT NULL DEFAULT 0, status TEXT NOT NULL DEFAULT 'ACTIVE',
            preferred_currency TEXT NOT NULL DEFAULT 'INR', theme TEXT NOT NULL DEFAULT 'dark',
            timezone TEXT NOT NULL DEFAULT 'Asia/Kolkata',
            gateway_cascade TEXT NOT NULL DEFAULT 'HDFC Nodal', payout_rail TEXT NOT NULL DEFAULT 'IMPS',
            wallet_balance TEXT NOT NULL DEFAULT '0.0000', bank_name TEXT,
            account_number TEXT, ifsc TEXT, vpa TEXT, business_name TEXT, gstin TEXT, created_at TEXT NOT NULL
        );
        CREATE TABLE user_state_items (
            id TEXT PRIMARY KEY, user_id TEXT NOT NULL, item_type TEXT NOT NULL,
            payload_json TEXT NOT NULL DEFAULT '{}', created_at TEXT NOT NULL
        );
        CREATE TABLE demo_access_requests (
            id TEXT PRIMARY KEY, user_id TEXT, name TEXT NOT NULL, email TEXT NOT NULL,
            phone TEXT NOT NULL, requested_role TEXT NOT NULL DEFAULT 'walkthrough',
            reason TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'PENDING',
            grant_token TEXT, admin_note TEXT, reviewed_at TEXT, created_at TEXT NOT NULL
        );
        """
    )
    conn.execute(
        """
        INSERT INTO users (id, name, email, phone, password_hash, account_number, ifsc, vpa, gstin, created_at)
        VALUES ('usr_legacy_1', 'Legacy User', 'legacy@pay.in', '+919811122334', ?, '50200098412351', 'HDFC0000128', 'legacy@hdfcbank', '27AABCN1518M1ZQ', '2026-01-01T00:00:00+00:00')
        """,
        (hash_password("StrongPass!2026"),),
    )
    conn.execute(
        """
        INSERT INTO user_state_items (id, user_id, item_type, payload_json, created_at)
        VALUES ('itm_leg_1', 'usr_legacy_1', 'card', '{"last4":"4242","token":"tok_plain","status":"ACTIVE"}', '2026-01-01T00:00:00+00:00')
        """
    )
    conn.execute(
        """
        INSERT INTO demo_access_requests (id, name, email, phone, reason, created_at)
        VALUES ('dreq_leg_1', 'Leg Req', 'leg@pay.in', '+919811123445', 'Legacy check', '2026-01-01T00:00:00+00:00')
        """
    )
    conn.commit()
    conn.close()

    async def _check() -> None:
        store = LocalSqliteStore(db_path=str(db_file), auto_seed=False)
        await store.ensure_initialized()
        user = await store.get_user_by_identifier("9811122334")
        assert user is not None and user["id"] == "usr_legacy_1"
        assert user["account_number"] == "50200098412351"
        items = await store.list_state_items("usr_legacy_1")
        assert items[0]["payload"]["token"] == "tok_plain"
        await store.close()

    anyio.run(_check)

    verify_conn = sqlite3.connect(str(db_file))
    row = verify_conn.execute("SELECT phone, account_number FROM users WHERE id = 'usr_legacy_1'").fetchone()
    drow = verify_conn.execute("SELECT phone FROM demo_access_requests WHERE id = 'dreq_leg_1'").fetchone()
    irow = verify_conn.execute("SELECT payload_json FROM user_state_items WHERE id = 'itm_leg_1'").fetchone()
    verify_conn.close()
    assert is_encrypted_value(row[0]) and is_encrypted_value(row[1])
    assert is_encrypted_value(drow[0])
    assert "tok_plain" not in irow[0]


@pytest.mark.asyncio
async def test_sqlalchemy_repository_encryption_state_update_and_field_clearing() -> None:
    class _SyncBridge:
        def __init__(self, sync_session: Session) -> None:
            self._sync = sync_session

        def add(self, instance: object) -> None:
            self._sync.add(instance)

        async def execute(self, statement: Any, *args: Any, **kwargs: Any) -> Any:
            return self._sync.execute(statement, *args, **kwargs)

        async def flush(self) -> None:
            self._sync.flush()

        async def refresh(self, instance: object) -> None:
            self._sync.refresh(instance)

    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    try:
        with Session(engine) as sync_session:
            bridge: Any = _SyncBridge(sync_session)
            user_repo = SqlAlchemyUserRepository(bridge)
            demo_repo = SqlAlchemyDemoRequestRepository(bridge)

            created = await user_repo.create(
                {
                    "id": "usr_sa_enc_1",
                    "name": "SA User",
                    "email": "sa.user@paycorp.in",
                    "phone": "+919811122334",
                    "vpa": "sauser@okhdfcbank",
                    "ifsc": "HDFC0000128",
                    "account_number": "50200098412351",
                    "gstin": "27AABCN1518M1ZQ",
                    "password_hash": hash_password("StrongPass!2026"),
                }
            )
            item = await user_repo.add_state_item(
                "usr_sa_enc_1",
                "card",
                {"last4": "4242", "token": "tok_init_1", "status": "ACTIVE"},
                item_id="itm_sa_1",
            )
            updated_item = await user_repo.update_state_item(
                "usr_sa_enc_1",
                "itm_sa_1",
                {"last4": "4242", "token": "tok_init_1", "status": "LOCKED"},
            )
            dreq = await demo_repo.create_demo_request(
                {
                    "id": "dreq_sa_1",
                    "name": "Demo SA",
                    "email": "demosa@paycorp.in",
                    "phone": "+919811123445",
                    "reason": "Testing SA encryption",
                }
            )
            sync_session.commit()

            assert created["phone"] == "+919811122334"
            assert item["payload"]["token"] == "tok_init_1"
            assert updated_item is not None and updated_item["payload"]["status"] == "LOCKED"
            assert dreq["phone"] == "+919811123445"

            # Verify encrypted at rest in ORM columns
            raw_u = sync_session.query(UserModel).filter_by(id="usr_sa_enc_1").one()
            assert is_encrypted_value(raw_u.phone)
            assert is_encrypted_value(raw_u.vpa)
            assert is_encrypted_value(raw_u.account_number)
            raw_i = sync_session.query(UserStateItemModel).filter_by(id="itm_sa_1").one()
            assert "tok_init_1" not in raw_i.payload_json
            raw_d = sync_session.query(DemoAccessRequestModel).filter_by(id="dreq_sa_1").one()
            assert is_encrypted_value(raw_d.phone)

            # Lookup by VPA & phone works seamlessly on encrypted rows
            assert (await user_repo.get_by_identifier("sauser@okhdfcbank"))["id"] == "usr_sa_enc_1"
            assert (await user_repo.get_by_identifier("9811122334"))["id"] == "usr_sa_enc_1"

            # Clearing fields with "" / None works cleanly
            cleared = await user_repo.update_fields("usr_sa_enc_1", {"vpa": "", "gstin": None})
            sync_session.commit()
            assert cleared is not None
            assert cleared["vpa"] is None
            assert cleared["gstin"] is None
    finally:
        engine.dispose()


def test_full_telemetry_events_public_endpoint_and_infra_probes(
    isolated_env: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    admin_base = settings.ADMIN_SECRET_PATH
    client = TestClient(app)
    user_client = TestClient(app)
    admin_client = TestClient(app)

    # 1. Guest/pre-auth safe telemetry endpoint validates strictly and stores activity
    assert (
        client.post(
            "/api/v1/telemetry/event",
            json={"action": "auth_view_loaded", "category": "auth", "detail": "Opened login view"},
            headers={"User-Agent": "StageA-TestAgent/1.0"},
        ).status_code
        == 201
    )
    assert (
        client.post(
            "/api/v1/telemetry/event",
            json={"action": "unauthorized_arbitrary_action", "category": "auth"},
        ).status_code
        == 422
    )
    assert (
        client.post(
            "/api/v1/telemetry/event",
            json={"action": "auth_view_loaded", "extra_field": "disallowed"},
        ).status_code
        == 422
    )
    # /api/v1/activity remains strictly authenticated
    assert (
        client.post(
            "/api/v1/activity",
            json={"action": "page_view", "category": "navigation"},
        ).status_code
        == 401
    )

    # 2. Failed login & demo status check emit telemetry
    reg = user_client.post(
        "/api/v1/auth/register",
        json={
            "name": "Telemetry Tester",
            "email": "telemetry@paycorp.in",
            "password": "StrongUserPass!2026",
            "phone": "9811122334",
        },
    )
    assert reg.status_code == 201
    assert (
        client.post(
            "/api/v1/auth/login",
            json={"identifier": "telemetry@paycorp.in", "password": "WrongPassword!1"},
            headers={"User-Agent": "FailLoginBrowser/2.0"},
        ).status_code
        == 401
    )
    assert (
        client.get(
            "/api/v1/auth/demo-requests/status",
            params={"email": "telemetry@paycorp.in"},
        ).status_code
        == 200
    )

    # 3. Payment declined (422) & CircuitBreakerOpen (503) emit PAYMENT_FAILED / PAYMENT_CIRCUIT_OPEN
    mock_orch = AsyncMock()
    mock_orch.process_payment.return_value = ProcessPaymentResult(
        payment_id=str(uuid.uuid4()),
        transaction_id="ord_declined_1",
        status=PaymentStatus.FAILED,
        gateway_ref=None,
        ledger_txn_id=None,
        reconciler_needed=False,
    )
    app.dependency_overrides[get_orchestrator] = lambda: mock_orch
    declined_resp = user_client.post(
        "/api/v1/payments/",
        headers={"Idempotency-Key": f"idem-fail-{uuid.uuid4().hex[:8]}"},
        json={
            "amount": "250.00",
            "currency": "INR",
            "source_token": "tok_declined",
            "reference_id": "ord_declined_1",
        },
    )
    assert declined_resp.status_code == 422
    assert declined_resp.headers["content-type"] == "application/problem+json"

    mock_orch.process_payment.side_effect = CircuitBreakerOpenException("Circuit open", retry_after=60)
    cb_resp = user_client.post(
        "/api/v1/payments/",
        headers={"Idempotency-Key": f"idem-cb-{uuid.uuid4().hex[:8]}"},
        json={
            "amount": "250.00",
            "currency": "INR",
            "source_token": "tok_cb",
            "reference_id": "ord_cb_1",
        },
    )
    app.dependency_overrides.clear()
    assert cb_resp.status_code == 503
    assert cb_resp.headers.get("Retry-After") == "60"

    # 4. Verify all events and live infrastructure probes in admin overview
    assert (
        admin_client.post(
            f"{admin_base}/login",
            json={"username": settings.ADMIN_USERNAME, "passkey": settings.ADMIN_PASSKEY},
        ).status_code
        == 200
    )

    class _OnlineRedis:
        async def ping(self) -> bool:
            return True

    monkeypatch.setattr(redis_mod.redis_client, "client", _OnlineRedis())
    monkeypatch.setattr(kafka_mod.kafka_producer, "producer", object())

    overview = admin_client.get(f"{admin_base}/api/overview", params={"limit": 200}).json()
    actions = {a["action"] for a in overview["activities"]}
    assert {
        "auth_view_loaded",
        "AUTH_LOGIN_FAILED",
        "DEMO_STATUS_CHECKED",
        "PAYMENT_FAILED",
        "PAYMENT_CIRCUIT_OPEN",
    }.issubset(actions)

    failed_login_evt = next(a for a in overview["activities"] if a["action"] == "AUTH_LOGIN_FAILED")
    assert failed_login_evt["metadata"]["user_agent"] == "FailLoginBrowser/2.0"
    assert failed_login_evt["metadata"]["request_path"] == "/api/v1/auth/login"
    assert failed_login_evt["metadata"]["reason"] == "invalid_credentials"
    assert "telemetry@paycorp.in" not in failed_login_evt["metadata"]["identifier_masked"]

    assert overview["stats"]["infrastructure"]["redis"] is True
    assert overview["stats"]["infrastructure"]["kafka"] is True


def test_redacter_masks_stage_a_pii_keys_while_preserving_audit_ids() -> None:
    sample = {
        "email": "user@paycorp.in",
        "user_email": "user@paycorp.in",
        "user_name": "Priya Nair",
        "user_id": "usr_123",
        "phone": "+919811122334",
        "vpa": "priya@okhdfcbank",
        "holder": "Priya Nair",
        "expiry": "08/29",
        "last4": "4821",
    }
    redacted = redact_sensitive_data(sample)
    assert redacted["email"] == "user@paycorp.in"
    assert redacted["user_email"] == "user@paycorp.in"
    assert redacted["user_name"] == "Priya Nair"
    assert redacted["user_id"] == "usr_123"
    for key in ("phone", "vpa", "holder", "expiry", "last4"):
        assert redacted[key] == "[REDACTED]"


def test_admin_template_contains_infra_telemetry_and_masked_vault_rendering() -> None:
    resp = TestClient(app).get(settings.ADMIN_SECRET_PATH)
    assert resp.status_code == 200
    html = resp.text
    for marker in (
        "Infrastructure &amp; Security Telemetry",
        "infra-pill-postgres",
        "infra-pill-redis",
        "infra-pill-kafka",
        "infra-pill-vault",
        "AES-256-GCM Owner Vault",
        "formatVaultSummary",
        "formatMaskedPhoneDisplay",
        "Vault: Owner-Encrypted",
    ):
        assert marker in html
