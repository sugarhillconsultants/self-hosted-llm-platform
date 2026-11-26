"""Per-client token quotas: fixed windows per minute and per day.

Reserve before the backend call (estimated prompt + max_tokens), settle to
the real usage after it, refund on failure. Reserving first is what makes a
quota hold under concurrency: ten parallel requests can't all pass a check
that only looks at tokens already spent.

The store is shared state (Redis on EKS, so the limit holds across gateway
replicas) or in-process memory (tests, local, a single replica). If the
store is unreachable the gateway fails OPEN, counts it, and logs it: a
quota outage must not become a full outage (ADR 0014).
"""

from __future__ import annotations

import logging
import math
import time
from dataclasses import dataclass, field
from typing import Protocol

from . import metrics
from .policy import Quota

log = logging.getLogger("gateway")

WINDOWS = (("minute", 60), ("day", 86400))


class QuotaStore(Protocol):
    async def incr(self, key: str, amount: int, ttl_s: int) -> int: ...
    async def aclose(self) -> None: ...


class MemoryStore:
    def __init__(self, clock=time.time):
        self._clock = clock
        self._data: dict[str, tuple[int, float]] = {}

    async def incr(self, key: str, amount: int, ttl_s: int) -> int:
        now = self._clock()
        value, expires = self._data.get(key, (0, now + ttl_s))
        if expires <= now:
            value, expires = 0, now + ttl_s
        value += amount
        self._data[key] = (value, expires)
        return value

    async def aclose(self) -> None:
        pass


class RedisStore:
    def __init__(self, url: str | None = None, client=None):
        if client is None:
            import redis.asyncio as redis  # only needed when QUOTA_REDIS_URL is set

            # Short timeouts: a slow quota store must not add seconds to every request.
            client = redis.from_url(url, socket_timeout=0.5, socket_connect_timeout=0.5)
        self._r = client

    async def incr(self, key: str, amount: int, ttl_s: int) -> int:
        async with self._r.pipeline(transaction=True) as p:
            p.incrby(key, amount)
            p.expire(key, ttl_s, nx=True)  # NX: Redis >= 7; first writer sets the window's expiry
            value, _ = await p.execute()
        return int(value)

    async def aclose(self) -> None:
        await self._r.aclose()


class QuotaExceeded(Exception):
    def __init__(self, window: str, limit: int, retry_after_s: int):
        super().__init__(f"token quota per {window} ({limit}) exceeded")
        self.window, self.limit, self.retry_after_s = window, limit, retry_after_s


class QuotaTooSmall(Exception):
    """One request needs more than the whole window allows: retrying can't help."""

    def __init__(self, window: str, limit: int, needed: int):
        super().__init__(f"request needs ~{needed} tokens but the per-{window} quota is {limit}; "
                         "lower max_tokens or raise the quota")
        self.window, self.limit, self.needed = window, limit, needed


@dataclass
class Reservation:
    client: str
    amount: int
    keys: list[tuple[str, int]] = field(default_factory=list)  # (key, ttl)
    remaining: dict[str, int] = field(default_factory=dict)  # window -> tokens left after reserving


class QuotaManager:
    def __init__(self, store: QuotaStore | None = None, clock=time.time):
        self.store = store or MemoryStore(clock)
        self._clock = clock

    def _limits(self, quota: Quota):
        for window, size in WINDOWS:
            limit = getattr(quota, f"tokens_per_{window}")
            if limit:
                yield window, size, limit

    async def reserve(self, client: str, quota: Quota, amount: int) -> Reservation:
        res = Reservation(client, amount)
        limits = list(self._limits(quota))
        for window, _, limit in limits:
            if amount > limit:
                raise QuotaTooSmall(window, limit, amount)
        now = self._clock()
        try:
            for window, size, limit in limits:
                start = int(now // size) * size
                key, ttl = f"quota:{client}:{window}:{start}", size + 60
                total = await self.store.incr(key, amount, ttl)
                res.keys.append((key, ttl))
                if total > limit:
                    await self._undo(res)
                    metrics.QUOTA_REJECTIONS.labels(client, window).inc()
                    raise QuotaExceeded(window, limit, max(1, math.ceil(start + size - now)))
                res.remaining[window] = limit - total
        except QuotaExceeded:
            raise
        except Exception as exc:  # store down: fail open (ADR 0014)
            metrics.QUOTA_STORE_ERRORS.inc()
            log.warning("quota store error, allowing request for %s: %r", client, exc)
            res.keys.clear()
            res.remaining.clear()
        return res

    async def _undo(self, res: Reservation) -> None:
        for key, ttl in res.keys:
            await self.store.incr(key, -res.amount, ttl)
        res.keys.clear()

    async def settle(self, res: Reservation, used: int) -> None:
        """Replace the reservation with what was really used (0 on failure)."""
        delta = used - res.amount
        if not delta or not res.keys:
            return
        try:
            for key, ttl in res.keys:
                await self.store.incr(key, delta, ttl)
            for w in res.remaining:
                res.remaining[w] = res.remaining[w] - delta
        except Exception as exc:
            metrics.QUOTA_STORE_ERRORS.inc()
            log.warning("quota store error settling %s: %r", res.client, exc)

    async def aclose(self) -> None:
        await self.store.aclose()
