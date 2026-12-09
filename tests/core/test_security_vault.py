"""Unit tests for core.security owner-bound AES-256-GCM encryption vault and masking."""
from __future__ import annotations

import pytest

from core.config import settings
from core.security import (
    _derive_owner_vault_key,
    decrypt_owner_state_payload,
    decrypt_owner_value,
    encrypt_owner_state_payload,
    encrypt_owner_value,
    is_encrypted_value,
    mask_sensitive_field,
)


def test_owner_vault_key_derivation_is_deterministic_and_owner_isolated(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "DATA_ENCRYPTION_KEY", "test-master-vault-key-2026")
    key_a1 = _derive_owner_vault_key("usr_owner_a")
    key_a2 = _derive_owner_vault_key("usr_owner_a")
    key_b = _derive_owner_vault_key("usr_owner_b")

    assert len(key_a1) == 32
    assert key_a1 == key_a2
    assert key_a1 != key_b

    with pytest.raises(ValueError):
        _derive_owner_vault_key("")


def test_encrypt_and_decrypt_owner_value_round_trip_and_isolation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "DATA_ENCRYPTION_KEY", "stage-a-secret-key")
    owner = "usr_priya_001"
    plaintext = "+919811122334"

    enc1 = encrypt_owner_value(owner, "phone", plaintext)
    enc2 = encrypt_owner_value(owner, "phone", plaintext)
    assert enc1 is not None and enc2 is not None
    assert is_encrypted_value(enc1)
    assert enc1 != enc2  # random 12-byte nonce ensures non-deterministic ciphertext
    assert plaintext not in enc1

    # Idempotent pass-through for already-encrypted values, None, and empty string
    assert encrypt_owner_value(owner, "phone", enc1) == enc1
    assert encrypt_owner_value(owner, "phone", None) is None
    assert encrypt_owner_value(owner, "phone", "") == ""

    # Verified owner can decrypt
    assert decrypt_owner_value(owner, "phone", enc1, actor_id=owner) == plaintext

    # Legacy unencrypted string passes through for authorized actor
    assert decrypt_owner_value(owner, "phone", "+919800000000", actor_id=owner) == "+919800000000"

    # Cross-owner actor fails immediately
    with pytest.raises(PermissionError):
        decrypt_owner_value(owner, "phone", enc1, actor_id="usr_attacker_999")

    # Wrong owner key / wrong field AAD / tampered ciphertext raise PermissionError
    with pytest.raises(PermissionError):
        decrypt_owner_value("usr_other", "phone", enc1, actor_id="usr_other")
    with pytest.raises(PermissionError):
        decrypt_owner_value(owner, "vpa", enc1, actor_id=owner)
    tampered = enc1[:-4] + ("AAAA" if not enc1.endswith("AAAA") else "BBBB")
    with pytest.raises(PermissionError):
        decrypt_owner_value(owner, "phone", tampered, actor_id=owner)


def test_mask_sensitive_field_formats_and_non_reversibility() -> None:
    assert mask_sensitive_field("phone", None) is None
    assert mask_sensitive_field("phone", "   ") is None

    masked_phone = mask_sensitive_field("phone", "+919811122334")
    assert masked_phone == "+91••••••2334"
    assert "981112" not in masked_phone
    assert masked_phone == mask_sensitive_field("phone", "+919811122334")

    masked_local_phone = mask_sensitive_field("phone", "9811122334")
    assert masked_local_phone is not None and masked_local_phone.endswith("2334")
    assert "981112" not in masked_local_phone

    masked_acct = mask_sensitive_field("account_number", "50200098412351")
    assert masked_acct == "••••••••••2351"
    assert "5020009841" not in masked_acct

    masked_ifsc = mask_sensitive_field("ifsc", "HDFC0000128")
    assert masked_ifsc == "HDFC••••128"
    assert "0000" not in masked_ifsc

    masked_gstin = mask_sensitive_field("gstin", "27AABCB1518M1ZQ")
    assert masked_gstin == "27••••••••••1ZQ"
    assert "AABCB1518M" not in masked_gstin

    masked_vpa = mask_sensitive_field("vpa", "bharatretail@hdfcbank")
    assert masked_vpa == "bh••••••••••@hdfcbank"
    assert "bharatretail" not in masked_vpa

    masked_default = mask_sensitive_field("custom", "secretvalue123")
    assert masked_default is not None
    assert masked_default.startswith("se") and masked_default.endswith("23")
    assert "cretvalue" not in masked_default


def test_encrypt_and_decrypt_owner_state_payload(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "DATA_ENCRYPTION_KEY", "stage-a-state-key")
    owner = "usr_state_owner"
    raw_payload = {
        "brand": "HDFC RuPay Select",
        "network": "RuPay",
        "bank": "HDFC Bank",
        "last4": "4821",
        "expiry": "08/29",
        "holder": "Priya Nair",
        "token": "tok_rupay_4821_abc",
        "vpa": "priya@hdfcbank",
        "account_number": "50200098412351",
        "ifsc": "HDFC0000128",
        "utr": "HDFCR512345678901",
        "reason": "Duplicate debit",
        "status": "ACTIVE",
    }

    enc = encrypt_owner_state_payload(owner, "card", raw_payload)
    assert enc["brand"] == "HDFC RuPay Select"
    assert enc["network"] == "RuPay"
    assert enc["status"] == "ACTIVE"
    for key in ("token", "holder", "expiry", "last4", "vpa", "account_number", "ifsc", "bank", "utr", "reason"):
        assert is_encrypted_value(enc[key])
        assert raw_payload[key] not in enc[key]

    dec = decrypt_owner_state_payload(owner, "card", enc, actor_id=owner)
    assert dec == raw_payload

    with pytest.raises(PermissionError):
        decrypt_owner_state_payload(owner, "card", enc, actor_id="usr_intruder")
