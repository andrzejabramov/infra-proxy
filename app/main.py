"""
Главный модуль infra-proxy.

Точка входа FastAPI-приложения. Собирает:
- API-роутеры
- Middleware (CORS, логирование)
- Lifespan (startup/shutdown)
- Health-check endpoint
"""

from __future__ import annotations

import logging
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse

from .api import api_router
from .audit import (
    AuditClient,
    AuditTracker,
    EventType,
    EventStatus,
    set_correlation_id,
    reset_correlation_id,
    get_correlation_id,
)
from .dependencies import get_audit_client, get_policy, shutdown as shutdown_deps
from .policies import PolicyError

# Настраиваем логирование
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger(__name__)


@asynccontextmanager
async def lifespan(app: FastAPI):
    """
    Lifespan контекст: startup и shutdown.

    Startup:
    - Логируем конфигурацию политик
    - Проверяем подключение к Docker

    Shutdown:
    - Закрываем соединения (Docker, HTTP-клиенты)
    """
    # Startup
    logger.info("Запуск infra-proxy...")
    policy = get_policy()
    logger.info(
        "Политики: операции=%s, контейнеры=%s",
        sorted(op.value for op in policy.allowed_operations),
        sorted(policy.allowed_containers),
    )

    audit = get_audit_client()
    logger.info("Audit client инициализирован")

    yield

    # Shutdown
    logger.info("Остановка infra-proxy...")
    await shutdown_deps()
    logger.info("infra-proxy остановлен")


app = FastAPI(
    title="infra-proxy",
    description="Безопасный мост к Docker для AI-агентов",
    version="0.1.0",
    lifespan=lifespan,
)

# CORS — разрешаем запросы от агента
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],  # В production заменить на конкретные origins
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


# --- Middleware для аудита запросов ---


@app.middleware("http")
async def audit_middleware(request: Request, call_next):
    """
    Логирует каждый HTTP-запрос в audit.

    Генерирует correlation_id, который используется во всех
    связанных событиях (policy checks, docker operations).
    """
    import time
    import uuid

    # Генерируем correlation_id для этого запроса
    cid = str(uuid.uuid4())
    set_correlation_id(cid)

    audit = get_audit_client()
    tracker = AuditTracker(audit)

    start = time.monotonic()
    status_code = 500

    try:
        response = await call_next(request)
        status_code = response.status_code
        return response
    finally:
        duration_ms = (time.monotonic() - start) * 1000.0

        # Отправляем событие о запросе
        from .audit import AuditEvent

        event = AuditEvent(
            event_type=EventType.REQUEST,
            client_id="agent",
            status=EventStatus.SUCCESS if status_code < 400 else EventStatus.FAILURE,
            endpoint=request.url.path,
            method=request.method,
            duration_ms=duration_ms,
            details={"status_code": status_code},
        )

        # Fire-and-forget
        import asyncio

        try:
            loop = asyncio.get_running_loop()
            loop.create_task(audit.send_event(event))
        except RuntimeError:
            pass

        reset_correlation_id()


# --- Обработка ошибок политик ---


@app.exception_handler(PolicyError)
async def policy_error_handler(request: Request, exc: PolicyError):
    """Глобальный обработчик PolicyError."""
    status_code = 403
    if "confirmation" in exc.code:
        status_code = 400
    elif "rate_limit" in exc.code:
        status_code = 429

    return JSONResponse(
        status_code=status_code,
        content={"error": str(exc), "code": exc.code},
    )


# --- Health-check ---


@app.get("/health", tags=["system"])
async def health() -> dict:
    """
    Health-check endpoint.

    Возвращает статус сервиса и Docker daemon.
    """
    from .docker_client import DockerClient
    from .dependencies import get_docker_client

    docker = get_docker_client()
    docker_health = await docker.health()

    return {
        "status": "ok",
        "service": "infra-proxy",
        "version": "0.1.0",
        "docker": docker_health,
    }


# --- Регистрация роутеров ---


app.include_router(api_router)


# --- Root ---


@app.get("/", tags=["system"])
async def root() -> dict:
    """Корневой endpoint — информация о сервисе."""
    return {
        "service": "infra-proxy",
        "description": "Безопасный мост к Docker для AI-агентов",
        "docs": "/docs",
        "health": "/health",
    }
