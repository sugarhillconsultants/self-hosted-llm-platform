# ADR 0014: Token quotas: reserve, settle, shared in Redis, fail open

- **Status:** Accepted
- **Date:** 2026-11-26

## Context
Each client gets a token budget per minute and per day, answered with
`429` and `Retry-After` when used up. Phase 4 runs two gateway replicas, so
a per-process counter would let each replica allow the full quota.

## Options considered
- **Count after the call** (add the real usage, refuse when over): ten
  concurrent requests all pass a check that only sees tokens already spent.
- **Token bucket** in Redis via a Lua script: smooth, but harder to explain
  in a 429 ("when can I retry?") and more code than this needs.
- **Fixed windows, reserve then settle:** before the call, add the estimated
  prompt plus `max_tokens` to this minute's and today's counters (`INCRBY`
  with an expiry); refuse and roll back if over; after the call, replace
  the reservation with real usage, or refund it on failure.

## Decision
Fixed windows with reserve/settle (`gateway/app/quota.py`). Counters live in
Valkey (`k8s/redis`, the BSD-licensed Redis fork ElastiCache runs), shared by
all gateway replicas; without `QUOTA_REDIS_URL`, in process memory (tests,
local, one replica). `Retry-After` is the seconds until the window resets.
A request that alone exceeds the window's limit gets `422`, not `429`,
because no amount of waiting would let it through.

If the store is unreachable the gateway **fails open**: the request is
allowed, `gateway_quota_store_errors_total` counts it, and a warning is
logged. Redis calls time out after 0.5 s.

## Consequences
- Quotas hold under concurrency and across replicas (tested against a real
  `redis-server` and with two gateway processes sharing one: 7 of 10
  concurrent requests allowed in total, not 7 each).
- Short answers are charged what they used, not their `max_tokens`, but a
  burst with large `max_tokens` is limited by reservations, which is the
  conservative direction.
- Fixed windows allow up to 2× the per-minute quota across a window
  boundary. Acceptable for cost control; a token bucket would fix it.
- Fail-open means a Redis outage removes quota enforcement until it's back.
  The choice is availability over strictness, which suits cost quotas;
  security limits would fail closed. No persistence: a Redis restart resets
  the current windows.
