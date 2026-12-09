"""
core/validators.py
------------------
Strict pure-Python boundary validators for emails, Indian/E.164 phone numbers,
passwords, IFSC codes, GSTINs, and bank account numbers.
"""
from __future__ import annotations

import re
from typing import Final

_EMAIL_RE: Final[re.Pattern[str]] = re.compile(
    r"^[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}$"
)
_IN_PHONE_RE: Final[re.Pattern[str]] = re.compile(
    r"^(?:\+?91[ -]?)?([6-9][0-9]{9})$"
)
_E164_PHONE_RE: Final[re.Pattern[str]] = re.compile(
    r"^\+([1-9][0-9]{7,14})$"
)
_DUMMY_PHONES: Final[frozenset[str]] = frozenset({"1234567890", "0123456789"})
_PASSWORD_UPPER_RE: Final[re.Pattern[str]] = re.compile(r"[A-Z]")
_PASSWORD_LOWER_RE: Final[re.Pattern[str]] = re.compile(r"[a-z]")
_PASSWORD_DIGIT_RE: Final[re.Pattern[str]] = re.compile(r"[0-9]")
_PASSWORD_SPECIAL_RE: Final[re.Pattern[str]] = re.compile(
    r"""[!@#$%^&*()_+\-=\[\]{};':"\\|,.<>/?~]"""
)
_IFSC_RE: Final[re.Pattern[str]] = re.compile(r"^[A-Z]{4}0[A-Z0-9]{6}$")
_GSTIN_RE: Final[re.Pattern[str]] = re.compile(
    r"^[0-9]{2}[A-Z]{5}[0-9]{4}[A-Z]{1}[1-9A-Z]{1}Z[0-9A-Z]{1}$"
)
_ACCOUNT_NUMBER_RE: Final[re.Pattern[str]] = re.compile(r"^[0-9]{9,18}$")


def _raise_val_err(message: str) -> None:
    raise ValueError(message)


def validate_email(value: str) -> str:
    """Normalize (strip+lower) and strictly validate an email address."""
    if not isinstance(value, str):
        _raise_val_err("Email must be a string.")
    cleaned = value.strip().lower()
    if not cleaned:
        _raise_val_err("Email address is required.")
    if re.search(r"\s", cleaned):
        _raise_val_err("Email address must not contain whitespace.")
    if len(cleaned) < 5 or len(cleaned) > 254:
        _raise_val_err("Email address must be between 5 and 254 characters.")
    if ".." in cleaned:
        _raise_val_err("Email address must not contain consecutive dots ('..').")
    if not _EMAIL_RE.fullmatch(cleaned):
        _raise_val_err("Enter a valid email address (e.g. name@company.in).")
    local, _, domain = cleaned.partition("@")
    if len(local) > 64 or len(domain) > 253:
        _raise_val_err("Email address local or domain part exceeds maximum length.")
    if local.startswith(".") or local.endswith("."):
        _raise_val_err("Email local part must not start or end with a dot.")
    if domain.startswith(".") or domain.endswith("."):
        _raise_val_err("Email domain must not start or end with a dot.")
    if any(
        len(label) > 63 or label.startswith("-") or label.endswith("-")
        for label in domain.split(".")
    ):
        _raise_val_err("Email domain labels must be 1-63 chars and not start or end with a hyphen.")
    return cleaned


