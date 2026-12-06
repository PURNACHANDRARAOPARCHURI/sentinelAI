"""Hot-store adapter (Upstash Redis managed, Valkey self-host, fakeredis for tests).

Per-transaction command budget (<= 8, two pipelines):
  read  pipeline: HGETALL feat:{s} | HGETALL gfeat:{s} | HGETALL gfeat:{r} | GET cfg:version
                  | INCR vel:{s}:1h:{bucket} | EXPIRE vel:{s}:1h:{bucket}            = 6
  write pipeline: HSET feat:{s} ... | XADD stream:outbox ...                         = 2
Rules/settings JSON is only re-read when cfg:version changes (in-process cache).
"""

from __future__ import annotations

import json
import time
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

import redis.asyncio as aioredis

from app.adapters.resilience import CircuitBreaker
from app.observability.metrics import UPSTASH_BUDGET, UPSTASH_MONTH

OUTBOX_STREAM = "stream:outbox"
OUTBOX_GROUP = "outbox-workers"
OUTBOX_MAXLEN = 200_000


def month_key() -> str:
    return datetime.now(UTC).strftime("%Y%m")


@dataclass
class HotRead:
    sender_features: dict[str, str]
    sender_graph: dict[str, str]
    receiver_graph: dict[str, str]
    cfg_version: str | None
    velocity_1h: int


