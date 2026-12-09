"""
presentation/api/v1/schemas.py
--------------------------------
Pydantic request/response schemas for the v1 API.

Design rules:
  - No domain objects cross this boundary. All domain types are mapped to
    plain Python primitives before being handed to Pydantic.
  - ``amount`` is modelled as ``Decimal`` on the wire (serialised as a JSON
    string so the client receives "2500.00", never 2500.0).
  - The ``field_validator`` on CreatePaymentRequest rejects raw float values
    before the orchestrator ever sees the request.
  - India-first defaults (INR) with deterministic multi-currency FX support.
  - RFC 7807 Problem Details (https://www.rfc-editor.org/rfc/rfc7807) is used
    for all 4xx error responses that carry domain-level semantics.
"""
from __future__ import annotations

from datetime import datetime
from decimal import Decimal
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

from core.validators import (
    validate_account_number,
    validate_email,
    validate_gstin,
    validate_ifsc,
    validate_password,
    validate_phone,
)


# ---------------------------------------------------------------------------
# Annotated amount type — reused by both request and response schemas
# ---------------------------------------------------------------------------

_PositiveDecimal = Annotated[
    Decimal,
    Field(
        gt=0,
        description=(
            "Monetary amount as an exact decimal (e.g. \"2500.00\"). "
            "Must be strictly greater than zero. "
            "Transmitted as a JSON string to prevent floating-point precision loss."
        ),
        examples=["2500.00", "48000.00", "100.00"],
    ),
]


# ---------------------------------------------------------------------------
# Payment Request & Response schemas
# ---------------------------------------------------------------------------


class CreatePaymentRequest(BaseModel):
    """
    POST /api/v1/payments — request body.

    ``reference_id`` is the upstream order / invoice identifier supplied by
    the merchant. It is used as ``transaction_id`` on the aggregate and as
    the idempotency handle at the domain level.
    """

    model_config = ConfigDict(json_encoders={Decimal: str})

    amount: _PositiveDecimal
    currency: str = Field(
        default="INR",
        min_length=3,
        max_length=3,
        description="ISO 4217 three-letter currency code (India-first default: \"INR\"; supports \"USD\", \"EUR\", \"GBP\", \"AED\", \"SGD\").",
        examples=["INR", "USD", "EUR"],
    )
    source_token: str = Field(
        ...,
        min_length=1,
        description=(
            "Tokenised payment source returned by the client-side SDK "
            "(RuPay/Visa card token, NPCI UPI VPA, etc.)."
        ),
        examples=["tok_rupay_4242", "upi:aarav@okhdfcbank", "tok_visa_4242"],
    )
    reference_id: str = Field(
        ...,
        min_length=1,
        description=(
            "Merchant-supplied idempotency handle — maps back to the upstream "
            "order or invoice. Duplicate requests with the same reference_id "
            "are deduplicated by the idempotency layer."
        ),
        examples=["ord_in_8a3f91", "inv-2026-10050001"],
    )

    @field_validator("amount", mode="before")
    @classmethod
    def coerce_amount_to_decimal(cls, v: object) -> Decimal:
        """
        Accept numeric strings from JSON bodies and coerce to Decimal.
        Reject float literals to enforce exact precision at the API boundary.
        """
        if isinstance(v, float):
            raise ValueError(
                "amount must be supplied as a decimal string (e.g. \"2500.00\"), "
                "not a JSON number, to prevent floating-point precision loss."
            )
        try:
            return Decimal(str(v))
        except Exception as exc:
            raise ValueError(f"Invalid amount value: {v!r}") from exc

    @field_validator("currency", mode="before")
    @classmethod
    def normalize_currency(cls, v: object) -> str:
        if v is None:
            return "INR"
        if isinstance(v, str):
            cleaned = v.strip().upper()
            return cleaned or "INR"
        raise ValueError("currency must be a 3-letter ISO 4217 code.")


