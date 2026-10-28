"""
infrastructure/messaging/kafka_producer.py
-------------------------------------------
Async Kafka producer service — uses structlog for structured logging.
"""
from __future__ import annotations

import json
import logging

import structlog
from aiokafka import AIOKafkaProducer

from core.config import settings

logger = structlog.get_logger(__name__)


class KafkaProducerService:
    def __init__(self) -> None:
        self.producer: AIOKafkaProducer | None = None

    async def start(self) -> None:
        producer = None
        try:
            # Suppress noisy background bootstrap logging when broker is not running locally
            logging.getLogger("aiokafka").setLevel(logging.CRITICAL)
            producer = AIOKafkaProducer(
                bootstrap_servers=settings.KAFKA_BOOTSTRAP_SERVERS,
                value_serializer=lambda v: json.dumps(v).encode("utf-8"),
                request_timeout_ms=1000,
            )
            await producer.start()
            self.producer = producer
            logging.getLogger("aiokafka").setLevel(logging.INFO)
            logger.info("kafka_producer_started", servers=settings.KAFKA_BOOTSTRAP_SERVERS)
        except Exception:
            self.producer = None
            if producer:
                try:
                    await producer.stop()
                except Exception:
                    pass
            logger.warning(
                "kafka_broker_offline",
                servers=settings.KAFKA_BOOTSTRAP_SERVERS,
                detail="Kafka/Redpanda broker not reachable at startup; outbox events will remain queued in DB until broker is online.",
            )

    async def stop(self) -> None:
        if self.producer:
            await self.producer.stop()
            logger.info("kafka_producer_stopped")

    async def send_event(self, topic: str, message: dict) -> None:
        if not self.producer:
            logger.warning("kafka_producer_not_initialized", topic=topic)
            return
        await self.producer.send_and_wait(topic, message)
        logger.debug("kafka_event_sent", topic=topic)


kafka_producer = KafkaProducerService()
