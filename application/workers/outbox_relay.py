"""
application/workers/outbox_relay.py
-----------------------------------
Transactional Outbox relay worker with telemetry and poison pill circuit breaker.

Connection-leak fix — 3-phase lock-free I/O pattern
----------------------------------------------------
Previous implementation held a single ``async with session.begin()`` open across
ALL Kafka network calls in the batch.  Under Kafka latency spikes this exhausted
the PostgreSQL connection pool because every idle connection was consumed by relay
goroutines waiting for Kafka ACKs.

The corrected pattern strictly separates I/O phases so that zero database
connections are held while network calls are in-flight:

  Phase 1 — LOCK & MARK (short transaction)
    SELECT … WHERE status='PENDING' FOR UPDATE SKIP LOCKED
    UPDATE status → 'SENDING'
    COMMIT → connection returned to pool immediately.

  Phase 2 — NETWORK I/O (no DB connection held)
    Call kafka_producer.send_event() for each event in the in-memory batch.
    No session, no transaction, no connection consumed.

  Phase 3 — FINALISE (one short transaction per event)
    On success  → UPDATE status='PROCESSED'
    On terminal → UPDATE status='DLQ'
    On transient → UPDATE status='PENDING', retry_count += 1
    COMMIT → connection returned to pool immediately.

Maximum DB connection hold time per cycle:
  Phase 1: one SELECT + one batch UPDATE  (~1–3 ms)
  Phase 3: one UPDATE per event           (~1 ms × batch_size, serial)
  Zero connections held during Kafka I/O regardless of broker latency.
"""
from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass


import structlog
from sqlalchemy import select, update

from infrastructure.database.session import async_session_maker, is_postgres_available
from infrastructure.database.models import OutboxEventModel
from infrastructure.messaging.kafka_producer import kafka_producer

logger = structlog.get_logger(__name__)

_POLL_INTERVAL_SECONDS = 2
_BATCH_SIZE = 50
_MAX_RETRIES = 5

# Exception class names that indicate the message itself is undeliverable
# regardless of broker health (payload too large, bad schema, etc.).
# These are caught by name because aiokafka may not be installed in all envs.
_TERMINAL_EXC_NAMES = frozenset(
    {"RecordTooLargeError", "ValueError", "TypeError", "KafkaConfigurationError"}
)


# ---------------------------------------------------------------------------
# Internal value object: holds everything needed to send one event to Kafka
# and then write the outcome back to the DB without re-querying.
# ---------------------------------------------------------------------------


@dataclass
class _PendingEvent:
    """Snapshot of an outbox row captured during Phase 1."""

    id: str
    event_type: str
    aggregate_type: str
    aggregate_id: str
    payload_dict: dict
    retry_count: int
    trace_id: str


# ---------------------------------------------------------------------------
# Phase helpers
# ---------------------------------------------------------------------------


async def _phase1_lock_and_mark(batch_size: int) -> list[_PendingEvent]:
    """
    Phase 1 — open a short transaction, claim PENDING rows, mark them SENDING,
    commit, and return the in-memory batch.  The DB connection is released
    before any Kafka I/O starts.
    """
    pending: list[_PendingEvent] = []

    async with async_session_maker() as session:
        async with session.begin():
            # Claim up to batch_size PENDING rows atomically.
            stmt = (
                select(OutboxEventModel)
                .where(OutboxEventModel.status == "PENDING")
                .order_by(OutboxEventModel.created_at.asc())
                .limit(batch_size)
                .with_for_update(skip_locked=True)
            )
            result = await session.execute(stmt)
            events = result.scalars().all()

            if not events:
                return pending

            ids_to_mark = [e.id for e in events]

            # Snapshot the data we need for Phase 2 before the session closes.
            for event in events:
                try:
                    payload_dict = json.loads(event.payload)
                except (json.JSONDecodeError, ValueError):
                    # Corrupt payload — treat as terminal; skip to DLQ immediately.
                    payload_dict = {}
                pending.append(
                    _PendingEvent(
                        id=event.id,
                        event_type=event.event_type,
                        aggregate_type=event.aggregate_type,
                        aggregate_id=event.aggregate_id,
                        payload_dict=payload_dict,
                        retry_count=event.retry_count,
                        trace_id=payload_dict.get("trace_id", "unknown"),
                    )
                )

            # Bulk-mark claimed rows as SENDING so other relay pods skip them.
            await session.execute(
                update(OutboxEventModel)
                .where(OutboxEventModel.id.in_(ids_to_mark))
                .values(status="SENDING")
            )
            # COMMIT here — connection returned to pool before any Kafka I/O.

    return pending


async def _phase3_finalise(event_id: str, new_status: str, new_retry_count: int) -> None:
    """
    Phase 3 — open a short transaction to write the final outcome for one
    event row, then commit immediately.
    """
    async with async_session_maker() as session:
        async with session.begin():
            await session.execute(
                update(OutboxEventModel)
                .where(OutboxEventModel.id == event_id)
                .values(status=new_status, retry_count=new_retry_count)
            )
            # COMMIT here — connection returned to pool.