class PaymentResponse(BaseModel):
    """
    Standard payment response — returned on 201 (CAPTURED) and 200 (GET poll).

    ``amount`` is serialised as a string to guarantee the client receives
    the exact decimal that was stored or converted (e.g. "2500.00", never 2500.0).
    """

    model_config = ConfigDict(json_encoders={Decimal: str})

    id: str = Field(..., description="Stable aggregate UUID assigned by the system.")
    reference_id: str = Field(..., description="Merchant-supplied reference_id echoed back.")
    status: str = Field(
        ...,
        description="Payment lifecycle state: PENDING | AUTHORIZED | CAPTURED | FAILED | PARTIALLY_REFUNDED | REFUNDED.",
    )
    amount: Decimal = Field(..., description="Amount as an exact decimal string (converted when FX display currency is active).")
    currency: str = Field(..., description="ISO 4217 three-letter currency code.")
    gateway_ref: str | None = Field(
        None, description="Acquirer reference number, populated on CAPTURED."
    )
    ledger_txn_id: str | None = Field(
        None, description="ID of the double-entry LedgerTransaction, populated on CAPTURED."
    )
    created_at: datetime = Field(..., description="UTC timestamp at which the payment was created.")
    base_amount: Decimal | None = Field(
        None, description="Canonical stored amount before FX conversion."
    )
    base_currency: str | None = Field(
        None, description="Canonical stored ISO 4217 currency code."
    )
    display_amount: Decimal | None = Field(
        None, description="Amount converted to active display currency."
    )
    display_currency: str | None = Field(
        None, description="Active display ISO 4217 currency code."
    )


class PaymentListResponse(BaseModel):
    """
    Paginated list of payments returned by GET /api/v1/payments.
    """

    model_config = ConfigDict(json_encoders={Decimal: str})

    payments: list[PaymentResponse]
    total: int = Field(..., ge=0, description="Total number of matching payment records.")
    limit: int = Field(..., ge=1, le=100, description="Page size limit applied to the query.")
    offset: int = Field(..., ge=0, description="Offset applied to the query.")


class LedgerEntryResponse(BaseModel):
    """
    A single immutable debit or credit line within a LedgerTransaction.

    Exposed by GET /api/v1/payments/{payment_id}/ledger for audit purposes.
    The sum of all ``amount`` values across entries for one transaction
    must equal zero (double-entry invariant).

    Sign convention:
      positive amount → debit  (e.g. 2500.00 on ACCOUNTS_RECEIVABLE)
      negative amount → credit (e.g. -2500.00 on GATEWAY_PAYABLE)
    """

    model_config = ConfigDict(json_encoders={Decimal: str})

    account_id: str = Field(
        ...,
        description="Nominal ledger account code (e.g. '1100.ACCOUNTS_RECEIVABLE').",
    )
    amount: Decimal = Field(
        ..., description="Entry amount: positive=debit, negative=credit."
    )
    currency: str = Field(..., description="ISO 4217 three-letter currency code.")
    created_at: datetime = Field(
        ..., description="UTC timestamp at which this entry was recorded."
    )


class LedgerResponse(BaseModel):
    """
    Full ledger view for a payment — returned by
    GET /api/v1/payments/{payment_id}/ledger.

    ``entries`` contains all debit and credit lines.
    """

    model_config = ConfigDict(json_encoders={Decimal: str})

    payment_id: str
    entries: list[LedgerEntryResponse]
    total: Decimal = Field(
        default=Decimal("0.00"),
        description="Arithmetic sum of all entry amounts. Balanced transaction = 0.00.",
    )


# ---------------------------------------------------------------------------
# Auth & Account Schemas
# ---------------------------------------------------------------------------


