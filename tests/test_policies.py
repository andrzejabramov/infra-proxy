"""
Тесты для app/policies.py.
"""

import pytest

from app.policies import (
    ConfirmationRequiredError,
    ContainerNotAllowedError,
    Operation,
    OperationNotAllowedError,
    Policy,
    PolicySettings,
    RateLimitExceededError,
)


def test_allowed_operation():
    """Разрешённая операция проходит проверку."""
    policy = Policy.from_settings(
        PolicySettings(
            allowed_operations="build,restart",
            allowed_containers="backend",
        )
    )
    # Не должно бросить исключение
    policy.check_operation(Operation.BUILD)
    policy.check_operation(Operation.RESTART)


def test_disallowed_operation():
    """Запрещённая операция бросает исключение."""
    policy = Policy.from_settings(
        PolicySettings(
            allowed_operations="build",
            allowed_containers="backend",
        )
    )
    with pytest.raises(OperationNotAllowedError):
        policy.check_operation(Operation.RM)


def test_allowed_container():
    """Разрешённый контейнер проходит проверку."""
    policy = Policy.from_settings(
        PolicySettings(
            allowed_operations="build",
            allowed_containers="backend,frontend",
        )
    )
    policy.check_container("backend")
    policy.check_container("frontend")


def test_disallowed_container():
    """Запрещённый контейнер бросает исключение."""
    policy = Policy.from_settings(
        PolicySettings(
            allowed_operations="build",
            allowed_containers="backend",
        )
    )
    with pytest.raises(ContainerNotAllowedError):
        policy.check_container("postgres")


def test_confirmation_required():
    """Destructive operation без подтверждения бросает исключение."""
    policy = Policy.from_settings(
        PolicySettings(
            allowed_operations="rm",
            allowed_containers="backend",
        )
    )
    with pytest.raises(ConfirmationRequiredError):
        policy.check_confirmation(Operation.RM, confirm=False)


def test_confirmation_provided():
    """Destructive operation с подтверждением проходит."""
    policy = Policy.from_settings(
        PolicySettings(
            allowed_operations="rm",
            allowed_containers="backend",
        )
    )
    # Не должно бросить
    policy.check_confirmation(Operation.RM, confirm=True)


def test_non_destructive_no_confirmation_needed():
    """Не-destructive операция не требует подтверждения."""
    policy = Policy.from_settings(
        PolicySettings(
            allowed_operations="build",
            allowed_containers="backend",
        )
    )
    # Не должно бросить, даже с confirm=False
    policy.check_confirmation(Operation.BUILD, confirm=False)


def test_rate_limit():
    """Rate limiter срабатывает после превышения лимита."""
    policy = Policy.from_settings(
        PolicySettings(
            allowed_operations="build",
            allowed_containers="backend",
            rate_limit=3,
            rate_window_seconds=60,
        )
    )

    # Первые 3 запроса проходят
    policy.check_rate_limit("agent")
    policy.check_rate_limit("agent")
    policy.check_rate_limit("agent")

    # 4-й бросает исключение
    with pytest.raises(RateLimitExceededError):
        policy.check_rate_limit("agent")


def test_rate_limit_different_clients():
    """Rate limiter считает отдельно для разных клиентов."""
    policy = Policy.from_settings(
        PolicySettings(
            allowed_operations="build",
            allowed_containers="backend",
            rate_limit=2,
            rate_window_seconds=60,
        )
    )

    policy.check_rate_limit("agent-1")
    policy.check_rate_limit("agent-1")

    # agent-2 имеет свой лимит
    policy.check_rate_limit("agent-2")
    policy.check_rate_limit("agent-2")

    # Оба исчерпали
    with pytest.raises(RateLimitExceededError):
        policy.check_rate_limit("agent-1")

    with pytest.raises(RateLimitExceededError):
        policy.check_rate_limit("agent-2")


def test_empty_allowed_containers():
    """Пустой список контейнеров = доступ запрещён ко всем."""
    policy = Policy.from_settings(
        PolicySettings(
            allowed_operations="build",
            allowed_containers="",
        )
    )
    with pytest.raises(ContainerNotAllowedError):
        policy.check_container("backend")
