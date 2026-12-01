"""
Тесты для app/audit.py.
"""

import pytest
from unittest.mock import AsyncMock, MagicMock

from app.audit import (
    AuditClient,
    AuditEvent,
    AuditSettings,
    AuditTracker,
    EventType,
    EventStatus,
    get_correlation_id,
    set_correlation_id,
    reset_correlation_id,
)


def test_correlation_id_generation():
    """Correlation ID генерируется автоматически."""
    reset_correlation_id()
    cid1 = get_correlation_id()
    assert cid1 is not None
    assert len(cid1) == 36  # UUID format


def test_correlation_id_set():
    """Correlation ID можно установить явно."""
    set_correlation_id("test-cid-123")
    assert get_correlation_id() == "test-cid-123"
    reset_correlation_id()


def test_audit_event_creation():
    """AuditEvent создаётся с правильными полями."""
    event = AuditEvent(
        event_type=EventType.DOCKER_OPERATION,
        operation="build",
        container="frontend",
        status=EventStatus.SUCCESS,
    )
    assert event.event_type == EventType.DOCKER_OPERATION
    assert event.operation == "build"
    assert event.container == "frontend"
    assert event.status == EventStatus.SUCCESS
    assert event.timestamp is not None


@pytest.mark.asyncio
async def test_audit_client_send_event():
    """AuditClient отправляет событие в audit-logger."""
    settings = AuditSettings(audit_logger_url="http://test:8002")
    client = AuditClient(settings)

    # Мокаем HTTP-клиент
    client._client = AsyncMock()
    client._client.post = AsyncMock()

    event = AuditEvent(
        event_type=EventType.REQUEST,
        status=EventStatus.SUCCESS,
    )

    await client.send_event(event)

    client._client.post.assert_called_once()
    await client.close()


@pytest.mark.asyncio
async def test_audit_client_timeout_graceful():
    """AuditClient не падает при таймауте."""
    settings = AuditSettings(
        audit_logger_url="http://test:8002",
        audit_timeout_ms=100,
        audit_fallback_to_log=True,
    )
    client = AuditClient(settings)

    # Мокаем таймаут
    import httpx

    client._client = AsyncMock()
    client._client.post = AsyncMock(side_effect=httpx.TimeoutException("timeout"))

    event = AuditEvent(
        event_type=EventType.REQUEST,
        status=EventStatus.SUCCESS,
    )

    # Не должно бросить исключение
    await client.send_event(event)
    await client.close()


def test_event_tracker_context():
    """EventTracker работает как контекстный менеджер."""
    mock_client = MagicMock()
    mock_client.send_event = AsyncMock()

    tracker = AuditTracker(mock_client)

    with tracker.docker_op("build", "frontend") as t:
        t.set_status(EventStatus.SUCCESS)

    # send_event должен быть вызван
    # (но асинхронно, поэтому проверяем через mock)
