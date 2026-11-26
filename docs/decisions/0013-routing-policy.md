# ADR 0013: Routing policy in a file, with pins that can't be overridden

- **Status:** Accepted
- **Date:** 2026-11-26

## Context
Until Phase 3 every request was routed the same way: self-hosted first,
Claude on failure, unless the caller named a backend. Real clients differ.
The RAG platform's documents carry U/S/TS classifications; S and TS text
must not be sent to a third-party API, while unclassified text may. A batch
client would rather wait for vLLM than pay for the API; an interactive one
would rather not wait.

## Options considered
- **Each client chooses** with `backend: ...`: puts a platform rule in
  every client, and one forgotten field sends TS text to Claude.
- **Per-client routing only:** the RAG platform sends both U and TS
  requests, so the client alone can't decide.
- **A policy file (ConfigMap) mapping clients and request tags to routes**,
  resolved in the gateway, with an explicit precedence.

## Decision
`k8s/gateway/policy.json`, resolved by `gateway/app/policy.py`. Requests may
carry `tags` (e.g. `classification:TS`). Precedence, strongest first:

1. **Pins**: a tag or client rule with `route: self_hosted` is a constraint.
   It wins over everything. A pinned request that names
   `backend: anthropic` is refused (403), not quietly obeyed and not
   quietly overridden. One too large for the self-hosted context (8,192
   tokens) is refused (413) rather than sent to the API.
2. The caller's explicit `backend`, if the client may use it.
3. Tag preference, then client preference (e.g. `task:reasoning` → API).
4. Size: too large for the self-hosted context → API (`too_large`).
5. Default: self-hosted, then Claude.

Cold-start policy resolves the same way (tag, client, then the
gateway-wide `COLD_START_POLICY`), so S/TS requests `wait` for vLLM instead
of failing during a cold start. Every response says which rule decided
(`route` / `x-route`), and `gateway_route_decisions_total` counts them.

## Consequences
- The guarantee for classified text is the gateway's, tested in
  `test_policy.py` and `test_api_phase4.py` (a TS request with vLLM down
  never reaches the API provider), and demonstrated on EKS by
  `scripts/phase4-policy.sh` and the fault test.
- It depends on the client tagging correctly: the gateway can't classify
  text. An untagged TS chunk would be routed like U. Defense in depth would
  be a deny-by-default client pin for clients that handle classified data;
  noted as a next step, not done.
- Tags are caller-supplied, so they never become metric labels.
- Token counts for the size rule are estimated (~3 characters per token,
  deliberately high) because the gateway has no tokenizer for each model.
