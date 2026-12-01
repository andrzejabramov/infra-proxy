"""
Тесты для app/api/containers.py.
"""

import pytest
from fastapi.testclient import TestClient
from unittest.mock import AsyncMock, MagicMock

from app.main import app
from app.docker_client import BuildResult, ContainerNotFoundError


@pytest.fixture
def mock_docker_client():
    """Мокирует DockerClient."""
    mock = MagicMock()
    mock.build = AsyncMock()
    mock.restart = AsyncMock()
    mock.logs = AsyncMock()
    mock.exec_command = AsyncMock()
    mock.rm = AsyncMock()
    mock.list_containers = AsyncMock()
    return mock


@pytest.fixture
def client(mock_docker_client):
    """Создаёт тестовый клиент с мокированным DockerClient."""
    from app import dependencies

    dependencies._docker_client = mock_docker_client
    return TestClient(app)


def test_build_success(client, mock_docker_client):
    """Build возвращает успех."""
    mock_docker_client.build.return_value = BuildResult(
        success=True,
        container="frontend",
        logs="Build complete",
        duration_ms=1000.0,
    )

    response = client.post("/api/v1/containers/build", json={"container": "frontend"})

    assert response.status_code == 200
    data = response.json()
    assert data["success"] is True
    assert data["container"] == "frontend"


def test_build_container_not_allowed(client, mock_docker_client):
    """Build запрещённого контейнера возвращает 403."""
    from app.policies import ContainerNotAllowedError

    mock_docker_client.build.side_effect = ContainerNotAllowedError(
        "postgres", ["backend"]
    )

    response = client.post("/api/v1/containers/build", json={"container": "postgres"})

    assert response.status_code == 403


def test_logs_success(client, mock_docker_client):
    """Logs возвращает логи контейнера."""
    from app.docker_client import LogsResult

    mock_docker_client.logs.return_value = LogsResult(
        container="backend",
        logs="2026-12-02 INFO Starting...",
        tail_lines=100,
    )

    response = client.get("/api/v1/containers/backend/logs?tail=100")

    assert response.status_code == 200
    data = response.json()
    assert data["container"] == "backend"
    assert "Starting" in data["logs"]


def test_rm_without_confirmation(client, mock_docker_client):
    """Rm без подтверждения возвращает 400."""
    from app.policies import ConfirmationRequiredError

    mock_docker_client.rm.side_effect = ConfirmationRequiredError("rm")

    response = client.delete("/api/v1/containers/backend")

    assert response.status_code == 400


def test_rm_with_confirmation(client, mock_docker_client):
    """Rm с подтверждением проходит."""
    mock_docker_client.rm.return_value = None

    response = client.delete("/api/v1/containers/backend?confirm=true")

    assert response.status_code == 200
    assert response.json()["status"] == "removed"
