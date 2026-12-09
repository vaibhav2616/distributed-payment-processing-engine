import structlog
from typing import Any

SENSITIVE_KEYS = {
    "source_token",
    "card_number",
    "cvv",
    "pan",
    "password",
    "authorization",
    "passkey",
    "admin_passkey",
    "password_hash",
    "token",
    "access_token",
    "secret",
    "account_number",
    "ifsc",
    "gstin",
    "phone",
    "vpa",
    "holder",
    "expiry",
    "last4",
    "cookie",
    "x-gateway-signature",
}


def redact_sensitive_data(data: Any) -> Any:
    """Recursively redact sensitive dictionary keys anywhere in nested structures."""
    if isinstance(data, dict):
        return {
            k: ("[REDACTED]" if str(k).lower() in SENSITIVE_KEYS else redact_sensitive_data(v))
            for k, v in data.items()
        }
    if isinstance(data, list):
        return [redact_sensitive_data(item) for item in data]
    return data


def mask_sensitive_data(logger: structlog.types.WrappedLogger, method_name: str, event_dict: structlog.types.EventDict) -> structlog.types.EventDict:
    """
    Deeply scan the event dictionary and redact any sensitive keys matching
    the blocklist before they are serialized.
    """
    return redact_sensitive_data(event_dict)
