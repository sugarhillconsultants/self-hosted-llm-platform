"""Phase 4 through the HTTP API: policy routing, quotas, cost."""

import asyncio

from app.metrics import REGISTRY
from app.policy import parse_policy
from app.providers.base import ProviderError
from app.quota import MemoryStore, QuotaManager

from .conftest import FakeProvider, auth_header

POLICY = parse_policy({
    "defaults": {"quota": {"tokens_per_minute": 100000}},
    "clients": {"quota-demo": {"quota": {"tokens_per_minute": 600}}},
    "tags": {"classification:TS": {"route": "self_hosted", "cold_start": "wait"}},
    "self_hosted_max_context_tokens": 1000,
    "prices": {"anthropic": {"input_per_mtok": 0.10, "output_per_mtok": 0.50},
               "self_hosted": {"output_per_mtok": 3.24}},
})


def chat(content="What is KEDA?", **kw):
    return {"messages": [{"role": "user", "content": content}], "max_tokens": 100, **kw}


def metric(name, **labels):
    return REGISTRY.get_sample_value(name, labels) or 0.0


def down():
    return FakeProvider("self_hosted", error=ProviderError("connect_error", "refused", retryable=True))


def test_response_carries_route_cost_and_quota_headers(make_client):
    client = make_client(FakeProvider("self_hosted"), FakeProvider("anthropic"), policy=POLICY)
    before = metric("gateway_cost_usd_total", backend="self_hosted", client="rag-platform")
    resp = client.post("/v1/chat", json=chat(), headers=auth_header(client))
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["route"] == "default" and resp.headers["x-route"] == "default"
    # FakeProvider reports 7 in / 3 out; self-hosted is priced on output only.
    assert body["cost_usd"] == round(3 * 3.24 / 1e6, 8)
    assert metric("gateway_cost_usd_total", backend="self_hosted", client="rag-platform") - before > 0
    # Remaining is after settling to real usage (10 tokens), not the reservation.
    assert int(resp.headers["x-quota-remaining-minute"]) == 100000 - 10


def test_fallback_is_priced_at_api_rates(make_client):
    client = make_client(down(), FakeProvider("anthropic"), policy=POLICY)
    body = client.post("/v1/chat", json=chat(), headers=auth_header(client)).json()
    assert body["served_by"] == "anthropic"
    assert body["cost_usd"] == round((7 * 0.10 + 3 * 0.50) / 1e6, 8)


def test_classified_request_is_not_sent_to_the_api_when_vllm_is_down(make_client):
    api = FakeProvider("anthropic")
    # wait_s 0: the wait policy gives up at once in a unit test.
    client = make_client(down(), api, policy=POLICY, router_kw={"wait_s": 0})
    resp = client.post("/v1/chat", json=chat(tags=["classification:TS"]), headers=auth_header(client))
    assert resp.status_code == 502
    assert api.calls == []  # the point: TS text never reached Claude


def test_classified_request_waits_for_vllm_then_succeeds(make_client):
    class ComesUp(FakeProvider):
        def __init__(self):
            super().__init__("self_hosted")
            self.n = 0

        async def complete(self, messages, **kw):
            self.n += 1
            if self.n < 3:
                raise ProviderError("disconnected", "pod killed", retryable=True)
            return await super().complete(messages, **kw)

    sh, api = ComesUp(), FakeProvider("anthropic")
    client = make_client(sh, api, policy=POLICY, router_kw={"wait_s": 5, "retry_interval_s": 0.01})
    resp = client.post("/v1/chat", json=chat(tags=["classification:TS"]), headers=auth_header(client))
    assert resp.status_code == 200 and resp.json()["served_by"] == "self_hosted"
    assert sh.n == 3 and api.calls == []


def test_pinned_request_asking_for_the_api_is_403(make_client):
    client = make_client(FakeProvider("self_hosted"), FakeProvider("anthropic"), policy=POLICY)
    resp = client.post("/v1/chat", json=chat(tags=["classification:TS"], backend="anthropic"),
                       headers=auth_header(client))
    assert resp.status_code == 403
    assert "self-hosted" in resp.json()["detail"]


def test_too_large_goes_to_the_api_and_pinned_too_large_is_413(make_client):
    api = FakeProvider("anthropic")
    client = make_client(FakeProvider("self_hosted"), api, policy=POLICY)
    big = "x" * 3000  # ~1000 tokens estimated, + max_tokens 100 > 1000
    resp = client.post("/v1/chat", json=chat(big), headers=auth_header(client))
    assert resp.json()["served_by"] == "anthropic" and resp.headers["x-route"] == "too_large"
    resp = client.post("/v1/chat", json=chat(big, tags=["classification:TS"]), headers=auth_header(client))
    assert resp.status_code == 413


