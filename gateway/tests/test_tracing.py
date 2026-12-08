"""Phase 6 tracing: the span tree for a request, and that it's off by default."""

import asyncio

import pytest
from opentelemetry import trace
from opentelemetry.instrumentation.fastapi import FastAPIInstrumentor
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from opentelemetry.trace import StatusCode

from app import tracing
from app.main import create_app
from app.providers.base import Message, ProviderError
from app.router import Router

from .conftest import FakeProvider, auth_header

EXPORTER = InMemorySpanExporter()
PROVIDER = TracerProvider()
PROVIDER.add_span_processor(SimpleSpanProcessor(EXPORTER))
# The global provider can be set once per process; the gateway's tracer is a
# proxy that picks it up.
trace.set_tracer_provider(PROVIDER)

SECRET_PROMPT = "the quarterly numbers are 4,211"


@pytest.fixture(autouse=True)
def clear():
    EXPORTER.clear()
    yield
    EXPORTER.clear()


def by_name(spans):
    return {s.name: s for s in spans}


def test_fallback_is_two_sibling_attempt_spans():
    primary = FakeProvider("self_hosted", error=ProviderError("connect_error", "refused", retryable=True))
    router = Router({"self_hosted": primary, "anthropic": FakeProvider("anthropic")}, "self_hosted")
    with trace.get_tracer("test").start_as_current_span("parent"):
        asyncio.run(router.complete([Message(role="user", content="hi")], max_tokens=8, temperature=0, client="t"))
    spans = by_name(EXPORTER.get_finished_spans())
    failed, served, parent = spans["backend self_hosted"], spans["backend anthropic"], spans["parent"]
    assert failed.parent.span_id == served.parent.span_id == parent.context.span_id
    assert failed.status.status_code is StatusCode.ERROR
    assert failed.attributes["gateway.error_reason"] == "connect_error"
    assert (served.attributes["gateway.outcome"], served.attributes["gateway.attempt"]) == ("ok", 2)
    assert served.attributes["gen_ai.usage.output_tokens"] == 3


def test_request_span_tree_continues_the_callers_trace(settings):
    primary = FakeProvider("self_hosted", error=ProviderError("timeout", "slow", retryable=True))
    router = Router({"self_hosted": primary, "anthropic": FakeProvider("anthropic")}, "self_hosted")
    app = create_app(settings=settings, router=router)
    FastAPIInstrumentor.instrument_app(app, tracer_provider=PROVIDER, excluded_urls=tracing.EXCLUDED_URLS,
                                       exclude_spans=["receive", "send"])
    from fastapi.testclient import TestClient

    caller_trace = "4bf92f3577b34da6a3ce929d0e0e4736"
    with TestClient(app) as client:
        headers = {**auth_header(client), "traceparent": f"00-{caller_trace}-00f067aa0ba902b7-01"}
        EXPORTER.clear()  # drop the /token request's spans
        r = client.post("/v1/chat", headers=headers,
                        json={"messages": [{"role": "user", "content": SECRET_PROMPT}], "max_tokens": 8})
        assert r.status_code == 200 and r.json()["served_by"] == "anthropic"
        client.get("/metrics")
        client.get("/health")
    spans = EXPORTER.get_finished_spans()
    server = next(s for s in spans if s.name == "POST /v1/chat")
    assert format(server.context.trace_id, "032x") == caller_trace
    assert server.attributes["gateway.served_by"] == "anthropic"
    assert server.attributes["gateway.fallback_reason"] == "timeout"
    assert server.attributes["gateway.client"] == "rag-platform"
    attempts = [s for s in spans if s.name.startswith("backend ")]
    assert [s.name for s in attempts] == ["backend self_hosted", "backend anthropic"]
    assert all(s.parent.span_id == server.context.span_id for s in attempts)
    assert not any(s.name.endswith(("http receive", "http send")) for s in spans)
    # Polling endpoints are not traced, and no span carries request content.
    assert not any("/metrics" in s.name or "/health" in s.name for s in spans)
    for s in spans:
        assert not any(SECRET_PROMPT in str(v) for v in (s.attributes or {}).values())
    FastAPIInstrumentor.uninstrument_app(app)


def test_tracing_is_off_without_an_endpoint(monkeypatch):
    monkeypatch.delenv("OTEL_EXPORTER_OTLP_ENDPOINT", raising=False)
    monkeypatch.delenv("OTEL_EXPORTER_OTLP_TRACES_ENDPOINT", raising=False)
    assert not tracing.enabled()
    assert tracing.enabled({"OTEL_EXPORTER_OTLP_ENDPOINT": "http://tempo:4318"})
    assert tracing.setup(object()) is False  # returns before touching the app


def test_trace_id_for_logs():
    assert tracing.trace_id() is None or len(tracing.trace_id()) == 32
    with trace.get_tracer("test").start_as_current_span("x") as span:
        assert tracing.trace_id() == format(span.get_span_context().trace_id, "032x")
