"""Unit tests for core.validators boundary validation and normalization."""
from __future__ import annotations

import pytest

from core.validators import (
    validate_account_number,
    validate_email,
    validate_gstin,
    validate_ifsc,
    validate_password,
    validate_phone,
)


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("  Priya.Nair@PayCorp.IN  ", "priya.nair@paycorp.in"),
        ("user+tag@sub.domain.co.in", "user+tag@sub.domain.co.in"),
        ("a@b.co", "a@b.co"),
    ],
)
def test_validate_email_accepts_and_normalizes_valid_addresses(raw: str, expected: str) -> None:
    assert validate_email(raw) == expected


@pytest.mark.parametrize(
    "raw",
    [
        "",
        "   ",
        "no-at-symbol.in",
        "priya@domain",
        "priya@domain.c",
        "priya@domain.123",
        "priya..nair@paycorp.in",
        "priya@pay..corp.in",
        "priya nair@paycorp.in",
        "priya@pay corp.in",
        ".priya@paycorp.in",
        "priya.@paycorp.in",
        "priya@-paycorp.in",
        "priya@paycorp-.in",
        f"{'a' * 65}@paycorp.in",
        f"{'a' * 245}@paycorp.in",
        f"user@{'b' * 64}.in",
    ],
)
def test_validate_email_rejects_malformed_addresses(raw: str) -> None:
    with pytest.raises(ValueError):
        validate_email(raw)


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("9811122334", "+919811122334"),
        ("  919811122334  ", "+919811122334"),
        ("+919811122334", "+919811122334"),
        ("+91 9811122334", "+919811122334"),
        ("+91-9811122334", "+919811122334"),
        ("9123456789", "+919123456789"),
        ("+14155552671", "+14155552671"),
        ("+447911123456", "+447911123456"),
    ],
)
def test_validate_phone_accepts_and_normalizes_valid_numbers(raw: str, expected: str) -> None:
    assert validate_phone(raw) == expected


@pytest.mark.parametrize(
    "raw",
    [
        "",
        "   ",
        "98111",
        "5811122334",
        "+915811122334",
        "+911234567890",
        "911234567890",
        "+91 98111 22334",
        "98111 22334",
        "98111abcde",
        "9999999999",
        "+919999999999",
        "+91-6666666666",
        "1234567890",
        "0123456789",
        "+1234567890",
        "+11234567890",
        "+19999999999",
        "+1999999999",
        "+6588888888",
        "+97155555555",
        "+4477777777",
        "+1 415 555 2671",
        "+1234567",
        "+1234567890123456",
        "+0123456789",
    ],
)
def test_validate_phone_rejects_invalid_dummy_and_spaced_numbers(raw: str) -> None:
    with pytest.raises(ValueError):
        validate_phone(raw)


def test_validate_password_accepts_strong_password_and_lists_unmet_requirements() -> None:
    assert validate_password("SecurePass2026!") == "SecurePass2026!"

    with pytest.raises(ValueError, match="uppercase") as exc_weak:
        validate_password("abc")
    msg = str(exc_weak.value)
    assert "8-128" in msg
    assert "uppercase" in msg
    assert "digit" in msg
    assert "special character" in msg

    with pytest.raises(ValueError, match="whitespace"):
        validate_password("Secure Pass2026!")

    with pytest.raises(ValueError, match="8-128"):
        validate_password("Aa1!" + "x" * 125)


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("  hdfc0000128 ", "HDFC0000128"),
        ("ICIC0000047", "ICIC0000047"),
    ],
)
def test_validate_ifsc_normalizes_valid_codes(raw: str, expected: str) -> None:
    assert validate_ifsc(raw) == expected


@pytest.mark.parametrize("raw", ["", "HDFC1000128", "HDF0000128", "HDFC000012", "HDFC00001289"])
def test_validate_ifsc_rejects_invalid_codes(raw: str) -> None:
    with pytest.raises(ValueError):
        validate_ifsc(raw)


def test_validate_gstin_normalizes_and_rejects_invalid() -> None:
    assert validate_gstin(" 27aabcn1518m1zq ") == "27AABCN1518M1ZQ"
    for bad in ("", "27AABCN1518M1ZQ1", "27AABCN1518M0ZQ", "AAAACN1518M1ZQ", "27AABCN1518M1AQ"):
        with pytest.raises(ValueError):
            validate_gstin(bad)


def test_validate_account_number_strips_spaces_and_enforces_digit_bounds() -> None:
    assert validate_account_number(" 5020 0098 4123 51 ") == "50200098412351"
    assert validate_account_number("123456789") == "123456789"
    assert validate_account_number("1" * 18) == "1" * 18
    for bad in ("", "12345678", "1" * 19, "5020009841A3", "12345678\t9"):
        with pytest.raises(ValueError):
            validate_account_number(bad)
