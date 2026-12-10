"""Routing and fallback: try the primary backend, fall back when it fails retryably."""

from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass
from typing import Literal

from opentelemetry import trace
from opentelemetry.trace import Status, StatusCode

from . import metrics
from .demand import DemandTracker
from .providers.base import Completion, Message, Provider, ProviderError
from .tracing import tracer

BackendChoice = Literal["auto", "self_hosted", "anthropic"]

log = logging.getLogger("gateway")


@dataclass
class RoutedCompletion:
    completion: Completion
    served_by: str
    latency_s: float
    fallback_reason: str | None = None
    total_s: float | None = None


# Backend statuses that mean the client's request itself was bad, and are
# passed through as-is. Everything else (401/403: the gateway's credentials;
# 404: a misconfigured model name; 429: the backend's rate limit, not the
# client's quota) is the gateway's problem: 502.
CLIENT_FAULT_STATUSES = frozenset({400, 413, 422})


class AllBackendsFailed(Exception):
    def __init__(self, errors: list[tuple[str, ProviderError]]):
        self.errors = errors
        summary = "; ".join(f"{name}: {err.reason}" for name, err in errors)
        super().__init__(f"all backends failed ({summary})")

    @property
    def status(self) -> int:
        # Only the FIRST backend's verdict can say the client's request was bad.
        # A 400 from the fallback, after the primary failed for its own reasons,
        # means the gateway built a request that backend rejects: a gateway
        # fault, so 502 (incident #2 surfaced as a misleading 400).
        # And only codes that describe the REQUEST: 401/403 from a backend
        # mean the gateway's own credentials failed (Phase 4: a missing
        # Claude key reached the client as 401, read as "your token is bad").
        first = self.errors[0][1]
        if not first.retryable and first.status in CLIENT_FAULT_STATUSES:
            return first.status
        # The last backend was busy, not broken (incident #17): a 429 tells the
        # client to come back, with the upstream's or the queue's Retry-After.
        if self.errors[-1][1].reason in BUSY:
            return 429
        return 502

    @property
    def retry_after_s(self) -> int | None:
        last = self.errors[-1][1]
        return (last.retry_after_s or 5) if last.reason in BUSY else None


# The fallback was busy: the API rate-limited us, or the gateway's own cap on
# requests in flight to it was full (incident #17).
BUSY = frozenset({"rate_limited", "fallback_saturated"})


# Failures meaning "the self-hosted backend isn't running (yet)", as opposed to
# "it's running and this request failed". Only these are worth waiting out
# under the "wait" cold-start policy.
NOT_RUNNING = frozenset({"connect_error", "connect_timeout"})
# What the wait policy retries: not running yet, or killed mid-request (the
# replacement pod will be "not running" for a while). Safe to repeat: a chat
# completion has no side effects.
WAIT_RETRY = NOT_RUNNING | {"disconnected"}

ColdStartPolicy = Literal["fallback", "wait"]


