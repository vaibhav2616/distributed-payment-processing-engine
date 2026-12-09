"""
infrastructure/database/repositories/user.py
-------------------------------------------
SQLAlchemy repository for UserModel and UserStateItemModel.
"""
from __future__ import annotations

import json
import uuid
from datetime import datetime, timezone
from decimal import Decimal
from typing import Any

from sqlalchemy import delete, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from core.security import (
    USER_SENSITIVE_FIELDS,
    decrypt_owner_state_payload,
    decrypt_owner_value,
    encrypt_owner_state_payload,
    encrypt_owner_value,
)
from core.validators import validate_phone
from infrastructure.database.models import UserModel, UserStateItemModel


def sanitize_user(user: dict[str, Any]) -> dict[str, Any]:
    """Return a copy of a user dictionary without password_hash."""
    return {k: v for k, v in user.items() if k != "password_hash"}


def _encrypt_user_field(user_id: str, field_name: str, value: Any) -> str | None:
    if value is None:
        return None
    text = value if isinstance(value, str) else str(value)
    if text == "":
        return None
    return encrypt_owner_value(user_id, field_name, text)


class SqlAlchemyUserRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    @staticmethod
    def _to_dict(model: UserModel, *, actor_id: str | None = None) -> dict[str, Any]:
        phone = model.phone
        account_number = model.account_number
        ifsc = model.ifsc
        vpa = model.vpa
        gstin = model.gstin
        if actor_id is not None:
            phone = decrypt_owner_value(model.id, "phone", phone, actor_id=actor_id)
            account_number = decrypt_owner_value(model.id, "account_number", account_number, actor_id=actor_id)
            ifsc = decrypt_owner_value(model.id, "ifsc", ifsc, actor_id=actor_id)
            vpa = decrypt_owner_value(model.id, "vpa", vpa, actor_id=actor_id)
            gstin = decrypt_owner_value(model.id, "gstin", gstin, actor_id=actor_id)
        return {
            "id": model.id,
            "name": model.name,
            "email": model.email,
            "phone": phone,
            "password_hash": model.password_hash,
            "role": model.role,
            "is_synthetic": bool(model.is_synthetic),
            "status": model.status,
            "preferred_currency": model.preferred_currency,
            "theme": model.theme,
            "timezone": model.timezone,
            "gateway_cascade": model.gateway_cascade,
            "payout_rail": model.payout_rail,
            "wallet_balance": str(Decimal(str(model.wallet_balance)).quantize(Decimal("0.01"))),
            "bank_name": model.bank_name,
            "account_number": account_number,
            "ifsc": ifsc,
            "vpa": vpa,
            "business_name": model.business_name,
            "gstin": gstin,
            "created_at": model.created_at.isoformat() if isinstance(model.created_at, datetime) else str(model.created_at),
        }

    @staticmethod
    def _state_to_dict(model: UserStateItemModel, *, actor_id: str | None = None) -> dict[str, Any]:
        try:
            payload = json.loads(model.payload_json) if model.payload_json else {}
        except Exception:
            payload = {}
        if actor_id is not None and isinstance(payload, dict):
            payload = decrypt_owner_state_payload(
                model.user_id,
                model.item_type,
                payload,
                actor_id=actor_id,
            )
        return {
            "id": model.id,
            "user_id": model.user_id,
            "item_type": model.item_type,
            "payload": payload,
            "created_at": model.created_at.isoformat() if isinstance(model.created_at, datetime) else str(model.created_at),
        }

    async def get_by_id(self, user_id: str) -> dict[str, Any] | None:
        stmt = select(UserModel).where(UserModel.id == user_id)
        result = await self._session.execute(stmt)
        model = result.scalar_one_or_none()
        return self._to_dict(model, actor_id=model.id) if model else None

    async def get_by_email(self, email: str) -> dict[str, Any] | None:
        normalized = email.strip().lower()
        stmt = select(UserModel).where(func.lower(UserModel.email) == normalized)
        result = await self._session.execute(stmt)
        model = result.scalar_one_or_none()
        return self._to_dict(model, actor_id=model.id) if model else None

    async def get_by_identifier(self, identifier: str) -> dict[str, Any] | None:
        cleaned = identifier.strip()
        if not cleaned:
            return None
        lowered = cleaned.lower()

        email_stmt = select(UserModel).where(func.lower(UserModel.email) == lowered)
        email_result = await self._session.execute(email_stmt)
        email_model = email_result.scalar_one_or_none()
        if email_model is not None:
            return self._to_dict(email_model, actor_id=email_model.id)

        phone_candidates = [cleaned]
        try:
            normalized_phone = validate_phone(cleaned)
            if normalized_phone not in phone_candidates:
                phone_candidates.append(normalized_phone)
        except ValueError:
            pass

        scan_stmt = select(UserModel).order_by(UserModel.created_at.desc())
        scan_result = await self._session.execute(scan_stmt)
        for model in scan_result.scalars().all():
            try:
                dec_vpa = decrypt_owner_value(model.id, "vpa", model.vpa, actor_id=model.id)
                dec_phone = decrypt_owner_value(model.id, "phone", model.phone, actor_id=model.id)
            except PermissionError:
                continue
            if dec_vpa and dec_vpa.strip().lower() == lowered:
                return self._to_dict(model, actor_id=model.id)
            if dec_phone:
                compact_phone = dec_phone.replace(" ", "").replace("-", "")
                if dec_phone in phone_candidates or compact_phone in phone_candidates:
                    return self._to_dict(model, actor_id=model.id)
        return None

    async def list_all(self, limit: int = 100, offset: int = 0) -> list[dict[str, Any]]:
        stmt = (
            select(UserModel)
            .order_by(UserModel.created_at.desc())
            .offset(offset)
            .limit(limit)
        )
        result = await self._session.execute(stmt)
        return [self._to_dict(m) for m in result.scalars().all()]

    async def create(self, user_data: dict[str, Any]) -> dict[str, Any]:
        user_id = user_data.get("id") or f"usr_{uuid.uuid4().hex[:12]}"
        created_at = user_data.get("created_at")
        if isinstance(created_at, str):
            created_at = datetime.fromisoformat(created_at)
        elif created_at is None:
            created_at = datetime.now(timezone.utc)

        model = UserModel(
            id=user_id,
            name=user_data["name"],
            email=user_data["email"].strip().lower(),
            phone=_encrypt_user_field(user_id, "phone", user_data.get("phone")),
            password_hash=user_data["password_hash"],
            role=user_data.get("role", "consumer"),
            is_synthetic=bool(user_data.get("is_synthetic", False)),
            status=user_data.get("status", "ACTIVE"),
            preferred_currency=user_data.get("preferred_currency", "INR"),
            theme=user_data.get("theme", "dark"),
            timezone=user_data.get("timezone", "Asia/Kolkata"),
            gateway_cascade=user_data.get(
                "gateway_cascade",
                "HDFC Nodal -> ICICI Acquirer -> Axis Backup",
            ),
            payout_rail=user_data.get("payout_rail", "IMPS"),
            wallet_balance=Decimal(str(user_data.get("wallet_balance", "0.00"))),
            bank_name=user_data.get("bank_name"),
            account_number=_encrypt_user_field(user_id, "account_number", user_data.get("account_number")),
            ifsc=_encrypt_user_field(user_id, "ifsc", user_data.get("ifsc")),
            vpa=_encrypt_user_field(user_id, "vpa", user_data.get("vpa")),
            business_name=user_data.get("business_name"),
            gstin=_encrypt_user_field(user_id, "gstin", user_data.get("gstin")),
            created_at=created_at,
        )
        self._session.add(model)
        await self._session.flush()
        return self._to_dict(model, actor_id=model.id)

    async def update_fields(self, user_id: str, updates: dict[str, Any]) -> dict[str, Any] | None:
        stmt = select(UserModel).where(UserModel.id == user_id)
        result = await self._session.execute(stmt)
        model = result.scalar_one_or_none()
        if model is None:
            return None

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
        for key, value in updates.items():
            if key in allowed:
                if key == "wallet_balance":
                    setattr(model, key, Decimal(str(value)))
                elif key in USER_SENSITIVE_FIELDS:
                    setattr(model, key, _encrypt_user_field(user_id, key, value))
                else:
                    setattr(model, key, value)

        await self._session.flush()
        return self._to_dict(model, actor_id=model.id)

    async def adjust_wallet_balance(self, user_id: str, delta: Decimal) -> dict[str, Any] | None:
        delta_dec = Decimal(str(delta)).quantize(Decimal("0.0001"))
        stmt = select(UserModel).where(UserModel.id == user_id).with_for_update()
        result = await self._session.execute(stmt)
        model = result.scalar_one_or_none()
        if model is None:
            return None

        update_stmt = (
            update(UserModel)
            .where(UserModel.id == user_id)
            .values(wallet_balance=UserModel.wallet_balance + delta_dec)
        )
        if delta_dec < Decimal("0.0000"):
            update_stmt = update_stmt.where(
                UserModel.wallet_balance + delta_dec >= Decimal("0.0000")
            )
        upd_res = await self._session.execute(update_stmt)
        if (upd_res.rowcount or 0) == 0:
            raise ValueError("Insufficient wallet balance.")
        await self._session.flush()
        await self._session.refresh(model)
        return self._to_dict(model, actor_id=model.id)

    async def list_state_items(
        self,
        user_id: str,
        item_type: str | None = None,
    ) -> list[dict[str, Any]]:
        stmt = select(UserStateItemModel).where(UserStateItemModel.user_id == user_id)
        if item_type is not None:
            stmt = stmt.where(UserStateItemModel.item_type == item_type)
        stmt = stmt.order_by(UserStateItemModel.created_at.desc())
        result = await self._session.execute(stmt)
        return [self._state_to_dict(m, actor_id=user_id) for m in result.scalars().all()]

    async def add_state_item(
        self,
        user_id: str,
        item_type: str,
        payload: dict[str, Any],
        item_id: str | None = None,
    ) -> dict[str, Any]:
        encrypted_payload = encrypt_owner_state_payload(user_id, item_type, payload)
        model = UserStateItemModel(
            id=item_id or f"itm_{uuid.uuid4().hex[:12]}",
            user_id=user_id,
            item_type=item_type,
            payload_json=json.dumps(encrypted_payload),
            created_at=datetime.now(timezone.utc),
        )
        self._session.add(model)
        await self._session.flush()
        return self._state_to_dict(model, actor_id=user_id)

    async def update_state_item(
        self,
        user_id: str,
        item_id: str,
        payload: dict[str, Any],
    ) -> dict[str, Any] | None:
        stmt = select(UserStateItemModel).where(
            UserStateItemModel.user_id == user_id,
            UserStateItemModel.id == item_id,
        )
        result = await self._session.execute(stmt)
        model = result.scalar_one_or_none()
        if model is None:
            return None
        encrypted_payload = encrypt_owner_state_payload(user_id, model.item_type, payload)
        model.payload_json = json.dumps(encrypted_payload)
        await self._session.flush()
        return self._state_to_dict(model, actor_id=user_id)

    async def delete_state_item(self, user_id: str, item_id: str) -> bool:
        stmt = delete(UserStateItemModel).where(
            UserStateItemModel.user_id == user_id,
            UserStateItemModel.id == item_id,
        )
        result = await self._session.execute(stmt)
        return (result.rowcount or 0) > 0
