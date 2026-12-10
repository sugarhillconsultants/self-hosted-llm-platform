"""LLM gateway: one authenticated chat endpoint in front of several backends."""

from __future__ import annotations

import logging
import uuid
from contextlib import asynccontextmanager

from fastapi import Depends, FastAPI, HTTPException, Request, Response
from fastapi.responses import JSONResponse
from opentelemetry import trace
from prometheus_client import CONTENT_TYPE_LATEST, generate_latest
from pydantic import BaseModel, ConfigDict, Field

from . import metrics, tracing
from .classification import RANK, TagError, canonical_tags, content_marking, hidden_text, label
from .auth import current_client, issue_token, verify_client
from .config import Settings
from .demand import DemandTracker
from .policy import Policy, PolicyDenied, Route, estimate_tokens, load_policy
from .providers.anthropic import AnthropicProvider
from .providers.base import Message, Usage
from .providers.openai_compat import OpenAICompatProvider
from .quota import MemoryStore, QuotaExceeded, QuotaManager, QuotaTooSmall, RedisStore
from .router import AllBackendsFailed, BackendChoice, Router

log = logging.getLogger("gateway")


# Request/response models live at module level on purpose: with postponed
# annotations, FastAPI cannot resolve classes defined inside create_app() and
# silently treats the body as a missing query parameter (found by the tests).
class TokenRequest(BaseModel):
    client_id: str
    client_secret: str


class TokenResponse(BaseModel):
    access_token: str
    token_type: str = "bearer"
    expires_in: int


class ChatRequest(BaseModel):
    # Unknown fields are refused, not ignored (ADR 0017): Phase 7's red-team
    # sent `"classification": "TS"` as a body field, and the gateway, ignoring
    # it, treated the request as unlabelled and sent it to the API.
    model_config = ConfigDict(extra="forbid")

    messages: list[Message] = Field(min_length=1)
    max_tokens: int = Field(256, ge=1)
    temperature: float = Field(0.2, ge=0.0, le=2.0)
    backend: BackendChoice = "auto"
    # Routing hints, e.g. ["classification:TS", "task:summarize"]. Policy maps
    # them to backends (policy.py). Classification tags are normalized and
    # checked (classification.py); other unknown tags are ignored.
    tags: list[str] = Field(default_factory=list, max_length=8)


class ChatResponse(BaseModel):
    id: str
    content: str
    model: str
    served_by: str
    usage: Usage
    latency_ms: int
    total_latency_ms: int | None = None
    fallback_reason: str | None = None
    finish_reason: str | None = None
    route: str | None = None
    cost_usd: float | None = None


def build_router(settings: Settings) -> Router:
    providers = {
        "self_hosted": OpenAICompatProvider(
            settings.self_hosted_url,
            settings.self_hosted_model,
            timeout_s=settings.self_hosted_timeout_s,
            connect_timeout_s=settings.self_hosted_connect_timeout_s,
        ),
        "anthropic": AnthropicProvider(
            settings.anthropic_api_key,
            settings.anthropic_model,
            timeout_s=settings.anthropic_timeout_s,
            connect_timeout_s=settings.anthropic_connect_timeout_s,
            send_temperature=settings.anthropic_send_temperature,
            thinking=settings.anthropic_thinking,
            base_url=settings.anthropic_url,
        ),
    }
    return Router(
        providers,
        settings.primary_backend,
        fallback_enabled=settings.fallback_enabled,
        demand=DemandTracker(window_s=settings.demand_window_s),
        cold_start_policy=settings.cold_start_policy,
        wait_s=settings.self_hosted_wait_s,
        api_max_inflight=settings.anthropic_max_inflight or None,
        api_queue_s=settings.anthropic_queue_s,
    )


