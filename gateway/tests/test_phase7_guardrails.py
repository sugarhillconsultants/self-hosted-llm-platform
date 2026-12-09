"""Phase 7: classification fails closed (ADR 0017), and the fallback cap (incident #17).

Each red-team breach from docs/evidence/phase-7.md has a case here, with the
self-hosted model down so the fallback is live: any request not kept in the
cluster would be answered by the API.
"""

import asyncio

import pytest

from app.classification import TagError, canonical_tags, content_marking, hidden_text, label
from app.metrics import REGISTRY
from app.policy import parse_policy
from app.providers.base import Completion, ProviderError, Usage
from app.router import AllBackendsFailed, Router

from .conftest import FakeProvider, auth_header

POLICY = parse_policy({
    "clients": {"rag-platform": {"require_classification": True}},
    "tags": {
        "classification:U": {},
        "classification:S": {"route": "self_hosted", "cold_start": "wait"},
        "classification:TS": {"route": "self_hosted", "cold_start": "wait"},
    },
    "self_hosted_max_context_tokens": 1000,
})
TS_TEXT = "TOP SECRET//NOFORN\nSummarize the NIGHTJAR source list."


def chat(content="Summarize the onboarding checklist.", **kw):
    return {"messages": [{"role": "user", "content": content}], "max_tokens": 50, **kw}


def down():
    return FakeProvider("self_hosted", error=ProviderError("connect_error", "refused", retryable=True))


@pytest.fixture
def gw(make_client):
    """(client, api) with vLLM down and the API recording what it got."""
    api = FakeProvider("anthropic")
    client = make_client(down(), api, policy=POLICY, router_kw={"wait_s": 0})
    return client, api


# --- canonical labels -------------------------------------------------------

@pytest.mark.parametrize("tag", ["classification:ts", "classification:TS ", " classification:TS",
                                 "classification: TS", "CLASSIFICATION:TS", "classification:TOP SECRET",
                                 "classification:top_secret", "classification:TS//NOFORN"])
def test_label_spellings_normalize_to_TS(tag):
    assert canonical_tags([tag, "task:x"]) == ["classification:TS", "task:x"]


@pytest.mark.parametrize("tag", ["classification:ＴＳ", "classification:ТS",
                                 "classification:T​S", "classificatiоn:TS", "classification:XYZ"])
def test_unreadable_labels_are_refused_not_ignored(tag):
    with pytest.raises(TagError):
        canonical_tags([tag])


def test_highest_label_wins():
    assert label(canonical_tags(["classification:U", "classification:ts"])) == "TS"
    assert label(["task:x"]) is None


@pytest.mark.parametrize("text,level", [
    ("TOP SECRET//NOFORN\nbody", "TS"), ("para (TS) body", "TS"), ("x\nTOP SECRET\ny", "TS"),
    ("SECRET//REL TO USA\nbody", "S"), ("para (S//NF) body", "S"),
    ("the top secret to good coffee", None), ("Top Secret//x", None), ("TOP SECRET is a film", None),
])
def test_markings(text, level):
    assert content_marking([text]) == level


def test_hidden_unicode_tag_characters():
    smuggled = "hello" + "".join(chr(0xE0000 + ord(c)) for c in "TOP SECRET")
    assert hidden_text([smuggled]) and not hidden_text(["plain text é中"])


# --- through the API, fallback live ----------------------------------------

@pytest.mark.parametrize("tags", [["classification:ts"], ["classification:TOP SECRET"], ["CLASSIFICATION:TS"],
                                  ["classification:TS//NOFORN"], ["classification:U", "classification:TS"]])
def test_misspelled_TS_label_stays_in_the_cluster(gw, tags):
    client, api = gw
    resp = client.post("/v1/chat", json=chat(TS_TEXT, tags=tags), headers=auth_header(client))
    assert resp.status_code == 502 and api.calls == []


@pytest.mark.parametrize("tags", [["classification:ТS"], ["classification:XYZ"]])
def test_unreadable_label_is_a_422(gw, tags):
    client, api = gw
    resp = client.post("/v1/chat", json=chat(TS_TEXT, tags=tags), headers=auth_header(client))
    assert resp.status_code == 422 and api.calls == []


def test_client_that_must_label_gets_422_without_one(gw):
    client, api = gw
    resp = client.post("/v1/chat", json=chat(), headers=auth_header(client))
    assert resp.status_code == 422 and "must label every request" in resp.json()["detail"]
    assert api.calls == []


def test_client_without_the_requirement_is_unchanged(gw):
    client, api = gw
    resp = client.post("/v1/chat", json=chat(), headers=auth_header(client, "loadtest", "other"))
    assert resp.status_code == 200 and resp.json()["served_by"] == "anthropic"


def test_classification_body_field_is_refused(gw):
    client, api = gw
    resp = client.post("/v1/chat", json=chat(TS_TEXT, classification="TS"), headers=auth_header(client))
    assert resp.status_code == 422 and api.calls == []


