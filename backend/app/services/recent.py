"""Bounded in-process cache of recent decisions.

Lets /result/:id render immediately (before the outbox persists to Neon) and keeps working
while Neon is down. Neon stays the source of truth once the row exists.
"""

from __future__ import annotations

from collections import OrderedDict
from typing import Any


class RecentDecisions:
    def __init__(self, capacity: int = 5000) -> None:
        self.capacity = capacity
        self._d: OrderedDict[str, dict[str, Any]] = OrderedDict()

    def put(self, txn_id: str, data: dict[str, Any]) -> None:
        self._d[txn_id] = data
        self._d.move_to_end(txn_id)
        while len(self._d) > self.capacity:
            self._d.popitem(last=False)

    def get(self, txn_id: str) -> dict[str, Any] | None:
        return self._d.get(txn_id)

    def update(self, txn_id: str, **fields: Any) -> None:
        if txn_id in self._d:
            self._d[txn_id].update(fields)

    def latest(self, n: int = 50) -> list[dict[str, Any]]:
        return list(reversed(list(self._d.values())[-n:]))


recent = RecentDecisions()