def validate_phone(value: str) -> str:
    """Validate Indian mobile (+91XXXXXXXXXX) or non-IN E.164 phone numbers."""
    if not isinstance(value, str):
        _raise_val_err("Phone number must be a string.")
    cleaned = value.strip()
    if not cleaned:
        _raise_val_err("Phone number is required.")
    if re.search(r"[\t\r\n]", cleaned):
        _raise_val_err("Phone number must not contain tabs or newlines.")
    if re.search(r"[A-Za-z]", cleaned):
        _raise_val_err("Phone number must not contain letters.")

    in_match = _IN_PHONE_RE.fullmatch(cleaned)
    if in_match is not None:
        local_10 = in_match.group(1)
        if len(set(local_10)) == 1:
            _raise_val_err("Phone number cannot consist of all identical digits.")
        if local_10 in _DUMMY_PHONES:
            _raise_val_err("Enter a valid non-dummy mobile number.")
        return f"+91{local_10}"

    if cleaned.startswith("+91") or re.fullmatch(r"91[ -]?[0-9]+", cleaned):
        _raise_val_err(
            "Enter a valid Indian 10-digit mobile number starting with 6-9 (e.g. +919811122334)."
        )

    if cleaned.startswith("+"):
        e164_match = _E164_PHONE_RE.fullmatch(cleaned)
        if e164_match is None:
            _raise_val_err(
                "Enter a valid E.164 phone number (+countrycode followed by 8-15 digits, no spaces)."
            )
        e164_digits = e164_match.group(1)
        if len(set(e164_digits)) == 1 or any(
            len(set(e164_digits[cc_len:])) == 1
            for cc_len in (1, 2, 3)
            if len(e164_digits) - cc_len >= 7
        ):
            _raise_val_err("Phone number cannot consist of all identical digits.")
        if "1234567890" in e164_digits or "0123456789" in e164_digits:
            _raise_val_err("Enter a valid non-dummy phone number.")
        return f"+{e164_digits}"

    _raise_val_err(
        "Enter a valid 10-digit Indian mobile number (6-9XXXXXXXXX) or E.164 number with '+' prefix."
    )
    return cleaned  # unreachable, satisfies type checker


def validate_password(value: str) -> str:
    """Enforce strong password complexity and list all unmet requirements."""
    if not isinstance(value, str):
        _raise_val_err("Password must be a string.")
    unmet: list[str] = []
    if len(value) < 8 or len(value) > 128:
        unmet.append("8-128 characters long")
    if re.search(r"\s", value):
        unmet.append("must not contain spaces or whitespace")
    if not _PASSWORD_UPPER_RE.search(value):
        unmet.append("at least 1 uppercase letter (A-Z)")
    if not _PASSWORD_LOWER_RE.search(value):
        unmet.append("at least 1 lowercase letter (a-z)")
    if not _PASSWORD_DIGIT_RE.search(value):
        unmet.append("at least 1 digit (0-9)")
    if not _PASSWORD_SPECIAL_RE.search(value):
        unmet.append("at least 1 special character (!@#$%^&*...)")
    if unmet:
        _raise_val_err(f"Password must meet all requirements: {'; '.join(unmet)}.")
    return value


def validate_ifsc(value: str) -> str:
    """Normalize to uppercase and enforce Indian IFSC format (AAAA0XXXXXX)."""
    if not isinstance(value, str):
        _raise_val_err("IFSC code must be a string.")
    cleaned = value.strip().upper()
    if not _IFSC_RE.fullmatch(cleaned):
        _raise_val_err("Enter a valid 11-character IFSC code (e.g. HDFC0000128).")
    return cleaned


def validate_gstin(value: str) -> str:
    """Normalize to uppercase and enforce 15-character Indian GSTIN format."""
    if not isinstance(value, str):
        _raise_val_err("GSTIN must be a string.")
    cleaned = value.strip().upper()
    if not _GSTIN_RE.fullmatch(cleaned):
        _raise_val_err("Enter a valid 15-character GSTIN (e.g. 27AABCN1518M1ZQ).")
    return cleaned


def validate_account_number(value: str) -> str:
    """Strip spaces and enforce 9 to 18 ASCII digits for bank account numbers."""
    if not isinstance(value, str):
        _raise_val_err("Account number must be a string.")
    cleaned = value.strip().replace(" ", "")
    if not _ACCOUNT_NUMBER_RE.fullmatch(cleaned):
        _raise_val_err("Bank account number must be 9 to 18 digits.")
    return cleaned
