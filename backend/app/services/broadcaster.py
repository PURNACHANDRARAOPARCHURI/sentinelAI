"""In-process pub/sub for SSE (the API runs as a single instance by design).

Topics:
  feed            - every decision (dashboard live feed)       no replay
  queue           - new / updated review cases (analyst queue) no replay
  expl:{txn_id}   - explanation tokens; replay buffer so a late subscriber gets the whole stream
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from typing import Any

_MAX_QUEUE = 500
_EXPL_TTL_S = 600


@dataclass
class _Topic:
    replay: bool
    history: list[dict[str, Any]] = field(default_factory=list)
    subscribers: set[asyncio.Queue] = field(default_factory=set)
    closed: bool = False
    touched: float = field(default_factory=time.monotonic)


class Broadcaster:
    def __init__(self) -> None:
        self._topics: dict[str, _Topic] = {}

    def _topic(self, name: str) -> _Topic:
        t = self._topics.get(name)
        if t is None:
            t = self._topics[name] = _Topic(replay=name.startswith("expl:"))
        t.touched = time.monotonic()
        return t

    def publish(self, topic: str, event: str, data: Any) -> None:
        t = self._topic(topic)
        msg = {"event": event, "data": data}
        if t.replay:
            t.history.append(msg)
        for q in list(t.subscribers):
            if q.qsize() < _MAX_QUEUE:  # slow consumer: drop instead of growing memory (backpressure)
                q.put_nowait(msg)

    def close(self, topic: str) -> None:
        t = self._topic(topic)
        t.closed = True
        for q in list(t.subscribers):
            q.put_nowait(None)

    def is_closed(self, topic: str) -> bool:
        t = self._topics.get(topic)
        return bool(t and t.closed)

    def exists(self, topic: str) -> bool:
        return topic in self._topics

    async def subscribe(self, topic: str, heartbeat_s: float = 15.0) -> AsyncIterator[dict[str, Any]]:
        t = self._topic(topic)
        for msg in list(t.history):
            yield msg
        if t.closed:
            return
        q: asyncio.Queue = asyncio.Queue()
        t.subscribers.add(q)
        try:
            while True:
                try:
                    msg = await asyncio.wait_for(q.get(), timeout=heartbeat_s)
                except TimeoutError:
                    yield {"event": "ping", "data": {}}
                    continue
                if msg is None:
                    return
                yield msg
        finally:
            t.subscribers.discard(q)

    def gc(self) -> None:
        now = time.monotonic()
        for name in [
            n
            for n, t in self._topics.items()
            if n.startswith("expl:") and not t.subscribers and now - t.touched > _EXPL_TTL_S
        ]:
            del self._topics[name]


broadcaster = Broadcaster()