class HotStore:
    def __init__(
        self,
        client: aioredis.Redis,
        *,
        timeout_s: float = 0.150,
        monthly_budget: int = 500_000,
        metered: bool = True,
        name: str = "redis",
    ) -> None:
        self.r = client
        self._rb: aioredis.Redis | None = None  # long-timeout client for blocking XREADGROUP only
        self.breaker = CircuitBreaker(name=name, timeout_s=timeout_s, cooldown_s=10)
        self.metered = metered  # count commands only for Upstash
        self.monthly_budget = monthly_budget
        self._pending_count = 0
        self._last_flush = time.monotonic()
        UPSTASH_BUDGET.set(monthly_budget)

    # ------------------------------------------------------------- metering
    def _count(self, n: int) -> None:
        self._pending_count += n

    async def flush_meter(self, force: bool = False) -> int | None:
        """Flush the app-side command counter at most every 5 minutes (1 extra command)."""
        if not self.metered or (not force and time.monotonic() - self._last_flush < 300):
            return None
        n, self._pending_count = self._pending_count + 1, 0
        self._last_flush = time.monotonic()
        key = f"meter:cmds:{month_key()}"
        total = int(await self.breaker.call(lambda: self.r.incrby(key, n)))
        UPSTASH_MONTH.set(total)
        return total

    async def month_usage(self) -> int:
        val = await self.breaker.call(lambda: self.r.get(f"meter:cmds:{month_key()}"))
        self._count(1)
        return int(val or 0) + self._pending_count

    # ------------------------------------------------------------- hot path
    async def read_for_txn(self, sender: str, receiver: str, now_ts: float) -> HotRead:
        bucket = int(now_ts // 3600)
        vkey = f"vel:{sender}:1h:{bucket}"

        async def _do() -> list[Any]:
            p = self.r.pipeline(transaction=False)
            p.hgetall(f"feat:{sender}")
            p.hgetall(f"gfeat:{sender}")
            p.hgetall(f"gfeat:{receiver}")
            p.get("cfg:version")
            p.incr(vkey)
            p.expire(vkey, 7200)
            return await p.execute()

        res = await self.breaker.call(_do)
        self._count(6)
        return HotRead(
            _dec(res[0]),
            _dec(res[1]),
            _dec(res[2]),
            res[3].decode() if isinstance(res[3], bytes) else res[3],
            int(res[4]),
        )

    async def write_for_txn(self, sender: str, features: dict[str, Any], outbox_msg: dict[str, Any]) -> str:
        async def _do() -> list[Any]:
            p = self.r.pipeline(transaction=False)
            if features:
                p.hset(f"feat:{sender}", mapping={k: _enc(v) for k, v in features.items()})
            p.xadd(
                OUTBOX_STREAM,
                {"data": json.dumps(outbox_msg, default=str)},
                maxlen=OUTBOX_MAXLEN,
                approximate=True,
            )
            return await p.execute()

        res = await self.breaker.call(_do)
        self._count(2 if features else 1)
        msg_id = res[-1]
        return msg_id.decode() if isinstance(msg_id, bytes) else str(msg_id)

    async def xadd_outbox(self, msg: dict[str, Any]) -> str:
        res = await self.breaker.call(
            lambda: self.r.xadd(
                OUTBOX_STREAM, {"data": json.dumps(msg, default=str)}, maxlen=OUTBOX_MAXLEN, approximate=True
            )
        )
        self._count(1)
        return res.decode() if isinstance(res, bytes) else str(res)

    # ------------------------------------------------------------- outbox consumer side (worker)
    async def outbox_ensure_group(self) -> None:
        async def _do() -> None:
            try:
                await self.r.xgroup_create(OUTBOX_STREAM, OUTBOX_GROUP, id="0", mkstream=True)
            except aioredis.ResponseError as e:  # group already exists: not a service failure
                if "BUSYGROUP" not in str(e):
                    raise

        await self.breaker.call(_do, timeout_s=5)
        self._count(1)

    async def outbox_read(
        self, consumer: str, count: int = 100, block_ms: int | None = None
    ) -> list[tuple[str, dict]]:
        timeout = 5.0 + (block_ms or 0) / 1000
        # a blocking read must outlive the 2 s socket timeout of the request-path client, otherwise every
        # idle wait raises TimeoutError and trips the breaker -> dedicated connection with a longer timeout
        client = self._blocking_client(block_ms) if block_ms else self.r
        res = await self.breaker.call(
            lambda: client.xreadgroup(
                OUTBOX_GROUP, consumer, {OUTBOX_STREAM: ">"}, count=count, block=block_ms
            ),
            timeout_s=timeout,
        )
        self._count(1)
        return _entries(res)

    def _blocking_client(self, block_ms: int) -> aioredis.Redis:
        if self._rb is None:
            pool = self.r.connection_pool
            kw = dict(pool.connection_kwargs)
            kw["socket_timeout"] = block_ms / 1000 + 5
            self._rb = aioredis.Redis(
                connection_pool=aioredis.ConnectionPool(
                    connection_class=pool.connection_class, max_connections=2, **kw
                )
            )
        return self._rb

    async def outbox_claim_stale(
        self, consumer: str, min_idle_ms: int = 60_000, count: int = 100
    ) -> list[tuple[str, dict]]:
        """Re-deliver messages a crashed/failed consumer never acked (XAUTOCLAIM)."""
        res = await self.breaker.call(
            lambda: self.r.xautoclaim(
                OUTBOX_STREAM, OUTBOX_GROUP, consumer, min_idle_time=min_idle_ms, start_id="0-0", count=count
            ),
            timeout_s=5,
        )
        self._count(1)
        msgs = res[1] if isinstance(res, list | tuple) and len(res) > 1 else []
        return [(_s(i), json.loads(f[b"data"] if b"data" in f else f["data"])) for i, f in msgs if f]

    async def outbox_delivery_counts(self, ids: list[str]) -> dict[str, int]:
        if not ids:
            return {}
        res = await self.breaker.call(
            lambda: self.r.xpending_range(
                OUTBOX_STREAM, OUTBOX_GROUP, min=min(ids), max=max(ids), count=len(ids) + 10
            ),
            timeout_s=5,
        )
        self._count(1)
        return {_s(p["message_id"]): int(p["times_delivered"]) for p in res}

    async def outbox_ack(self, ids: list[str]) -> None:
        if ids:
            await self.breaker.call(lambda: self.r.xack(OUTBOX_STREAM, OUTBOX_GROUP, *ids), timeout_s=5)
            self._count(1)

    # ------------------------------------------------------------- config cache
    async def get_json(self, key: str) -> Any | None:
        raw = await self.breaker.call(lambda: self.r.get(key))
        self._count(1)
        return json.loads(raw) if raw else None

    async def set_config(self, key: str, value: Any) -> int:
        """Write cfg:rules / cfg:settings and bump cfg:version for invalidation."""

        async def _do() -> list[Any]:
            p = self.r.pipeline(transaction=True)
            p.set(key, json.dumps(value, default=str))
            p.incr("cfg:version")
            return await p.execute()

        res = await self.breaker.call(_do)
        self._count(2)
        return int(res[1])

    # ------------------------------------------------------------- generic helpers
    async def hset_many(self, items: dict[str, dict[str, Any]]) -> None:
        async def _do() -> None:
            p = self.r.pipeline(transaction=False)
            for key, mapping in items.items():
                if mapping:
                    p.hset(key, mapping={k: _enc(v) for k, v in mapping.items()})
            await p.execute()

        await self.breaker.call(_do, timeout_s=5.0)
        self._count(len(items))

    async def setex(self, key: str, ttl: int, value: str) -> None:
        await self.breaker.call(lambda: self.r.set(key, value, ex=ttl))
        self._count(1)

    async def get(self, key: str) -> str | None:
        v = await self.breaker.call(lambda: self.r.get(key))
        self._count(1)
        return v.decode() if isinstance(v, bytes) else v

    async def delete(self, key: str) -> None:
        await self.breaker.call(lambda: self.r.delete(key))
        self._count(1)

    async def ping(self) -> float:
        start = time.perf_counter()
        await self.breaker.call(self.r.ping)
        self._count(1)
        return (time.perf_counter() - start) * 1000

    async def close(self) -> None:
        if self.metered and self._pending_count:
            try:
                await self.flush_meter(force=True)
            except Exception:  # noqa: BLE001,S110 - best effort on shutdown
                pass
        if self._rb is not None:
            await self._rb.aclose()
        await self.r.aclose()


def _s(v: Any) -> str:
    return v.decode() if isinstance(v, bytes) else str(v)


def _entries(res: Any) -> list[tuple[str, dict]]:
    out: list[tuple[str, dict]] = []
    for _stream, msgs in res or []:
        for mid, fields in msgs:
            raw = fields.get(b"data", fields.get("data"))
            out.append((_s(mid), json.loads(raw)))
    return out


def _dec(h: dict) -> dict[str, str]:
    return {
        (k.decode() if isinstance(k, bytes) else k): (v.decode() if isinstance(v, bytes) else v)
        for k, v in (h or {}).items()
    }


def _enc(v: Any) -> str | int | float:
    if isinstance(v, bool):
        return int(v)
    if isinstance(v, int | float | str):
        return v
    return json.dumps(v, default=str)


def make_redis_client(url: str) -> aioredis.Redis:
    # rediss:// => TLS (Upstash). Short socket timeouts; the breaker enforces 150 ms on top.
    return aioredis.from_url(
        url, socket_timeout=2, socket_connect_timeout=2, health_check_interval=30, retry_on_timeout=False
    )
