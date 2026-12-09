"""
application/services/seed.py
----------------------------
Idempotent India-first synthetic account seeder.

Seeds ONLY the two demo personas:
  1. usr_merchant_bharat (Bharat Retail Digital Hub Pvt Ltd)
  2. usr_consumer_aarav (Aarav Sharma)

Newly registered users never inherit synthetic data; they start with empty state.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal
import uuid
from typing import Any

from core.security import hash_password
from domain.entities.ledger import LedgerEntry, LedgerTransaction
from domain.entities.payment import PaymentAggregate, PaymentStatus

_ACCOUNT_RECEIVABLE = "1100.ACCOUNTS_RECEIVABLE"
_ACCOUNT_GW_PAYABLE = "2100.GATEWAY_PAYABLE"


def _deterministic_uuid(seed_id: str) -> str:
    """Convert non-UUID seed identifiers into deterministic UUIDv5 strings for Postgres Uuid columns."""
    try:
        return str(uuid.UUID(seed_id))
    except (ValueError, AttributeError, TypeError):
        return str(uuid.uuid5(uuid.NAMESPACE_DNS, f"dppe:{seed_id}"))


async def seed_synthetic_accounts(store: Any) -> dict[str, bool]:
    """
    Idempotently seed `usr_merchant_bharat` and `usr_consumer_aarav` along with
    their India-first INR payments, ledger entries, and isolated state items.
    """
    now = datetime.now(timezone.utc)
    seeded = {"merchant": False, "consumer": False}

    # ------------------------------------------------------------------
    # 1. Merchant: Bharat Retail Digital Hub Pvt Ltd
    # ------------------------------------------------------------------
    merchant = await store.get_user_by_id("usr_merchant_bharat")
    if merchant is None:
        await store.create_user(
            {
                "id": "usr_merchant_bharat",
                "name": "Bharat Retail Digital Hub Pvt Ltd",
                "business_name": "Bharat Retail Digital Hub Pvt Ltd",
                "email": "merchant@bharatretail.in",
                "phone": "+91 98200 12345",
                "password_hash": hash_password("merchantPass2026"),
                "role": "merchant",
                "is_synthetic": True,
                "status": "APPROVED",
                "preferred_currency": "INR",
                "theme": "dark",
                "timezone": "Asia/Kolkata",
                "gateway_cascade": "HDFC Nodal -> ICICI Acquirer -> Axis Backup",
                "payout_rail": "IMPS",
                "wallet_balance": Decimal("6200500.00"),
                "bank_name": "HDFC Bank",
                "account_number": "50200098412351",
                "ifsc": "HDFC0000128",
                "vpa": "bharatretail@hdfcbank",
                "gstin": "27AABCB1518M1ZQ",
                "created_at": now - timedelta(days=45),
            }
        )
        seeded["merchant"] = True

    merchant_payments = [
        (
            "pmt_bharat_e92bf18a",
            "ord_in_8921f0e4",
            Decimal("48000.00"),
            PaymentStatus.CAPTURED,
            "gw_hdfc_nodal_44",
            Decimal("0.00"),
            timedelta(minutes=30),
        ),
        (
            "pmt_bharat_c10298ea",
            "ord_in_3310b991",
            Decimal("14250.00"),
            PaymentStatus.CAPTURED,
            "gw_icici_acq_19",
            Decimal("0.00"),
            timedelta(hours=1),
        ),
        (
            "pmt_bharat_94a71928",
            "ord_in_10298ea9",
            Decimal("32500.00"),
            PaymentStatus.PENDING,
            None,
            Decimal("0.00"),
            timedelta(hours=2),
        ),
        (
            "pmt_bharat_4f10a82b",
            "ord_in_94a71928",
            Decimal("8900.00"),
            PaymentStatus.CAPTURED,
            "gw_sbi_upi_switch",
            Decimal("0.00"),
            timedelta(hours=3),
        ),
        (
            "pmt_bharat_7b1928ca",
            "ord_in_551029aa",
            Decimal("1200.00"),
            PaymentStatus.REFUNDED,
            "gw_kotak_direct_08",
            Decimal("1200.00"),
            timedelta(hours=4),
        ),
        (
            "pmt_bharat_3d0918ca",
            "ord_in_672199bb",
            Decimal("64800.00"),
            PaymentStatus.CAPTURED,
            "gw_yesbank_3ds_21",
            Decimal("0.00"),
            timedelta(hours=5),
        ),
    ]

    for pid, txid, amt, status, gw_ref, refunded, age in merchant_payments:
        if await store.get_by_id(pid) is None:
            ts = now - age
            agg = PaymentAggregate(
                payment_id=pid,
                transaction_id=txid,
                idempotency_key=f"idem_{txid}",
                amount=amt,
                currency="INR",
                status=status,
                gateway_ref=gw_ref,
                amount_refunded=refunded,
                user_id="usr_merchant_bharat",
                created_at=ts,
                updated_at=ts,
            )
            await store.save_payment(agg)
            if status in (PaymentStatus.CAPTURED, PaymentStatus.REFUNDED):
                txn = LedgerTransaction.build(
                    reference=pid,
                    description=f"Bharat Retail INR settlement — {txid}",
                    entries=[
                        LedgerEntry.debit(
                            transaction_id=pid,
                            account_id=_ACCOUNT_RECEIVABLE,
                            amount=amt,
                            currency="INR",
                        ),
                        LedgerEntry.credit(
                            transaction_id=pid,
                            account_id=_ACCOUNT_GW_PAYABLE,
                            amount=amt,
                            currency="INR",
                        ),
                    ],
                )
                await store.add_ledger_transaction(txn)

    existing_merchant_items = await store.list_state_items("usr_merchant_bharat")
    if not existing_merchant_items:
        # 2 corporate cards
        await store.add_state_item(
            "usr_merchant_bharat",
            "card",
            {
                "brand": "HDFC Corporate RuPay Select",
                "network": "RuPay",
                "bank": "HDFC Bank",
                "last4": "4821",
                "expiry": "08/29",
                "token": "tok_hdfc_corp_4821",
                "status": "ACTIVE",
            },
            item_id="itm_bharat_card_1",
        )
        await store.add_state_item(
            "usr_merchant_bharat",
            "card",
            {
                "brand": "ICICI Business Visa Infinite",
                "network": "Visa",
                "bank": "ICICI Bank",
                "last4": "9104",
                "expiry": "11/28",
                "token": "tok_icici_corp_9104",
                "status": "ACTIVE",
            },
            item_id="itm_bharat_card_2",
        )
        # 2 VPAs
        await store.add_state_item(
            "usr_merchant_bharat",
            "vpa",
            {
                "vpa": "bharatretail@hdfcbank",
                "bank": "HDFC Bank",
                "primary": True,
                "status": "VERIFIED",
            },
            item_id="itm_bharat_vpa_1",
        )
        await store.add_state_item(
            "usr_merchant_bharat",
            "vpa",
            {
                "vpa": "bharatretail@icici",
                "bank": "ICICI Bank",
                "primary": False,
                "status": "VERIFIED",
            },
            item_id="itm_bharat_vpa_2",
        )
        # 2 payouts
        await store.add_state_item(
            "usr_merchant_bharat",
            "payout",
            {
                "payout_id": "po_hdfc_90124",
                "amount": "250000.00",
                "currency": "INR",
                "rail": "IMPS",
                "bank": "HDFC Bank",
                "ifsc": "HDFC0000128",
                "status": "SETTLED",
            },
            item_id="itm_bharat_payout_1",
        )
        await store.add_state_item(
            "usr_merchant_bharat",
            "payout",
            {
                "payout_id": "po_axis_90125",
                "amount": "145000.00",
                "currency": "INR",
                "rail": "NEFT",
                "bank": "Axis Bank",
                "ifsc": "UTIB0000054",
                "status": "SETTLED",
            },
            item_id="itm_bharat_payout_2",
        )
        # 1 payment link
        await store.add_state_item(
            "usr_merchant_bharat",
            "link",
            {
                "link_id": "lnk_bharat_fest01",
                "title": "Bharat Retail Wholesale Invoice #IN-4092",
                "amount": "18500.00",
                "currency": "INR",
                "url": "/checkout?ref=ord_in_lnk4092&amount=18500.00&cur=INR",
                "status": "ACTIVE",
            },
            item_id="itm_bharat_link_1",
        )
        # 1 dispute
        await store.add_state_item(
            "usr_merchant_bharat",
            "dispute",
            {
                "dispute_id": "dsp_in_77102",
                "payment_id": "pmt_bharat_7b1928ca",
                "amount": "1200.00",
                "currency": "INR",
                "reason": "Duplicate UPI AutoPay debit reported via Kotak Bank",
                "status": "RESOLVED",
                "bank": "Kotak Mahindra Bank",
            },
            item_id="itm_bharat_dispute_1",
        )

    # ------------------------------------------------------------------
    # 2. Consumer: Aarav Sharma
    # ------------------------------------------------------------------
    consumer = await store.get_user_by_id("usr_consumer_aarav")
    if consumer is None:
        await store.create_user(
            {
                "id": "usr_consumer_aarav",
                "name": "Aarav Sharma",
                "email": "aarav.sharma@okhdfcbank",
                "phone": "+91 98765 43210",
                "password_hash": hash_password("aaravPass2026"),
                "role": "consumer",
                "is_synthetic": True,
                "status": "ACTIVE",
                "preferred_currency": "INR",
                "theme": "dark",
                "timezone": "Asia/Kolkata",
                "gateway_cascade": "HDFC Nodal -> ICICI Acquirer -> Axis Backup",
                "payout_rail": "IMPS",
                "wallet_balance": Decimal("12850.00"),
                "bank_name": "HDFC Bank",
                "account_number": "50100088991122",
                "ifsc": "HDFC0000128",
                "vpa": "aarav.sharma@okhdfcbank",
                "business_name": None,
                "gstin": None,
                "created_at": now - timedelta(days=21),
            }
        )
        seeded["consumer"] = True

    consumer_payments = [
        (
            "pmt_aarav_1001",
            "ord_aarav_upi_1001",
            Decimal("1490.00"),
            PaymentStatus.CAPTURED,
            "gw_hdfc_upi_71",
            timedelta(minutes=45),
        ),
        (
            "pmt_aarav_1002",
            "ord_aarav_card_1002",
            Decimal("3299.00"),
            PaymentStatus.CAPTURED,
            "gw_sbi_cards_34",
            timedelta(hours=6),
        ),
        (
            "pmt_aarav_1003",
            "ord_aarav_upi_1003",
            Decimal("850.00"),
            PaymentStatus.CAPTURED,
            "gw_kotak_upi_12",
            timedelta(days=1),
        ),
    ]

    for pid, txid, amt, status, gw_ref, age in consumer_payments:
        if await store.get_by_id(pid) is None:
            ts = now - age
            agg = PaymentAggregate(
                payment_id=pid,
                transaction_id=txid,
                idempotency_key=f"idem_{txid}",
                amount=amt,
                currency="INR",
                status=status,
                gateway_ref=gw_ref,
                amount_refunded=Decimal("0.00"),
                user_id="usr_consumer_aarav",
                created_at=ts,
                updated_at=ts,
            )
            await store.save_payment(agg)
            txn = LedgerTransaction.build(
                reference=pid,
                description=f"Aarav Sharma UPI/Card payment — {txid}",
                entries=[
                    LedgerEntry.debit(
                        transaction_id=pid,
                        account_id=_ACCOUNT_RECEIVABLE,
                        amount=amt,
                        currency="INR",
                    ),
                    LedgerEntry.credit(
                        transaction_id=pid,
                        account_id=_ACCOUNT_GW_PAYABLE,
                        amount=amt,
                        currency="INR",
                    ),
                ],
            )
            await store.add_ledger_transaction(txn)

    existing_consumer_items = await store.list_state_items("usr_consumer_aarav")
    if not existing_consumer_items:
        # 2 cards
        await store.add_state_item(
            "usr_consumer_aarav",
            "card",
            {
                "brand": "HDFC Millennia RuPay Platinum",
                "network": "RuPay",
                "bank": "HDFC Bank",
                "last4": "5591",
                "expiry": "05/29",
                "token": "tok_hdfc_rupay_5591",
                "status": "ACTIVE",
            },
            item_id="itm_aarav_card_1",
        )
        await store.add_state_item(
            "usr_consumer_aarav",
            "card",
            {
                "brand": "SBI SimplyCLICK Visa",
                "network": "Visa",
                "bank": "State Bank of India",
                "last4": "3042",
                "expiry": "12/28",
                "token": "tok_sbi_visa_3042",
                "status": "ACTIVE",
            },
            item_id="itm_aarav_card_2",
        )
        # 2 VPAs
        await store.add_state_item(
            "usr_consumer_aarav",
            "vpa",
            {
                "vpa": "aarav.sharma@okhdfcbank",
                "bank": "HDFC Bank",
                "primary": True,
                "status": "VERIFIED",
            },
            item_id="itm_aarav_vpa_1",
        )
        await store.add_state_item(
            "usr_consumer_aarav",
            "vpa",
            {
                "vpa": "aarav.sharma@oksbi",
                "bank": "State Bank of India",
                "primary": False,
                "status": "VERIFIED",
            },
            item_id="itm_aarav_vpa_2",
        )

    return seeded


async def seed_synthetic_accounts_postgres() -> dict[str, bool]:
    """
    Idempotently seed the two synthetic demo personas (`usr_merchant_bharat` and
    `usr_consumer_aarav`), their INR payments, double-entry ledger lines, and
    isolated user state items into PostgreSQL.

    Safe to call at startup: checks existence cleanly and uses deterministic UUIDv5
    identifiers for PostgreSQL native `Uuid` columns.
    """
    from infrastructure.database.repositories.ledger import SqlAlchemyLedgerRepository
    from infrastructure.database.repositories.payment import SqlAlchemyPaymentRepository
    from infrastructure.database.repositories.user import SqlAlchemyUserRepository
    from infrastructure.database.session import async_session_maker

    now = datetime.now(timezone.utc)
    seeded = {"merchant": False, "consumer": False}

    async with async_session_maker() as session:
        async with session.begin():
            user_repo = SqlAlchemyUserRepository(session)
            payment_repo = SqlAlchemyPaymentRepository(session)
            ledger_repo = SqlAlchemyLedgerRepository(session)

            existing_merchant = await user_repo.get_by_id("usr_merchant_bharat")
            existing_consumer = await user_repo.get_by_id("usr_consumer_aarav")
            if existing_merchant is not None and existing_consumer is not None:
                return seeded

            if existing_merchant is None:
                await user_repo.create(
                    {
                        "id": "usr_merchant_bharat",
                        "name": "Bharat Retail Digital Hub Pvt Ltd",
                        "business_name": "Bharat Retail Digital Hub Pvt Ltd",
                        "email": "merchant@bharatretail.in",
                        "phone": "+91 98200 12345",
                        "password_hash": hash_password("merchantPass2026"),
                        "role": "merchant",
                        "is_synthetic": True,
                        "status": "APPROVED",
                        "preferred_currency": "INR",
                        "theme": "dark",
                        "timezone": "Asia/Kolkata",
                        "gateway_cascade": "HDFC Nodal -> ICICI Acquirer -> Axis Backup",
                        "payout_rail": "IMPS",
                        "wallet_balance": Decimal("6200500.00"),
                        "bank_name": "HDFC Bank",
                        "account_number": "50200098412351",
                        "ifsc": "HDFC0000128",
                        "vpa": "bharatretail@hdfcbank",
                        "gstin": "27AABCB1518M1ZQ",
                        "created_at": now - timedelta(days=45),
                    }
                )
                seeded["merchant"] = True

                merchant_payments = [
                    (
                        "pmt_bharat_e92bf18a",
                        "ord_in_8921f0e4",
                        Decimal("48000.00"),
                        PaymentStatus.CAPTURED,
                        "gw_hdfc_nodal_44",
                        Decimal("0.00"),
                        timedelta(minutes=30),
                    ),
                    (
                        "pmt_bharat_c10298ea",
                        "ord_in_3310b991",
                        Decimal("14250.00"),
                        PaymentStatus.CAPTURED,
                        "gw_icici_acq_19",
                        Decimal("0.00"),
                        timedelta(hours=1),
                    ),
                    (
                        "pmt_bharat_94a71928",
                        "ord_in_10298ea9",
                        Decimal("32500.00"),
                        PaymentStatus.PENDING,
                        None,
                        Decimal("0.00"),
                        timedelta(hours=2),
                    ),
                    (
                        "pmt_bharat_4f10a82b",
                        "ord_in_94a71928",
                        Decimal("8900.00"),
                        PaymentStatus.CAPTURED,
                        "gw_sbi_upi_switch",
                        Decimal("0.00"),
                        timedelta(hours=3),
                    ),
                    (
                        "pmt_bharat_7b1928ca",
                        "ord_in_551029aa",
                        Decimal("1200.00"),
                        PaymentStatus.REFUNDED,
                        "gw_kotak_direct_08",
                        Decimal("1200.00"),
                        timedelta(hours=4),
                    ),
                    (
                        "pmt_bharat_3d0918ca",
                        "ord_in_672199bb",
                        Decimal("64800.00"),
                        PaymentStatus.CAPTURED,
                        "gw_yesbank_3ds_21",
                        Decimal("0.00"),
                        timedelta(hours=5),
                    ),
                ]

                for raw_pid, txid, amt, status, gw_ref, refunded, age in merchant_payments:
                    pg_pid = _deterministic_uuid(raw_pid)
                    if await payment_repo.get_by_payment_id(pg_pid) is None and await payment_repo.get(txid) is None:
                        ts = now - age
                        agg = PaymentAggregate(
                            payment_id=pg_pid,
                            transaction_id=txid,
                            idempotency_key=f"idem_{txid}",
                            amount=amt,
                            currency="INR",
                            status=status,
                            gateway_ref=gw_ref,
                            amount_refunded=refunded,
                            user_id="usr_merchant_bharat",
                            created_at=ts,
                            updated_at=ts,
                        )
                        await payment_repo.add(agg)
                        if status in (PaymentStatus.CAPTURED, PaymentStatus.REFUNDED):
                            txn_id = _deterministic_uuid(f"ltx:{raw_pid}")
                            txn = LedgerTransaction.build(
                                transaction_id=txn_id,
                                reference=pg_pid,
                                description=f"Bharat Retail INR settlement — {txid}",
                                entries=[
                                    LedgerEntry(
                                        id=_deterministic_uuid(f"le:debit:{raw_pid}"),
                                        transaction_id=txn_id,
                                        account_id=_ACCOUNT_RECEIVABLE,
                                        amount=amt,
                                        currency="INR",
                                    ),
                                    LedgerEntry(
                                        id=_deterministic_uuid(f"le:credit:{raw_pid}"),
                                        transaction_id=txn_id,
                                        account_id=_ACCOUNT_GW_PAYABLE,
                                        amount=-amt,
                                        currency="INR",
                                    ),
                                ],
                            )
                            await ledger_repo.add(txn)

                existing_merchant_items = await user_repo.list_state_items("usr_merchant_bharat")
                if not existing_merchant_items:
                    await user_repo.add_state_item(
                        "usr_merchant_bharat",
                        "card",
                        {
                            "brand": "HDFC Corporate RuPay Select",
                            "network": "RuPay",
                            "bank": "HDFC Bank",
                            "last4": "4821",
                            "expiry": "08/29",
                            "token": "tok_hdfc_corp_4821",
                            "status": "ACTIVE",
                        },
                        item_id="itm_bharat_card_1",
                    )
                    await user_repo.add_state_item(
                        "usr_merchant_bharat",
                        "card",
                        {
                            "brand": "ICICI Business Visa Infinite",
                            "network": "Visa",
                            "bank": "ICICI Bank",
                            "last4": "9104",
                            "expiry": "11/28",
                            "token": "tok_icici_corp_9104",
                            "status": "ACTIVE",
                        },
                        item_id="itm_bharat_card_2",
                    )
                    await user_repo.add_state_item(
                        "usr_merchant_bharat",
                        "vpa",
                        {
                            "vpa": "bharatretail@hdfcbank",
                            "bank": "HDFC Bank",
                            "primary": True,
                            "status": "VERIFIED",
                        },
                        item_id="itm_bharat_vpa_1",
                    )
                    await user_repo.add_state_item(
                        "usr_merchant_bharat",
                        "vpa",
                        {
                            "vpa": "bharatretail@icici",
                            "bank": "ICICI Bank",
                            "primary": False,
                            "status": "VERIFIED",
                        },
                        item_id="itm_bharat_vpa_2",
                    )
                    await user_repo.add_state_item(
                        "usr_merchant_bharat",
                        "payout",
                        {
                            "payout_id": "po_hdfc_90124",
                            "amount": "250000.00",
                            "currency": "INR",
                            "rail": "IMPS",
                            "bank": "HDFC Bank",
                            "ifsc": "HDFC0000128",
                            "status": "SETTLED",
                        },
                        item_id="itm_bharat_payout_1",
                    )
                    await user_repo.add_state_item(
                        "usr_merchant_bharat",
                        "payout",
                        {
                            "payout_id": "po_axis_90125",
                            "amount": "145000.00",
                            "currency": "INR",
                            "rail": "NEFT",
                            "bank": "Axis Bank",
                            "ifsc": "UTIB0000054",
                            "status": "SETTLED",
                        },
                        item_id="itm_bharat_payout_2",
                    )
                    await user_repo.add_state_item(
                        "usr_merchant_bharat",
                        "link",
                        {
                            "link_id": "lnk_bharat_fest01",
                            "title": "Bharat Retail Wholesale Invoice #IN-4092",
                            "amount": "18500.00",
                            "currency": "INR",
                            "url": "/checkout?ref=ord_in_lnk4092&amount=18500.00&cur=INR",
                            "status": "ACTIVE",
                        },
                        item_id="itm_bharat_link_1",
                    )
                    await user_repo.add_state_item(
                        "usr_merchant_bharat",
                        "dispute",
                        {
                            "dispute_id": "dsp_in_77102",
                            "payment_id": _deterministic_uuid("pmt_bharat_7b1928ca"),
                            "amount": "1200.00",
                            "currency": "INR",
                            "reason": "Duplicate UPI AutoPay debit reported via Kotak Bank",
                            "status": "RESOLVED",
                            "bank": "Kotak Mahindra Bank",
                        },
                        item_id="itm_bharat_dispute_1",
                    )

            if existing_consumer is None:
                await user_repo.create(
                    {
                        "id": "usr_consumer_aarav",
                        "name": "Aarav Sharma",
                        "email": "aarav.sharma@okhdfcbank",
                        "phone": "+91 98765 43210",
                        "password_hash": hash_password("aaravPass2026"),
                        "role": "consumer",
                        "is_synthetic": True,
                        "status": "ACTIVE",
                        "preferred_currency": "INR",
                        "theme": "dark",
                        "timezone": "Asia/Kolkata",
                        "gateway_cascade": "HDFC Nodal -> ICICI Acquirer -> Axis Backup",
                        "payout_rail": "IMPS",
                        "wallet_balance": Decimal("12850.00"),
                        "bank_name": "HDFC Bank",
                        "account_number": "50100088991122",
                        "ifsc": "HDFC0000128",
                        "vpa": "aarav.sharma@okhdfcbank",
                        "business_name": None,
                        "gstin": None,
                        "created_at": now - timedelta(days=21),
                    }
                )
                seeded["consumer"] = True

                consumer_payments = [
                    (
                        "pmt_aarav_1001",
                        "ord_aarav_upi_1001",
                        Decimal("1490.00"),
                        PaymentStatus.CAPTURED,
                        "gw_hdfc_upi_71",
                        timedelta(minutes=45),
                    ),
                    (
                        "pmt_aarav_1002",
                        "ord_aarav_card_1002",
                        Decimal("3299.00"),
                        PaymentStatus.CAPTURED,
                        "gw_sbi_cards_34",
                        timedelta(hours=6),
                    ),
                    (
                        "pmt_aarav_1003",
                        "ord_aarav_upi_1003",
                        Decimal("850.00"),
                        PaymentStatus.CAPTURED,
                        "gw_kotak_upi_12",
                        timedelta(days=1),
                    ),
                ]

                for raw_pid, txid, amt, status, gw_ref, age in consumer_payments:
                    pg_pid = _deterministic_uuid(raw_pid)
                    if await payment_repo.get_by_payment_id(pg_pid) is None and await payment_repo.get(txid) is None:
                        ts = now - age
                        agg = PaymentAggregate(
                            payment_id=pg_pid,
                            transaction_id=txid,
                            idempotency_key=f"idem_{txid}",
                            amount=amt,
                            currency="INR",
                            status=status,
                            gateway_ref=gw_ref,
                            amount_refunded=Decimal("0.00"),
                            user_id="usr_consumer_aarav",
                            created_at=ts,
                            updated_at=ts,
                        )
                        await payment_repo.add(agg)
                        txn_id = _deterministic_uuid(f"ltx:{raw_pid}")
                        txn = LedgerTransaction.build(
                            transaction_id=txn_id,
                            reference=pg_pid,
                            description=f"Aarav Sharma UPI/Card payment — {txid}",
                            entries=[
                                LedgerEntry(
                                    id=_deterministic_uuid(f"le:debit:{raw_pid}"),
                                    transaction_id=txn_id,
                                    account_id=_ACCOUNT_RECEIVABLE,
                                    amount=amt,
                                    currency="INR",
                                ),
                                LedgerEntry(
                                    id=_deterministic_uuid(f"le:credit:{raw_pid}"),
                                    transaction_id=txn_id,
                                    account_id=_ACCOUNT_GW_PAYABLE,
                                    amount=-amt,
                                    currency="INR",
                                ),
                            ],
                        )
                        await ledger_repo.add(txn)

                existing_consumer_items = await user_repo.list_state_items("usr_consumer_aarav")
                if not existing_consumer_items:
                    await user_repo.add_state_item(
                        "usr_consumer_aarav",
                        "card",
                        {
                            "brand": "HDFC Millennia RuPay Platinum",
                            "network": "RuPay",
                            "bank": "HDFC Bank",
                            "last4": "5591",
                            "expiry": "05/29",
                            "token": "tok_hdfc_rupay_5591",
                            "status": "ACTIVE",
                        },
                        item_id="itm_aarav_card_1",
                    )
                    await user_repo.add_state_item(
                        "usr_consumer_aarav",
                        "card",
                        {
                            "brand": "SBI SimplyCLICK Visa",
                            "network": "Visa",
                            "bank": "State Bank of India",
                            "last4": "3042",
                            "expiry": "12/28",
                            "token": "tok_sbi_visa_3042",
                            "status": "ACTIVE",
                        },
                        item_id="itm_aarav_card_2",
                    )
                    await user_repo.add_state_item(
                        "usr_consumer_aarav",
                        "vpa",
                        {
                            "vpa": "aarav.sharma@okhdfcbank",
                            "bank": "HDFC Bank",
                            "primary": True,
                            "status": "VERIFIED",
                        },
                        item_id="itm_aarav_vpa_1",
                    )
                    await user_repo.add_state_item(
                        "usr_consumer_aarav",
                        "vpa",
                        {
                            "vpa": "aarav.sharma@oksbi",
                            "bank": "State Bank of India",
                            "primary": False,
                            "status": "VERIFIED",
                        },
                        item_id="itm_aarav_vpa_2",
                    )

    return seeded
