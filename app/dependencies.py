"""
FastAPI dependencies.

Централизованное создание и управление singleton-объектами:
- Policy
- AuditClient
- DockerClient

Все dependencies — singleton в рамках процесса. Это важно, потому что:
1. DockerClient держит соединение с Docker daemon
2. AuditClient держит HTTP-клиент к audit-logger
3. Policy читает настройки один раз при старте
"""

from __future__ import annotations

from .audit import AuditClient, AuditSettings
from .docker_client import DockerClient
from .policies import Policy, PolicySettings

# Singleton-объекты, создаются при первом вызове
_policy: Policy | None = None
_audit_client: AuditClient | None = None
_docker_client: DockerClient | None = None


def get_policy() -> Policy:
    """Возвращает singleton Policy."""
    global _policy
    if _policy is None:
        _policy = Policy.from_settings()
    return _policy


def get_audit_client() -> AuditClient:
    """Возвращает singleton AuditClient."""
    global _audit_client
    if _audit_client is None:
        _audit_client = AuditClient.from_settings()
    return _audit_client


def get_docker_client() -> DockerClient:
    """Возвращает singleton DockerClient."""
    global _docker_client
    if _docker_client is None:
        settings = AuditSettings()
        _docker_client = DockerClient(
            policy=get_policy(),
            audit=get_audit_client(),
            socket_path="/var/run/docker.sock",
        )
    return _docker_client


async def shutdown() -> None:
    """
    Закрывает все ресурсы при shutdown приложения.

    Вызывается в lifespan FastAPI.
    """
    global _docker_client, _audit_client

    if _docker_client is not None:
        await _docker_client.close()
        _docker_client = None

    if _audit_client is not None:
        await _audit_client.close()
        _audit_client = None