class SelectSyntheticRequest(BaseModel):
    account_id: str = Field(
        ...,
        min_length=1,
        description="Synthetic demo account identifier.",
        examples=["usr_merchant_bharat", "usr_consumer_aarav"],
    )
    demo_token: str | None = Field(
        default=None,
        description="Optional approved demo access grant token.",
    )

    @field_validator("account_id", mode="before")
    @classmethod
    def _clean_account_id(cls, v: object) -> str:
        if not isinstance(v, str):
            raise ValueError("account_id must be a string.")
        cleaned = v.strip()
        if not cleaned:
            raise ValueError("account_id must not be blank.")
        return cleaned


class RegisterRequest(BaseModel):
    name: str = Field(..., min_length=1, max_length=120, examples=["Priya Nair"])
    email: str = Field(..., min_length=5, max_length=254, examples=["priya.nair@paycorp.in"])
    password: str = Field(..., min_length=8, max_length=128, examples=["SecurePass2026!"])
    phone: str = Field(..., min_length=10, max_length=20, examples=["+919811122334"])
    role: str = Field(default="consumer", examples=["consumer"])
    business_name: str | None = Field(default=None, examples=["Nair Digital Ventures Pvt Ltd"])
    bank_name: str | None = Field(default=None, examples=["HDFC Bank"])
    gstin: str | None = Field(default=None, examples=["27AABCN1518M1ZQ"])

    @field_validator("name", mode="before")
    @classmethod
    def _validate_name(cls, v: object) -> str:
        if not isinstance(v, str):
            raise ValueError("Name must be a string.")
        cleaned = v.strip()
        if not cleaned:
            raise ValueError("Name must not be blank.")
        return cleaned

    @field_validator("email", mode="before")
    @classmethod
    def _validate_email(cls, v: object) -> str:
        if not isinstance(v, str):
            raise ValueError("Email must be a string.")
        return validate_email(v)

    @field_validator("password", mode="before")
    @classmethod
    def _validate_password(cls, v: object) -> str:
        if not isinstance(v, str):
            raise ValueError("Password must be a string.")
        return validate_password(v)

    @field_validator("phone", mode="before")
    @classmethod
    def _validate_phone(cls, v: object) -> str:
        if not isinstance(v, str):
            raise ValueError("Phone number is required.")
        return validate_phone(v)

    @field_validator("role", mode="before")
    @classmethod
    def _validate_role(cls, v: object) -> str:
        if v is None:
            return "consumer"
        if not isinstance(v, str):
            raise ValueError("Role must be a string.")
        cleaned = v.strip().lower() or "consumer"
        if cleaned not in {"consumer", "merchant"}:
            raise ValueError("Invalid role. New accounts must register as 'consumer'.")
        return cleaned

    @field_validator("gstin", mode="before")
    @classmethod
    def _validate_register_gstin(cls, v: object) -> str | None:
        if v is None:
            return None
        if not isinstance(v, str):
            raise ValueError("GSTIN must be a string.")
        if not v.strip():
            return None
        return validate_gstin(v)


class LoginRequest(BaseModel):
    identifier: str | None = Field(default=None, examples=["aarav.sharma@okhdfcbank"])
    email: str | None = Field(default=None, examples=["merchant@bharatretail.in"])
    password: str = Field(..., min_length=1, examples=["aaravPass2026"])


