"""
API для HTTP-запросов от имени агента.

Агент не имеет прямого доступа к сети (для безопасности).
Если ему нужно проверить API другого сервиса — он делает это
через infra-proxy, который логирует запрос и применяет политики.
"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter
from pydantic import BaseModel, Field, HttpUrl

import httpx

router = APIRouter(prefix="/network", tags=["network"])


class CurlRequest(BaseModel):
    url: str = Field(..., description="URL для запроса")
    method: str = Field("GET", description="HTTP метод")
    headers: dict[str, str] = Field(default_factory=dict)
    body: Any = Field(None, description="Тело запроса (для POST/PUT/PATCH)")
    timeout_ms: int = Field(5000, ge=100, le=30000, description="Таймаут в мс")


class CurlResponse(BaseModel):
    status_code: int
    headers: dict[str, str]
    body: Any
    duration_ms: float
    error: str | None = None


# Whitelist разрешённых хостов. Агент может обращаться только к ним.
# В будущем можно вынести в переменные окружения.
ALLOWED_HOSTS = {
    "backend",
    "frontend",
    "secret-proxy",
    "audit-logger",
    "localhost",
    "127.0.0.1",
}


def _check_host_allowed(url: str) -> None:
    """Проверяет, что хост в whitelist."""
    from urllib.parse import urlparse

    parsed = urlparse(url)
    host = parsed.hostname or ""

    # Разрешаем внутренние имена сервисов Docker
    if host in ALLOWED_HOSTS:
        return

    # Разрешаем IP из приватных диапазонов (для Docker-сети)
    if host.startswith("172.") or host.startswith("10.") or host.startswith("192.168."):
        return

    raise ValueError(
        f"Хост '{host}' не входит в whitelist разрешённых. "
        f"Разрешены: {', '.join(sorted(ALLOWED_HOSTS))}"
    )


@router.post("/curl", response_model=CurlResponse)
async def curl(request: CurlRequest) -> CurlResponse:
    """
    Выполняет HTTP-запрос от имени агента.

    Хост должен быть в whitelist. Все запросы логируются в audit.
    Это защита от exfiltration данных — агент не может отправить
    данные на внешний сервер.
    """
    import time

    try:
        _check_host_allowed(request.url)
    except ValueError as e:
        return CurlResponse(
            status_code=0,
            headers={},
            body=None,
            duration_ms=0,
            error=str(e),
        )

    start = time.monotonic()

    try:
        async with httpx.AsyncClient(
            timeout=request.timeout_ms / 1000.0,
            follow_redirects=True,
        ) as client:
            response = await client.request(
                method=request.method,
                url=request.url,
                headers=request.headers,
                json=request.body if isinstance(request.body, (dict, list)) else None,
                content=request.body if isinstance(request.body, str) else None,
            )

            duration_ms = (time.monotonic() - start) * 1000.0

            # Пытаемся распарсить body как JSON, иначе как текст
            try:
                body = response.json()
            except Exception:
                body = response.text

            return CurlResponse(
                status_code=response.status_code,
                headers=dict(response.headers),
                body=body,
                duration_ms=duration_ms,
            )
    except httpx.TimeoutException:
        duration_ms = (time.monotonic() - start) * 1000.0
        return CurlResponse(
            status_code=0,
            headers={},
            body=None,
            duration_ms=duration_ms,
            error=f"Timeout after {request.timeout_ms} ms",
        )
    except httpx.HTTPError as e:
        duration_ms = (time.monotonic() - start) * 1000.0
        return CurlResponse(
            status_code=0,
            headers={},
            body=None,
            duration_ms=duration_ms,
            error=str(e),
        )


@router.get("/health/{service}")
async def check_service_health(service: str) -> dict[str, Any]:
    """
    Проверяет здоровье внутреннего сервиса.

    Делает GET /health на указанный сервис и возвращает результат.
    """
    if service not in ALLOWED_HOSTS:
        return {
            "service": service,
            "available": False,
            "error": f"Сервис '{service}' не в whitelist",
        }

    try:
        async with httpx.AsyncClient(timeout=2.0) as client:
            response = await client.get(f"http://{service}/health")
            return {
                "service": service,
                "available": response.status_code == 200,
                "status_code": response.status_code,
                "response": response.json() if response.status_code == 200 else None,
            }
    except httpx.HTTPError as e:
        return {
            "service": service,
            "available": False,
            "error": str(e),
        }
