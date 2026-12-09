"""
core/security.py
----------------
Security utilities:
  - Password hashing & verification via hashlib.scrypt + secrets + hmac.compare_digest
  - HMAC-SHA256 signed session tokens for user (`dppe_session`) and admin (`dppe_admin_session`)
  - Constant-time admin credential verification
  - Owner-bound AES-256-GCM + HKDF-SHA256 encryption at rest & non-reversible masking
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import secrets
import time
from typing import Any

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

from core.config import settings

USER_SESSION_COOKIE = "dppe_session"
ADMIN_SESSION_COOKIE = "dppe_admin_session"
DEMO_GRANT_COOKIE = "dppe_demo_grant"

_SCRYPT_N = 16384
_SCRYPT_R = 8
_SCRYPT_P = 1
_SCRYPT_DKLEN = 32


def _b64url_encode(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _b64url_decode(data: str) -> bytes:
    padding = "=" * (-len(data) % 4)
    return base64.urlsafe_b64decode(f"{data}{padding}".encode("ascii"))


# ---------------------------------------------------------------------------
# Password hashing (scrypt)
# ---------------------------------------------------------------------------


def hash_password(password: str) -> str:
    """Hash a plaintext password using hashlib.scrypt and a 16-byte random salt."""
    if not password:
        raise ValueError("Password must not be empty.")
    salt = secrets.token_bytes(16)
    derived = hashlib.scrypt(
        password.encode("utf-8"),
        salt=salt,
        n=_SCRYPT_N,
        r=_SCRYPT_R,
        p=_SCRYPT_P,
        dklen=_SCRYPT_DKLEN,
    )
    return (
        f"scrypt${_SCRYPT_N}${_SCRYPT_R}${_SCRYPT_P}$"
        f"{_b64url_encode(salt)}${_b64url_encode(derived)}"
    )


def verify_password(password: str, stored_hash: str) -> bool:
    """Verify a plaintext password against a stored scrypt hash in constant time."""
    if not password or not stored_hash:
        return False
    try:
        algo, n_str, r_str, p_str, salt_b64, dk_b64 = stored_hash.split("$", 5)
        if algo != "scrypt":
            return False
        n = int(n_str)
        r = int(r_str)
        p = int(p_str)
        salt = _b64url_decode(salt_b64)
        expected_dk = _b64url_decode(dk_b64)
        candidate_dk = hashlib.scrypt(
            password.encode("utf-8"),
            salt=salt,
            n=n,
            r=r,
            p=p,
            dklen=len(expected_dk),
        )
        return hmac.compare_digest(candidate_dk, expected_dk)
    except Exception:
        return False


# ---------------------------------------------------------------------------
# HMAC-SHA256 Signed Session Tokens
# ---------------------------------------------------------------------------


def create_session_token(
    subject: str,
    *,
    role: str = "consumer",
    scope: str = "user",
    ttl_seconds: int = 86400,
    extra: dict[str, Any] | None = None,
) -> str:
    """Create a URL-safe HMAC-SHA256 signed session token with explicit scope & expiry."""
    now = int(time.time())
    payload: dict[str, Any] = {
        "sub": subject,
        "role": role,
        "scope": scope,
        "iat": now,
        "exp": now + ttl_seconds,
        "jti": secrets.token_hex(8),
    }
    if extra:
        for k, v in extra.items():
            if k not in {"sub", "role", "scope", "iat", "exp"}:
                payload[k] = v

    payload_bytes = json.dumps(payload, separators=(",", ":"), sort_keys=True).encode("utf-8")
    payload_b64 = _b64url_encode(payload_bytes)
    sig = hmac.new(
        settings.SESSION_SECRET.encode("utf-8"),
        payload_b64.encode("ascii"),
        hashlib.sha256,
    ).digest()
    return f"{payload_b64}.{_b64url_encode(sig)}"


def create_user_token(user_id: str, role: str = "consumer", ttl_seconds: int = 86400) -> str:
    """Create a signed user session token (`scope="user"`)."""
    return create_session_token(user_id, role=role, scope="user", ttl_seconds=ttl_seconds)


def create_admin_token(username: str | None = None, ttl_seconds: int = 14400) -> str:
    """Create a signed admin session token (`scope="admin"`)."""
    admin_sub = (username or settings.ADMIN_USERNAME).strip() or settings.ADMIN_USERNAME
    return create_session_token(admin_sub, role="admin", scope="admin", ttl_seconds=ttl_seconds)


def verify_session_token(
    token: str | None,
    *,
    expected_scope: str | None = "user",
) -> dict[str, Any] | None:
    """
    Verify signature, expiration, and scope of a signed session token.
    Returns the decoded payload dict on success, or None if invalid/expired/wrong scope.
    """
    if not token or "." not in token:
        return None
    try:
        payload_b64, sig_b64 = token.split(".", 1)
        expected_sig = hmac.new(
            settings.SESSION_SECRET.encode("utf-8"),
            payload_b64.encode("ascii"),
            hashlib.sha256,
        ).digest()
        provided_sig = _b64url_decode(sig_b64)
        if not hmac.compare_digest(provided_sig, expected_sig):
            return None

        payload = json.loads(_b64url_decode(payload_b64).decode("utf-8"))
        if not isinstance(payload, dict):
            return None

        exp = payload.get("exp")
        if not isinstance(exp, (int, float)) or time.time() >= float(exp):
            return None

        if expected_scope is not None and payload.get("scope") != expected_scope:
            return None

        return payload
    except Exception:
        return None


def verify_user_token(token: str | None) -> dict[str, Any] | None:
    """Verify a user session token (`scope="user"`)."""
    return verify_session_token(token, expected_scope="user")


def verify_admin_token(token: str | None) -> dict[str, Any] | None:
    """Verify an admin session token (`scope="admin"`)."""
    return verify_session_token(token, expected_scope="admin")


# ---------------------------------------------------------------------------
# Admin Credential Verification
# ---------------------------------------------------------------------------


def verify_admin_credentials(passkey: str, username: str | None = None) -> bool:
    """
    Verify admin passkey (and username when provided) in constant time
    against `settings.ADMIN_PASSKEY` and `settings.ADMIN_USERNAME`.
    """
    if not isinstance(passkey, str) or not passkey:
        return False
    try:
        passkey_ok = hmac.compare_digest(
            passkey.encode("utf-8"),
            settings.ADMIN_PASSKEY.encode("utf-8"),
        )
        if username is not None:
            if not isinstance(username, str):
                return False
            cleaned_user = username.strip()
            if cleaned_user != "":
                username_ok = hmac.compare_digest(
                    cleaned_user.encode("utf-8"),
                    settings.ADMIN_USERNAME.encode("utf-8"),
                )
                return passkey_ok and username_ok
        return passkey_ok
    except (UnicodeEncodeError, TypeError, ValueError):
        return False


# ---------------------------------------------------------------------------
# Owner-Bound Encryption Vault (AES-256-GCM + HKDF-SHA256)
# ---------------------------------------------------------------------------

_ENC_PREFIX = "enc:v1:"
USER_SENSITIVE_FIELDS: tuple[str, ...] = ("phone", "account_number", "ifsc", "gstin", "vpa")
STATE_PAYLOAD_SENSITIVE_KEYS: tuple[str, ...] = (
    "token",
    "holder",
    "expiry",
    "last4",
    "vpa",
    "account_number",
    "ifsc",
    "bank",
    "utr",
    "reason",
)


def _derive_owner_vault_key(owner_id: str) -> bytes:
    """Derive a unique 32-byte AES-256 key per owner_id via HKDF-SHA256."""
    owner_clean = str(owner_id or "").strip()
    if not owner_clean:
        raise ValueError("owner_id must not be empty when deriving vault key.")
    master = (settings.DATA_ENCRYPTION_KEY or "").strip() or settings.SESSION_SECRET
    hkdf = HKDF(
        algorithm=hashes.SHA256(),
        length=32,
        salt=b"dppe:owner-vault:v1",
        info=f"owner:{owner_clean}".encode("utf-8"),
    )
    return hkdf.derive(master.encode("utf-8"))


def is_encrypted_value(value: str | None) -> bool:
    """Return True if value carries the versioned encryption envelope prefix."""
    return isinstance(value, str) and value.startswith(_ENC_PREFIX)


def encrypt_owner_value(owner_id: str, field_name: str, plaintext: str | None) -> str | None:
    """Encrypt a non-empty string bound to (owner_id, field_name) using AES-256-GCM."""
    if plaintext is None:
        return None
    if not isinstance(plaintext, str):
        plaintext = str(plaintext)
    if plaintext == "":
        return ""
    if is_encrypted_value(plaintext):
        return plaintext

    key = _derive_owner_vault_key(owner_id)
    nonce = secrets.token_bytes(12)
    aad = f"dppe:owner:{owner_id}:field:{field_name}".encode("utf-8")
    ct = AESGCM(key).encrypt(nonce, plaintext.encode("utf-8"), aad)
    return f"{_ENC_PREFIX}{_b64url_encode(nonce + ct)}"


def decrypt_owner_value(
    owner_id: str,
    field_name: str,
    stored: str | None,
    *,
    actor_id: str | None = None,
) -> str | None:
    """
    Decrypt an owner-bound encrypted value, enforcing owner isolation when actor_id is provided.
    Legacy unencrypted strings pass through unchanged for the authorized caller.
    """
    if actor_id is not None and actor_id != owner_id:
        raise PermissionError("Only the data owner may decrypt sensitive data.")
    if stored is None:
        return None
    if not isinstance(stored, str) or not is_encrypted_value(stored):
        return stored

    raw_b64 = stored[len(_ENC_PREFIX) :]
    try:
        blob = _b64url_decode(raw_b64)
        if len(blob) < 13:
            raise ValueError("Encrypted payload too short.")
        nonce, ct = blob[:12], blob[12:]
        key = _derive_owner_vault_key(owner_id)
        aad = f"dppe:owner:{owner_id}:field:{field_name}".encode("utf-8")
        plaintext = AESGCM(key).decrypt(nonce, ct, aad)
        return plaintext.decode("utf-8")
    except InvalidTag as exc:
        raise PermissionError("Decryption failed: invalid owner key or associated data.") from exc
    except PermissionError:
        raise
    except Exception as exc:
        raise PermissionError("Decryption failed: corrupted encrypted payload.") from exc


def mask_sensitive_field(field_name: str, value: str | None) -> str | None:
    """Produce a deterministic, non-reversible display mask for a sensitive field."""
    if value is None:
        return None
    cleaned = str(value).strip()
    if not cleaned:
        return None
    if is_encrypted_value(cleaned):
        return "••••••••"

    field = (field_name or "").strip().lower()
    if field == "phone":
        digits = "".join(ch for ch in cleaned if ch.isdigit())
        if len(digits) <= 4:
            return "•" * len(digits) if digits else "••••"
        if cleaned.startswith("+") and len(digits) > 10:
            cc = digits[: len(digits) - 10]
            local = digits[len(digits) - 10 :]
            return f"+{cc}{'•' * (len(local) - 4)}{local[-4:]}"
        if cleaned.startswith("+"):
            return f"+{'•' * (len(digits) - 4)}{digits[-4:]}"
        return f"{'•' * (len(digits) - 4)}{digits[-4:]}"

    if field == "account_number":
        compact = "".join(cleaned.split())
        if len(compact) <= 4:
            return "•" * len(compact)
        return f"{'•' * (len(compact) - 4)}{compact[-4:]}"

    if field == "ifsc":
        if len(cleaned) <= 7:
            return cleaned[:2] + "•" * max(1, len(cleaned) - 2)
        return f"{cleaned[:4]}{'•' * (len(cleaned) - 7)}{cleaned[-3:]}"

    if field == "gstin":
        if len(cleaned) <= 5:
            return cleaned[:1] + "•" * max(1, len(cleaned) - 1)
        return f"{cleaned[:2]}{'•' * (len(cleaned) - 5)}{cleaned[-3:]}"

    if field == "vpa":
        if "@" in cleaned:
            handle, domain = cleaned.split("@", 1)
            if len(handle) <= 1:
                masked_handle = "•" * max(1, len(handle))
            elif len(handle) == 2:
                masked_handle = f"{handle[0]}•"
            else:
                masked_handle = f"{handle[:2]}{'•' * (len(handle) - 2)}"
            return f"{masked_handle}@{domain}"

    if len(cleaned) <= 2:
        return "•" * len(cleaned)
    if len(cleaned) <= 4:
        return f"{cleaned[0]}{'•' * (len(cleaned) - 2)}{cleaned[-1]}"
    return f"{cleaned[:2]}{'•' * (len(cleaned) - 4)}{cleaned[-2:]}"


def encrypt_owner_state_payload(
    owner_id: str,
    item_type: str,
    payload: dict[str, Any],
) -> dict[str, Any]:
    """Encrypt sensitive fields within a UserStateItem payload bound to (owner_id, item_type)."""
    encrypted = dict(payload or {})
    for key in STATE_PAYLOAD_SENSITIVE_KEYS:
        val = encrypted.get(key)
        if isinstance(val, str) and val != "":
            encrypted[key] = encrypt_owner_value(owner_id, f"state:{item_type}:{key}", val)
    return encrypted


def decrypt_owner_state_payload(
    owner_id: str,
    item_type: str,
    payload: dict[str, Any],
    *,
    actor_id: str | None = None,
) -> dict[str, Any]:
    """Decrypt sensitive fields within a UserStateItem payload for the verified owner."""
    if actor_id is not None and actor_id != owner_id:
        raise PermissionError("Only the data owner may decrypt sensitive data.")
    decrypted = dict(payload or {})
    for key in STATE_PAYLOAD_SENSITIVE_KEYS:
        val = decrypted.get(key)
        if isinstance(val, str) and is_encrypted_value(val):
            decrypted[key] = decrypt_owner_value(
                owner_id,
                f"state:{item_type}:{key}",
                val,
                actor_id=actor_id,
            )
    return decrypted
