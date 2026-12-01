"""
Политики безопасности infra-proxy.

Этот модуль — единственный источник правды о том, какие операции
разрешены AI-агенту. Все API-endpoints обязаны вызывать check_*
перед выполнением действия.

Принципы:
1. Whitelist по умолчанию: всё, что не разрешено явно — запрещено.
2. Destructive operations требуют явного подтверждения (confirm=true).
3. Доступ только к контейнерам из разрешённого списка (стек проекта).
4. Rate limiting — защита от "сошедшего с ума" агента.
"""

from __future__ import annotations

import time
from collections import defaultdict
from dataclasses import dataclass, field
from enum import Enum
from threading import Lock
from typing import Iterable

from pydantic_settings import BaseSettings


class Operation(str, Enum):
    """Разрешённые операции. Всё, чего нет в этом enum — запрещено."""

    BUILD = "build"
    RESTART = "restart"
    LOGS = "logs"
    CURL = "curl"
    EXEC = "exec"
    RM = "rm"
    STOP = "stop"
    START = "start"
    HEALTH = "health"


# Операции, которые меняют состояние контейнера необратимо.
# Для них требуется флаг confirm=true в запросе.
DESTRUCTIVE_OPERATIONS: frozenset[Operation] = frozenset(
    {
        Operation.RM,
        Operation.STOP,
    }
)


class PolicyError(Exception):
    """Базовое исключение для нарушений политики."""

    def __init__(self, message: str, code: str):
        super().__init__(message)
        self.code = code


class OperationNotAllowedError(PolicyError):
    def __init__(self, operation: Operation):
        super().__init__(
            f"Операция '{operation.value}' не разрешена политикой",
            code="operation_not_allowed",
        )


class ContainerNotAllowedError(PolicyError):
    def __init__(self, container: str, allowed: Iterable[str]):
        super().__init__(
            f"Контейнер '{container}' не входит в разрешённый стек. "
            f"Разрешены: {', '.join(sorted(allowed)) or '—'}",
            code="container_not_allowed",
        )


class ConfirmationRequiredError(PolicyError):
    def __init__(self, operation: Operation):
        super().__init__(
            f"Операция '{operation.value}' требует подтверждения "
            f"(передайте confirm=true)",
            code="confirmation_required",
        )


class RateLimitExceededError(PolicyError):
    def __init__(self, limit: int, window_seconds: int):
        super().__init__(
            f"Превышен лимит запросов: {limit} за {window_seconds} секунд",
            code="rate_limit_exceeded",
        )


class PolicySettings(BaseSettings):
    """
    Настройки политик. Читаются из переменных окружения.

    ALLOWED_CONTAINERS — список имён контейнеров, к которым агент
    имеет доступ. Передаётся через запятую: "backend,frontend,redis".
    Пустой список = доступ запрещён ко всем (fail-safe).
    """

    model_config = {"env_prefix": "INFRA_"}

    allowed_containers: str = ""
    allowed_operations: str = "build,restart,logs,curl,exec,health"
    rate_limit: int = 60  # запросов
    rate_window_seconds: int = 60  # в минуту


@dataclass
class _RateLimiter:
    """Простой sliding window rate limiter. Потокобезопасный."""

    limit: int
    window_seconds: int
    _hits: dict[str, list[float]] = field(default_factory=lambda: defaultdict(list))
    _lock: Lock = field(default_factory=Lock)

    def check(self, key: str) -> None:
        now = time.monotonic()
        cutoff = now - self.window_seconds

        with self._lock:
            # Удаляем устаревшие попадания
            hits = self._hits[key]
            self._hits[key] = [t for t in hits if t > cutoff]

            if len(self._hits[key]) >= self.limit:
                raise RateLimitExceededError(self.limit, self.window_seconds)

            self._hits[key].append(now)


class Policy:
    """
    Главный класс политик. Singleton в рамках процесса.

    Использование:
        policy = Policy.from_settings()
        policy.check_operation(Operation.RM)
        policy.check_container("backend")
        policy.check_confirmation(Operation.RM, confirm=True)
        policy.check_rate_limit(client_id="agent-1")
    """

    def __init__(
        self,
        allowed_operations: set[Operation],
        allowed_containers: set[str],
        rate_limiter: _RateLimiter,
    ):
        self._allowed_operations = allowed_operations
        self._allowed_containers = allowed_containers
        self._rate_limiter = rate_limiter

    @classmethod
    def from_settings(cls, settings: PolicySettings | None = None) -> "Policy":
        settings = settings or PolicySettings()

        # Парсим разрешённые операции
        raw_ops = {
            s.strip().lower()
            for s in settings.allowed_operations.split(",")
            if s.strip()
        }
        allowed_ops: set[Operation] = set()
        for op_name in raw_ops:
            try:
                allowed_ops.add(Operation(op_name))
            except ValueError:
                # Неизвестная операция — игнорируем, но логируем через raise
                # при первом использовании. Здесь просто пропускаем.
                continue

        # Парсим разрешённые контейнеры
        raw_containers = {
            s.strip() for s in settings.allowed_containers.split(",") if s.strip()
        }

        rate_limiter = _RateLimiter(
            limit=settings.rate_limit,
            window_seconds=settings.rate_window_seconds,
        )

        return cls(
            allowed_operations=allowed_ops,
            allowed_containers=raw_containers,
            rate_limiter=rate_limiter,
        )

    def check_operation(self, operation: Operation) -> None:
        """Проверяет, разрешена ли операция в принципе."""
        if operation not in self._allowed_operations:
            raise OperationNotAllowedError(operation)

    def check_container(self, container_name: str) -> None:
        """
        Проверяет, что контейнер входит в разрешённый стек.

        Это защита от scenario, когда агент пытается выполнить
        `docker rm postgres` или `docker exec -it some_other_container`.
        """
        if container_name not in self._allowed_containers:
            raise ContainerNotAllowedError(container_name, self._allowed_containers)

    def check_confirmation(self, operation: Operation, confirm: bool) -> None:
        """
        Для destructive operations требует confirm=True.

        Это защита от "сошедшего с ума" агента, который может
        случайно вызвать rm без явного намерения.
        """
        if operation in DESTRUCTIVE_OPERATIONS and not confirm:
            raise ConfirmationRequiredError(operation)

    def check_rate_limit(self, client_id: str = "default") -> None:
        """
        Защита от бесконечных циклов.

        Если агент начнёт вызывать build в цикле (например, из-за
        галлюцинации), rate limiter остановит это.
        """
        self._rate_limiter.check(client_id)

    @property
    def allowed_containers(self) -> frozenset[str]:
        return frozenset(self._allowed_containers)

    @property
    def allowed_operations(self) -> frozenset[Operation]:
        return frozenset(self._allowed_operations)
