"""Prometheus metrics. Labels stay low-cardinality: backend, outcome, reason, client.

`client` is bounded by the CLIENTS list (unknown callers never get a token),
and tags are never labels: they come from callers.
"""

from prometheus_client import CollectorRegistry, Counter, Gauge, Histogram

REGISTRY = CollectorRegistry()

REQUESTS = Counter(
    "gateway_requests_total",
    "Backend calls by backend and outcome (ok | error).",
    ["backend", "outcome"],
    registry=REGISTRY,
)
FALLBACKS = Counter(
    "gateway_fallbacks_total",
    "Requests served by the fallback backend, by why the primary failed.",
    ["from_backend", "to_backend", "reason"],
    registry=REGISTRY,
)
LATENCY = Histogram(
    "gateway_backend_latency_seconds",
    "Latency of successful backend calls.",
    ["backend"],
    buckets=(0.1, 0.25, 0.5, 1, 2, 4, 8, 16, 32, 64),
    registry=REGISTRY,
)
TOKENS = Counter(
    "gateway_tokens_total",
    "Tokens processed, by backend, direction (input | output) and client.",
    ["backend", "direction", "client"],
    registry=REGISTRY,
)
REQUEST_DURATION = Histogram(
    "gateway_request_duration_seconds",
    "What the caller waited, including failed attempts before a fallback.",
    ["served_by", "fallback"],
    buckets=(0.1, 0.25, 0.5, 1, 2, 4, 8, 16, 32, 64, 128, 300, 600),
    registry=REGISTRY,
)
COLD_START_WAITS = Counter(
    "gateway_cold_start_waits_total",
    "Retries while waiting for the self-hosted backend to start (wait policy).",
    registry=REGISTRY,
)
SELF_HOSTED_DEMAND = Gauge(
    "gateway_self_hosted_demand",
    "In-flight self-hosted requests plus recent ones that fell back: KEDA's scaling signal.",
    registry=REGISTRY,
)
SELF_HOSTED_INFLIGHT = Gauge(
    "gateway_self_hosted_inflight",
    "Requests currently being served by, or waiting for, the self-hosted backend.",
    registry=REGISTRY,
)


def bind_demand(tracker) -> None:
    """Make the demand gauges read the tracker live at scrape time."""
    SELF_HOSTED_DEMAND.set_function(lambda: tracker.snapshot()["self_hosted_demand"])
    SELF_HOSTED_INFLIGHT.set_function(lambda: tracker.inflight_count)
QUOTA_REJECTIONS = Counter(
    "gateway_quota_rejections_total",
    "Requests refused with 429 because a client's token quota was used up.",
    ["client", "window"],
    registry=REGISTRY,
)
QUOTA_STORE_ERRORS = Counter(
    "gateway_quota_store_errors_total",
    "Quota store calls that failed; the request was allowed (fail open).",
    registry=REGISTRY,
)
COST_USD = Counter(
    "gateway_cost_usd_total",
    "Estimated spend: API list price, or the self-hosted effective rate per token (ADR 0006).",
    ["backend", "client"],
    registry=REGISTRY,
)
ROUTE_DECISIONS = Counter(
    "gateway_route_decisions_total",
    "Which policy rule chose the backends (pin:<tag> collapses to pin).",
    ["decided_by"],
    registry=REGISTRY,
)
POLICY_DENIALS = Counter(
    "gateway_policy_denials_total",
    "Requests refused by routing policy (403 conflicting backend, 413 too large while pinned).",
    ["client", "status"],
    registry=REGISTRY,
)


CONTENT_MARKING_PINS = Counter(
    "gateway_content_marking_pins_total",
    "Requests kept in the cluster because their text carries a classification marking "
    "above their label (ADR 0017).",
    ["client", "level"],
    registry=REGISTRY,
)
FALLBACK_SATURATED = Counter(
    "gateway_fallback_saturated_total",
    "Requests that waited for a free slot to the fallback API and didn't get one (incident #17).",
    ["backend"],
    registry=REGISTRY,
)
API_INFLIGHT = Gauge(
    "gateway_api_inflight",
    "Requests in flight to a capped API backend (incident #17).",
    ["backend"],
    registry=REGISTRY,
)