class AccountSettingsPatchRequest(BaseModel):
    preferred_currency: str | None = Field(default=None, examples=["INR", "USD"])
    currency: str | None = Field(default=None, examples=["INR", "USD"])
    theme: str | None = Field(default=None, examples=["dark", "light"])
    timezone: str | None = Field(default=None, examples=["Asia/Kolkata"])
    gateway_cascade: str | None = Field(
        default=None,
        examples=["HDFC Nodal -> ICICI Acquirer -> Axis Backup"],
    )
    payout_rail: str | None = Field(default=None, examples=["IMPS", "NEFT", "RTGS"])
    bank_name: str | None = Field(default=None, examples=["HDFC Bank"])
    ifsc: str | None = Field(default=None, examples=["HDFC0000128"])
    account_number: str | None = Field(default=None, examples=["50200098412351"])
    vpa: str | None = Field(default=None, examples=["priya@okhdfcbank"])
    business_name: str | None = Field(default=None, examples=["Nair Digital Ventures Pvt Ltd"])
    gstin: str | None = Field(default=None, examples=["27AABCN1518M1ZQ"])
    name: str | None = Field(default=None)
    phone: str | None = Field(default=None)

    @field_validator("phone", mode="before")
    @classmethod
    def _validate_optional_phone(cls, v: object) -> str | None:
        if v is None:
            return None
        if not isinstance(v, str):
            raise ValueError("Phone number must be a string.")
        if not v.strip():
            return None
        return validate_phone(v)

    @field_validator("ifsc", mode="before")
    @classmethod
    def _validate_optional_ifsc(cls, v: object) -> str | None:
        if v is None:
            return None
        if not isinstance(v, str):
            raise ValueError("IFSC code must be a string.")
        if not v.strip():
            return None
        return validate_ifsc(v)

    @field_validator("gstin", mode="before")
    @classmethod
    def _validate_optional_gstin(cls, v: object) -> str | None:
        if v is None:
            return None
        if not isinstance(v, str):
            raise ValueError("GSTIN must be a string.")
        if not v.strip():
            return None
        return validate_gstin(v)

    @field_validator("account_number", mode="before")
    @classmethod
    def _validate_optional_account_number(cls, v: object) -> str | None:
        if v is None:
            return None
        if not isinstance(v, str):
            raise ValueError("Account number must be a string.")
        if not v.strip():
            return None
        return validate_account_number(v)

    @field_validator("payout_rail", mode="before")
    @classmethod
    def _validate_optional_payout_rail(cls, v: object) -> str | None:
        if v is None:
            return None
        if not isinstance(v, str):
            raise ValueError("Payout rail must be a string.")
        cleaned = v.strip().upper()
        if not cleaned:
            return None
        if cleaned not in {"IMPS", "NEFT", "RTGS"}:
            raise ValueError("Payout rail must be one of 'IMPS', 'NEFT', or 'RTGS'.")
        return cleaned


class DemoAccessRequestCreate(BaseModel):
    name: str = Field(..., min_length=2, max_length=120, examples=["Priya Nair"])
    email: str = Field(..., min_length=5, max_length=254, examples=["priya.nair@paycorp.in"])
    phone: str = Field(..., min_length=8, max_length=20, examples=["+919811122334"])
    requested_role: Literal["walkthrough", "consumer", "merchant"] = Field(
        default="walkthrough",
        examples=["walkthrough", "consumer", "merchant"],
    )
    reason: str = Field(
        ...,
        min_length=5,
        max_length=500,
        examples=["Evaluating payment orchestration and double-entry ledger audit flows."],
    )

    @field_validator("name", mode="before")
    @classmethod
    def _clean_name(cls, v: object) -> str:
        if not isinstance(v, str):
            raise ValueError("Name must be a string.")
        cleaned = v.strip()
        if len(cleaned) < 2:
            raise ValueError("Name must be at least 2 characters.")
        return cleaned

    @field_validator("email", mode="before")
    @classmethod
    def _validate_demo_email(cls, v: object) -> str:
        if not isinstance(v, str):
            raise ValueError("Email must be a string.")
        return validate_email(v)

    @field_validator("phone", mode="before")
    @classmethod
    def _validate_demo_phone(cls, v: object) -> str:
        if not isinstance(v, str):
            raise ValueError("Phone number must be a string.")
        return validate_phone(v)

    @field_validator("requested_role", mode="before")
    @classmethod
    def _normalize_requested_role(cls, v: object) -> str:
        if v is None:
            return "walkthrough"
        if not isinstance(v, str):
            raise ValueError("requested_role must be a string.")
        return v.strip().lower()

    @field_validator("reason", mode="before")
    @classmethod
    def _clean_reason(cls, v: object) -> str:
        if not isinstance(v, str):
            raise ValueError("Reason must be a string.")
        cleaned = v.strip()
        if len(cleaned) < 5:
            raise ValueError("Reason must be at least 5 characters.")
        return cleaned


