"""
API endpoints для управления контейнерами.

Все endpoints:
1. Валидируют входные данные через Pydantic
2. Вызывают DockerClient (который проверяет политики и логирует)
3. Возвращают структурированные ответы
4. Обрабатывают ошибки и возвращают правильные HTTP-статусы
"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field

from ..docker_client import (
    ContainerNotFoundError,
    DockerClient,
    DockerClientError,
    DockerOperationError,
)
from ..dependencies import get_docker_client
from ..policies import (
    ConfirmationRequiredError,
    ContainerNotAllowedError,
    OperationNotAllowedError,
    PolicyError,
    RateLimitExceededError,
)

router = APIRouter(prefix="/containers", tags=["containers"])


# --- Request/Response модели ---


class BuildRequest(BaseModel):
    container: str = Field(..., description="Имя контейнера для пересборки")


class BuildResponse(BaseModel):
    success: bool
    container: str
    logs: str
    duration_ms: float


class RestartRequest(BaseModel):
    container: str


class RestartResponse(BaseModel):
    success: bool
    container: str
    duration_ms: float


class LogsResponse(BaseModel):
    container: str
    logs: str
    tail_lines: int


class ExecRequest(BaseModel):
    container: str
    command: str | list[str] = Field(
        ..., description="Команда для выполнения. Строка или массив аргументов."
    )


class ExecResponse(BaseModel):
    container: str
    command: str
    exit_code: int
    stdout: str
    stderr: str
    duration_ms: float


class RmRequest(BaseModel):
    container: str
    confirm: bool = Field(
        False, description="Подтверждение удаления. Обязательно True."
    )


class ContainerInfoResponse(BaseModel):
    name: str
    status: str
    image: str
    created: str


class ErrorResponse(BaseModel):
    error: str
    code: str
    details: dict[str, Any] | None = None


# --- Обработка ошибок политик ---


def _handle_policy_error(e: PolicyError) -> HTTPException:
    """Преобразует PolicyError в HTTPException с правильным статусом."""
    if isinstance(e, OperationNotAllowedError):
        return HTTPException(status_code=403, detail={"error": str(e), "code": e.code})
    if isinstance(e, ContainerNotAllowedError):
        return HTTPException(status_code=403, detail={"error": str(e), "code": e.code})
    if isinstance(e, ConfirmationRequiredError):
        return HTTPException(status_code=400, detail={"error": str(e), "code": e.code})
    if isinstance(e, RateLimitExceededError):
        return HTTPException(status_code=429, detail={"error": str(e), "code": e.code})
    return HTTPException(status_code=400, detail={"error": str(e), "code": e.code})


def _handle_docker_error(e: DockerClientError) -> HTTPException:
    """Преобразует DockerClientError в HTTPException."""
    if isinstance(e, ContainerNotFoundError):
        return HTTPException(status_code=404, detail={"error": str(e), "code": e.code})
    if isinstance(e, DockerOperationError):
        return HTTPException(status_code=500, detail={"error": str(e), "code": e.code})
    return HTTPException(status_code=500, detail={"error": str(e), "code": e.code})


# --- Endpoints ---


@router.post("/build", response_model=BuildResponse)
async def build_container(
    request: BuildRequest,
    docker: DockerClient = Depends(get_docker_client),
) -> BuildResponse:
    """
    Пересобирает контейнер через docker compose build.

    Требует разрешения операции BUILD и доступа к контейнеру.
    """
    try:
        result = await docker.build(request.container)
        return BuildResponse(
            success=result.success,
            container=result.container,
            logs=result.logs,
            duration_ms=result.duration_ms,
        )
    except PolicyError as e:
        raise _handle_policy_error(e)
    except DockerClientError as e:
        raise _handle_docker_error(e)


@router.post("/restart", response_model=RestartResponse)
async def restart_container(
    request: RestartRequest,
    docker: DockerClient = Depends(get_docker_client),
) -> RestartResponse:
    """Перезапускает контейнер."""
    try:
        result = await docker.restart(request.container)
        return RestartResponse(
            success=result.success,
            container=result.container,
            duration_ms=result.duration_ms,
        )
    except PolicyError as e:
        raise _handle_policy_error(e)
    except DockerClientError as e:
        raise _handle_docker_error(e)


@router.get("/{container}/logs", response_model=LogsResponse)
async def get_container_logs(
    container: str,
    tail: int = Query(100, ge=1, le=10000, description="Количество строк"),
    since: str | None = Query(None, description="ISO timestamp"),
    docker: DockerClient = Depends(get_docker_client),
) -> LogsResponse:
    """
    Возвращает логи контейнера.

    tail: от 1 до 10000 строк
    since: ISO timestamp, с какого времени брать логи
    """
    try:
        result = await docker.logs(container, tail=tail, since=since)
        return LogsResponse(
            container=result.container,
            logs=result.logs,
            tail_lines=result.tail_lines,
        )
    except PolicyError as e:
        raise _handle_policy_error(e)
    except DockerClientError as e:
        raise _handle_docker_error(e)


@router.post("/exec", response_model=ExecResponse)
async def exec_in_container(
    request: ExecRequest,
    docker: DockerClient = Depends(get_docker_client),
) -> ExecResponse:
    """
    Выполняет команду внутри контейнера.

    ОПАСНО: команда выполняется с правами контейнера.
    Все вызовы логируются в audit.
    """
    try:
        result = await docker.exec_command(request.container, request.command)
        return ExecResponse(
            container=result.container,
            command=result.command,
            exit_code=result.exit_code,
            stdout=result.stdout,
            stderr=result.stderr,
            duration_ms=result.duration_ms,
        )
    except PolicyError as e:
        raise _handle_policy_error(e)
    except DockerClientError as e:
        raise _handle_docker_error(e)


@router.delete("/{container}")
async def remove_container(
    container: str,
    confirm: bool = Query(
        False, description="Подтверждение удаления. Должно быть True."
    ),
    docker: DockerClient = Depends(get_docker_client),
) -> dict[str, str]:
    """
    Удаляет контейнер. Требует подтверждения через query param ?confirm=true.

    Это защита от случайного удаления.
    """
    try:
        await docker.rm(container, confirm=confirm)
        return {"status": "removed", "container": container}
    except PolicyError as e:
        raise _handle_policy_error(e)
    except DockerClientError as e:
        raise _handle_docker_error(e)


@router.get("/", response_model=list[ContainerInfoResponse])
async def list_containers(
    docker: DockerClient = Depends(get_docker_client),
) -> list[ContainerInfoResponse]:
    """
    Возвращает список контейнеров из разрешённого стека.

    Контейнеры вне стека не возвращаются (даже если существуют).
    """
    try:
        containers = await docker.list_containers()
        return [
            ContainerInfoResponse(
                name=c.name,
                status=c.status,
                image=c.image,
                created=c.created,
            )
            for c in containers
        ]
    except PolicyError as e:
        raise _handle_policy_error(e)
    except DockerClientError as e:
        raise _handle_docker_error(e)
