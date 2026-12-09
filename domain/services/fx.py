"""
domain/services/fx.py
---------------------
Deterministic India-first Foreign Exchange (FX) conversion service.
Pure Python stdlib (Decimal) — zero framework or network dependencies.
"""
from __future__ import annotations

from decimal import Decimal, InvalidOperation, ROUND_HALF_UP

DEFAULT_CURRENCY = "INR"

# Exact deterministic rates per 1.00 INR
FX_RATES: dict[str, Decimal] = {
    "INR": Decimal("1.0000"),
    "USD": Decimal("0.0120"),
    "EUR": Decimal("0.0110"),
    "GBP": Decimal("0.0095"),
    "AED": Decimal("0.0440"),
    "SGD": Decimal("0.0160"),
}

CURRENCY_SYMBOLS: dict[str, str] = {
    "INR": "₹",
    "USD": "$",
    "EUR": "€",
    "GBP": "£",
    "AED": "AED ",
    "SGD": "S$",
}

SUPPORTED_CURRENCIES: tuple[str, ...] = tuple(FX_RATES.keys())

_TWO_PLACES = Decimal("0.01")


def _normalize_currency(code: str) -> str:
    if not isinstance(code, str) or not code.strip():
        raise ValueError(f"Unsupported currency: '{code}'.")
    normalized = code.strip().upper()
    if normalized not in FX_RATES:
        raise ValueError(
            f"Unsupported currency '{code}'. Supported currencies: {', '.join(SUPPORTED_CURRENCIES)}."
        )
    return normalized


def convert_amount(
    amount: Decimal | str | int | float,
    from_currency: str,
    to_currency: str,
) -> Decimal:
    """
    Convert a monetary amount deterministically between supported currencies
    using INR as the base currency, quantized to 0.01 (ROUND_HALF_UP).
    """
    src = _normalize_currency(from_currency)
    dst = _normalize_currency(to_currency)

    try:
        dec_amount = amount if isinstance(amount, Decimal) else Decimal(str(amount))
    except (InvalidOperation, ValueError, TypeError) as exc:
        raise ValueError(f"Invalid monetary amount: '{amount}'.") from exc

    if src == dst:
        return dec_amount.quantize(_TWO_PLACES, rounding=ROUND_HALF_UP)

    inr_amount = dec_amount / FX_RATES[src]
    converted = inr_amount * FX_RATES[dst]
    return converted.quantize(_TWO_PLACES, rounding=ROUND_HALF_UP)


def get_rates_payload() -> dict[str, object]:
    """Return deterministic FX rate table payload anchored at INR."""
    return {
        "base": DEFAULT_CURRENCY,
        "rates": {code: str(rate) for code, rate in FX_RATES.items()},
        "symbols": dict(CURRENCY_SYMBOLS),
    }
