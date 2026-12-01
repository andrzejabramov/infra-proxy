"""
Обёртка над Docker SDK с политиками и аудитом.

Этот модуль — единственная точка взаимодействия с Docker daemon.
Все API endpoints обязаны использовать DockerClient, а не обращаться
к docker SDK напрямую. Это гарантирует, что:
1. Каждая операция проходит проверку политик
2. Каждая операция логируется в audit
3. Логика работы с Docker SDK изолирована и тестируема

Архитектурные решения:
- Docker SDK используется только здесь (Single Responsibility)
- Политики проверяются ДО операции (fail-fast)
- Аудит логирует и успехи, и отказы
- Ошибки Docker SDK оборачиваются в наши исключения
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any

import docker
from docker.errors import APIError, DockerException, NotFound

from .audit import AuditClient, AuditTracker, EventStatus
from .policies import Operation, Policy, PolicyError

logger = logging.getLogger(__name__)


# --- Исключения ---


class DockerClientError(Exception):
    """Базовое исключение для ошибок Docker-клиента."""

    def __init__(self, message: str, code: str, original: Exception | None = None):
        super().__init__(message)
        self.code = code
        self.original = original


class ContainerNotFoundError(DockerClientError):
    def __init__(self, container: str):
        super().__init__(
            f"Контейнер '{container}' не найден",
            code="container_not_found",
        )


class DockerOperationError(DockerClientError):
    def __init__(self, operation: str, container: str, original: Exception):
        super().__init__(
            f"Операция '{operation}' для контейнера '{container}' не удалась: {original}",
            code="docker_operation_error",
            original=original,
        )


# --- Модели результатов ---


@dataclass
class BuildResult:
    success: bool
    container: str
    logs: str
    duration_ms: float


@dataclass
class RestartResult:
    success: bool
    container: str
    duration_ms: float


@dataclass
class LogsResult:
    container: str
    logs: str
    tail_lines: int


@dataclass
class ExecResult:
    container: str
    command: str
    exit_code: int
    stdout: str
    stderr: str
    duration_ms: float


@dataclass
class ContainerInfo:
    name: str
    status: str  # running, exited, paused, etc.
    image: str
    created: str


# --- Клиент ---


class DockerClient:
    """
    Безопасный клиент для работы с Docker.

    Использование:
        client = DockerClient(policy=policy, audit=audit_client)
        result = await client.build("frontend")
        logs = await client.logs("backend", tail=100)
    """

    def __init__(
        self,
        policy: Policy,
        audit: AuditClient,
        socket_path: str = "/var/run/docker.sock",
    ):
        self._policy = policy
        self._audit = audit
        self._tracker = AuditTracker(audit)
        self._socket_path = socket_path
        self._docker: docker.DockerClient | None = None

    def _get_docker(self) -> docker.DockerClient:
        """Ленивая инициализация Docker-клиента."""
        if self._docker is None:
            try:
                self._docker = docker.DockerClient(
                    base_url=f"unix://{self._socket_path}"
                )
                # Проверяем соединение
                self._docker.ping()
            except DockerException as e:
                raise DockerClientError(
                    f"Не удалось подключиться к Docker daemon: {e}",
                    code="docker_connection_error",
                    original=e,
                )
        return self._docker

    # --- Операции ---

    async def build(self, container: str) -> BuildResult:
        """
        Пересобирает контейнер.

        Реализация: docker compose build <container>
        Это требует, чтобы docker compose был доступен в окружении.
        """
        import time

        self._policy.check_operation(Operation.BUILD)
        self._policy.check_container(container)
        self._policy.check_rate_limit(client_id="agent")

        start = time.monotonic()
        with self._tracker.docker_op("build", container) as tracker:
            try:
                # Для build используем subprocess, т.к. docker-py не умеет compose
                import subprocess

                result = subprocess.run(
                    ["docker", "compose", "build", container],
                    capture_output=True,
                    text=True,
                    timeout=300,  # 5 минут на сборку
                )

                duration_ms = (time.monotonic() - start) * 1000.0
                logs = result.stdout + result.stderr

                if result.returncode != 0:
                    tracker.set_error("build_failed", f"Exit code: {result.returncode}")
                    tracker.add_detail("logs_tail", logs[-500:])
                    raise DockerOperationError(
                        "build", container, Exception(logs[-500:])
                    )

                tracker.set_status(EventStatus.SUCCESS)
                tracker.add_detail("logs_length", len(logs))

                return BuildResult(
                    success=True,
                    container=container,
                    logs=logs,
                    duration_ms=duration_ms,
                )
            except subprocess.TimeoutExpired as e:
                tracker.set_error("build_timeout", "Превышен таймаут 300 сек")
                raise DockerOperationError("build", container, e)

    async def restart(self, container: str) -> RestartResult:
        """Перезапускает контейнер."""
        import time

        self._policy.check_operation(Operation.RESTART)
        self._policy.check_container(container)
        self._policy.check_rate_limit(client_id="agent")

        start = time.monotonic()
        with self._tracker.docker_op("restart", container) as tracker:
            try:
                docker_client = self._get_docker()
                ctr = docker_client.containers.get(container)
                ctr.restart(timeout=30)

                duration_ms = (time.monotonic() - start) * 1000.0
                tracker.set_status(EventStatus.SUCCESS)

                return RestartResult(
                    success=True,
                    container=container,
                    duration_ms=duration_ms,
                )
            except NotFound:
                tracker.set_error("container_not_found", container)
                raise ContainerNotFoundError(container)
            except (APIError, DockerException) as e:
                tracker.set_error("docker_error", str(e))
                raise DockerOperationError("restart", container, e)

    async def logs(
        self, container: str, tail: int = 100, since: str | None = None
    ) -> LogsResult:
        """
        Возвращает логи контейнера.

        tail: количество последних строк
        since: ISO timestamp, логи с какого времени
        """
        self._policy.check_operation(Operation.LOGS)
        self._policy.check_container(container)
        self._policy.check_rate_limit(client_id="agent")

        with self._tracker.docker_op("logs", container) as tracker:
            try:
                docker_client = self._get_docker()
                ctr = docker_client.containers.get(container)

                kwargs: dict[str, Any] = {"tail": tail, "timestamps": True}
                if since:
                    kwargs["since"] = since

                raw_logs = ctr.logs(**kwargs)
                # Docker SDK возвращает bytes, декодируем
                if isinstance(raw_logs, bytes):
                    logs_text = raw_logs.decode("utf-8", errors="replace")
                else:
                    logs_text = b"".join(raw_logs).decode("utf-8", errors="replace")

                tracker.set_status(EventStatus.SUCCESS)
                tracker.add_detail("lines_returned", logs_text.count("\n"))

                return LogsResult(
                    container=container,
                    logs=logs_text,
                    tail_lines=tail,
                )
            except NotFound:
                tracker.set_error("container_not_found", container)
                raise ContainerNotFoundError(container)
            except (APIError, DockerException) as e:
                tracker.set_error("docker_error", str(e))
                raise DockerOperationError("logs", container, e)

    async def exec_command(
        self, container: str, command: str | list[str]
    ) -> ExecResult:
        """
        Выполняет команду внутри контейнера.

        ВАЖНО: эта операция потенциально опасна. В будущем нужно
        добавить whitelist команд (только ls, cat, curl, etc.).
        Сейчас логируем всё для анализа.
        """
        import time

        self._policy.check_operation(Operation.EXEC)
        self._policy.check_container(container)
        self._policy.check_rate_limit(client_id="agent")

        # Нормализуем команду для логирования
        if isinstance(command, list):
            command_str = " ".join(command)
            cmd_list = command
        else:
            command_str = command
            # Разбиваем на части для exec (упрощённо)
            cmd_list = command.split()

        start = time.monotonic()
        with self._tracker.docker_op("exec", container) as tracker:
            tracker.add_detail("command", command_str)
            try:
                docker_client = self._get_docker()
                ctr = docker_client.containers.get(container)

                exit_code, output = ctr.exec_run(cmd_list, demux=True)
                stdout_bytes, stderr_bytes = output

                stdout = (stdout_bytes or b"").decode("utf-8", errors="replace")
                stderr = (stderr_bytes or b"").decode("utf-8", errors="replace")

                duration_ms = (time.monotonic() - start) * 1000.0

                status = EventStatus.SUCCESS if exit_code == 0 else EventStatus.FAILURE
                tracker.set_status(status)
                tracker.add_detail("exit_code", exit_code)
                tracker.add_detail("stdout_length", len(stdout))
                tracker.add_detail("stderr_length", len(stderr))

                return ExecResult(
                    container=container,
                    command=command_str,
                    exit_code=exit_code,
                    stdout=stdout,
                    stderr=stderr,
                    duration_ms=duration_ms,
                )
            except NotFound:
                tracker.set_error("container_not_found", container)
                raise ContainerNotFoundError(container)
            except (APIError, DockerException) as e:
                tracker.set_error("docker_error", str(e))
                raise DockerOperationError("exec", container, e)

    async def rm(self, container: str, confirm: bool = False) -> None:
        """
        Удаляет контейнер. Требует подтверждения.

        Это destructive operation — политика проверит confirm=True.
        """
        self._policy.check_operation(Operation.RM)
        self._policy.check_container(container)
        self._policy.check_confirmation(Operation.RM, confirm)
        self._policy.check_rate_limit(client_id="agent")

        with self._tracker.docker_op("rm", container) as tracker:
            try:
                docker_client = self._get_docker()
                ctr = docker_client.containers.get(container)
                ctr.remove(force=True)
                tracker.set_status(EventStatus.SUCCESS)
            except NotFound:
                tracker.set_error("container_not_found", container)
                raise ContainerNotFoundError(container)
            except (APIError, DockerException) as e:
                tracker.set_error("docker_error", str(e))
                raise DockerOperationError("rm", container, e)

    async def list_containers(self) -> list[ContainerInfo]:
        """
        Возвращает список контейнеров из разрешённого стека.

        Это не требует отдельной операции — используем LOGS как
        "read-only" разрешение. В будущем можно добавить LIST.
        """
        self._policy.check_operation(Operation.LOGS)
        self._policy.check_rate_limit(client_id="agent")

        with self._tracker.docker_op("list", None) as tracker:
            try:
                docker_client = self._get_docker()
                all_containers = docker_client.containers.list(all=True)

                # Фильтруем только разрешённые контейнеры
                allowed = self._policy.allowed_containers
                result: list[ContainerInfo] = []

                for ctr in all_containers:
                    if ctr.name in allowed:
                        result.append(
                            ContainerInfo(
                                name=ctr.name,
                                status=ctr.status,
                                image=(
                                    ctr.image.tags[0] if ctr.image.tags else "unknown"
                                ),
                                created=str(ctr.attrs.get("Created", "")),
                            )
                        )

                tracker.set_status(EventStatus.SUCCESS)
                tracker.add_detail("containers_returned", len(result))
                return result
            except (APIError, DockerException) as e:
                tracker.set_error("docker_error", str(e))
                raise DockerClientError(
                    f"Не удалось получить список контейнеров: {e}",
                    code="list_error",
                    original=e,
                )

    async def health(self) -> dict[str, Any]:
        """
        Проверка здоровья Docker daemon.

        Возвращает информацию о подключении и разрешённых контейнерах.
        """
        self._policy.check_operation(Operation.HEALTH)

        with self._tracker.docker_op("health", None) as tracker:
            try:
                docker_client = self._get_docker()
                info = docker_client.info()

                tracker.set_status(EventStatus.SUCCESS)
                return {
                    "docker_available": True,
                    "docker_version": info.get("ServerVersion"),
                    "containers_running": info.get("ContainersRunning", 0),
                    "containers_total": info.get("Containers", 0),
                    "allowed_containers": sorted(self._policy.allowed_containers),
                    "allowed_operations": sorted(
                        op.value for op in self._policy.allowed_operations
                    ),
                }
            except DockerClientError as e:
                tracker.set_error(e.code, str(e))
                return {
                    "docker_available": False,
                    "error": str(e),
                    "allowed_containers": sorted(self._policy.allowed_containers),
                }

    async def close(self) -> None:
        """Закрывает соединение с Docker daemon."""
        if self._docker is not None:
            self._docker.close()
            self._docker = None
