"""
Клиент аудита infra-proxy.

Отправляет события в audit-logger через HTTP API. Все вызовы
неблокирующие — если audit-logger недоступен, сервис продолжает
работать (graceful degradation).

Архитектурное решение:
- Аудит — это side-effect, не бизнес-логика.
- Падение audit-logger не должно ронять infra-proxy.
- Но мы должны знать о проблемах с аудитом (fallback на локальный лог).

События:
- request: каждый HTTP-запрос к infra-proxy
- docker_operation: каждая операция с Docker
- policy_violation: нарушение политики безопасности
- error: необработанная ошибка
"""

from __future__ import annotations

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


# --- Контекстный корреляционный ID ---
# Позволяет связать все события одного запроса, даже если они
# генерируются в разных частях кода (endpoint -> policy -> docker_client).
_correlation_id_var: ContextVar[str | None] = ContextVar("correlation_id", default=None)


def get_correlation_id() -> str:
    """Возвращает текущий correlation_id или генерирует новый."""
    cid = _correlation_id_var.get()
    if cid is None:
        cid = str(uuid.uuid4())
        _correlation_id_var.set(cid)
    return cid


def set_correlation_id(cid: str) -> None:
    """Устанавливает correlation_id для текущего контекста."""
    _correlation_id_var.set(cid)


def reset_correlation_id() -> None:
    """Сбрасывает correlation_id (вызывать в конце запроса)."""
    _correlation_id_var.set(None)


# --- Модели событий ---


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
    """
    Структурированное событие аудита.

    Все поля опциональны кроме timestamp и event_type — это позволяет
    логировать разные типы событий без дублирования кода.
    """

    timestamp: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))
    event_type: EventType
    correlation_id: str = Field(default_factory=get_correlation_id)
    client_id: str = "agent"  # Идентификатор агента (в будущем — из JWT)
    status: EventStatus = EventStatus.SUCCESS

    # Контекст операции
    operation: str | None = None  # "build", "restart", "exec", etc.
    container: str | None = None
    endpoint: str | None = None  # HTTP endpoint
    method: str | None = None  # HTTP method

    # Результаты
    duration_ms: float | None = None
    error_code: str | None = None
    error_message: str | None = None

    # Дополнительные данные (без чувствительной информации!)
    details: dict[str, Any] = Field(default_factory=dict)

    model_config = {
        "json_schema_extra": {
            "example": {
                "timestamp": "2026-12-02T10:30:00Z",
                "event_type": "docker_operation",
                "correlation_id": "550e8400-e29b-41d4-a716-446655440000",
                "client_id": "agent",
                "status": "success",
                "operation": "build",
                "container": "frontend",
                "duration_ms": 1234.5,
            }
        }
    }


# --- Настройки ---


class AuditSettings(BaseSettings):
    """
    Настройки клиента аудита.

    AUDIT_LOGGER_URL — URL audit-logger сервиса.
    AUDIT_TIMEOUT_MS — таймаут отправки события (короткий, чтобы не блокировать).
    AUDIT_FALLBACK_TO_LOG — если True, при недоступности audit-logger
    пишем события в локальный лог (для отладки).
    """

    model_config = {"env_prefix": "INFRA_"}

    audit_logger_url: str = "http://audit-logger:8002"
    audit_timeout_ms: int = 1000
    audit_fallback_to_log: bool = True


# --- Клиент ---


class AuditClient:
    """
    Клиент для отправки событий в audit-logger.

    Использование:
        audit = AuditClient.from_settings()

        # В начале запроса:
        with audit.track(operation="build", container="frontend") as tracker:
            # ... выполняем операцию ...
            tracker.set_status("success")

        # Или явно:
        await audit.send_event(AuditEvent(
            event_type=EventType.POLICY_VIOLATION,
            operation="rm",
            status=EventStatus.DENIED,
            error_code="operation_not_allowed",
        ))
    """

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
        """
        Отправляет событие в audit-logger.

        Неблокирующий вызов: если audit-logger недоступен, логируем
        локально и продолжаем работу.
        """
        try:
            response = await self._client.post(
                "/events",
                json=event.model_dump(mode="json"),
            )
            response.raise_for_status()
        except httpx.TimeoutException:
            logger.warning(
                "Audit timeout: не удалось отправить событие %s за %d ms",
                event.event_type,
                self._settings.audit_timeout_ms,
            )
            if self._settings.audit_fallback_to_log:
                logger.info("Audit fallback: %s", event.model_dump_json())
        except httpx.HTTPStatusError as e:
            logger.warning(
                "Audit HTTP error: %s при отправке %s",
                e.response.status_code,
                event.event_type,
            )
            if self._settings.audit_fallback_to_log:
                logger.info("Audit fallback: %s", event.model_dump_json())
        except Exception as e:
            # Ловим всё — аудит не должен ронять сервис
            logger.error("Audit unexpected error: %s", e, exc_info=True)
            if self._settings.audit_fallback_to_log:
                logger.info("Audit fallback: %s", event.model_dump_json())

    async def close(self) -> None:
        """Закрывает HTTP-клиент (вызывать при shutdown)."""
        await self._client.aclose()


# --- Convenience-методы для типичных событий ---


class _EventTracker:
    """
    Контекстный менеджер для трекинга операции.

    Автоматически измеряет duration и отправляет событие при выходе.
    """

    def __init__(
        self,
        client: AuditClient,
        event_type: EventType,
        operation: str | None = None,
        container: str | None = None,
        endpoint: str | None = None,
        method: str | None = None,
        client_id: str = "agent",
    ):
        self._client = client
        self._event_type = event_type
        self._operation = operation
        self._container = container
        self._endpoint = endpoint
        self._method = method
        self._client_id = client_id
        self._status = EventStatus.SUCCESS
        self._error_code: str | None = None
        self._error
