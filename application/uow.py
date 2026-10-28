"""
application/uow.py
-------------------
Unit-of-Work abstraction.
"""
from __future__ import annotations

from abc import ABC, abstractmethod

from domain.interfaces.gateway import PaymentGatewayInterface
from domain.interfaces.ledger_repository import AbstractLedgerRepository
from domain.interfaces.outbox import AbstractOutboxRepository
from domain.interfaces.repository import AbstractPaymentRepository
from infrastructure.database.session import async_session_maker
from infrastructure.database.repositories.payment import SqlAlchemyPaymentRepository
from infrastructure.database.repositories.outbox import SqlAlchemyOutboxRepository
from infrastructure.database.repositories.ledger import SqlAlchemyLedgerRepository
from infrastructure.external.gateway_client import gateway_client


class AbstractUnitOfWork(ABC):
    payments: AbstractPaymentRepository
    outbox: AbstractOutboxRepository
    ledger: AbstractLedgerRepository
    gateway: PaymentGatewayInterface

    @abstractmethod
    async def __aenter__(self) -> "AbstractUnitOfWork": ...

    @abstractmethod
    async def __aexit__(self, exc_type, exc_val, exc_tb) -> None: ...

    @abstractmethod
    async def begin(self) -> None: ...

    @abstractmethod
    async def commit(self) -> None: ...

    @abstractmethod
    async def rollback(self) -> None: ...


class SqlAlchemyUnitOfWork(AbstractUnitOfWork):
    def __init__(self) -> None:
        self.session_maker = async_session_maker
        self.gateway = gateway_client
        self.session = None

    async def begin(self) -> None:
        if self.session is None:
            self.session = self.session_maker()
            self.payments = SqlAlchemyPaymentRepository(self.session)
            self.outbox = SqlAlchemyOutboxRepository(self.session)
            self.ledger = SqlAlchemyLedgerRepository(self.session)
        if not self.session.in_transaction():
            await self.session.begin()

    async def __aenter__(self) -> "SqlAlchemyUnitOfWork":
        await self.begin()
        return self

    async def __aexit__(self, exc_type, exc_val, exc_tb) -> None:
        try:
            if exc_type:
                await self.rollback()
            else:
                await self.commit()
        finally:
            if self.session:
                await self.session.close()

    async def commit(self) -> None:
        if self.session and self.session.in_transaction():
            await self.session.commit()

    async def rollback(self) -> None:
        if self.session and self.session.in_transaction():
            await self.session.rollback()
