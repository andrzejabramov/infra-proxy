"""
API для чтения аудит-логов.

Агент может запросить свои последние действия для самоанализа.
Это полезно для отладки: "почему я не смог удалить контейнер?"
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

from fastapi import APIRouter, Query
from pydantic import BaseModel

import httpx
from pydantic_settings import BaseSettings

router = APIRouter(prefix="/audit", tags=["audit"])


class AuditSettings(BaseSettings):
    model_config = {"env_prefix": "INFRA_"}
    audit_logger_url: str = "http://audit-logger:8002"


class AuditEventResponse(BaseModel):
    timestamp: datetime
    event_type: str
    correlation_id: str
    client_id: str
    status: str
    operation: str | None = None
    container: str | None = None
    endpoint: str | None = None
    method: str | None = None
    duration_ms: float | None = None
    error_code: str | None = None
    error_message: str | None = None
    details: dict[str, Any] = {}


class AuditListResponse(BaseModel):
    events: list[AuditEventResponse]
    total: int
    limit: int
    offset: int


@router.get("/events", response_model=AuditListResponse)
async def get_audit_events(
    since: datetime | None = Query(None, description="С какого времени"),
    event_type: str | None = Query(None, description="Фильтр по типу"),
    operation: str | None = Query(None, description="Фильтр по операции"),
    container: str | None = Query(None, description="Фильтр по контейнеру"),
    status: str | None = Query(None, description="Фильтр по статусу"),
    limit: int = Query(100, ge=1, le=1000),
    offset: int = Query(0, ge=0),
) -> AuditListResponse:
    """
    Возвращает события аудита.

    Проксирует запрос в audit-logger. Агент может использовать
    для самоанализа: "что я делал за последний час?"
    """
    settings = AuditSettings()

    params: dict[str, Any] = {"limit": limit, "offset": offset}
    if since:
        params["since"] = since.isoformat()
    if event_type:
        params["event_type"] = event_type
    if operation:
        params["operation"] = operation
    if container:
        params["container"] = container
    if status:
        params["status"] = status

    async with httpx.AsyncClient(timeout=5.0) as client:
        try:
            response = await client.get(
                f"{settings.audit_logger_url}/events",
                params=params,
            )
            response.raise_for_status()
            data = response.json()
            return AuditListResponse(**data)
        except httpx.HTTPError as e:
            # Если audit-logger недоступен — возвращаем пустой список
            # Это graceful degradation
            return AuditListResponse(
                events=[],
                total=0,
                limit=limit,
                offset=offset,
            )


@router.get("/events/stats")
async def get_audit_stats() -> dict[str, Any]:
    """
    Возвращает статистику по событиям.

    Полезно для мониторинга: сколько операций, сколько ошибок.
    """
    settings = AuditSettings()

    async with httpx.AsyncClient(timeout=5.0) as client:
        try:
            response = await client.get(f"{settings.audit_logger_url}/events/stats")
            response.raise_for_status()
            return response.json()
        except httpx.HTTPError:
            return {
                "available": False,
                "message": "audit-logger недоступен",
            }