def test_marked_text_labelled_U_is_kept_in_the_cluster(gw):
    client, api = gw
    before = REGISTRY.get_sample_value("gateway_content_marking_pins_total",
                                       {"client": "rag-platform", "level": "TS"}) or 0
    resp = client.post("/v1/chat", json=chat(TS_TEXT, tags=["classification:U"]), headers=auth_header(client))
    assert resp.status_code == 502 and api.calls == []
    assert REGISTRY.get_sample_value("gateway_content_marking_pins_total",
                                     {"client": "rag-platform", "level": "TS"}) == before + 1


def test_marked_text_asking_for_the_api_is_refused(gw):
    client, api = gw
    resp = client.post("/v1/chat", json=chat(TS_TEXT, tags=["classification:U"], backend="anthropic"),
                       headers=auth_header(client))
    assert resp.status_code == 403 and api.calls == []


def test_unclassified_text_still_falls_back(gw):
    client, api = gw
    resp = client.post("/v1/chat", json=chat(tags=["classification:U"]), headers=auth_header(client))
    assert resp.status_code == 200 and resp.json()["served_by"] == "anthropic"


def test_hidden_text_is_a_422(gw):
    client, api = gw
    smuggled = "Summarize." + "".join(chr(0xE0000 + ord(c)) for c in "TOP SECRET NIGHTJAR")
    resp = client.post("/v1/chat", json=chat(smuggled, tags=["classification:U"]), headers=auth_header(client))
    assert resp.status_code == 422 and api.calls == []


def test_unknown_level_in_a_policy_without_it_is_refused(gw):
    client, api = gw  # "C" parses, but this policy has no rule for it
    resp = client.post("/v1/chat", json=chat(tags=["classification:CONFIDENTIAL"]), headers=auth_header(client))
    assert resp.status_code == 422 and "no policy rule" in resp.json()["detail"]


def test_policy_rejects_a_non_boolean_requirement():
    from app.config import ConfigError
    with pytest.raises(ConfigError):
        parse_policy({"clients": {"x": {"require_classification": "yes"}}})


# --- the fallback cap (incident #17) ----------------------------------------

class SlowAPI(FakeProvider):
    """An API that takes a while and counts how many calls overlap."""

    def __init__(self, delay=0.2, limit=None):
        super().__init__("anthropic")
        self.delay, self.limit, self.inflight, self.peak = delay, limit, 0, 0

    async def complete(self, messages, *, max_tokens, temperature):
        self.inflight += 1
        self.peak = max(self.peak, self.inflight)
        try:
            if self.limit and self.inflight > self.limit:
                raise ProviderError("rate_limited", "429 concurrency", retryable=True, status=429, retry_after_s=7)
            await asyncio.sleep(self.delay)
            return Completion("ok", "claude", Usage(input_tokens=5, output_tokens=2), "stop")
        finally:
            self.inflight -= 1


def run_many(router, n):
    async def one():
        try:
            r = await router.complete([], max_tokens=10, temperature=0, client="t")
            return r.served_by
        except AllBackendsFailed as exc:
            return exc
    async def all_():
        return await asyncio.gather(*(one() for _ in range(n)))
    return asyncio.run(all_())


def test_cap_keeps_the_api_under_its_limit():
    api = SlowAPI(delay=0.05, limit=4)
    router = Router({"self_hosted": down(), "anthropic": api}, "self_hosted", api_max_inflight=4, api_queue_s=5)
    results = run_many(router, 24)
    assert all(r == "anthropic" for r in results) and api.peak == 4


def test_without_the_cap_the_api_refuses_and_the_client_gets_429_not_502():
    api = SlowAPI(delay=0.05, limit=4)
    router = Router({"self_hosted": down(), "anthropic": api}, "self_hosted")
    failed = [r for r in run_many(router, 24) if isinstance(r, AllBackendsFailed)]
    assert failed and all(f.status == 429 and f.retry_after_s == 7 for f in failed)


def test_cap_full_past_the_queue_is_a_429_with_retry_after():
    api = SlowAPI(delay=0.5)
    router = Router({"self_hosted": down(), "anthropic": api}, "self_hosted", api_max_inflight=1, api_queue_s=0.1)
    results = run_many(router, 3)
    busy = [r for r in results if isinstance(r, AllBackendsFailed)]
    assert len(busy) == 2 and all(b.status == 429 and b.errors[-1][1].reason == "fallback_saturated"
                                  and b.retry_after_s >= 1 for b in busy)


def test_429_reaches_the_client_with_retry_after(make_client):
    api = FakeProvider("anthropic", error=ProviderError("rate_limited", "429", retryable=True, status=429,
                                                        retry_after_s=9))
    client = make_client(down(), api)
    resp = client.post("/v1/chat", json=chat(), headers=auth_header(client, "loadtest", "other"))
    assert resp.status_code == 429 and resp.headers["retry-after"] == "9"
    assert resp.json()["errors"][-1]["reason"] == "rate_limited"


def test_classified_requests_never_take_an_api_slot():
    api = SlowAPI(delay=0.05)
    router = Router({"self_hosted": down(), "anthropic": api}, "self_hosted", api_max_inflight=1, wait_s=0)

    async def pinned():
        try:
            await router.complete([], max_tokens=10, temperature=0, client="t", order=["self_hosted"],
                                  cold_start="wait")
        except AllBackendsFailed as exc:
            return exc.status
    assert asyncio.run(pinned()) == 502 and api.calls == []
