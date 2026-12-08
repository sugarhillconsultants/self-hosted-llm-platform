"""OpenTelemetry tracing: off unless OTEL_EXPORTER_OTLP_ENDPOINT is set.

The span tree for one request (Phase 6):

    POST /v1/chat                    server span; continues a caller's trace
      backend self_hosted            one per attempt: outcome, reason, tokens
        POST                         the HTTP call to vLLM (httpx)
      backend anthropic              only after a fallback
        POST

A RAG client that sends `traceparent` (enterprise-rag-platform with OTel on)
puts its own retrieval span and this whole tree under one trace.

Configuration is the standard OTel environment (OTEL_EXPORTER_OTLP_ENDPOINT,
OTEL_SERVICE_NAME, OTEL_TRACES_SAMPLER...). Without an endpoint the API's
no-op tracer is used: no exporter, no instrumentation, nothing to pay for.
Request content (prompts, answers) is never put on a span.
"""

from __future__ import annotations

import logging
import os

from opentelemetry import trace

log = logging.getLogger("gateway")
tracer = trace.get_tracer("llm-gateway")

# Polled by Prometheus and KEDA every few seconds: traced, they would bury the
# requests worth looking at.
EXCLUDED_URLS = "health,metrics,scaling"


def enabled(env: dict | None = None) -> bool:
    env = os.environ if env is None else env
    return bool(env.get("OTEL_EXPORTER_OTLP_ENDPOINT") or env.get("OTEL_EXPORTER_OTLP_TRACES_ENDPOINT"))


def setup(app) -> bool:
    """Install the SDK, the OTLP exporter and the FastAPI/httpx instrumentation.
    Returns whether tracing is on."""
    if not enabled():
        return False
    from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
    from opentelemetry.instrumentation.fastapi import FastAPIInstrumentor
    from opentelemetry.instrumentation.httpx import HTTPXClientInstrumentor
    from opentelemetry.sdk.resources import Resource
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.export import BatchSpanProcessor

    resource = Resource.create({"service.name": os.environ.get("OTEL_SERVICE_NAME", "llm-gateway")})
    provider = TracerProvider(resource=resource)
    provider.add_span_processor(BatchSpanProcessor(OTLPSpanExporter()))
    trace.set_tracer_provider(provider)
    # exclude_spans: no per-chunk "http receive/send" children under every request.
    FastAPIInstrumentor.instrument_app(app, excluded_urls=EXCLUDED_URLS, exclude_spans=["receive", "send"])
    HTTPXClientInstrumentor().instrument()
    log.info("tracing on: OTLP to %s", os.environ.get("OTEL_EXPORTER_OTLP_ENDPOINT")
             or os.environ.get("OTEL_EXPORTER_OTLP_TRACES_ENDPOINT"))
    return True


def trace_id() -> str | None:
    """The current trace's id in hex, for log lines; None when not tracing."""
    ctx = trace.get_current_span().get_span_context()
    return format(ctx.trace_id, "032x") if ctx.is_valid else None
