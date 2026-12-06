"""FastAPI dependencies: access to the composed services (set up once in main.lifespan)."""

from __future__ import annotations

from typing import Any

from fastapi import Request

from app.adapters.registry import Adapters


def adapters(request: Request) -> Adapters:
    return request.app.state.adapters


def pipeline(request: Request) -> Any:
    return request.app.state.pipeline


def services(request: Request) -> Any:
    return request.app.state
