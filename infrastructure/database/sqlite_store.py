"""
infrastructure/database/sqlite_store.py
---------------------------------------
Async SQLite persistence store (stdlib sqlite3 via asyncio.to_thread + asyncio.Lock).
Provides offline-capable persistence for users, payments, double-entry ledger,
transactional outbox, per-user state items, and activity logs.
"""
from __future__ import annotations

import asyncio
import json
import sqlite3
import uuid
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any

from sqlalchemy.exc import IntegrityError

from core.config import settings
from core.security import (
    STATE_PAYLOAD_SENSITIVE_KEYS,
    USER_SENSITIVE_FIELDS,
    decrypt_owner_state_payload,
    decrypt_owner_value,
    encrypt_owner_state_payload,
    encrypt_owner_value,
    is_encrypted_value,
)
from core.validators import validate_phone
from domain.entities.ledger import LedgerEntry, LedgerTransaction
from domain.entities.payment import PaymentAggregate, PaymentStatus
from domain.interfaces.ledger_repository import AbstractLedgerRepository
from domain.interfaces.outbox import AbstractOutboxRepository
from domain.interfaces.repository import AbstractPaymentRepository
from infrastructure.external.gateway_client import gateway_client


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _parse_dt(value: str | datetime | None) -> datetime:
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=timezone.utc)
    if not value:
        return datetime.now(timezone.utc)
    dt = datetime.fromisoformat(value)
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def _encrypt_user_field(user_id: str, field_name: str, value: Any) -> str | None:
    if value is None:
        return None
    text = value if isinstance(value, str) else str(value)
    if text == "":
        return None
    return encrypt_owner_value(user_id, field_name, text)


