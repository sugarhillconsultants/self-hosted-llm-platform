# ADR 0006: How the gateway prices a request

- **Status:** Accepted (Phase 4); the self-hosted rate is revisited after the
  Phase 4 capacity test and replaced by measured GPU-hours in Phase 7
- **Date:** 2026-11-26

## Context
Every response and the `gateway_cost_usd_total{backend,client}` counter
carry a cost, so a platform team can see spend per client and backend. The
API side is easy: tokens × list price. The self-hosted side is not: the GPU
costs the same per hour whether it serves one request or a hundred, and it
also costs money while idle or starting (Phase 3: ~22 minutes of GPU after
the last request, ~7 minutes before the first answer).

## Options considered
- **Per-request GPU time** (latency × hourly rate ÷ concurrency): needs the
  concurrency at each moment and still ignores idle and cold-start time.
- **Measured GPU-hours ÷ tokens served** over a period: the true number, but
  only knowable after the fact, from Karpenter/Cost Explorer, not per request.
- **An effective $/token rate from measured throughput**, applied per
  request, plus the true number computed afterwards for reports.

## Decision
The third. `k8s/gateway/policy.json` holds a price table per backend:

| Backend | Input $/M tokens | Output $/M tokens | Source |
|---|---|---|---|
| `anthropic` (Claude Haiku 5.5) | 0.10 | 0.50 | Anthropic list price, prompts ≤ 100K tokens (Oct 2026) |
| `self_hosted` (Qwen2.5-7B, 1 × L4) | 0 | 3.24 | $0.805/h On-Demand `g6.xlarge` ÷ (69 output tokens/s × 3600), Phase 2's 4-concurrent throughput |

Input tokens are free on the self-hosted side because the GPU-hour is
charged entirely to output tokens; splitting it would need a prefill cost
model this project doesn't have.

## Consequences
- **At these numbers, self-hosting is ~6× more expensive per output token
  than the fallback**, even at full utilization, and much worse when idle
  time is counted. The cost case for this model and hardware is negative,
  so the reason to self-host here is control: classified text that must not
  leave the cluster (ADR 0013), predictable latency, no per-token vendor
  dependency. The README says so rather than implying a saving.
- The self-hosted rate is an estimate that is only as good as its
  throughput number. The Phase 4 capacity test replaces 69 tokens/s with a
  measured saturation figure; Phase 7's cost report divides real GPU-hours
  (Cost Explorer, `Project` tag) by tokens served, which includes idle and
  cold-start time, and reports both.
- Prices live in config, not code: a model or price change is a ConfigMap
  edit, which rolls the gateway (the generated name carries a hash).
- The >100K-token API price tier is not modelled; the gateway's
  `MAX_TOKENS_LIMIT` and the clients here keep prompts far below it.
