"""
domain/interfaces/outbox.py
-----------------------------
Abstract Outbox port — domain-layer contract for the transactional outbox.

Keeps the application layer free of SQLAlchemy / infrastructure knowledge.
The concrete SqlAlchemy adapter (infrastructure/database/repositories/outbox.py)
implements this interface and is injected via the Unit of Work.

NO framework imports.  NO ORM imports.  Pure ABC + stdlib only.
"""
from __future__ import annotations

from abc import ABC, abstractmethod

from domain.events.payment_events import DomainEvent


class AbstractOutboxRepository(ABC):
    """
    Port for the Transactional Outbox pattern.

    An event enqueued here is persisted within the *same database transaction*
    as the aggregate state change, guaranteeing exactly-once delivery semantics
    when combined with the outbox relay worker.
    """

    @abstractmethod
    async def enqueue(
        self,
        aggregate_type: str,
        aggregate_id: str,
        event_type: str,
        payload: str,
    ) -> None:
        """
        Persist a domain event to the outbox table inside the current
        unit-of-work transaction.

        The relay worker will later read these rows and publish them to Kafka,
        marking each one as processed atomically via SELECT FOR UPDATE SKIP LOCKED.
        """
        ...

    async def enqueue_event(self, event: DomainEvent) -> None:
        """
        Convenience method to enqueue a DomainEvent instance.
        """
        import json
        payload = json.dumps(event.to_dict()) if hasattr(event, "to_dict") else "{}"
        await self.enqueue(
            aggregate_type=getattr(event, "aggregate_type", "payment"),
            aggregate_id=getattr(event, "aggregate_id", ""),
            event_type=getattr(event, "event_type", event.__class__.__name__),
            payload=payload,
        )
