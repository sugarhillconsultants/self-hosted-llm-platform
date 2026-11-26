import json
from pathlib import Path

import pytest

from app.config import ConfigError
from app.policy import PolicyDenied, estimate_tokens, load_policy, parse_policy
from app.providers.base import Message

# The policy the cluster runs (k8s/gateway: the gateway-policy ConfigMap).
EXAMPLE = Path(__file__).resolve().parents[2] / "k8s" / "gateway" / "policy.json"

POLICY = parse_policy({
    "defaults": {"route": "auto", "cold_start": "fallback",
                 "quota": {"tokens_per_minute": 1000, "tokens_per_day": 10000}},
    "clients": {
        "rag-platform": {"quota": {"tokens_per_minute": 5000}},
        "air-gapped": {"route": "self_hosted", "cold_start": "wait"},
        "api-only": {"route": "anthropic", "allowed_backends": ["anthropic"]},
    },
    "tags": {
        "classification:U": {},
        "classification:S": {"route": "self_hosted", "cold_start": "wait"},
        "classification:TS": {"route": "self_hosted", "cold_start": "wait"},
        "task:reasoning": {"route": "anthropic"},
    },
    "self_hosted_max_context_tokens": 8192,
    "prices": {"anthropic": {"input_per_mtok": 0.10, "output_per_mtok": 0.50}},
})


def resolve(client="rag-platform", **kw):
    return POLICY.resolve(client, **kw)


def test_default_is_self_hosted_then_fallback():
    r = resolve()
    assert (r.order, r.cold_start, r.decided_by) == (["self_hosted", "anthropic"], "fallback", "default")


def test_unclassified_tag_changes_nothing():
    assert resolve(tags=["classification:U"]).order == ["self_hosted", "anthropic"]


@pytest.mark.parametrize("level", ["S", "TS"])
def test_classified_text_never_leaves_the_cluster(level):
    r = resolve(tags=[f"classification:{level}"])
    assert r.order == ["self_hosted"]
    assert r.cold_start == "wait"
    assert r.decided_by == f"pin:classification:{level}"


def test_pin_beats_a_preference_in_any_order():
    # A "use the API" tag must not undo "must stay": order of tags is irrelevant.
    for tags in (["task:reasoning", "classification:TS"], ["classification:TS", "task:reasoning"]):
        assert resolve(tags=tags).order == ["self_hosted"]


def test_explicit_api_choice_on_pinned_request_is_refused_not_ignored():
    with pytest.raises(PolicyDenied) as exc:
        resolve(tags=["classification:TS"], choice="anthropic")
    assert exc.value.status == 403


def test_explicit_self_hosted_on_pinned_request_is_fine():
    assert resolve(tags=["classification:S"], choice="self_hosted").order == ["self_hosted"]


def test_too_large_goes_to_api():
    r = resolve(input_tokens=8000, max_tokens=512)
    assert (r.order, r.decided_by) == (["anthropic"], "too_large")


def test_too_large_and_pinned_is_413():
    with pytest.raises(PolicyDenied) as exc:
        resolve(tags=["classification:TS"], input_tokens=8000, max_tokens=512)
    assert exc.value.status == 413


def test_client_pin():
    r = resolve("air-gapped")
    assert (r.order, r.cold_start, r.decided_by) == (["self_hosted"], "wait", "pin:client")
    with pytest.raises(PolicyDenied):
        resolve("air-gapped", choice="anthropic")


def test_tag_preference_for_api():
    r = resolve(tags=["task:reasoning"])
    assert (r.order, r.decided_by) == (["anthropic"], "tag:task:reasoning")


def test_client_restricted_explicit_choice():
    with pytest.raises(PolicyDenied) as exc:
        resolve("api-only", choice="self_hosted")
    assert exc.value.status == 403
    assert resolve("api-only").order == ["anthropic"]


def test_explicit_choice_has_no_fallback():
    r = resolve(choice="self_hosted")
    assert (r.order, r.decided_by) == (["self_hosted"], "explicit")


def test_fallback_disabled_gateway_wide():
    assert resolve(fallback_enabled=False).order == ["self_hosted"]


def test_unknown_client_and_tags_get_defaults():
    r = POLICY.resolve("someone-new", tags=["nonsense"])
    assert r.order == ["self_hosted", "anthropic"]
    assert POLICY.client("someone-new").quota.tokens_per_minute == 1000


def test_clients_inherit_unset_quota_fields_from_defaults():
    q = POLICY.client("rag-platform").quota
    assert (q.tokens_per_minute, q.tokens_per_day) == (5000, 10000)


def test_price():
    assert POLICY.price("anthropic").cost(1_000_000, 1_000_000) == pytest.approx(0.60)
    assert POLICY.price("self_hosted").cost(10, 10) == 0.0


def test_estimate_tokens_errs_high():
    msgs = [Message(role="user", content="x" * 3000)]
    assert estimate_tokens(msgs) >= 1000


@pytest.mark.parametrize("bad", [
    {"defaults": {"route": "somewhere"}},
    {"defaults": {"cold_start": "maybe"}},
    {"clients": {"x": {"quota": {"tokens_per_minute": -5}}}},
    {"clients": {"x": {"rout": "auto"}}},          # typo: rejected, not ignored
    {"tags": {"t": {"quota": {}}}},
    {"prices": {"openai": {}}},
    {"clients": {"x": {"allowed_backends": ["gpt"]}}},
    {"unknown": 1},
])
def test_bad_policy_fails_loudly(bad):
    with pytest.raises(ConfigError):
        parse_policy(bad)


def test_no_file_means_phase_3_behavior():
    p = load_policy(None)
    r = p.resolve("anyone")
    assert r.order == ["self_hosted", "anthropic"]
    assert p.client("anyone").quota.tokens_per_minute is None


def test_example_policy_file_is_valid_and_pins_classified_text():
    p = load_policy(str(EXAMPLE))
    assert p.resolve("rag-platform", tags=["classification:TS"]).order == ["self_hosted"]
    assert p.price("anthropic").output_per_mtok > 0
    json.loads(EXAMPLE.read_text())  # and is plain JSON


def test_missing_file_fails_loudly(tmp_path):
    with pytest.raises(ConfigError):
        load_policy(str(tmp_path / "nope.json"))


def test_gateway_wide_cold_start_applies_unless_policy_sets_one():
    # Regression: a policy file must not silently override COLD_START_POLICY
    # (deploy-gateway.sh --policy wait would stop working).
    p = parse_policy({"clients": {"batch": {"cold_start": "wait"}}})
    assert p.resolve("anyone", default_cold_start="wait").cold_start == "wait"
    assert p.resolve("anyone").cold_start == "fallback"
    assert p.resolve("batch", default_cold_start="fallback").cold_start == "wait"
    assert load_policy(str(EXAMPLE)).resolve("loadtest", default_cold_start="wait").cold_start == "wait"
