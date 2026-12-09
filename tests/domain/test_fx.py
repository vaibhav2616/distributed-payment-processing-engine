"""
tests/domain/test_fx.py
-----------------------
Unit tests for the deterministic India-first FX conversion domain service.
"""
from __future__ import annotations

from decimal import Decimal

import pytest

from domain.services.fx import (
    CURRENCY_SYMBOLS,
    DEFAULT_CURRENCY,
    FX_RATES,
    SUPPORTED_CURRENCIES,
    convert_amount,
    get_rates_payload,
)


def test_default_currency_is_inr():
    assert DEFAULT_CURRENCY == "INR"
    assert FX_RATES["INR"] == Decimal("1.0000")


def test_exact_deterministic_rates():
    expected = {
        "INR": Decimal("1.0000"),
        "USD": Decimal("0.0120"),
        "EUR": Decimal("0.0110"),
        "GBP": Decimal("0.0095"),
        "AED": Decimal("0.0440"),
        "SGD": Decimal("0.0160"),
    }
    assert FX_RATES == expected
    assert set(SUPPORTED_CURRENCIES) == set(expected.keys())
    assert set(CURRENCY_SYMBOLS.keys()) == set(expected.keys())


def test_convert_inr_to_supported_currencies():
    assert convert_amount(Decimal("1000.00"), "INR", "USD") == Decimal("12.00")
    assert convert_amount(Decimal("1000.00"), "INR", "EUR") == Decimal("11.00")
    assert convert_amount(Decimal("1000.00"), "INR", "GBP") == Decimal("9.50")
    assert convert_amount(Decimal("1000.00"), "INR", "AED") == Decimal("44.00")
    assert convert_amount(Decimal("1000.00"), "INR", "SGD") == Decimal("16.00")


def test_round_half_up_quantization_to_two_decimal_places():
    # 10.00 INR * 0.0095 GBP = 0.095 -> rounds UP to 0.10 (ROUND_HALF_UP, not 0.10/0.09 banker's edge)
    assert convert_amount(Decimal("10.00"), "INR", "GBP") == Decimal("0.10")
    # 30.00 INR * 0.0095 GBP = 0.285 -> banker's ROUND_HALF_EVEN would give 0.28, ROUND_HALF_UP gives 0.29
    assert convert_amount(Decimal("30.00"), "INR", "GBP") == Decimal("0.29")
    # Negative ledger credit rounding symmetry
    assert convert_amount(Decimal("-30.00"), "INR", "GBP") == Decimal("-0.29")
    # Same-currency quantization
    assert convert_amount("125.555", "inr", "INR") == Decimal("125.56")


def test_cross_currency_conversion_usd_to_eur():
    # 12.00 USD -> 1000.00 INR -> 11.00 EUR
    assert convert_amount(Decimal("12.00"), "USD", "EUR") == Decimal("11.00")
    # Case-insensitive whitespace-trimmed currency codes
    assert convert_amount("24.00", " usd ", "eur") == Decimal("22.00")


def test_get_rates_payload():
    payload = get_rates_payload()
    assert payload["base"] == "INR"
    assert payload["rates"] == {
        "INR": "1.0000",
        "USD": "0.0120",
        "EUR": "0.0110",
        "GBP": "0.0095",
        "AED": "0.0440",
        "SGD": "0.0160",
    }
    assert payload["symbols"]["INR"] == "₹"
    assert payload["symbols"]["USD"] == "$"


@pytest.mark.parametrize("bad_code", ["", "   ", "XYZ", "JPY", "BTC", "IN"])
def test_invalid_currency_code_raises_value_error(bad_code: str):
    with pytest.raises(ValueError):
        convert_amount(Decimal("100.00"), bad_code, "INR")
    with pytest.raises(ValueError):
        convert_amount(Decimal("100.00"), "INR", bad_code)


def test_invalid_amount_raises_value_error():
    with pytest.raises(ValueError):
        convert_amount("not-a-number", "INR", "USD")
