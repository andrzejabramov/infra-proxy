"""
API-роутеры infra-proxy.

Все endpoints собраны здесь для удобной регистрации в main.py.
"""

from fastapi import APIRouter

from .containers import router as containers_router
from .logs import router as logs_router
from .network import router as network_router

api_router = APIRouter(prefix="/api/v1")

api_router.include_router(containers_router)
api_router.include_router(logs_router)
api_router.include_router(network_router)

__all__ = ["api_router"]
