"""
tests/presentation/api/v1/test_currency_conversion.py
------------------------------------------------------
Acceptance & regression tests for deterministic FX conversion across account
dashboard, payment listing, payment detail, ledger lines, and UI placement.
"""
from __future__ import annotations

import asyncio
import uuid
from decimal import Decimal
from html.parser import HTMLParser
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from core.config import settings
from domain.services.fx import convert_amount
from infrastructure.cache import redis as redis_mod
from infrastructure.database import session as db_session
from main import app
from presentation.api.v1 import auth as auth_mod
from presentation.middleware import idempotency as idempotency_mod


@pytest.fixture
def isolated_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    db_file = tmp_path / "fx_test.db"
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


def test_fx_rates_endpoint_returns_inr_anchored_rates(isolated_env):
    client = TestClient(app)
    resp = client.get("/api/v1/fx/rates")
    assert resp.status_code == 200
    data = resp.json()
    assert data["base"] == "INR"
    assert data["rates"] == {
        "INR": "1.0000",
        "USD": "0.0120",
        "EUR": "0.0110",
        "GBP": "0.0095",
        "AED": "0.0440",
        "SGD": "0.0160",
    }
    assert data["symbols"]["INR"] == "₹"


def test_preferred_currency_updates_dashboard_payments_detail_and_ledger(isolated_env):
    client = TestClient(app)

    # Register fresh consumer user, onboard as merchant, and create a 10000.00 INR payment
    reg = client.post(
        "/api/v1/auth/register",
        json={
            "name": "Rohan Kulkarni",
            "email": "rohan.kulkarni@fintech.in",
            "password": "StrongFxPassword!2026",
            "phone": "9811122334",
            "role": "consumer",
            "bank_name": "HDFC Bank",
        },
    )
    assert reg.status_code == 201, reg.text

    onboard = client.post(
        "/api/v1/account/merchant-onboarding",
        json={
            "business_name": "Kulkarni Fintech Pvt Ltd",
            "bank_name": "HDFC Bank",
            "ifsc": "HDFC0000128",
            "account_number": "50200098412351",
            "payout_rail": "IMPS",
        },
    )
    assert onboard.status_code == 200, onboard.text
    assert onboard.json()["user"]["role"] == "merchant"

    base_inr = Decimal("10000.00")
    pay = client.post(
        "/api/v1/payments/",
        headers={"Idempotency-Key": f"idem-fx-{uuid.uuid4().hex[:10]}"},
        json={
            "amount": str(base_inr),
            "currency": "INR",
            "source_token": "tok_rupay_1122",
            "reference_id": f"ord_fx_{uuid.uuid4().hex[:8]}",
        },
    )
    assert pay.status_code == 201
    payment_id = pay.json()["id"]

    # Switch preferred currency to USD
    patch_usd = client.patch(
        "/api/v1/account/settings",
        json={"preferred_currency": "USD"},
    )
    assert patch_usd.status_code == 200
    assert patch_usd.json()["settings"]["preferred_currency"] == "USD"

    expected_usd = convert_amount(base_inr, "INR", "USD")
    assert expected_usd == Decimal("120.00")

    # 1) Dashboard reflects USD
    dash_usd = client.get("/api/v1/account/dashboard").json()
    assert dash_usd["currency"] == "USD"
    assert Decimal(str(dash_usd["wallet_balance"])) == expected_usd
    assert Decimal(str(dash_usd["kpis"]["captured_volume"])) == expected_usd
    assert Decimal(str(dash_usd["payments"][0]["amount"])) == expected_usd
    assert dash_usd["payments"][0]["currency"] == "USD"

    # 2) Payments listing reflects USD
    list_usd = client.get("/api/v1/payments").json()
    assert len(list_usd["payments"]) == 1
    assert Decimal(str(list_usd["payments"][0]["amount"])) == expected_usd
    assert list_usd["payments"][0]["currency"] == "USD"

    # 3) Single payment detail reflects USD
    detail_usd = client.get(f"/api/v1/payments/{payment_id}").json()
    assert Decimal(str(detail_usd["amount"])) == expected_usd
    assert detail_usd["currency"] == "USD"
    assert Decimal(str(detail_usd["base_amount"])) == base_inr
    assert detail_usd["base_currency"] == "INR"

    # 4) Ledger lines reflect USD and maintain zero-sum invariant
    ledger_usd = client.get(f"/api/v1/payments/{payment_id}/ledger").json()
    assert len(ledger_usd["entries"]) == 2
    amounts_usd = sorted(Decimal(str(e["amount"])) for e in ledger_usd["entries"])
    assert amounts_usd == [-expected_usd, expected_usd]
    assert all(e["currency"] == "USD" for e in ledger_usd["entries"])
    assert Decimal(str(ledger_usd["total"])) == Decimal("0.00")

    # Switch to EUR -> verify all 4 endpoints update deterministically
    patch_eur = client.patch(
        "/api/v1/account/settings",
        json={"preferred_currency": "EUR"},
    )
    assert patch_eur.status_code == 200
    expected_eur = convert_amount(base_inr, "INR", "EUR")
    assert expected_eur == Decimal("110.00")

    assert Decimal(str(client.get("/api/v1/account/dashboard").json()["wallet_balance"])) == expected_eur
    assert Decimal(str(client.get("/api/v1/payments").json()["payments"][0]["amount"])) == expected_eur
    assert Decimal(str(client.get(f"/api/v1/payments/{payment_id}").json()["amount"])) == expected_eur
    ledger_eur = client.get(f"/api/v1/payments/{payment_id}/ledger").json()
    assert sorted(Decimal(str(e["amount"])) for e in ledger_eur["entries"]) == [-expected_eur, expected_eur]
    assert all(e["currency"] == "EUR" for e in ledger_eur["entries"])
    assert Decimal(str(ledger_eur["total"])) == Decimal("0.00")

    # Switch back to INR -> verify all 4 endpoints return original INR values
    patch_inr = client.patch(
        "/api/v1/account/settings",
        json={"preferred_currency": "INR"},
    )
    assert patch_inr.status_code == 200

    assert Decimal(str(client.get("/api/v1/account/dashboard").json()["wallet_balance"])) == base_inr
    assert Decimal(str(client.get("/api/v1/payments").json()["payments"][0]["amount"])) == base_inr
    assert Decimal(str(client.get(f"/api/v1/payments/{payment_id}").json()["amount"])) == base_inr
    ledger_inr = client.get(f"/api/v1/payments/{payment_id}/ledger").json()
    assert sorted(Decimal(str(e["amount"])) for e in ledger_inr["entries"]) == [-base_inr, base_inr]
    assert all(e["currency"] == "INR" for e in ledger_inr["entries"])
    assert Decimal(str(ledger_inr["total"])) == Decimal("0.00")

    # Verify merchant-only /links and /payouts execute cleanly after merchant onboarding
    link_resp = client.post(
        "/api/v1/account/links",
        json={"amount": "1500.00", "currency": "INR", "title": "FX Settlement Invoice"},
    )
    assert link_resp.status_code == 201, link_resp.text
    payout_resp = client.post(
        "/api/v1/account/payouts",
        json={"amount": "1000.00", "currency": "INR", "rail": "IMPS"},
    )
    assert payout_resp.status_code == 201, payout_resp.text
    assert Decimal(str(payout_resp.json()["dashboard"]["base_wallet_balance"])) == Decimal("9000.00")