class Router:
    def __init__(
        self,
        providers: dict[str, Provider],
        primary: str,
        *,
        fallback_enabled: bool = True,
        demand: DemandTracker | None = None,
        tracked_backend: str = "self_hosted",
        cold_start_policy: ColdStartPolicy = "fallback",
        wait_s: float = 600.0,
        retry_interval_s: float = 5.0,
        api_max_inflight: int | None = None,
        api_queue_s: float = 10.0,
    ):
        if primary not in providers:
            raise ValueError(f"primary backend {primary!r} has no provider")
        if cold_start_policy not in ("fallback", "wait"):
            raise ValueError("cold_start_policy must be fallback or wait")
        self.providers = providers
        self.primary = primary
        self.fallback_enabled = fallback_enabled
        self.demand = demand or DemandTracker()
        self.tracked_backend = tracked_backend
        self.cold_start_policy = cold_start_policy
        self.wait_s = wait_s
        self.retry_interval_s = retry_interval_s
        # Incident #17: 48 clients falling back at once exceeded the Claude
        # API account's concurrency limit and 44 got a 502. Requests to the
        # untracked (API) backend take a slot first; past the cap they wait up
        # to api_queue_s for one, then fail as "fallback_saturated", which the
        # client gets as a 429 with Retry-After, not a 502.
        self.api_max_inflight = api_max_inflight
        self.api_queue_s = api_queue_s
        self._api_slots = asyncio.Semaphore(api_max_inflight) if api_max_inflight else None

    async def _attempt(self, name: str, provider: Provider, messages, max_tokens, temperature, cold_start):
        """One backend call. For the tracked (self-hosted) backend: counted as
        in-flight demand while it runs, and under the "wait" policy, retried
        while the backend isn't running, until wait_s has passed."""
        if name != self.tracked_backend:
            if self._api_slots is None:
                return await provider.complete(messages, max_tokens=max_tokens, temperature=temperature)
            try:
                await asyncio.wait_for(self._api_slots.acquire(), self.api_queue_s)
            except asyncio.TimeoutError:
                metrics.FALLBACK_SATURATED.labels(name).inc()
                raise ProviderError(
                    "fallback_saturated",
                    f"{self.api_max_inflight} requests already in flight to {name}; "
                    f"none finished within {self.api_queue_s:.0f}s",
                    retryable=True, status=429, retry_after_s=max(1, round(self.api_queue_s)),
                ) from None
            metrics.API_INFLIGHT.labels(name).inc()
            try:
                return await provider.complete(messages, max_tokens=max_tokens, temperature=temperature)
            finally:
                metrics.API_INFLIGHT.labels(name).dec()
                self._api_slots.release()
        deadline = time.monotonic() + self.wait_s
        with self.demand.inflight():
            while True:
                try:
                    return await provider.complete(messages, max_tokens=max_tokens, temperature=temperature)
                except ProviderError as err:
                    if (
                        cold_start != "wait"
                        or err.reason not in WAIT_RETRY
                        or time.monotonic() + self.retry_interval_s > deadline
                    ):
                        raise
                    metrics.COLD_START_WAITS.inc()
                    trace.get_current_span().add_event("cold_start_wait", {"reason": err.reason})
                    await asyncio.sleep(self.retry_interval_s)

    def _order(self, choice: BackendChoice) -> list[str]:
        if choice != "auto":
            # An explicit choice is honored with no fallback: a caller asking
            # for the self-hosted model (e.g. an eval run) must not silently
            # get an answer from a different model.
            return [choice]
        others = [name for name in self.providers if name != self.primary]
        return [self.primary, *others] if self.fallback_enabled else [self.primary]

    async def complete(
        self,
        messages: list[Message],
        *,
        max_tokens: int,
        temperature: float,
        client: str,
        choice: BackendChoice = "auto",
        order: list[str] | None = None,
        cold_start: ColdStartPolicy | None = None,
    ) -> RoutedCompletion:
        """`order` and `cold_start` come from the routing policy (policy.py);
        without them, the gateway-wide settings apply (Phases 0-3)."""
        order = order or self._order(choice)
        unknown = [n for n in order if n not in self.providers]
        if unknown:
            raise ValueError(f"no provider for {unknown}")
        cold_start = cold_start or self.cold_start_policy
        if self.tracked_backend in order:
            # Counted as self-hosted demand for its whole life, even if the
            # Claude API ends up answering it (ADR 0012).
            with self.demand.wanting():
                return await self._complete(order, messages, max_tokens, temperature, client, cold_start)
        return await self._complete(order, messages, max_tokens, temperature, client, cold_start)

    async def _complete(self, order, messages, max_tokens, temperature, client, cold_start) -> RoutedCompletion:
        errors: list[tuple[str, ProviderError]] = []
        request_start = time.perf_counter()
        for name in order:
            provider = self.providers[name]
            start = time.perf_counter()
            # One span per backend attempt: a fallback shows as two siblings,
            # the failed one carrying its reason (Phase 6).
            with tracer.start_as_current_span(f"backend {name}", record_exception=False,
                                              set_status_on_exception=False) as span:
                span.set_attribute("gateway.backend", name)
                span.set_attribute("gateway.attempt", len(errors) + 1)
                try:
                    completion = await self._attempt(name, provider, messages, max_tokens, temperature, cold_start)
                except ProviderError as err:
                    span.set_attribute("gateway.outcome", "error")
                    span.set_attribute("gateway.error_reason", err.reason)
                    if err.status is not None:
                        span.set_attribute("http.response.status_code", err.status)
                    span.set_status(Status(StatusCode.ERROR, err.reason))
                    if name == self.tracked_backend and err.retryable:
                        self.demand.missed()  # for visibility; demand is concurrency
                    metrics.REQUESTS.labels(name, "error").inc()
                    # The full upstream message goes to the log; only the short
                    # reason goes to metrics, spans and clients (incident #2:
                    # the reason "upstream_4xx" alone didn't say what was wrong).
                    log.warning(
                        "backend %s failed after %.2fs: reason=%s status=%s retryable=%s: %s",
                        name, time.perf_counter() - start, err.reason, err.status, err.retryable, err,
                    )
                    errors.append((name, err))
                    if not err.retryable:
                        break
                    continue
                span.set_attribute("gateway.outcome", "ok")
                span.set_attribute("gen_ai.response.model", completion.model)
                span.set_attribute("gen_ai.usage.input_tokens", completion.usage.input_tokens)
                span.set_attribute("gen_ai.usage.output_tokens", completion.usage.output_tokens)

            latency = time.perf_counter() - start
            metrics.REQUESTS.labels(name, "ok").inc()
            metrics.LATENCY.labels(name).observe(latency)
            metrics.TOKENS.labels(name, "input", client).inc(completion.usage.input_tokens)
            metrics.TOKENS.labels(name, "output", client).inc(completion.usage.output_tokens)

            fallback_reason = None
            if errors:
                from_name, first_err = errors[0]
                fallback_reason = first_err.reason
                metrics.FALLBACKS.labels(from_name, name, fallback_reason).inc()
            # What the caller waited, failed attempts included: Phase 0 showed
            # backend latency alone hides the cost of a fallback.
            total = time.perf_counter() - request_start
            metrics.REQUEST_DURATION.labels(name, "yes" if errors else "no").observe(total)
            return RoutedCompletion(completion, name, latency, fallback_reason, total)

        raise AllBackendsFailed(errors)

    async def aclose(self) -> None:
        for provider in self.providers.values():
            await provider.aclose()