class LocalSqliteStore:
    """
    Thread-safe, async SQLite store backed by Python stdlib `sqlite3`
    via `asyncio.to_thread` and serialized with `asyncio.Lock`.
    """

    def __init__(self, db_path: str | None = None, *, auto_seed: bool = True) -> None:
        self.db_path = db_path or settings.LOCAL_DB_PATH
        self.auto_seed = auto_seed
        self._db_lock = asyncio.Lock()
        self._init_lock = asyncio.Lock()
        self._initialized = False
        self._seeding_task: asyncio.Task[Any] | None = None
        self._conn: sqlite3.Connection | None = None

    def _get_conn_sync(self) -> sqlite3.Connection:
        if self._conn is None:
            if self.db_path != ":memory:":
                Path(self.db_path).parent.mkdir(parents=True, exist_ok=True)
            conn = sqlite3.connect(self.db_path, check_same_thread=False)
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA foreign_keys = ON;")
            if self.db_path != ":memory:":
                conn.execute("PRAGMA journal_mode = WAL;")
            self._conn = conn
        return self._conn

    async def _run_sync(self, fn: Any, *args: Any, **kwargs: Any) -> Any:
        async with self._db_lock:
            return await asyncio.to_thread(fn, *args, **kwargs)

    def _init_schema_sync(self) -> None:
        conn = self._get_conn_sync()
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS users (
                id TEXT PRIMARY KEY,
                name TEXT NOT NULL,
                email TEXT NOT NULL UNIQUE,
                phone TEXT,
                password_hash TEXT NOT NULL,
                role TEXT NOT NULL DEFAULT 'consumer',
                is_synthetic INTEGER NOT NULL DEFAULT 0,
                status TEXT NOT NULL DEFAULT 'ACTIVE',
                preferred_currency TEXT NOT NULL DEFAULT 'INR',
                theme TEXT NOT NULL DEFAULT 'dark',
                timezone TEXT NOT NULL DEFAULT 'Asia/Kolkata',
                gateway_cascade TEXT NOT NULL DEFAULT 'HDFC Nodal -> ICICI Acquirer -> Axis Backup',
                payout_rail TEXT NOT NULL DEFAULT 'IMPS',
                wallet_balance TEXT NOT NULL DEFAULT '0.0000',
                bank_name TEXT,
                account_number TEXT,
                ifsc TEXT,
                vpa TEXT,
                business_name TEXT,
                gstin TEXT,
                created_at TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS ix_users_email ON users(email);

            CREATE TABLE IF NOT EXISTS payments (
                payment_id TEXT PRIMARY KEY,
                transaction_id TEXT NOT NULL UNIQUE,
                idempotency_key TEXT NOT NULL UNIQUE,
                user_id TEXT,
                amount TEXT NOT NULL,
                currency TEXT NOT NULL,
                amount_refunded TEXT NOT NULL DEFAULT '0.00',
                status TEXT NOT NULL,
                gateway_ref TEXT,
                failure_reason TEXT,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS ix_payments_user_id ON payments(user_id);
            CREATE INDEX IF NOT EXISTS ix_payments_status ON payments(status);
            CREATE INDEX IF NOT EXISTS ix_payments_created_at ON payments(created_at);

            CREATE TABLE IF NOT EXISTS ledger_transactions (
                id TEXT PRIMARY KEY,
                reference_id TEXT NOT NULL,
                description TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS ix_ledger_transactions_ref ON ledger_transactions(reference_id);

            CREATE TABLE IF NOT EXISTS ledger_entries (
                id TEXT PRIMARY KEY,
                transaction_id TEXT NOT NULL,
                account_id TEXT NOT NULL,
                amount TEXT NOT NULL,
                currency TEXT NOT NULL,
                created_at TEXT NOT NULL,
                FOREIGN KEY (transaction_id) REFERENCES ledger_transactions(id) ON DELETE CASCADE
            );
            CREATE INDEX IF NOT EXISTS ix_ledger_entries_txn ON ledger_entries(transaction_id);

            CREATE TABLE IF NOT EXISTS outbox_events (
                id TEXT PRIMARY KEY,
                aggregate_type TEXT NOT NULL,
                aggregate_id TEXT NOT NULL,
                event_type TEXT NOT NULL,
                payload TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'PENDING',
                retry_count INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS ix_outbox_status ON outbox_events(status);

            CREATE TABLE IF NOT EXISTS user_state_items (
                id TEXT PRIMARY KEY,
                user_id TEXT NOT NULL,
                item_type TEXT NOT NULL,
                payload_json TEXT NOT NULL DEFAULT '{}',
                created_at TEXT NOT NULL,
                FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE
            );
            CREATE INDEX IF NOT EXISTS ix_user_state_user_type ON user_state_items(user_id, item_type);

            CREATE TABLE IF NOT EXISTS activity_logs (
                id TEXT PRIMARY KEY,
                user_id TEXT,
                user_email TEXT,
                user_name TEXT,
                user_role TEXT,
                action TEXT NOT NULL,
                category TEXT NOT NULL DEFAULT 'general',
                resource_type TEXT,
                resource_id TEXT,
                detail TEXT NOT NULL DEFAULT '',
                metadata_json TEXT NOT NULL DEFAULT '{}',
                ip_address TEXT,
                created_at TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS ix_activity_logs_user_id ON activity_logs(user_id);
            CREATE INDEX IF NOT EXISTS ix_activity_logs_created_at ON activity_logs(created_at);
            CREATE INDEX IF NOT EXISTS ix_activity_logs_category ON activity_logs(category);

            CREATE TABLE IF NOT EXISTS demo_access_requests (
                id TEXT PRIMARY KEY,
                user_id TEXT,
                name TEXT NOT NULL,
                email TEXT NOT NULL,
                phone TEXT NOT NULL,
                requested_role TEXT NOT NULL DEFAULT 'walkthrough',
                reason TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'PENDING',
                grant_token TEXT,
                admin_note TEXT,
                reviewed_at TEXT,
                created_at TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS ix_demo_req_user_id ON demo_access_requests(user_id);
            CREATE INDEX IF NOT EXISTS ix_demo_req_email ON demo_access_requests(email);
            CREATE INDEX IF NOT EXISTS ix_demo_req_status ON demo_access_requests(status);
            CREATE INDEX IF NOT EXISTS ix_demo_req_grant_token ON demo_access_requests(grant_token);
            CREATE INDEX IF NOT EXISTS ix_demo_req_created_at ON demo_access_requests(created_at);
            """
        )
        # Upgrade any pre-existing unencrypted synthetic/legacy rows at rest
        migrated = False
        user_rows = conn.execute(
            "SELECT id, phone, account_number, ifsc, vpa, gstin FROM users"
        ).fetchall()
        for urow in user_rows:
            uid = urow["id"]
            updates: list[str] = []
            params: list[Any] = []
            for field in USER_SENSITIVE_FIELDS:
                val = urow[field]
                if isinstance(val, str) and val != "" and not is_encrypted_value(val):
                    updates.append(f"{field} = ?")
                    params.append(encrypt_owner_value(uid, field, val))
            if updates:
                params.append(uid)
                conn.execute(
                    f"UPDATE users SET {', '.join(updates)} WHERE id = ?",
                    tuple(params),
                )
                migrated = True

        item_rows = conn.execute(
            "SELECT id, user_id, item_type, payload_json FROM user_state_items"
        ).fetchall()
        for irow in item_rows:
            try:
                payload = json.loads(irow["payload_json"]) if irow["payload_json"] else {}
            except Exception:
                continue
            if isinstance(payload, dict) and any(
                isinstance(payload.get(k), str) and payload.get(k) != "" and not is_encrypted_value(payload.get(k))
                for k in STATE_PAYLOAD_SENSITIVE_KEYS
            ):
                enc_payload = encrypt_owner_state_payload(irow["user_id"], irow["item_type"], payload)
                conn.execute(
                    "UPDATE user_state_items SET payload_json = ? WHERE id = ?",
                    (json.dumps(enc_payload), irow["id"]),
                )
                migrated = True

        demo_rows = conn.execute("SELECT id, phone FROM demo_access_requests").fetchall()
        for drow in demo_rows:
            dphone = drow["phone"]
            if isinstance(dphone, str) and dphone != "" and not is_encrypted_value(dphone):
                enc_dphone = encrypt_owner_value(f"demo:{drow['id']}", "phone", dphone)
                conn.execute(
                    "UPDATE demo_access_requests SET phone = ? WHERE id = ?",
                    (enc_dphone, drow["id"]),
                )
                migrated = True

        if migrated or True:
            conn.commit()

    async def ensure_initialized(self) -> None:
        if self._initialized:
            return
        if self._seeding_task is asyncio.current_task():
            return
        async with self._init_lock:
            if self._initialized:
                return
            await self._run_sync(self._init_schema_sync)
            if self.auto_seed:
                self._seeding_task = asyncio.current_task()
                try:
                    from application.services.seed import seed_synthetic_accounts
                    await seed_synthetic_accounts(self)
                finally:
                    self._seeding_task = None
            self._initialized = True

    async def close(self) -> None:
        def _close_sync() -> None:
            if self._conn is not None:
                self._conn.close()
                self._conn = None

        await self._run_sync(_close_sync)
        self._initialized = False

    # ------------------------------------------------------------------
    # Row mappers
    # ------------------------------------------------------------------

    @staticmethod
    def _row_to_user(row: sqlite3.Row, *, actor_id: str | None = None) -> dict[str, Any]:
        uid = row["id"]
        phone = row["phone"]
        account_number = row["account_number"]
        ifsc = row["ifsc"]
        vpa = row["vpa"]
        gstin = row["gstin"]
        if actor_id is not None:
            phone = decrypt_owner_value(uid, "phone", phone, actor_id=actor_id)
            account_number = decrypt_owner_value(uid, "account_number", account_number, actor_id=actor_id)
            ifsc = decrypt_owner_value(uid, "ifsc", ifsc, actor_id=actor_id)
            vpa = decrypt_owner_value(uid, "vpa", vpa, actor_id=actor_id)
            gstin = decrypt_owner_value(uid, "gstin", gstin, actor_id=actor_id)
        return {
            "id": uid,
            "name": row["name"],
            "email": row["email"],
            "phone": phone,
            "password_hash": row["password_hash"],
            "role": row["role"],
            "is_synthetic": bool(row["is_synthetic"]),
            "status": row["status"],
            "preferred_currency": row["preferred_currency"],
            "theme": row["theme"],
            "timezone": row["timezone"],
            "gateway_cascade": row["gateway_cascade"],
            "payout_rail": row["payout_rail"],
            "wallet_balance": str(Decimal(str(row["wallet_balance"])).quantize(Decimal("0.01"))),
            "bank_name": row["bank_name"],
            "account_number": account_number,
            "ifsc": ifsc,
            "vpa": vpa,
            "business_name": row["business_name"],
            "gstin": gstin,
            "created_at": row["created_at"],
        }

    @staticmethod
    def _row_to_payment(row: sqlite3.Row) -> PaymentAggregate:
        return PaymentAggregate(
            payment_id=row["payment_id"],
            transaction_id=row["transaction_id"],
            idempotency_key=row["idempotency_key"],
            amount=Decimal(str(row["amount"])),
            currency=row["currency"],
            status=PaymentStatus(row["status"]),
            gateway_ref=row["gateway_ref"],
            failure_reason=row["failure_reason"],
            amount_refunded=Decimal(str(row["amount_refunded"])),
            user_id=row["user_id"],
            created_at=_parse_dt(row["created_at"]),
            updated_at=_parse_dt(row["updated_at"]),
        )

    @staticmethod
    def _row_to_state_item(row: sqlite3.Row, *, actor_id: str | None = None) -> dict[str, Any]:
        try:
            payload = json.loads(row["payload_json"]) if row["payload_json"] else {}
        except Exception:
            payload = {}
        if actor_id is not None and isinstance(payload, dict):
            payload = decrypt_owner_state_payload(
                row["user_id"],
                row["item_type"],
                payload,
                actor_id=actor_id,
            )
        return {
            "id": row["id"],
            "user_id": row["user_id"],
            "item_type": row["item_type"],
            "payload": payload,
            "created_at": row["created_at"],
        }

    @staticmethod
    def _row_to_activity(row: sqlite3.Row) -> dict[str, Any]:
        try:
            metadata = json.loads(row["metadata_json"]) if row["metadata_json"] else {}
        except Exception:
            metadata = {}
        return {
            "id": row["id"],
            "user_id": row["user_id"],
            "user_email": row["user_email"],
            "user_name": row["user_name"],
            "user_role": row["user_role"],
            "action": row["action"],
            "category": row["category"],
            "resource_type": row["resource_type"],
            "resource_id": row["resource_id"],
            "detail": row["detail"],
            "metadata": metadata,
            "ip_address": row["ip_address"],
            "created_at": row["created_at"],
        }

    @staticmethod
    def _row_to_demo_request(row: sqlite3.Row) -> dict[str, Any]:
        owner_id = f"demo:{row['id']}"
        try:
            phone = decrypt_owner_value(owner_id, "phone", row["phone"], actor_id=owner_id)
        except PermissionError:
            phone = None
        return {
            "id": row["id"],
            "user_id": row["user_id"],
            "name": row["name"],
            "email": row["email"],
            "phone": phone,
            "requested_role": row["requested_role"],
            "reason": row["reason"],
            "status": row["status"],
            "grant_token": row["grant_token"],
            "admin_note": row["admin_note"],
            "reviewed_at": row["reviewed_at"],
            "created_at": row["created_at"],
        }

    # ------------------------------------------------------------------
    # Users
    # ------------------------------------------------------------------

    async def get_user_by_id(self, user_id: str) -> dict[str, Any] | None:
        await self.ensure_initialized()

        def _op() -> dict[str, Any] | None:
            conn = self._get_conn_sync()
            row = conn.execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone()
            return self._row_to_user(row, actor_id=row["id"]) if row else None

        return await self._run_sync(_op)

    async def get_user_by_email(self, email: str) -> dict[str, Any] | None:
        await self.ensure_initialized()
        normalized = email.strip().lower()

        def _op() -> dict[str, Any] | None:
            conn = self._get_conn_sync()
            row = conn.execute(
                "SELECT * FROM users WHERE LOWER(email) = ?", (normalized,)
            ).fetchone()
            return self._row_to_user(row, actor_id=row["id"]) if row else None

        return await self._run_sync(_op)

    async def get_user_by_identifier(self, identifier: str) -> dict[str, Any] | None:
        await self.ensure_initialized()
        cleaned = identifier.strip()
        if not cleaned:
            return None
        lowered = cleaned.lower()
        phone_candidates = [cleaned]
        try:
            normalized_phone = validate_phone(cleaned)
            if normalized_phone not in phone_candidates:
                phone_candidates.append(normalized_phone)
        except ValueError:
            pass

        def _op() -> dict[str, Any] | None:
            conn = self._get_conn_sync()
            email_row = conn.execute(
                "SELECT * FROM users WHERE LOWER(email) = ?",
                (lowered,),
            ).fetchone()
            if email_row:
                return self._row_to_user(email_row, actor_id=email_row["id"])

            rows = conn.execute(
                "SELECT * FROM users ORDER BY created_at DESC"
            ).fetchall()
            for row in rows:
                uid = row["id"]
                try:
                    dec_vpa = decrypt_owner_value(uid, "vpa", row["vpa"], actor_id=uid)
                    dec_phone = decrypt_owner_value(uid, "phone", row["phone"], actor_id=uid)
                except PermissionError:
                    continue
                if dec_vpa and dec_vpa.strip().lower() == lowered:
                    return self._row_to_user(row, actor_id=uid)
                if dec_phone:
                    compact_phone = dec_phone.replace(" ", "").replace("-", "")
                    if dec_phone in phone_candidates or compact_phone in phone_candidates:
                        return self._row_to_user(row, actor_id=uid)
            return None

        return await self._run_sync(_op)

    async def list_users(self, limit: int = 100, offset: int = 0) -> list[dict[str, Any]]:
        await self.ensure_initialized()

        def _op() -> list[dict[str, Any]]:
            conn = self._get_conn_sync()
            rows = conn.execute(
                "SELECT * FROM users ORDER BY created_at DESC LIMIT ? OFFSET ?",
                (limit, offset),
            ).fetchall()
            return [self._row_to_user(r) for r in rows]

        return await self._run_sync(_op)

    async def create_user(self, user_data: dict[str, Any]) -> dict[str, Any]:
        await self.ensure_initialized()
        user_id = user_data.get("id") or f"usr_{uuid.uuid4().hex[:12]}"
        created_at = user_data.get("created_at")
        if isinstance(created_at, datetime):
            created_at_str = created_at.isoformat()
        elif isinstance(created_at, str) and created_at:
            created_at_str = created_at
        else:
            created_at_str = _now_iso()

        wallet_bal = str(Decimal(str(user_data.get("wallet_balance", "0.00"))).quantize(Decimal("0.0001")))

        def _op() -> dict[str, Any]:
            conn = self._get_conn_sync()
            conn.execute(
                """
                INSERT INTO users (
                    id, name, email, phone, password_hash, role, is_synthetic, status,
                    preferred_currency, theme, timezone, gateway_cascade, payout_rail,
                    wallet_balance, bank_name, account_number, ifsc, vpa,
                    business_name, gstin, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    user_id,
                    user_data["name"],
                    user_data["email"].strip().lower(),
                    _encrypt_user_field(user_id, "phone", user_data.get("phone")),
                    user_data["password_hash"],
                    user_data.get("role", "consumer"),
                    1 if user_data.get("is_synthetic", False) else 0,
                    user_data.get("status", "ACTIVE"),
                    user_data.get("preferred_currency", "INR"),
                    user_data.get("theme", "dark"),
                    user_data.get("timezone", "Asia/Kolkata"),
                    user_data.get(
                        "gateway_cascade",
                        "HDFC Nodal -> ICICI Acquirer -> Axis Backup",
                    ),
                    user_data.get("payout_rail", "IMPS"),
                    wallet_bal,
                    user_data.get("bank_name"),
                    _encrypt_user_field(user_id, "account_number", user_data.get("account_number")),
                    _encrypt_user_field(user_id, "ifsc", user_data.get("ifsc")),
                    _encrypt_user_field(user_id, "vpa", user_data.get("vpa")),
                    user_data.get("business_name"),
                    _encrypt_user_field(user_id, "gstin", user_data.get("gstin")),
                    created_at_str,
                ),
            )
            conn.commit()
            row = conn.execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone()
            return self._row_to_user(row, actor_id=user_id)

        return await self._run_sync(_op)

    async def update_user(self, user_id: str, updates: dict[str, Any]) -> dict[str, Any] | None:
        await self.ensure_initialized()
        allowed = {
            "name",
            "phone",
            "role",
            "status",
            "preferred_currency",
            "theme",
            "timezone",
            "gateway_cascade",
            "payout_rail",
            "wallet_balance",
            "bank_name",
            "account_number",
            "ifsc",
            "vpa",
            "business_name",
            "gstin",
            "password_hash",
        }
        filtered = {k: v for k, v in updates.items() if k in allowed}

        def _op() -> dict[str, Any] | None:
            conn = self._get_conn_sync()
            existing = conn.execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone()
            if not existing:
                return None
            if filtered:
                assignments = []
                params: list[Any] = []
                for col, val in filtered.items():
                    assignments.append(f"{col} = ?")
                    if col == "wallet_balance":
                        params.append(str(Decimal(str(val)).quantize(Decimal("0.0001"))))
                    elif col in USER_SENSITIVE_FIELDS:
                        params.append(_encrypt_user_field(user_id, col, val))
                    else:
                        params.append(val)
                params.append(user_id)
                conn.execute(
                    f"UPDATE users SET {', '.join(assignments)} WHERE id = ?",
                    tuple(params),
                )
                conn.commit()
            row = conn.execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone()
            return self._row_to_user(row, actor_id=user_id) if row else None

        return await self._run_sync(_op)

    async def adjust_wallet_balance(self, user_id: str, delta: Decimal) -> dict[str, Any] | None:
        await self.ensure_initialized()

        def _op() -> dict[str, Any] | None:
            conn = self._get_conn_sync()
            row = conn.execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone()
            if not row:
                return None
            current = Decimal(str(row["wallet_balance"]))
            new_bal = (current + Decimal(str(delta))).quantize(Decimal("0.0001"))
            if new_bal < Decimal("0.0000"):
                raise ValueError("Insufficient wallet balance.")
            conn.execute(
                "UPDATE users SET wallet_balance = ? WHERE id = ?",
                (str(new_bal), user_id),
            )
            conn.commit()
            updated = conn.execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone()
            return self._row_to_user(updated, actor_id=user_id)

        return await self._run_sync(_op)

    # ------------------------------------------------------------------
    # Payments
    # ------------------------------------------------------------------

    async def save_payment(self, payment: PaymentAggregate) -> None:
        await self.ensure_initialized()

        def _op() -> None:
            conn = self._get_conn_sync()
            conn.execute(
                """
                INSERT INTO payments (
                    payment_id, transaction_id, idempotency_key, user_id,
                    amount, currency, amount_refunded, status,
                    gateway_ref, failure_reason, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    payment.payment_id,
                    payment.transaction_id,
                    payment.idempotency_key,
                    payment.user_id,
                    str(payment.amount),
                    str(payment.currency),
                    str(payment.amount_refunded),
                    payment.status.value,
                    payment.gateway_ref,
                    payment.failure_reason,
                    payment.created_at.isoformat(),
                    payment.updated_at.isoformat(),
                ),
            )
            conn.commit()

        await self._run_sync(_op)

    async def save(self, payment: PaymentAggregate) -> None:
        await self.save_payment(payment)

    async def update_payment(self, payment: PaymentAggregate) -> None:
        await self.ensure_initialized()

        def _op() -> None:
            conn = self._get_conn_sync()
            conn.execute(
                """
                UPDATE payments
                SET status = ?,
                    gateway_ref = ?,
                    failure_reason = ?,
                    amount_refunded = ?,
                    user_id = COALESCE(?, user_id),
                    updated_at = ?
                WHERE payment_id = ?
                """,
                (
                    payment.status.value,
                    payment.gateway_ref,
                    payment.failure_reason,
                    str(payment.amount_refunded),
                    payment.user_id,
                    payment.updated_at.isoformat(),
                    payment.payment_id,
                ),
            )
            conn.commit()

        await self._run_sync(_op)

    async def update_status(
        self,
        payment_id: str,
        status: PaymentStatus | str,
        *,
        gateway_ref: str | None = None,
        failure_reason: str | None = None,
        amount_refunded: Decimal | None = None,
    ) -> PaymentAggregate | None:
        await self.ensure_initialized()
        status_val = status.value if isinstance(status, PaymentStatus) else str(status)

        def _op() -> PaymentAggregate | None:
            conn = self._get_conn_sync()
            row = conn.execute(
                "SELECT * FROM payments WHERE payment_id = ?", (payment_id,)
            ).fetchone()
            if not row:
                return None
            new_gw_ref = gateway_ref if gateway_ref is not None else row["gateway_ref"]
            new_reason = failure_reason if failure_reason is not None else row["failure_reason"]
            new_refunded = (
                str(amount_refunded.quantize(Decimal("0.01")))
                if amount_refunded is not None
                else row["amount_refunded"]
            )
            now_iso = _now_iso()
            conn.execute(
                """
                UPDATE payments
                SET status = ?, gateway_ref = ?, failure_reason = ?, amount_refunded = ?, updated_at = ?
                WHERE payment_id = ?
                """,
                (status_val, new_gw_ref, new_reason, new_refunded, now_iso, payment_id),
            )
            conn.commit()
            updated = conn.execute(
                "SELECT * FROM payments WHERE payment_id = ?", (payment_id,)
            ).fetchone()
            return self._row_to_payment(updated) if updated else None

        return await self._run_sync(_op)

    async def update_payment_status(
        self,
        payment_id: str,
        status: PaymentStatus | str,
        *,
        gateway_ref: str | None = None,
        failure_reason: str | None = None,
        amount_refunded: Decimal | None = None,
    ) -> PaymentAggregate | None:
        return await self.update_status(
            payment_id,
            status,
            gateway_ref=gateway_ref,
            failure_reason=failure_reason,
            amount_refunded=amount_refunded,
        )

    async def get_by_id(self, payment_id: str) -> PaymentAggregate | None:
        await self.ensure_initialized()

        def _op() -> PaymentAggregate | None:
            conn = self._get_conn_sync()
            row = conn.execute(
                "SELECT * FROM payments WHERE payment_id = ?", (payment_id,)
            ).fetchone()
            return self._row_to_payment(row) if row else None

        return await self._run_sync(_op)

    async def get_payment_by_id(self, payment_id: str) -> PaymentAggregate | None:
        return await self.get_by_id(payment_id)

    async def get_payment_by_transaction_id(self, transaction_id: str) -> PaymentAggregate | None:
        await self.ensure_initialized()

        def _op() -> PaymentAggregate | None:
            conn = self._get_conn_sync()
            row = conn.execute(
                "SELECT * FROM payments WHERE transaction_id = ?", (transaction_id,)
            ).fetchone()
            return self._row_to_payment(row) if row else None

        return await self._run_sync(_op)

    async def get_by_idempotency_key(self, idempotency_key: str) -> PaymentAggregate | None:
        await self.ensure_initialized()

        def _op() -> PaymentAggregate | None:
            conn = self._get_conn_sync()
            row = conn.execute(
                "SELECT * FROM payments WHERE idempotency_key = ?", (idempotency_key,)
            ).fetchone()
            return self._row_to_payment(row) if row else None

        return await self._run_sync(_op)

    async def get_payment_by_idempotency_key(self, idempotency_key: str) -> PaymentAggregate | None:
        return await self.get_by_idempotency_key(idempotency_key)

    async def get_payment_by_reference(self, reference_id: str) -> PaymentAggregate | None:
        await self.ensure_initialized()

        def _op() -> PaymentAggregate | None:
            conn = self._get_conn_sync()
            row = conn.execute(
                """
                SELECT * FROM payments
                WHERE payment_id = ? OR gateway_ref = ? OR transaction_id = ? OR idempotency_key = ?
                LIMIT 1
                """,
                (reference_id, reference_id, reference_id, reference_id),
            ).fetchone()
            return self._row_to_payment(row) if row else None

        return await self._run_sync(_op)

    async def list_recent(
        self,
        limit: int = 50,
        offset: int = 0,
        status: PaymentStatus | None = None,
        user_id: str | None = None,
    ) -> list[PaymentAggregate]:
        await self.ensure_initialized()

        def _op() -> list[PaymentAggregate]:
            conn = self._get_conn_sync()
            clauses: list[str] = []
            params: list[Any] = []
            if status is not None:
                clauses.append("status = ?")
                params.append(status.value if isinstance(status, PaymentStatus) else str(status))
            if user_id is not None:
                clauses.append("user_id = ?")
                params.append(user_id)
            where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
            params.extend([limit, offset])
            rows = conn.execute(
                f"SELECT * FROM payments {where_sql} ORDER BY created_at DESC LIMIT ? OFFSET ?",
                tuple(params),
            ).fetchall()
            return [self._row_to_payment(r) for r in rows]

        return await self._run_sync(_op)

    async def list_recent_payments(
        self,
        limit: int = 50,
        offset: int = 0,
        status: PaymentStatus | None = None,
        user_id: str | None = None,
    ) -> list[PaymentAggregate]:
        return await self.list_recent(limit=limit, offset=offset, status=status, user_id=user_id)

    async def count(
        self,
        status: PaymentStatus | None = None,
        user_id: str | None = None,
    ) -> int:
        await self.ensure_initialized()

        def _op() -> int:
            conn = self._get_conn_sync()
            clauses: list[str] = []
            params: list[Any] = []
            if status is not None:
                clauses.append("status = ?")
                params.append(status.value if isinstance(status, PaymentStatus) else str(status))
            if user_id is not None:
                clauses.append("user_id = ?")
                params.append(user_id)
            where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
            row = conn.execute(
                f"SELECT COUNT(*) AS cnt FROM payments {where_sql}",
                tuple(params),
            ).fetchone()
            return int(row["cnt"]) if row else 0

        return await self._run_sync(_op)

    async def count_payments(
        self,
        status: PaymentStatus | None = None,
        user_id: str | None = None,
    ) -> int:
        return await self.count(status=status, user_id=user_id)

    async def get_stale_pending_ids(
        self,
        older_than_seconds: int = 300,
        batch_size: int = 50,
    ) -> list[str]:
        await self.ensure_initialized()
        cutoff = (datetime.now(timezone.utc) - timedelta(seconds=older_than_seconds)).isoformat()

        def _op() -> list[str]:
            conn = self._get_conn_sync()
            rows = conn.execute(
                """
                SELECT payment_id FROM payments
                WHERE status = 'PENDING' AND created_at < ?
                ORDER BY created_at ASC
                LIMIT ?
                """,
                (cutoff, batch_size),
            ).fetchall()
            return [r["payment_id"] for r in rows]

        return await self._run_sync(_op)

    # ------------------------------------------------------------------
    # Ledger
    # ------------------------------------------------------------------

    async def add_ledger_transaction(self, ledger_txn: LedgerTransaction) -> None:
        await self.ensure_initialized()

        def _op() -> None:
            conn = self._get_conn_sync()
            conn.execute(
                """
                INSERT INTO ledger_transactions (id, reference_id, description, created_at)
                VALUES (?, ?, ?, ?)
                """,
                (
                    ledger_txn.id,
                    ledger_txn.reference,
                    ledger_txn.description,
                    ledger_txn.created_at.isoformat(),
                ),
            )
            for entry in ledger_txn.entries:
                conn.execute(
                    """
                    INSERT INTO ledger_entries (id, transaction_id, account_id, amount, currency, created_at)
                    VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (
                        entry.id,
                        entry.transaction_id,
                        entry.account_id,
                        str(entry.amount),
                        entry.currency,
                        entry.created_at.isoformat(),
                    ),
                )
            conn.commit()

        await self._run_sync(_op)

    async def get_ledger_transaction(self, ledger_txn_id: str) -> LedgerTransaction | None:
        await self.ensure_initialized()

        def _op() -> LedgerTransaction | None:
            conn = self._get_conn_sync()
            txn_row = conn.execute(
                "SELECT * FROM ledger_transactions WHERE id = ?", (ledger_txn_id,)
            ).fetchone()
            if not txn_row:
                return None
            entry_rows = conn.execute(
                "SELECT * FROM ledger_entries WHERE transaction_id = ? ORDER BY created_at ASC",
                (ledger_txn_id,),
            ).fetchall()
            entries = tuple(
                LedgerEntry(
                    id=r["id"],
                    transaction_id=r["transaction_id"],
                    account_id=r["account_id"],
                    amount=Decimal(str(r["amount"])),
                    currency=r["currency"],
                    created_at=_parse_dt(r["created_at"]),
                )
                for r in entry_rows
            )
            return LedgerTransaction(
                id=txn_row["id"],
                reference=txn_row["reference_id"],
                description=txn_row["description"],
                entries=entries,
                created_at=_parse_dt(txn_row["created_at"]),
            )

        return await self._run_sync(_op)

    async def get_ledger_by_reference(self, reference_id: str) -> list[LedgerTransaction]:
        await self.ensure_initialized()

        def _op() -> list[LedgerTransaction]:
            conn = self._get_conn_sync()
            txn_rows = conn.execute(
                "SELECT * FROM ledger_transactions WHERE reference_id = ? ORDER BY created_at ASC",
                (reference_id,),
            ).fetchall()
            txns: list[LedgerTransaction] = []
            for txn_row in txn_rows:
                entry_rows = conn.execute(
                    "SELECT * FROM ledger_entries WHERE transaction_id = ? ORDER BY created_at ASC",
                    (txn_row["id"],),
                ).fetchall()
                entries = tuple(
                    LedgerEntry(
                        id=r["id"],
                        transaction_id=r["transaction_id"],
                        account_id=r["account_id"],
                        amount=Decimal(str(r["amount"])),
                        currency=r["currency"],
                        created_at=_parse_dt(r["created_at"]),
                    )
                    for r in entry_rows
                )
                txns.append(
                    LedgerTransaction(
                        id=txn_row["id"],
                        reference=txn_row["reference_id"],
                        description=txn_row["description"],
                        entries=entries,
                        created_at=_parse_dt(txn_row["created_at"]),
                    )
                )
            return txns

        return await self._run_sync(_op)

    # ------------------------------------------------------------------
    # Outbox
    # ------------------------------------------------------------------

    async def enqueue_outbox_event(
        self,
        aggregate_type: str,
        aggregate_id: str,
        event_type: str,
        payload: str,
    ) -> str:
        await self.ensure_initialized()
        event_id = str(uuid.uuid4())
        now_iso = _now_iso()

        def _op() -> str:
            conn = self._get_conn_sync()
            conn.execute(
                """
                INSERT INTO outbox_events (
                    id, aggregate_type, aggregate_id, event_type, payload, status, retry_count, created_at
                ) VALUES (?, ?, ?, ?, ?, 'PENDING', 0, ?)
                """,
                (event_id, aggregate_type, aggregate_id, event_type, payload, now_iso),
            )
            conn.commit()
            return event_id

        return await self._run_sync(_op)

    async def list_outbox_events(
        self,
        limit: int = 100,
        status: str | None = None,
    ) -> list[dict[str, Any]]:
        await self.ensure_initialized()

        def _op() -> list[dict[str, Any]]:
            conn = self._get_conn_sync()
            if status:
                rows = conn.execute(
                    "SELECT * FROM outbox_events WHERE status = ? ORDER BY created_at DESC LIMIT ?",
                    (status, limit),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM outbox_events ORDER BY created_at DESC LIMIT ?",
                    (limit,),
                ).fetchall()
            return [dict(r) for r in rows]

        return await self._run_sync(_op)

    # ------------------------------------------------------------------
    # User State Items
    # ------------------------------------------------------------------

    async def list_state_items(
        self,
        user_id: str,
        item_type: str | None = None,
    ) -> list[dict[str, Any]]:
        await self.ensure_initialized()

        def _op() -> list[dict[str, Any]]:
            conn = self._get_conn_sync()
            if item_type is not None:
                rows = conn.execute(
                    "SELECT * FROM user_state_items WHERE user_id = ? AND item_type = ? ORDER BY created_at DESC",
                    (user_id, item_type),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM user_state_items WHERE user_id = ? ORDER BY created_at DESC",
                    (user_id,),
                ).fetchall()
            return [self._row_to_state_item(r, actor_id=user_id) for r in rows]

        return await self._run_sync(_op)

    async def add_state_item(
        self,
        user_id: str,
        item_type: str,
        payload: dict[str, Any],
        item_id: str | None = None,
    ) -> dict[str, Any]:
        await self.ensure_initialized()
        resolved_id = item_id or f"itm_{uuid.uuid4().hex[:12]}"
        now_iso = _now_iso()
        encrypted_payload = encrypt_owner_state_payload(user_id, item_type, payload)

        def _op() -> dict[str, Any]:
            conn = self._get_conn_sync()
            conn.execute(
                """
                INSERT INTO user_state_items (id, user_id, item_type, payload_json, created_at)
                VALUES (?, ?, ?, ?, ?)
                """,
                (resolved_id, user_id, item_type, json.dumps(encrypted_payload), now_iso),
            )
            conn.commit()
            row = conn.execute(
                "SELECT * FROM user_state_items WHERE id = ?", (resolved_id,)
            ).fetchone()
            return self._row_to_state_item(row, actor_id=user_id)

        return await self._run_sync(_op)

    async def update_state_item(
        self,
        user_id: str,
        item_id: str,
        payload: dict[str, Any],
    ) -> dict[str, Any] | None:
        await self.ensure_initialized()

        def _op() -> dict[str, Any] | None:
            conn = self._get_conn_sync()
            row = conn.execute(
                "SELECT * FROM user_state_items WHERE user_id = ? AND id = ?",
                (user_id, item_id),
            ).fetchone()
            if not row:
                return None
            encrypted_payload = encrypt_owner_state_payload(user_id, row["item_type"], payload)
            conn.execute(
                "UPDATE user_state_items SET payload_json = ? WHERE user_id = ? AND id = ?",
                (json.dumps(encrypted_payload), user_id, item_id),
            )
            conn.commit()
            updated = conn.execute(
                "SELECT * FROM user_state_items WHERE id = ?", (item_id,)
            ).fetchone()
            return self._row_to_state_item(updated, actor_id=user_id)

        return await self._run_sync(_op)

    async def delete_state_item(self, user_id: str, item_id: str) -> bool:
        await self.ensure_initialized()

        def _op() -> bool:
            conn = self._get_conn_sync()
            cur = conn.execute(
                "DELETE FROM user_state_items WHERE user_id = ? AND id = ?",
                (user_id, item_id),
            )
            conn.commit()
            return cur.rowcount > 0

        return await self._run_sync(_op)

    # ------------------------------------------------------------------
    # Activity Logs
    # ------------------------------------------------------------------

    async def add_activity_log(self, entry: dict[str, Any]) -> dict[str, Any]:
        await self.ensure_initialized()
        resolved_id = entry.get("id") or f"act_{uuid.uuid4().hex[:12]}"
        created_at = entry.get("created_at")
        if isinstance(created_at, datetime):
            created_at_str = created_at.isoformat()
        elif isinstance(created_at, str) and created_at:
            created_at_str = created_at
        else:
            created_at_str = _now_iso()

        metadata = entry.get("metadata")
        if metadata is None and "metadata_json" in entry:
            metadata_json = entry["metadata_json"]
        else:
            metadata_json = json.dumps(metadata or {})

        def _op() -> dict[str, Any]:
            conn = self._get_conn_sync()
            conn.execute(
                """
                INSERT INTO activity_logs (
                    id, user_id, user_email, user_name, user_role,
                    action, category, resource_type, resource_id,
                    detail, metadata_json, ip_address, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    resolved_id,
                    entry.get("user_id"),
                    entry.get("user_email"),
                    entry.get("user_name"),
                    entry.get("user_role"),
                    entry["action"],
                    entry.get("category", "general"),
                    entry.get("resource_type"),
                    entry.get("resource_id"),
                    entry.get("detail", ""),
                    metadata_json,
                    entry.get("ip_address"),
                    created_at_str,
                ),
            )
            conn.commit()
            row = conn.execute(
                "SELECT * FROM activity_logs WHERE id = ?", (resolved_id,)
            ).fetchone()
            return self._row_to_activity(row)

        return await self._run_sync(_op)

    async def list_activity_logs(
        self,
        limit: int = 50,
        offset: int = 0,
        user_id: str | None = None,
        category: str | None = None,
        action: str | None = None,
    ) -> list[dict[str, Any]]:
        await self.ensure_initialized()

        def _op() -> list[dict[str, Any]]:
            conn = self._get_conn_sync()
            clauses: list[str] = []
            params: list[Any] = []
            if user_id is not None:
                clauses.append("user_id = ?")
                params.append(user_id)
            if category is not None:
                clauses.append("category = ?")
                params.append(category)
            if action is not None:
                clauses.append("action = ?")
                params.append(action)
            where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
            params.extend([limit, offset])
            rows = conn.execute(
                f"SELECT * FROM activity_logs {where_sql} ORDER BY created_at DESC LIMIT ? OFFSET ?",
                tuple(params),
            ).fetchall()
            return [self._row_to_activity(r) for r in rows]

        return await self._run_sync(_op)

    async def count_activity_logs(
        self,
        user_id: str | None = None,
        category: str | None = None,
        action: str | None = None,
    ) -> int:
        await self.ensure_initialized()

        def _op() -> int:
            conn = self._get_conn_sync()
            clauses: list[str] = []
            params: list[Any] = []
            if user_id is not None:
                clauses.append("user_id = ?")
                params.append(user_id)
            if category is not None:
                clauses.append("category = ?")
                params.append(category)
            if action is not None:
                clauses.append("action = ?")
                params.append(action)
            where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
            row = conn.execute(
                f"SELECT COUNT(*) AS cnt FROM activity_logs {where_sql}",
                tuple(params),
            ).fetchone()
            return int(row["cnt"]) if row else 0

        return await self._run_sync(_op)

    # ------------------------------------------------------------------
    # Demo Access Requests
    # ------------------------------------------------------------------

    async def create_demo_request(self, data: dict[str, Any]) -> dict[str, Any]:
        await self.ensure_initialized()
        request_id = data.get("id") or f"dreq_{uuid.uuid4().hex[:12]}"
        created_at = data.get("created_at")
        if isinstance(created_at, datetime):
            created_at_str = created_at.isoformat()
        elif isinstance(created_at, str) and created_at:
            created_at_str = created_at
        else:
            created_at_str = _now_iso()

        reviewed_at = data.get("reviewed_at")
        if isinstance(reviewed_at, datetime):
            reviewed_at_str: str | None = reviewed_at.isoformat()
        elif isinstance(reviewed_at, str) and reviewed_at:
            reviewed_at_str = reviewed_at
        else:
            reviewed_at_str = None

        raw_phone = str(data["phone"]).strip()
        encrypted_phone = encrypt_owner_value(f"demo:{request_id}", "phone", raw_phone) or raw_phone

        def _op() -> dict[str, Any]:
            conn = self._get_conn_sync()
            conn.execute(
                """
                INSERT INTO demo_access_requests (
                    id, user_id, name, email, phone, requested_role,
                    reason, status, grant_token, admin_note, reviewed_at, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    request_id,
                    data.get("user_id"),
                    str(data["name"]).strip(),
                    str(data["email"]).strip().lower(),
                    encrypted_phone,
                    str(data.get("requested_role") or "walkthrough").strip().lower(),
                    str(data["reason"]).strip(),
                    str(data.get("status") or "PENDING").strip().upper(),
                    data.get("grant_token"),
                    data.get("admin_note"),
                    reviewed_at_str,
                    created_at_str,
                ),
            )
            conn.commit()
            row = conn.execute(
                "SELECT * FROM demo_access_requests WHERE id = ?", (request_id,)
            ).fetchone()
            return self._row_to_demo_request(row)

        return await self._run_sync(_op)

    async def list_demo_requests(
        self,
        status: str | None = None,
        limit: int = 200,
        offset: int = 0,
    ) -> list[dict[str, Any]]:
        await self.ensure_initialized()

        def _op() -> list[dict[str, Any]]:
            conn = self._get_conn_sync()
            if status is not None and status.strip():
                rows = conn.execute(
                    """
                    SELECT * FROM demo_access_requests
                    WHERE status = ?
                    ORDER BY created_at DESC, rowid DESC
                    LIMIT ? OFFSET ?
                    """,
                    (status.strip().upper(), limit, offset),
                ).fetchall()
            else:
                rows = conn.execute(
                    """
                    SELECT * FROM demo_access_requests
                    ORDER BY created_at DESC, rowid DESC
                    LIMIT ? OFFSET ?
                    """,
                    (limit, offset),
                ).fetchall()
            return [self._row_to_demo_request(r) for r in rows]

        return await self._run_sync(_op)

    async def get_demo_request_by_id(self, request_id: str) -> dict[str, Any] | None:
        await self.ensure_initialized()

        def _op() -> dict[str, Any] | None:
            conn = self._get_conn_sync()
            row = conn.execute(
                "SELECT * FROM demo_access_requests WHERE id = ?", (request_id,)
            ).fetchone()
            return self._row_to_demo_request(row) if row else None

        return await self._run_sync(_op)

    async def get_latest_demo_request_by_email(self, email: str) -> dict[str, Any] | None:
        await self.ensure_initialized()
        normalized = email.strip().lower()
        if not normalized:
            return None

        def _op() -> dict[str, Any] | None:
            conn = self._get_conn_sync()
            row = conn.execute(
                """
                SELECT * FROM demo_access_requests
                WHERE LOWER(email) = ?
                ORDER BY created_at DESC, rowid DESC
                LIMIT 1
                """,
                (normalized,),
            ).fetchone()
            return self._row_to_demo_request(row) if row else None

        return await self._run_sync(_op)

    async def get_demo_request_by_grant_token(
        self, grant_token: str
    ) -> dict[str, Any] | None:
        await self.ensure_initialized()
        cleaned = grant_token.strip()
        if not cleaned:
            return None

        def _op() -> dict[str, Any] | None:
            conn = self._get_conn_sync()
            row = conn.execute(
                "SELECT * FROM demo_access_requests WHERE grant_token = ?", (cleaned,)
            ).fetchone()
            return self._row_to_demo_request(row) if row else None

        return await self._run_sync(_op)

    async def update_demo_request(
        self, request_id: str, updates: dict[str, Any]
    ) -> dict[str, Any] | None:
        await self.ensure_initialized()
        allowed = {"status", "grant_token", "admin_note", "reviewed_at", "user_id"}
        filtered = {k: v for k, v in updates.items() if k in allowed}

        def _op() -> dict[str, Any] | None:
            conn = self._get_conn_sync()
            existing = conn.execute(
                "SELECT * FROM demo_access_requests WHERE id = ?", (request_id,)
            ).fetchone()
            if not existing:
                return None
            if filtered:
                assignments: list[str] = []
                params: list[Any] = []
                for col, val in filtered.items():
                    assignments.append(f"{col} = ?")
                    if col == "reviewed_at" and isinstance(val, datetime):
                        params.append(val.isoformat())
                    elif col == "status" and isinstance(val, str):
                        params.append(val.strip().upper())
                    else:
                        params.append(val)
                params.append(request_id)
                conn.execute(
                    f"UPDATE demo_access_requests SET {', '.join(assignments)} WHERE id = ?",
                    tuple(params),
                )
                conn.commit()
            row = conn.execute(
                "SELECT * FROM demo_access_requests WHERE id = ?", (request_id,)
            ).fetchone()
            return self._row_to_demo_request(row) if row else None

        return await self._run_sync(_op)

    async def execute_uow_batch(self, ops: list[tuple[Any, ...]]) -> None:
        """
        Execute a list of staged UoW write operations inside a single atomic
        SQLite transaction. Rolls back cleanly on any error and translates
        sqlite3.IntegrityError into sqlalchemy.exc.IntegrityError so
        orchestrators (e.g. PaymentOrchestrator) catch idempotency conflicts.
        """
        if not ops:
            return
        await self.ensure_initialized()

        def _op() -> None:
            conn = self._get_conn_sync()
            try:
                conn.execute("BEGIN")
                for op in ops:
                    kind = op[0]
                    if kind == "payment_add":
                        payment: PaymentAggregate = op[1]
                        conn.execute(
                            """
                            INSERT INTO payments (
                                payment_id, transaction_id, idempotency_key, user_id,
                                amount, currency, amount_refunded, status,
                                gateway_ref, failure_reason, created_at, updated_at
                            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                            """,
                            (
                                payment.payment_id,
                                payment.transaction_id,
                                payment.idempotency_key,
                                payment.user_id,
                                str(payment.amount),
                                str(payment.currency),
                                str(payment.amount_refunded),
                                payment.status.value,
                                payment.gateway_ref,
                                payment.failure_reason,
                                payment.created_at.isoformat(),
                                payment.updated_at.isoformat(),
                            ),
                        )
                    elif kind == "payment_update":
                        payment = op[1]
                        conn.execute(
                            """
                            UPDATE payments
                            SET status = ?,
                                gateway_ref = ?,
                                failure_reason = ?,
                                amount_refunded = ?,
                                user_id = COALESCE(?, user_id),
                                updated_at = ?
                            WHERE payment_id = ?
                            """,
                            (
                                payment.status.value,
                                payment.gateway_ref,
                                payment.failure_reason,
                                str(payment.amount_refunded),
                                payment.user_id,
                                payment.updated_at.isoformat(),
                                payment.payment_id,
                            ),
                        )
                    elif kind == "ledger_add":
                        ledger_txn: LedgerTransaction = op[1]
                        conn.execute(
                            """
                            INSERT INTO ledger_transactions (id, reference_id, description, created_at)
                            VALUES (?, ?, ?, ?)
                            """,
                            (
                                ledger_txn.id,
                                ledger_txn.reference,
                                ledger_txn.description,
                                ledger_txn.created_at.isoformat(),
                            ),
                        )
                        for entry in ledger_txn.entries:
                            conn.execute(
                                """
                                INSERT INTO ledger_entries (id, transaction_id, account_id, amount, currency, created_at)
                                VALUES (?, ?, ?, ?, ?, ?)
                                """,
                                (
                                    entry.id,
                                    entry.transaction_id,
                                    entry.account_id,
                                    str(entry.amount),
                                    entry.currency,
                                    entry.created_at.isoformat(),
                                ),
                            )
                    elif kind == "outbox_enqueue":
                        _, aggregate_type, aggregate_id, event_type, payload = op
                        conn.execute(
                            """
                            INSERT INTO outbox_events (
                                id, aggregate_type, aggregate_id, event_type, payload, status, retry_count, created_at
                            ) VALUES (?, ?, ?, ?, ?, 'PENDING', 0, ?)
                            """,
                            (str(uuid.uuid4()), aggregate_type, aggregate_id, event_type, payload, _now_iso()),
                        )
                conn.commit()
            except Exception:
                conn.rollback()
                raise

        try:
            await self._run_sync(_op)
        except sqlite3.IntegrityError as exc:
            raise IntegrityError("SQLite integrity error", params={}, orig=exc) from exc


# ---------------------------------------------------------------------------
# UoW / Repository Adapters over LocalSqliteStore (for seamless offline UoW)
# ---------------------------------------------------------------------------


class SqlitePaymentRepository(AbstractPaymentRepository):
    def __init__(self, store: LocalSqliteStore, uow: "SqliteUnitOfWork | None" = None) -> None:
        self._store = store
        self._uow = uow

    async def add(self, entity: PaymentAggregate) -> None:
        if self._uow is not None:
            self._uow._stage(("payment_add", entity), payment=entity)
            return
        try:
            await self._store.save_payment(entity)
        except sqlite3.IntegrityError as exc:
            raise IntegrityError("SQLite integrity error", params={}, orig=exc) from exc

    async def get(self, transaction_id: str) -> PaymentAggregate | None:
        if self._uow is not None:
            for p in self._uow._staged_payments.values():
                if p.transaction_id == transaction_id:
                    return p
        return await self._store.get_payment_by_transaction_id(transaction_id)

    async def get_by_payment_id(self, payment_id: str) -> PaymentAggregate | None:
        if self._uow is not None and payment_id in self._uow._staged_payments:
            return self._uow._staged_payments[payment_id]
        return await self._store.get_by_id(payment_id)

    async def get_by_idempotency_key(self, idempotency_key: str) -> PaymentAggregate | None:
        if self._uow is not None:
            for p in self._uow._staged_payments.values():
                if p.idempotency_key == idempotency_key:
                    return p
        return await self._store.get_by_idempotency_key(idempotency_key)

    async def exists(self, transaction_id: str) -> bool:
        return await self.get(transaction_id) is not None

    async def update(self, entity: PaymentAggregate) -> None:
        if self._uow is not None:
            self._uow._stage(("payment_update", entity), payment=entity)
            return
        await self._store.update_payment(entity)

    async def get_stale_pending_ids(
        self,
        older_than_seconds: int = 300,
        batch_size: int = 50,
    ) -> list[str]:
        return await self._store.get_stale_pending_ids(older_than_seconds, batch_size)

    async def lock_pending_by_id(self, payment_id: str) -> PaymentAggregate | None:
        payment = await self.get_by_payment_id(payment_id)
        if payment is None or payment.status != PaymentStatus.PENDING:
            return None
        return payment

    async def lock_by_reference_id(self, reference_id: str) -> PaymentAggregate | None:
        return await self._store.get_payment_by_reference(reference_id)

    async def lock_by_id(self, payment_id: str) -> PaymentAggregate | None:
        return await self.get_by_payment_id(payment_id)

    async def list_recent(
        self,
        limit: int = 50,
        offset: int = 0,
        status: PaymentStatus | None = None,
        user_id: str | None = None,
    ) -> list[PaymentAggregate]:
        return await self._store.list_recent(limit=limit, offset=offset, status=status, user_id=user_id)

    async def count(
        self,
        status: PaymentStatus | None = None,
        user_id: str | None = None,
    ) -> int:
        return await self._store.count(status=status, user_id=user_id)


class SqliteLedgerRepository(AbstractLedgerRepository):
    def __init__(self, store: LocalSqliteStore, uow: "SqliteUnitOfWork | None" = None) -> None:
        self._store = store
        self._uow = uow

    async def add(self, ledger_txn: LedgerTransaction) -> None:
        if self._uow is not None:
            self._uow._stage(("ledger_add", ledger_txn))
            return
        await self._store.add_ledger_transaction(ledger_txn)

    async def get(self, ledger_txn_id: str) -> LedgerTransaction | None:
        return await self._store.get_ledger_transaction(ledger_txn_id)

    async def get_by_reference(self, reference_id: str) -> list[LedgerTransaction]:
        return await self._store.get_ledger_by_reference(reference_id)


class SqliteOutboxRepository(AbstractOutboxRepository):
    def __init__(self, store: LocalSqliteStore, uow: "SqliteUnitOfWork | None" = None) -> None:
        self._store = store
        self._uow = uow

    async def enqueue(
        self,
        aggregate_type: str,
        aggregate_id: str,
        event_type: str,
        payload: str,
    ) -> None:
        if self._uow is not None:
            self._uow._stage(("outbox_enqueue", aggregate_type, aggregate_id, event_type, payload))
            return
        await self._store.enqueue_outbox_event(
            aggregate_type=aggregate_type,
            aggregate_id=aggregate_id,
            event_type=event_type,
            payload=payload,
        )


class SqliteUnitOfWork:
    """Async Unit-of-Work adapter backed by LocalSqliteStore with atomic commit/rollback."""

    def __init__(self, store: LocalSqliteStore) -> None:
        self._store = store
        self._pending_ops: list[tuple[Any, ...]] = []
        self._staged_payments: dict[str, PaymentAggregate] = {}
        self.payments = SqlitePaymentRepository(store, uow=self)
        self.ledger = SqliteLedgerRepository(store, uow=self)
        self.outbox = SqliteOutboxRepository(store, uow=self)
        self.gateway = gateway_client

    def _stage(self, op: tuple[Any, ...], payment: PaymentAggregate | None = None) -> None:
        self._pending_ops.append(op)
        if payment is not None:
            self._staged_payments[payment.payment_id] = payment

    async def begin(self) -> None:
        await self._store.ensure_initialized()

    async def __aenter__(self) -> "SqliteUnitOfWork":
        await self.begin()
        return self

    async def __aexit__(self, exc_type: Any, exc_val: Any, exc_tb: Any) -> None:
        if exc_type:
            await self.rollback()
        else:
            await self.commit()

    async def commit(self) -> None:
        if self._pending_ops:
            ops = list(self._pending_ops)
            try:
                await self._store.execute_uow_batch(ops)
            finally:
                self._pending_ops.clear()
                self._staged_payments.clear()

    async def rollback(self) -> None:
        self._pending_ops.clear()
        self._staged_payments.clear()