def test_frontend_currency_selector_only_in_account_settings():
    html_path = Path(__file__).resolve().parents[4] / "frontend" / "index.html"
    html = html_path.read_text(encoding="utf-8")

    class _SelectLocator(HTMLParser):
        def __init__(self) -> None:
            super().__init__()
            self.stack: list[tuple[str, str]] = []
            self.selects: list[tuple[str, list[str]]] = []

        def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
            attr_dict = dict(attrs)
            elem_id = attr_dict.get("id") or ""
            self.stack.append((tag.lower(), elem_id))
            if tag.lower() == "select":
                ancestor_ids = [aid for _, aid in self.stack if aid]
                self.selects.append((elem_id, ancestor_ids))

        def handle_endtag(self, tag: str) -> None:
            t = tag.lower()
            for idx in range(len(self.stack) - 1, -1, -1):
                if self.stack[idx][0] == t:
                    del self.stack[idx:]
                    break

    parser = _SelectLocator()
    parser.feed(html)

    currency_selects = [
        (sel_id, ancestors)
        for sel_id, ancestors in parser.selects
        if "currency" in sel_id.lower()
    ]
    assert len(currency_selects) == 2
    assert {s[0] for s in currency_selects} == {
        "settings-base-currency",
        "modal-settings-currency",
    }

    for sel_id, ancestors in currency_selects:
        assert (
            "page-account-settings" in ancestors
            or "modal-account-settings" in ancestors
        ), f"Currency selector {sel_id} must live inside Account Settings, got {ancestors}"
        assert "topbar" not in ancestors
        assert "page-terminal" not in ancestors
        assert "page-links" not in ancestors
