"""Adapter layer: every external service sits behind an interface chosen by env var.

DATA_BACKEND=managed   -> Neon (pooled, sslmode=require, no stmt cache) / Upstash / Qdrant Cloud
DATA_BACKEND=selfhost  -> postgres:16 / valkey / qdrant containers
DATA_BACKEND=memory    -> in-process fakes (unit tests only)
"""

from app.adapters.registry import Adapters, get_adapters, init_adapters, shutdown_adapters

__all__ = ["Adapters", "get_adapters", "init_adapters", "shutdown_adapters"]