class MerchantOnboardingRequest(BaseModel):
    business_name: str = Field(
        ..., min_length=2, max_length=160, examples=["Nair Digital Ventures Pvt Ltd"]
    )
    bank_name: str = Field(..., min_length=2, max_length=120, examples=["HDFC Bank"])
    ifsc: str = Field(..., min_length=11, max_length=11, examples=["HDFC0000128"])
    account_number: str = Field(..., min_length=9, max_length=24, examples=["50200098412351"])
    gstin: str | None = Field(default=None, examples=["27AABCN1518M1ZQ"])
    payout_rail: Literal["IMPS", "NEFT", "RTGS"] = Field(
        default="IMPS",
        examples=["IMPS", "NEFT", "RTGS"],
    )

    @field_validator("business_name", mode="before")
    @classmethod
    def _clean_business_name(cls, v: object) -> str:
        if not isinstance(v, str):
            raise ValueError("Business name must be a string.")
        cleaned = v.strip()
        if len(cleaned) < 2:
            raise ValueError("Business name must be at least 2 characters.")
        return cleaned

    @field_validator("bank_name", mode="before")
    @classmethod
    def _clean_bank_name(cls, v: object) -> str:
        if not isinstance(v, str):
            raise ValueError("Bank name must be a string.")
        cleaned = v.strip()
        if len(cleaned) < 2:
            raise ValueError("Bank name must be at least 2 characters.")
        return cleaned

    @field_validator("ifsc", mode="before")
    @classmethod
    def _validate_ifsc(cls, v: object) -> str:
        if not isinstance(v, str):
            raise ValueError("IFSC code must be a string.")
        return validate_ifsc(v)

    @field_validator("account_number", mode="before")
    @classmethod
    def _validate_account_number(cls, v: object) -> str:
        if not isinstance(v, str):
            raise ValueError("Account number must be a string.")
        return validate_account_number(v)

    @field_validator("gstin", mode="before")
    @classmethod
    def _validate_optional_gstin(cls, v: object) -> str | None:
        if v is None:
            return None
        if not isinstance(v, str):
            raise ValueError("GSTIN must be a string.")
        if not v.strip():
            return None
        return validate_gstin(v)

    @field_validator("payout_rail", mode="before")
    @classmethod
    def _normalize_payout_rail(cls, v: object) -> str:
        if v is None:
            return "IMPS"
        if not isinstance(v, str):
            raise ValueError("payout_rail must be a string.")
        return v.strip().upper()


class AddCardRequest(BaseModel):
    network: str = Field(default="RuPay", min_length=1, examples=["RuPay", "Visa", "Mastercard"])
    last4: str = Field(..., min_length=4, max_length=4, examples=["4821"])
    expiry: str = Field(..., min_length=4, max_length=7, examples=["08/29"])
    holder: str | None = Field(default=None, examples=["Aarav Sharma"])
    brand: str | None = Field(default=None, examples=["HDFC Millennia RuPay Platinum"])
    bank: str | None = Field(default=None, examples=["HDFC Bank"])


class AddVpaRequest(BaseModel):
    vpa: str = Field(..., min_length=3, examples=["aarav.sharma@okhdfcbank"])
    bank: str = Field(default="HDFC Bank", min_length=1, examples=["HDFC Bank"])
    primary: bool = Field(default=False)