NOW = 1_800_000_030.0  # fixed clock: 30 s into a minute, so the test can't straddle a boundary


def test_quota_exceeded_is_429_with_retry_after(make_client):
    store = MemoryStore(clock=lambda: NOW)
    client = make_client(FakeProvider("self_hosted"), FakeProvider("anthropic"), policy=POLICY,
                         quotas=QuotaManager(store, clock=lambda: NOW))
    before = metric("gateway_quota_rejections_total", client="quota-demo", window="minute")
    asyncio.run(store.incr("quota:quota-demo:minute:1800000000", 590, 120))  # this minute's 600 nearly spent
    resp = client.post("/v1/chat", json=chat(max_tokens=50), headers=auth_header(client, "quota-demo", "tiny"))
    assert resp.status_code == 429
    assert resp.headers["Retry-After"] == "30"
    assert resp.json()["window"] == "minute" and resp.json()["limit"] == 600
    assert metric("gateway_quota_rejections_total", client="quota-demo", window="minute") == before + 1


def test_short_answers_are_charged_what_they_used_not_their_max_tokens(make_client):
    client = make_client(FakeProvider("self_hosted"), FakeProvider("anthropic"), policy=POLICY)
    h = auth_header(client, "quota-demo", "tiny")
    # Each reserves ~263 (estimate + max_tokens 250) and settles to 10 used:
    # 20 sequential requests fit in 600. Charging max_tokens, the 3rd would fail.
    codes = [client.post("/v1/chat", json=chat(max_tokens=250), headers=h).status_code for _ in range(20)]
    assert codes == [200] * 20


def test_request_larger_than_the_quota_is_422_not_429(make_client):
    client = make_client(FakeProvider("self_hosted"), FakeProvider("anthropic"), policy=POLICY)
    # ~208 estimated + 512 > 600: can never fit, so retrying after Retry-After is pointless.
    resp = client.post("/v1/chat", json=chat("y" * 600, max_tokens=512),
                       headers=auth_header(client, "quota-demo", "tiny"))
    assert resp.status_code == 422
    assert "Retry-After" not in resp.headers


def test_failed_request_refunds_quota(make_client):
    qm = QuotaManager(MemoryStore())
    fail = FakeProvider("self_hosted", error=ProviderError("upstream_4xx", "bad", retryable=False, status=400))
    client = make_client(fail, FakeProvider("anthropic"), policy=POLICY, quotas=qm)
    h = auth_header(client, "quota-demo", "tiny")
    for _ in range(10):  # 10 x ~113 reserved would be > 600 if not refunded
        assert client.post("/v1/chat", json=chat(), headers=h).status_code == 400


def test_no_policy_file_keeps_phase_3_behavior(make_client):
    client = make_client(FakeProvider("self_hosted"), FakeProvider("anthropic"))
    resp = client.post("/v1/chat", json=chat(tags=["classification:TS"]), headers=auth_header(client))
    assert resp.status_code == 200
    assert resp.json()["cost_usd"] == 0.0
    assert not any(h.startswith("x-quota") for h in resp.headers)


def test_backend_auth_failure_is_502_not_the_clients_401(make_client):
    # Phase 4 AWS session: the cluster's Claude key was missing; Claude's 401
    # reached the client, whose own token was fine (incident #12).
    api = FakeProvider("anthropic", error=ProviderError("upstream_4xx", "invalid x-api-key", retryable=False, status=401))
    client = make_client(FakeProvider("self_hosted"), api, policy=POLICY)
    resp = client.post("/v1/chat", json=chat("x" * 3000), headers=auth_header(client))  # too_large: Claude only
    assert resp.status_code == 502
    assert resp.json()["errors"] == [{"backend": "anthropic", "reason": "upstream_4xx"}]


def test_request_faults_still_pass_through(make_client):
    for status in (400, 413, 422):
        bad = FakeProvider("self_hosted", error=ProviderError("upstream_4xx", "bad", retryable=False, status=status))
        client = make_client(bad, FakeProvider("anthropic"), policy=POLICY)
        assert client.post("/v1/chat", json=chat(), headers=auth_header(client)).status_code == status
    for status in (401, 403, 404, 429):
        bad = FakeProvider("self_hosted", error=ProviderError("upstream_4xx", "x", retryable=False, status=status))
        client = make_client(bad, FakeProvider("anthropic"), policy=POLICY)
        assert client.post("/v1/chat", json=chat(), headers=auth_header(client)).status_code == 502
