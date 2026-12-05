# ADR 0006: How the gateway prices a request

- **Status:** Accepted (Phase 4); self-hosted rate revised from the Phase 4
  capacity test on 2026-12-04; replaced by measured GPU-hours in Phase 7
- **Date:** 2026-11-26, revised 2026-12-04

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
| `self_hosted` (Qwen2.5-7B, 1 × L4) | 0 | 0.63 | $0.805/h On-Demand `g6.xlarge` ÷ (355 output tokens/s × 3600): the Phase 4 capacity test at 24 concurrent, KEDA's per-replica target |

Input tokens are free on the self-hosted side because the GPU-hour is
charged entirely to output tokens; splitting it would need a prefill cost
model this project doesn't have.

## Revision, 2026-12-04: the first rate was priced at the wrong load

The first version used Phase 2's 69 tokens/s at 4 concurrent requests,
which gave $3.24/M output tokens, ~6× Claude Haiku 5.5, and concluded that
self-hosting this model costs more per token at any load. Phase 4's
capacity test measured the whole curve on one L4 (short prompts, 128-token
answers):

| Concurrent | Output tok/s | p50 | $/M output tokens |
|---|---|---|---|
| 1 | 18.5 | 7.3 s | 12.09 |
| 4 | 69.0 | 7.6 s | 3.24 |
| 24 | 355 | 8.6 s | 0.63 |
| 32 | 486 | 8.7 s | 0.46 |
| 64 | 827 | 9.9 s | 0.27 |
| 96 | 1,073 | 11.5 s | 0.21 |

vLLM's continuous batching makes the GPU-hour nearly fixed while tokens
per hour grow ~58× from 1 to 96 clients. **Break-even with Haiku's $0.50
is at roughly 30 concurrent requests**; at 96 the L4 is 2.4× cheaper.

## Consequences
- **The cost case depends on utilization, not on the model.** Idle or
  lightly used (as in most of this project's sessions, and including the
  ~22 minutes of GPU after the last request), self-hosting costs several
  times the API per token. Busy, it costs less. Data residency (ADR 0013)
  is a reason to self-host at any load; cost is a reason only above
  ~30 concurrent requests per GPU.
- None of these figures include data movement, which before ADR 0015 cost
  more than the GPU: each cold start pulled ~25 GB through the NAT gateway
  (incident #14). With the weights and image in S3 and ECR, a cold start's
  network cost should be cents; `scripts/nat-bytes.sh` checks it.
- The per-request rate is now priced at KEDA's target load (24), so it
  understates cost when the GPU is underused. Phase 7's cost report
  divides real GPU-hours (Cost Explorer, `Project` tag) by tokens served,
  which includes idle and cold-start time, and reports both.
- Caveats on the curve: the test's prompts are ~40 tokens; RAG prompts
  with retrieved chunks are 1,000+, which costs prefill time and KV-cache
  memory per request, so the real curve sits lower. The capacity runs did
  not record their GPU type; the single-client rate (18.5 tok/s) matches
  Phase 2's measured L4 (17.6) and is about half what an A10G (`g5`)
  decodes, so L4 is inferred, not recorded. Scripts now record it.
- Prices live in config, not code: a model or price change is a ConfigMap
  edit, which rolls the gateway (the generated name carries a hash).
- The >100K-token API price tier is not modelled; the gateway's
  `MAX_TOKENS_LIMIT` and the clients here keep prompts far below it.