class CreatePayoutRequest(BaseModel):
    model_config = ConfigDict(json_encoders={Decimal: str})

    amount: _PositiveDecimal
    account_number: str | None = Field(default=None, examples=["50200098412351"])
    ifsc: str | None = Field(default=None, examples=["HDFC0000128"])
    rail: str = Field(default="IMPS", examples=["IMPS", "NEFT", "RTGS"])
    currency: str = Field(default="INR", min_length=3, max_length=3, examples=["INR"])
    bank: str | None = Field(default=None, examples=["HDFC Bank"])

    @field_validator("amount", mode="before")
    @classmethod
    def coerce_payout_amount(cls, v: object) -> Decimal:
        if isinstance(v, float):
            return Decimal(str(v)).quantize(Decimal("0.01"))
        try:
            return Decimal(str(v)).quantize(Decimal("0.01"))
        except Exception as exc:
            raise ValueError(f"Invalid amount value: {v!r}") from exc

    @field_validator("currency", mode="before")
    @classmethod
    def normalize_payout_currency(cls, v: object) -> str:
        if v is None:
            return "INR"
        if isinstance(v, str):
            cleaned = v.strip().upper()
            return cleaned or "INR"
        raise ValueError("currency must be a 3-letter ISO 4217 code.")


class CreatePaymentLinkRequest(BaseModel):
    model_config = ConfigDict(json_encoders={Decimal: str})

    amount: _PositiveDecimal
    title: str | None = Field(default=None, examples=["Wholesale Invoice #IN-4092"])
    description: str | None = Field(default=None, examples=["Settlement Invoice"])
    expiry: str | None = Field(default="7d", examples=["24h", "7d", "30d"])
    reference_id: str | None = Field(default=None, examples=["lnk_in_4092"])
    url: str | None = Field(default=None)
    currency: str = Field(default="INR", min_length=3, max_length=3, examples=["INR"])

    @field_validator("amount", mode="before")
    @classmethod
    def coerce_link_amount(cls, v: object) -> Decimal:
        try:
            return Decimal(str(v)).quantize(Decimal("0.01"))
        except Exception as exc:
            raise ValueError(f"Invalid amount value: {v!r}") from exc

    @field_validator("currency", mode="before")
    @classmethod
    def normalize_link_currency(cls, v: object) -> str:
        if v is None:
            return "INR"
        if isinstance(v, str):
            cleaned = v.strip().upper()
            return cleaned or "INR"
        raise ValueError("currency must be a 3-letter ISO 4217 code.")


class CreateDisputeRequest(BaseModel):
    model_config = ConfigDict(json_encoders={Decimal: str})

    payment_id: str = Field(..., min_length=1, examples=["pmt_bharat_7b1928ca"])
    amount: _PositiveDecimal
    reason: str = Field(default="Disputed debit", min_length=1, examples=["Duplicate UPI debit"])
    currency: str = Field(default="INR", min_length=3, max_length=3, examples=["INR"])
    bank: str | None = Field(default=None, examples=["HDFC Bank"])

    @field_validator("amount", mode="before")
    @classmethod
    def coerce_dispute_amount(cls, v: object) -> Decimal:
        try:
            return Decimal(str(v)).quantize(Decimal("0.01"))
        except Exception as exc:
            raise ValueError(f"Invalid amount value: {v!r}") from exc

    @field_validator("currency", mode="before")
    @classmethod
    def normalize_dispute_currency(cls, v: object) -> str:
        if v is None:
            return "INR"
        if isinstance(v, str):
            cleaned = v.strip().upper()
            return cleaned or "INR"
        raise ValueError("currency must be a 3-letter ISO 4217 code.")


class ActivityLogRequest(BaseModel):
    model_config = ConfigDict(extra="allow")

    action: str = Field(..., min_length=1, max_length=128, examples=["page_view"])
    category: str | None = Field(default=None, examples=["navigation"])
    detail: str = Field(default="", max_length=1000)
    resource_type: str | None = Field(default=None)
    resource_id: str | None = Field(default=None)
    metadata: dict[str, Any] | None = Field(default=None)


