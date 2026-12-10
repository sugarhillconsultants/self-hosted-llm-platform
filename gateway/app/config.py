"""Gateway configuration, read once from environment variables.

Everything is explicit and fails loudly at startup: a gateway that starts with
a missing JWT secret or an unparseable client list is worse than one that
refuses to start.
"""

from __future__ import annotations

import os
from dataclasses import dataclass


class ConfigError(RuntimeError):
    pass


def _parse_clients(raw: str) -> dict[str, str]:
    """Parse CLIENTS="id1:secret1,id2:secret2" into {id: secret}."""
    clients: dict[str, str] = {}
    for entry in filter(None, (e.strip() for e in raw.split(","))):
        client_id, sep, secret = entry.partition(":")
        if not sep or not client_id or not secret:
            raise ConfigError(f"CLIENTS entry {entry!r} must look like id:secret")
        clients[client_id] = secret
    return clients


@dataclass(frozen=True)
class Settings:
    jwt_secret: str
    clients: dict[str, str]
    jwt_ttl_s: int = 3600

    # Self-hosted backend: anything speaking the OpenAI chat-completions API
    # (vLLM on EKS, llama.cpp server locally).
    self_hosted_url: str = "http://localhost:8080"
    self_hosted_model: str = "local-model"
    self_hosted_timeout_s: float = 30.0
    # Separate, short connect timeout: generating tokens can legitimately take
    # 30s, but failing to even open a connection should be known in ~2s so the
    # fallback isn't delayed (incident #3).
    self_hosted_connect_timeout_s: float = 2.0

    # Fallback backend.
    anthropic_api_key: str | None = None
    anthropic_model: str = "claude-haiku-5-5"
    anthropic_url: str = "https://api.anthropic.com"
    anthropic_timeout_s: float = 60.0
    anthropic_connect_timeout_s: float = 5.0
    # Newer Claude models reject `temperature` with a 400 (incident #2), so it
    # is not sent unless explicitly enabled for a model that accepts it.
    anthropic_send_temperature: bool = False
    # Sent as {"type": ...}. "disabled" keeps the whole max_tokens budget for
    # the answer (incident #15); "adaptive" lets the model think; "" omits the
    # field (Sonnet 5.5 rejects "disabled", and wants "between_tools").
    anthropic_thinking: str | None = "disabled"
    # Incident #17: a cap on requests in flight to the API, under the account's
    # own concurrency limit; past it, wait anthropic_queue_s, then 429. 0 = no cap.
    # Per gateway pod: the total is replicas x this (2 x 4 = 8 on EKS).
    anthropic_max_inflight: int = 4
    anthropic_queue_s: float = 10.0

    # Which backend "auto" routing tries first.
    primary_backend: str = "self_hosted"
    fallback_enabled: bool = True

    max_tokens_limit: int = 2048

    # Phase 3: scale-from-zero. What a request does when the self-hosted
    # backend isn't running: "fallback" to the Claude API at once, or "wait"
    # (retry) up to self_hosted_wait_s for it to start. ADR 0004.
    cold_start_policy: str = "fallback"
    self_hosted_wait_s: float = 600.0
    # How long a request that wanted self-hosted but fell back still counts
    # as demand (keeps vLLM requested while traffic is being served elsewhere).
    demand_window_s: float = 120.0

    # Phase 4: routing, quota and price policy (policy.py, ADRs 0006, 0013, 0014).
    # No file: Phase 0-3 behavior, no quotas, no prices.
    policy_file: str | None = None
    # Shared quota counters across gateway replicas. Unset: in-process memory,
    # correct only with one replica.
    quota_redis_url: str | None = None

    @classmethod
    def from_env(cls, env: dict[str, str] | None = None) -> "Settings":
        env = dict(os.environ if env is None else env)

        jwt_secret = env.get("JWT_SECRET", "")
        if len(jwt_secret) < 32:
            raise ConfigError("JWT_SECRET must be set and at least 32 characters")

        clients = _parse_clients(env.get("CLIENTS", ""))
        if not clients:
            raise ConfigError("CLIENTS must list at least one id:secret pair")

        primary = env.get("PRIMARY_BACKEND", "self_hosted")
        if primary not in ("self_hosted", "anthropic"):
            raise ConfigError("PRIMARY_BACKEND must be self_hosted or anthropic")

        policy = env.get("COLD_START_POLICY", "fallback")
        if policy not in ("fallback", "wait"):
            raise ConfigError("COLD_START_POLICY must be fallback or wait")

        return cls(
            jwt_secret=jwt_secret,
            clients=clients,
            jwt_ttl_s=int(env.get("JWT_TTL_S", "3600")),
            self_hosted_url=env.get("SELF_HOSTED_URL", cls.self_hosted_url).rstrip("/"),
            self_hosted_model=env.get("SELF_HOSTED_MODEL", cls.self_hosted_model),
            self_hosted_timeout_s=float(env.get("SELF_HOSTED_TIMEOUT_S", "30")),
            self_hosted_connect_timeout_s=float(env.get("SELF_HOSTED_CONNECT_TIMEOUT_S", "2")),
            anthropic_api_key=env.get("ANTHROPIC_API_KEY") or None,
            anthropic_model=env.get("ANTHROPIC_MODEL", cls.anthropic_model),
            anthropic_url=env.get("ANTHROPIC_URL", cls.anthropic_url).rstrip("/"),
            anthropic_timeout_s=float(env.get("ANTHROPIC_TIMEOUT_S", "60")),
            anthropic_connect_timeout_s=float(env.get("ANTHROPIC_CONNECT_TIMEOUT_S", "5")),
            anthropic_send_temperature=env.get("ANTHROPIC_SEND_TEMPERATURE", "false").lower() == "true",
            anthropic_thinking=env.get("ANTHROPIC_THINKING", "disabled").strip() or None,
            anthropic_max_inflight=int(env.get("ANTHROPIC_MAX_INFLIGHT", "4")),
            anthropic_queue_s=float(env.get("ANTHROPIC_QUEUE_S", "10")),
            primary_backend=primary,
            fallback_enabled=env.get("FALLBACK_ENABLED", "true").lower() == "true",
            max_tokens_limit=int(env.get("MAX_TOKENS_LIMIT", "2048")),
            cold_start_policy=policy,
            self_hosted_wait_s=float(env.get("SELF_HOSTED_WAIT_S", "600")),
            demand_window_s=float(env.get("DEMAND_WINDOW_S", "120")),
            policy_file=env.get("POLICY_FILE") or None,
            quota_redis_url=env.get("QUOTA_REDIS_URL") or None,
        )
