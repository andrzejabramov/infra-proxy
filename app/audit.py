"""
Клиент аудита infra-proxy.
Отправляет события в audit-logger через HTTP API.
"""

from __future__ import annotations
import asyncio
import logging
import time
import uuid
from contextvars import ContextVar
from datetime import datetime, timezone
from enum import Enum
from typing import Any

import httpx
from pydantic import BaseModel, Field
from pydantic_settings import BaseSettings

logger = logging.getLogger(__name__)

_correlation_id_var: ContextVar[str | None] = ContextVar("correlation_id", default=None)


def get_correlation_id() -> str:
    cid = _correlation_id_var.get()
    if cid is None:
        cid = str(uuid.uuid4())
        _correlation_id_var.set(cid)
    return cid


def set_correlation_id(cid: str) -> None:
    _correlation_id_var.set(cid)


def reset_correlation_id() -> None:
    _correlation_id_var.set(None)


class EventType(str, Enum):
    REQUEST = "request"
    DOCKER_OPERATION = "docker_operation"
    POLICY_VIOLATION = "policy_violation"
    ERROR = "error"


class EventStatus(str, Enum):
    SUCCESS = "success"
    FAILURE = "failure"
    DENIED = "denied"


class AuditEvent(BaseModel):
    timestamp: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))
    event_type: EventType
    correlation_id: str = Field(default_factory=get_correlation_id)
    client_id: str = "agent"
    status: EventStatus = EventStatus.SUCCESS
    operation: str | None = None
    container: str | None = None
    endpoint: str | None = None
    method: str | None = None
    duration_ms: float | None = None
    error_code: str | None = None
    error_message: str | None = None
    details: dict[str, Any] = Field(default_factory=dict)


class AuditSettings(BaseSettings):
    model_config = {"env_prefix": "INFRA_"}
    audit_logger_url: str = "http://audit-logger:8002"
    audit_timeout_ms: int = 1000
    audit_fallback_to_log: bool = True


class AuditTracker:
    """Контекстный менеджер для отслеживания времени и статуса операции."""

    def __init__(self, client: "AuditClient", event: AuditEvent | None = None):
        self._client = client
        if event is None:
            event = AuditEvent(event_type=EventType.REQUEST)
        self._event = event
        self._start_time: float | None = None

    def set_status(self, status: EventStatus | str) -> None:
        if isinstance(status, str):
            status = EventStatus(status)
        self._event.status = status

    def set_error(self, code: str, message: str) -> None:
        self._event.error_code = code
        self._event.error_message = message
        self._event.status = EventStatus.FAILURE

    def docker_op(
        self, operation: str | None = None, container: str | None = None
    ) -> "AuditTracker":
        """Шорткат для Docker-операций."""
        if operation:
            self._event.operation = operation
        if container:
            self._event.container = container
        self._event.event_type = EventType.DOCKER_OPERATION
        self._start_time = time.time()
        return self

    async def __aenter__(self) -> "AuditTracker":
        self._start_time = time.time()
        return self

    async def __aexit__(self, exc_type, exc_val, exc_tb) -> bool:
        if self._start_time:
            self._event.duration_ms = (time.time() - self._start_time) * 1000
        if exc_type is not None:
            self.set_error("unhandled_exception", str(exc_val))
        await self._client.send_event(self._event)
        return False

    def __enter__(self) -> "AuditTracker":
        self._start_time = time.time()
        return self

    def __exit__(self, exc_type, exc_val, exc_tb) -> bool:
        if self._start_time:
            self._event.duration_ms = (time.time() - self._start_time) * 1000
        if exc_type is not None:
            self.set_error("unhandled_exception", str(exc_val))
        # Fire-and-forget для синхронного контекста
        try:
            loop = asyncio.get_running_loop()
            loop.create_task(self._client.send_event(self._event))
        except RuntimeError:
            pass
        return False


class AuditClient:
    def __init__(self, settings: AuditSettings):
        self._settings = settings
        self._client = httpx.AsyncClient(
            base_url=settings.audit_logger_url,
            timeout=settings.audit_timeout_ms / 1000.0,
        )

    @classmethod
    def from_settings(cls, settings: AuditSettings | None = None) -> "AuditClient":
        return cls(settings or AuditSettings())

    async def send_event(self, event: AuditEvent) -> None:
        try:
            response = await self._client.post(
                "/events", json=event.model_dump(mode="json")
            )
            response.raise_for_status()
        except httpx.TimeoutException:
            logger.warning("Audit timeout: %s", event.event_type)
            if self._settings.audit_fallback_to_log:
                logger.info("Audit fallback: %s", event.model_dump_json())
        except Exception as e:
            logger.error("Audit error: %s", e, exc_info=True)
            if self._settings.audit_fallback_to_log:
                logger.info("Audit fallback: %s", event.model_dump_json())

    def track(
        self,
        operation: str | None = None,
        container: str | None = None,
        endpoint: str | None = None,
        method: str | None = None,
        event_type: EventType = EventType.DOCKER_OPERATION,
    ) -> AuditTracker:
        """Создает контекстный менеджер для аудита операции."""
        event = AuditEvent(
            event_type=event_type,
            operation=operation,
            container=container,
            endpoint=endpoint,
            method=method,
        )
        return AuditTracker(self, event)

    def docker_op(
        self, operation: str | None = None, container: str | None = None
    ) -> AuditTracker:
        """Шорткат для создания трекера Docker-операций."""
        return self.track(
            operation=operation,
            container=container,
            event_type=EventType.DOCKER_OPERATION,
        )

    async def close(self) -> None:
        await self._client.aclose()