ALLOWED_PUBLIC_TELEMETRY_ACTIONS: frozenset[str] = frozenset(
    {
        "page_view",
        "auth_view_loaded",
        "auth_tab_switched",
        "login_validation_failed",
        "signup_validation_failed",
        "demo_banner_viewed",
        "demo_banner_clicked",
        "demo_request_opened",
        "demo_validation_failed",
        "demo_status_polled",
        "theme_toggled",
        "currency_preview_changed",
        "portal_navigation",
    }
)


class PublicTelemetryEventRequest(BaseModel):
    """Strictly bounded schema for pre-auth/guest frontend telemetry events."""

    model_config = ConfigDict(extra="forbid")

    action: str = Field(..., min_length=1, max_length=64, examples=["auth_view_loaded"])
    category: Literal["navigation", "auth", "settings", "general"] | None = Field(
        default=None,
        examples=["auth"],
    )
    detail: str = Field(default="", max_length=300)
    resource_type: str | None = Field(default=None, max_length=48)
    resource_id: str | None = Field(default=None, max_length=80)
    metadata: dict[str, str | int | float | bool | None] | None = Field(default=None)

    @field_validator("action", mode="before")
    @classmethod
    def _validate_action(cls, v: object) -> str:
        if not isinstance(v, str):
            raise ValueError("action must be a string.")
        cleaned = v.strip().lower()
        if cleaned not in ALLOWED_PUBLIC_TELEMETRY_ACTIONS:
            raise ValueError(f"Unsupported public telemetry action: '{cleaned}'.")
        return cleaned

    @field_validator("category", mode="before")
    @classmethod
    def _normalize_category(cls, v: object) -> str | None:
        if v is None:
            return None
        if not isinstance(v, str):
            raise ValueError("category must be a string.")
        cleaned = v.strip().lower()
        return cleaned or None

    @field_validator("detail", mode="before")
    @classmethod
    def _clean_detail(cls, v: object) -> str:
        if v is None:
            return ""
        if not isinstance(v, str):
            raise ValueError("detail must be a string.")
        return v.strip()[:300]

    @field_validator("metadata")
    @classmethod
    def _validate_metadata_bounds(
        cls, v: dict[str, str | int | float | bool | None] | None
    ) -> dict[str, str | int | float | bool | None] | None:
        if v is None:
            return None
        if len(v) > 12:
            raise ValueError("metadata may contain at most 12 keys.")
        bounded: dict[str, str | int | float | bool | None] = {}
        for key, val in v.items():
            if not isinstance(key, str) or not key.strip() or len(key) > 48:
                raise ValueError("metadata keys must be non-empty strings up to 48 chars.")
            if isinstance(val, str) and len(val) > 160:
                raise ValueError("metadata string values must be at most 160 chars.")
            bounded[key.strip()] = val
        return bounded


# ---------------------------------------------------------------------------
# RFC 7807 Problem Details — used for 422 / 4xx domain errors
# ---------------------------------------------------------------------------


class ProblemDetail(BaseModel):
    """
    RFC 7807 Problem Details object.

    https://www.rfc-editor.org/rfc/rfc7807

    Used for domain-level error responses (card declined, duplicate, etc.)
    so clients can distinguish between framework validation failures
    (FastAPI's native 422) and domain-semantic rejections.
    """

    type: str = Field(
        ...,
        description="A URI identifying the problem type (e.g. 'payment-declined').",
        examples=["payment-declined", "duplicate-transaction"],
    )
    title: str = Field(
        ...,
        description="Short, human-readable summary of the problem type.",
        examples=["Gateway Rejected", "Duplicate Transaction"],
    )
    status: int = Field(..., description="HTTP status code.", examples=[422, 409])
    detail: str = Field(
        ..., description="Human-readable explanation specific to this occurrence."
    )
    instance: str | None = Field(
        None,
        description="URI identifying the specific resource that caused the error.",
    )