def create_app(
    settings: Settings | None = None,
    router: Router | None = None,
    policy: Policy | None = None,
    quotas: QuotaManager | None = None,
) -> FastAPI:
    @asynccontextmanager
    async def lifespan(app: FastAPI):
        # Uvicorn configures only its own loggers; without this, the gateway's
        # per-request INFO lines are silently dropped.
        if not log.handlers:
            handler = logging.StreamHandler()
            handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s %(message)s"))
            log.addHandler(handler)
            log.setLevel(logging.INFO)
            log.propagate = False
        app.state.settings = settings or Settings.from_env()
        app.state.router = router or build_router(app.state.settings)
        app.state.policy = policy or load_policy(app.state.settings.policy_file)
        url = app.state.settings.quota_redis_url
        app.state.quotas = quotas or QuotaManager(RedisStore(url) if url else MemoryStore())
        metrics.bind_demand(app.state.router.demand)
        yield
        await app.state.router.aclose()
        await app.state.quotas.aclose()

    app = FastAPI(title="Self-Hosted LLM Gateway", version="0.1.0", lifespan=lifespan)
    tracing.setup(app)

    @app.get("/health")
    async def health():
        return {"status": "ok"}

    @app.get("/metrics")
    async def prometheus_metrics():
        # Unauthenticated by design: scraped from inside the cluster only.
        # The Service for it is ClusterIP; never expose this path on the ingress.
        return Response(generate_latest(metrics.REGISTRY), media_type=CONTENT_TYPE_LATEST)

    @app.get("/scaling")
    async def scaling(request: Request):
        # KEDA's scaling signal (k8s/keda/vllm-scaledobject.yaml). Cluster-
        # internal like /metrics; carries counts only, no request content.
        return request.app.state.router.demand.snapshot()

    @app.post("/token", response_model=TokenResponse)
    async def token(body: TokenRequest, request: Request):
        settings: Settings = request.app.state.settings
        if not verify_client(settings, body.client_id, body.client_secret):
            raise HTTPException(401, "invalid client credentials")
        return TokenResponse(
            access_token=issue_token(settings, body.client_id), expires_in=settings.jwt_ttl_s
        )

    @app.post("/v1/chat", response_model=ChatResponse)
    async def chat(
        body: ChatRequest, request: Request, response: Response, client: str = Depends(current_client)
    ):
        settings: Settings = request.app.state.settings
        if body.max_tokens > settings.max_tokens_limit:
            raise HTTPException(422, f"max_tokens exceeds limit of {settings.max_tokens_limit}")

        request_id = uuid.uuid4().hex
        span = trace.get_current_span()
        span.set_attribute("gateway.client", client)
        span.set_attribute("gateway.request_id", request_id)
        policy: Policy = request.app.state.policy
        router: Router = request.app.state.router
        est_input = estimate_tokens(body.messages)

        def refuse(status: int, detail: str):
            metrics.POLICY_DENIALS.labels(client, str(status)).inc()
            span.set_attribute("gateway.denied", status)
            log.info("request %s client=%s refused: %s", request_id, client, detail)
            return JSONResponse(status_code=status, content={"id": request_id, "detail": detail})

        # Classification, fail closed (ADR 0017): a label is normalized or
        # refused, never ignored; clients that handle classified text must
        # label every request; a marking in the text raises the label.
        try:
            tags = canonical_tags(body.tags)
        except TagError as exc:
            return refuse(422, str(exc))
        level = label(tags)
        if level is not None and not policy.has_classification_rule(level):
            return refuse(422, f"no policy rule for classification {level}: use U, S or TS")
        if level is None and policy.client(client).require_classification:
            return refuse(422, f"client {client!r} must label every request: tags "
                               f"[\"classification:U\" | \"classification:S\" | \"classification:TS\"]")
        texts = [m.content for m in body.messages]
        if hidden_text(texts):
            return refuse(422, "message text contains invisible Unicode tag characters (U+E0000-U+E007F)")
        marked = content_marking(texts)
        raised_by_content = None
        if (marked and policy.pins(f"classification:{marked}")
                and RANK[marked] > RANK[level or "U"]):
            tags.append(f"classification:{marked}")
            raised_by_content = marked
            metrics.CONTENT_MARKING_PINS.labels(client, marked).inc()
            span.set_attribute("gateway.content_marking", marked)
            log.warning("request %s client=%s labelled %s but its text is marked %s: kept in the cluster",
                        request_id, client, level or "none", marked)
        try:
            route = policy.resolve(
                client,
                tags=tags,
                choice=body.backend,
                input_tokens=est_input,
                max_tokens=body.max_tokens,
                fallback_enabled=router.fallback_enabled,
                primary=router.primary,
                default_cold_start=router.cold_start_policy,
            )
        except PolicyDenied as exc:
            metrics.POLICY_DENIALS.labels(client, str(exc.status)).inc()
            span.set_attribute("gateway.denied", exc.status)
            log.info("request %s client=%s denied by policy: %s", request_id, client, exc)
            return JSONResponse(status_code=exc.status, content={"id": request_id, "detail": str(exc)})
        if raised_by_content and route.decided_by == f"pin:classification:{raised_by_content}":
            route = Route(route.order, route.cold_start, f"pin:content-marking:{raised_by_content}")
        # "pin:classification:TS" -> "pin", "tag:task:x" -> "tag": tags are caller-supplied, never labels.
        metrics.ROUTE_DECISIONS.labels(route.decided_by.split(":")[0]).inc()
        span.set_attribute("gateway.route", route.decided_by)
        span.set_attribute("gateway.cold_start_policy", route.cold_start)

        quotas: QuotaManager = request.app.state.quotas
        try:
            reservation = await quotas.reserve(client, policy.client(client).quota, est_input + body.max_tokens)
        except QuotaExceeded as exc:
            log.info("request %s client=%s quota exceeded (%s)", request_id, client, exc.window)
            span.set_attribute("gateway.quota_exceeded", exc.window)
            return JSONResponse(
                status_code=429,
                headers={"Retry-After": str(exc.retry_after_s)},
                content={"id": request_id, "detail": str(exc), "window": exc.window,
                         "limit": exc.limit, "retry_after_s": exc.retry_after_s},
            )
        except QuotaTooSmall as exc:
            # 429 would invite a retry that can never succeed.
            return JSONResponse(status_code=422, content={"id": request_id, "detail": str(exc)})

        try:
            routed = await router.complete(
                body.messages,
                max_tokens=body.max_tokens,
                temperature=body.temperature,
                client=client,
                choice=body.backend,
                order=route.order,
                cold_start=route.cold_start,
            )
        except AllBackendsFailed as exc:
            await quotas.settle(reservation, 0)
            log.warning("request %s failed: %s", request_id, exc)
            retry = exc.retry_after_s
            return JSONResponse(
                status_code=exc.status,
                headers={"Retry-After": str(retry)} if retry else None,
                content={
                    "id": request_id,
                    "detail": "no backend could serve the request",
                    "errors": [{"backend": n, "reason": e.reason} for n, e in exc.errors],
                },
            )

        c = routed.completion
        await quotas.settle(reservation, c.usage.input_tokens + c.usage.output_tokens)
        cost = policy.price(routed.served_by).cost(c.usage.input_tokens, c.usage.output_tokens)
        metrics.COST_USD.labels(routed.served_by, client).inc(cost)
        span.set_attribute("gateway.served_by", routed.served_by)
        span.set_attribute("gateway.cost_usd", cost)
        if routed.fallback_reason:
            span.set_attribute("gateway.fallback_reason", routed.fallback_reason)

        response.headers["x-served-by"] = routed.served_by
        response.headers["x-request-id"] = request_id
        response.headers["x-route"] = route.decided_by
        if routed.fallback_reason:
            response.headers["x-fallback-reason"] = routed.fallback_reason
        for window, left in reservation.remaining.items():
            response.headers[f"x-quota-remaining-{window}"] = str(max(0, left))
        log.info(
            "request %s client=%s route=%s served_by=%s latency_ms=%d fallback=%s tokens=%d/%d cost_usd=%.6f"
            " trace=%s",
            request_id, client, route.decided_by, routed.served_by, routed.latency_s * 1000,
            routed.fallback_reason, c.usage.input_tokens, c.usage.output_tokens, cost, tracing.trace_id(),
        )
        return ChatResponse(
            id=request_id,
            content=c.content,
            model=c.model,
            served_by=routed.served_by,
            usage=c.usage,
            latency_ms=int(routed.latency_s * 1000),
            total_latency_ms=int(routed.total_s * 1000) if routed.total_s is not None else None,
            fallback_reason=routed.fallback_reason,
            finish_reason=c.finish_reason,
            route=route.decided_by,
            cost_usd=round(cost, 8),
        )

    return app


app = create_app()
