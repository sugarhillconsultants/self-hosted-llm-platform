"""Routing, cold-start, quota and price policy, read from one JSON file.

Who may use which backend is a platform decision, so it lives in config
(a ConfigMap on EKS), not in each client. A request is resolved to a Route:
the backends to try in order, the cold-start policy, and which rule decided.

Precedence, strongest first (ADR 0013):

1. **Pins.** A rule whose route is ``self_hosted`` is a constraint, not a
   preference: the request must not leave the cluster. A pin from any tag
   (e.g. ``classification:TS``) or from the client's own policy wins over
   everything, and an explicit ``backend: anthropic`` on a pinned request is
   refused (403) rather than quietly obeyed or quietly overridden.
2. **Explicit choice** in the request (``backend``), if the client may use it.
3. **Tag preference** (first matching tag in the request's order).
4. **Client preference.**
5. **Size.** A request too big for the self-hosted context goes to the API
   (reason ``too_large``). A pinned request that is too big is refused (413).
6. **Default.**
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path

from .config import ConfigError

ROUTES = ("auto", "self_hosted", "anthropic")
COLD_START = ("fallback", "wait")
BACKENDS = ("self_hosted", "anthropic")


class PolicyDenied(Exception):
    """The request conflicts with policy; status is 403 or 413."""

    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status


@dataclass(frozen=True)
class Rule:
    route: str | None = None
    cold_start: str | None = None

    @property
    def pins(self) -> bool:
        return self.route == "self_hosted"


@dataclass(frozen=True)
class Quota:
    tokens_per_minute: int | None = None
    tokens_per_day: int | None = None


@dataclass(frozen=True)
class ClientPolicy:
    rule: Rule = Rule()
    quota: Quota = Quota()
    # Backends this client may name explicitly with `backend: ...`.
    allowed_backends: frozenset[str] = frozenset(BACKENDS)
    # Every request must carry a classification tag (ADR 0017): for clients
    # that handle classified text, a missing label is a mistake to refuse,
    # not an "unclassified" to send to the API.
    require_classification: bool = False


@dataclass(frozen=True)
class Price:
    input_per_mtok: float = 0.0
    output_per_mtok: float = 0.0

    def cost(self, input_tokens: int, output_tokens: int) -> float:
        return (input_tokens * self.input_per_mtok + output_tokens * self.output_per_mtok) / 1e6


@dataclass(frozen=True)
class Route:
    order: list[str]
    cold_start: str
    decided_by: str  # "pin:<tag>", "pin:client", "explicit", "tag:<tag>", "client", "too_large", "default"


def estimate_tokens(messages) -> int:
    """Rough upper estimate of prompt tokens without a tokenizer: ~3 chars per
    token (English runs ~4 for Qwen's tokenizer; 3 errs on the side of "too
    big") plus a few tokens of chat template per message. Used only for the
    size rule and quota reservations; billing uses the backend's real count."""
    return sum(len(m.content) // 3 + 8 for m in messages)


@dataclass(frozen=True)
class Policy:
    defaults: ClientPolicy = ClientPolicy(Rule("auto", None))
    clients: dict[str, ClientPolicy] = field(default_factory=dict)
    tags: dict[str, Rule] = field(default_factory=dict)
    self_hosted_max_context_tokens: int | None = None
    prices: dict[str, Price] = field(default_factory=dict)

    def client(self, client_id: str) -> ClientPolicy:
        return self.clients.get(client_id, self.defaults)

    def price(self, backend: str) -> Price:
        return self.prices.get(backend, Price())

    def has_classification_rule(self, level: str) -> bool:
        """Whether `classification:<level>` is a tag this policy knows. A level
        it doesn't (e.g. C here) is refused, not treated as unclassified. A
        policy with no classification rules at all (or no policy file) gives
        labels no meaning, so any label is accepted, as before."""
        if not any(t.startswith("classification:") for t in self.tags):
            return True
        return f"classification:{level}" in self.tags

    def pins(self, tag: str) -> bool:
        rule = self.tags.get(tag)
        return bool(rule and rule.pins)

    def resolve(
        self,
        client_id: str,
        *,
        tags: list[str] | None = None,
        choice: str = "auto",
        input_tokens: int = 0,
        max_tokens: int = 0,
        fallback_enabled: bool = True,
        primary: str = "self_hosted",
        default_cold_start: str = "fallback",
    ) -> Route:
        """`default_cold_start` is the gateway-wide COLD_START_POLICY: the policy
        file overrides it only where a client, tag or `defaults` sets one."""
        tags = tags or []
        cp = self.client(client_id)
        tag_rules = [(t, self.tags[t]) for t in tags if t in self.tags]

        cold_start = next(
            (r.cold_start for _, r in tag_rules if r.cold_start),
            cp.rule.cold_start or self.defaults.rule.cold_start or default_cold_start,
        )
        too_large = (
            self.self_hosted_max_context_tokens is not None
            and input_tokens + max_tokens > self.self_hosted_max_context_tokens
        )

        def auto_order() -> list[str]:
            others = [b for b in BACKENDS if b != primary]
            return [primary, *others] if fallback_enabled else [primary]

        # 1. Pins.
        pin = next((f"pin:{t}" for t, r in tag_rules if r.pins), None)
        if pin is None and cp.rule.pins:
            pin = "pin:client"
        if pin:
            if choice not in ("auto", "self_hosted"):
                raise PolicyDenied(403, f"policy ({pin}) keeps this request on the self-hosted model; "
                                        f"backend={choice!r} is not allowed")
            if too_large:
                raise PolicyDenied(413, f"request (~{input_tokens}+{max_tokens} tokens) exceeds the "
                                        f"self-hosted context ({self.self_hosted_max_context_tokens}) "
                                        f"and policy ({pin}) forbids the API")
            return Route(["self_hosted"], cold_start, pin)

        # 2. Explicit choice.
        if choice != "auto":
            if choice not in cp.allowed_backends:
                raise PolicyDenied(403, f"client {client_id!r} may not choose backend={choice!r}")
            return Route([choice], cold_start, "explicit")

        # 3-4. Preferences (only non-pinning routes reach here).
        pref = next(((f"tag:{t}", r.route) for t, r in tag_rules if r.route), None)
        if pref is None and cp.rule.route and cp.rule.route != "auto":
            pref = ("client", cp.rule.route)
        if pref and pref[1] == "anthropic":
            return Route(["anthropic"], cold_start, pref[0])

        # 5. Size.
        if too_large and "anthropic" in BACKENDS:
            return Route(["anthropic"], cold_start, "too_large")

        # 6. Default (or an explicit "auto" preference).
        return Route(auto_order(), cold_start, pref[0] if pref else "default")


# ---------------------------------------------------------------- loading


def _rule(raw: dict, where: str) -> Rule:
    route, cold = raw.get("route"), raw.get("cold_start")
    if route is not None and route not in ROUTES:
        raise ConfigError(f"{where}: route must be one of {ROUTES}, got {route!r}")
    if cold is not None and cold not in COLD_START:
        raise ConfigError(f"{where}: cold_start must be one of {COLD_START}, got {cold!r}")
    return Rule(route, cold)


def _quota(raw: dict | None, where: str, base: Quota | None = None) -> Quota:
    base = base or Quota()
    raw = raw or {}
    vals = {}
    for k in ("tokens_per_minute", "tokens_per_day"):
        v = raw.get(k, getattr(base, k))
        if v is not None and (not isinstance(v, int) or v <= 0):
            raise ConfigError(f"{where}: quota.{k} must be a positive integer or null")
        vals[k] = v
    return Quota(**vals)


def _client(raw: dict, where: str, base: ClientPolicy | None = None) -> ClientPolicy:
    unknown = set(raw) - {"route", "cold_start", "quota", "allowed_backends", "require_classification"}
    if unknown:
        raise ConfigError(f"{where}: unknown keys {sorted(unknown)}")
    rule = _rule(raw, where)
    if base:
        rule = Rule(rule.route or base.rule.route, rule.cold_start or base.rule.cold_start)
    allowed = raw.get("allowed_backends")
    if allowed is None:
        allowed_set = base.allowed_backends if base else frozenset(BACKENDS)
    else:
        bad = set(allowed) - set(BACKENDS)
        if bad:
            raise ConfigError(f"{where}: allowed_backends has unknown {sorted(bad)}")
        allowed_set = frozenset(allowed)
    req = raw.get("require_classification", base.require_classification if base else False)
    if not isinstance(req, bool):
        raise ConfigError(f"{where}: require_classification must be true or false")
    return ClientPolicy(rule, _quota(raw.get("quota"), where, base.quota if base else None), allowed_set, req)


def parse_policy(raw: dict) -> Policy:
    unknown = set(raw) - {"defaults", "clients", "tags", "self_hosted_max_context_tokens", "prices", "_comment"}
    if unknown:
        raise ConfigError(f"policy: unknown top-level keys {sorted(unknown)}")
    defaults = _client(raw.get("defaults", {}), "defaults", ClientPolicy(Rule("auto", None)))
    # Clients inherit anything they don't set from defaults (quota included).
    clients = {cid: _client(c, f"clients.{cid}", defaults) for cid, c in raw.get("clients", {}).items()}
    tags = {}
    for t, r in raw.get("tags", {}).items():
        if set(r) - {"route", "cold_start"}:
            raise ConfigError(f"tags.{t}: only route and cold_start are allowed")
        tags[t] = _rule(r, f"tags.{t}")
    prices = {}
    for b, p in raw.get("prices", {}).items():
        if b not in BACKENDS:
            raise ConfigError(f"prices: unknown backend {b!r}")
        prices[b] = Price(float(p.get("input_per_mtok", 0)), float(p.get("output_per_mtok", 0)))
    ctx = raw.get("self_hosted_max_context_tokens")
    return Policy(defaults, clients, tags, ctx, prices)


def load_policy(path: str | None) -> Policy:
    """No file: everything defaults (Phase 0-3 behavior, no quotas)."""
    if not path:
        return Policy()
    try:
        return parse_policy(json.loads(Path(path).read_text()))
    except (OSError, json.JSONDecodeError) as exc:
        raise ConfigError(f"POLICY_FILE {path}: {exc}") from exc