# ---------------------------------------------------------------------------
# Main poll loop
# ---------------------------------------------------------------------------


async def poll_outbox_events() -> None:
    """
    Continuously poll the outbox table and relay events to Kafka/Redpanda.

    Uses the strict 3-phase lock-free I/O pattern described in the module
    docstring so that PostgreSQL connections are never held during Kafka I/O.
    """
    logger.info("outbox_relay_started", poll_interval=_POLL_INTERVAL_SECONDS)
    pg_unavailable_logged = False
    backoff_seconds = _POLL_INTERVAL_SECONDS

    while True:
        try:
            if not await is_postgres_available(timeout_seconds=1.0):
                if not pg_unavailable_logged:
                    logger.warning(
                        "outbox_relay_postgres_unavailable",
                        backoff_seconds=backoff_seconds,
                    )
                    pg_unavailable_logged = True
                await asyncio.sleep(backoff_seconds)
                backoff_seconds = min(30, max(5, backoff_seconds * 2))
                continue

            if pg_unavailable_logged:
                logger.info("outbox_relay_postgres_restored")
                pg_unavailable_logged = False
            backoff_seconds = _POLL_INTERVAL_SECONDS

            # ── PHASE 1: Short transaction — claim & mark SENDING ──────────
            batch: list[_PendingEvent] = await _phase1_lock_and_mark(_BATCH_SIZE)

            if not batch:
                await asyncio.sleep(_POLL_INTERVAL_SECONDS)
                continue

            logger.debug("outbox_relay_batch_claimed", count=len(batch))

            # ── PHASE 2: Kafka network I/O — zero DB connections held ──────
            for event in batch:
                with structlog.contextvars.bound_contextvars(
                    trace_id=event.trace_id,
                    outbox_event_id=event.id,
                    aggregate_type=event.aggregate_type,
                    aggregate_id=event.aggregate_id,
                    event_type=event.event_type,
                    retry_count=event.retry_count,
                ):
                    # ── PHASE 3: Finalise outcome in its own short txn ─────
                    if event.retry_count >= _MAX_RETRIES:
                        logger.critical(
                            "outbox_event_poison_pill",
                            reason="max_retries_exceeded",
                        )
                        await _phase3_finalise(event.id, "DLQ", event.retry_count)
                        continue

                    # Corrupt payload — no point retrying.
                    if not event.payload_dict:
                        logger.critical(
                            "outbox_event_terminal_error",
                            error="empty or corrupt payload",
                            exc_type="JSONDecodeError",
                        )
                        await _phase3_finalise(event.id, "DLQ", event.retry_count)
                        continue

                    try:
                        topic = event.event_type.replace(".", "-")
                        await kafka_producer.send_event(topic, event.payload_dict)

                        # ── Success path ───────────────────────────────────
                        logger.info("outbox_event_relayed", topic=topic)
                        await _phase3_finalise(event.id, "PROCESSED", event.retry_count)

                    except Exception as exc:
                        exc_name = exc.__class__.__name__

                        if exc_name in _TERMINAL_EXC_NAMES:
                            # Terminal error — the message itself is broken.
                            logger.critical(
                                "outbox_event_terminal_error",
                                error=str(exc),
                                exc_type=exc_name,
                            )
                            await _phase3_finalise(event.id, "DLQ", event.retry_count)
                        else:
                            # Transient error — broker unreachable / timeout.
                            # Reset to PENDING so the next poll cycle retries.
                            new_retry_count = event.retry_count + 1
                            logger.warning(
                                "outbox_event_transient_error",
                                error=str(exc),
                                exc_type=exc_name,
                                new_retry_count=new_retry_count,
                            )
                            await _phase3_finalise(event.id, "PENDING", new_retry_count)
                        # Do NOT break the batch — continue to the next event.

        except asyncio.CancelledError:
            logger.info("outbox_relay_stopped")
            raise
        except Exception as exc:
            logger.warning("outbox_relay_poll_error", error=str(exc))

        await asyncio.sleep(_POLL_INTERVAL_SECONDS)


class OutboxRelayWorker:
    """Transactional Outbox relay worker that streams events to Redpanda/Kafka."""

    def __init__(
        self,
        poll_interval: int = _POLL_INTERVAL_SECONDS,
        batch_size: int = _BATCH_SIZE,
        max_retries: int = _MAX_RETRIES,
    ) -> None:
        self.poll_interval = poll_interval
        self.batch_size = batch_size
        self.max_retries = max_retries

    async def run(self) -> None:
        logger.info("outbox_relay_worker_starting", poll_interval=self.poll_interval)
        # Retry connecting to Redpanda/Kafka until cluster is ready
        while True:
            try:
                await kafka_producer.start()
                break
            except Exception as exc:
                logger.warning("kafka_producer_wait_retry", error=str(exc))
                await asyncio.sleep(2)

        try:
            await poll_outbox_events()
        finally:
            await kafka_producer.stop()


if __name__ == "__main__":
    worker = OutboxRelayWorker()
    asyncio.run(worker.run())
