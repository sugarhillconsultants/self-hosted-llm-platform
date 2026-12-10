# Self-Hosted LLM Platform

Self-hosted open-weight LLM serving on AWS EKS (Terraform, vLLM, KEDA scale-to-zero), with an LLM gateway for routing, fallback and cost control, and a CI eval gate that blocks regressions.

<!-- Badges: fill in once each claim is true, not before. -->
![Status](https://img.shields.io/badge/Status-Verified_on_EKS-brightgreen?style=flat-square)
![Incidents](https://img.shields.io/badge/Incidents-19_documented-orange?style=flat-square)
![EKS](https://img.shields.io/badge/AWS-EKS-FF9900?style=flat-square&logo=amazonaws&logoColor=white)
![Terraform](https://img.shields.io/badge/Terraform-IaC-7B42BC?style=flat-square&logo=terraform&logoColor=white)
![vLLM](https://img.shields.io/badge/vLLM-self--hosted-blue?style=flat-square)
![KEDA](https://img.shields.io/badge/KEDA-queue--depth_autoscaling-326CE5?style=flat-square)

**Status: fully verified end-to-end** (2026-12-10): Terraform-provisioned
EKS ([Phase 1](docs/evidence/phase-1.md)), a self-hosted open-weight LLM on a
GPU node that scales to zero ([Phases 2–3](docs/evidence/phase-2.md),
[3](docs/evidence/phase-3.md)), a gateway routing between it and the Claude
API with live fallback and classification pins ([Phase 4](docs/evidence/phase-4.md)),
a CI eval gate that has actually blocked a regressing change
([Phase 5](docs/evidence/phase-5.md), PR #11), observability with an alert
that fired on real faults ([Phase 6](docs/evidence/phase-6.md)), and a
red-team of the gateway, the fix it justified, the break-even and the final
teardown ([Phase 7](docs/evidence/phase-7.md)). Every job in
`.github/workflows/` has run against real infrastructure. The environment
is destroyed: `terraform state list` for `envs/demo` is empty, and nothing
is left billing. Full account of what broke along the way, 19 incidents:
[`docs/incidents.md`](docs/incidents.md).

This project closes the four honest gaps in the rest of this portfolio:
Kubernetes and Terraform were in my stack badges but in no deployed project;
AWS was a certification but not a deployment; every LLM call went to a hosted
API rather than a model I served myself; and drift monitoring covered a
classifier, but nothing watched prompt/model regressions, token cost, or
latency for an LLM.

## How it connects to the rest of the portfolio

- **[Reproducible Fine-Tuning Pipeline](https://github.com/sugarhillconsultants/reproducible-finetuning-pipeline)** →
  its LoRA-trained adapter is served here alongside the base model, so the
  registry's F1 gate and this repo's eval gate cover the same artifact twice.
- **[Multi-Cloud MLOps Showcase](https://github.com/sugarhillconsultants/multi-cloud-mlops-showcase)** →
  the credential-free OIDC pattern, now applied to AWS (IAM role trust on the
  GitHub OIDC provider) instead of Azure federated credentials.
- **[Enterprise RAG Platform](https://github.com/sugarhillconsultants/enterprise-rag-platform)** and
  **[Multi-Agent Security Platform](https://github.com/sugarhillconsultants/multi-agent-security-platform)** →
  become real clients of this gateway, so its cost and latency numbers come
  from real callers, not only a load script.
- **[AI Red-Teaming Platform](https://github.com/sugarhillconsultants/ai-redteam-platform)** →
  gets a new target: a self-hosted model with no provider-side safety layer,
  which is exactly where its findings matter most.
- **[Model Observability Dashboard](https://github.com/sugarhillconsultants/model-observability-dashboard)** →
  covered classical drift; this repo covers the LLM equivalent (eval-score
  drift, cost drift, latency drift).

## Architecture

```
            ┌───────────────────── GitHub Actions (OIDC → AWS IAM role) ─────────────────────┐
            │ terraform plan/apply │ build+push to ECR │ eval gate │ deploy (immutable SHA tag) │
            └────────────────────────────────────────────────────────────────────────────────┘
                                                │
  clients (RAG platform, multi-agent platform, loadtest)
                │  JWT
                ▼
     ┌──────────────────────┐   primary    ┌─────────────────────────────┐
     │  LLM Gateway (FastAPI)│────────────▶│ vLLM (open-weight model      │
     │  routing · fallback   │             │ + LoRA adapter) on GPU node  │
     │  quotas · cost meter  │   fallback  │ group, scale-to-zero via KEDA│
     │  OTel spans           │────────┐    └─────────────────────────────┘
     └──────────────────────┘        │                ▲ queue-depth metric
                │                     └──▶ Claude API  │
                ▼                                      │
   Prometheus ◀── /metrics (gateway + vLLM) ───────────┘
   Grafana: p50/p95 latency · tokens/s · $/1K tokens · eval score over time
   Traces: OpenTelemetry → Tempo (RAG retrieval → gateway → model)
```

Design decisions are recorded as ADRs in [`docs/decisions/`](docs/decisions/).

## What's actually in this repo

| Path | What it does |
|---|---|
| `infra/terraform/bootstrap/` | $50/month budget alarm, S3 state bucket (native locking), GitHub OIDC provider, `plan` and `apply` roles, and what outlives each environment: the model-weights bucket and the vLLM image mirror in ECR (ADR 0015). Applied by hand. |
| `infra/terraform/envs/demo/` | VPC with a free S3 gateway endpoint, EKS with 2 CPU nodes and access entries, ECR repo, Karpenter IAM and Spot-interruption queue, vLLM's read-only Pod Identity role for the weights. Created per session, destroyed after (~$0.31/hour, plus a GPU only while vLLM runs). |
| `infra/terraform/modules/budget` | AWS Budget with actual and forecast alerts; the cost guardrail is infrastructure, not a promise |
| `infra/terraform/modules/github-oidc` | OIDC provider + two roles, each trusted by exactly one kind of workflow run |
| `infra/terraform/modules/ecr` | Image repository with immutable tags and a lifecycle policy |
| `infra/terraform/modules/cluster-admins` | Who gets EKS cluster-admin besides the applier; pure logic with `terraform test` cases |
| `infra/terraform/modules/iam-irsa` | Not used yet: pod-level IAM (gateway reads secrets; nothing else gets AWS access) |
| `k8s/vllm/` | vLLM v0.34.0 serving Qwen2.5-7B-Instruct (weights pinned to a commit) on the GPU node, from the image mirrored into ECR; an init container copies the weights from S3 into a cache on the node, and vLLM runs offline (incident #14) |
| `k8s/karpenter/` | The `gpu` NodePool (g6 / L4 or g5 / A10G, Spot first, at most 2 GPUs, removed when empty) and its EC2NodeClass |
| `k8s/platform/` | Helm values for Karpenter and the NVIDIA device plugin |
| `k8s/keda/` | KEDA ScaledObject: vLLM 0–2 replicas on gateway-reported demand (24 concurrent per replica, from the Phase 4 capacity test), 10-minute cooldown |
| `k8s/overlays/eks/` | The gateway on EKS: 2 replicas on system nodes, Valkey, a PodDisruptionBudget, cold-start policy setting |
| `k8s/overlays/vllm-autoscaled/` | vLLM starting at 0 replicas plus its ScaledObject |
| `k8s/gateway/` | Gateway Deployment and Service, and `policy.json`: routing, quotas and prices per client and tag, generated into a ConfigMap |
| `k8s/redis/` | Valkey for quota counters shared by the gateway replicas; only the gateway may connect |
| `k8s/local-model/` | Phase 0 stand-in for vLLM: llama.cpp server on CPU, same OpenAI-compatible API |
| `k8s/overlays/local/` | kind overlay: base + gateway + local model + NodePort on localhost:8000 |
| `k8s/observability/` | Phase 6 (ADR 0016): Helm values for kube-prometheus-stack and Tempo (no persistent volumes), PodMonitors for the gateway and vLLM, the `GatewayFallbackRateHigh` alert with promtool unit tests (`check.sh`), and the dashboard as JSON |
| `gateway/app/` | FastAPI gateway: client-credentials JWT auth, policy routing (classified text pinned to self-hosted), fallback, cold-start policy per client or tag, token quotas (429 + `Retry-After`), cost per request, self-hosted demand for KEDA (`/scaling`), Prometheus metrics (OTel in Phase 6) |
| `gateway/app/classification.py` | Phase 7 (ADR 0017): classification labels fail closed: normalized or refused (422), never ignored; markings in the text pin the request; invisible Unicode tag characters refused. Found by the red-team: 15 of 29 ways to mislabel TS text reached the API before it |
| `gateway/app/tracing.py` | OpenTelemetry, off unless an OTLP endpoint is set: a span per backend attempt under the request, continuing a caller's trace; no request text on spans |
| `gateway/app/providers/` | One adapter per backend behind a common interface: `openai_compat.py` (vLLM or llama.cpp) and `anthropic.py` |
| `gateway/tests/` | Router, API, provider, demand, cold-start, policy and quota tests with mocked backends; the Redis store also against a real `redis-server` (119 tests) |
| `evals/golden/` | Golden sets sampled with a fixed seed from public, licensed data: SQuAD 2.0 (RAG groundedness), XSTest (refusal correctness), deepset/prompt-injections (injection screening); `SOURCES.json` records each source and checksum, `build_golden.py` rebuilds them |
| `evals/scorers/` | Deterministic scorers: answer string plus the right citation, or "not covered" when the passages don't hold it; refusal phrases; the production screener's own verdict parser (ADR 0005: no judge model yet) |
| `evals/run.py`, `evals/gate.py` | Score any target (CPU Qwen, Claude, vLLM) through the gateway's provider code; compare with the base branch's baselines and fail on a drop beyond `evals/gate.json`'s tolerance |
| `evals/baselines/` | Accepted scores per target, with the prompt and golden-set hashes they were measured on |
| `prompts/` | The prompts the gate measures: the RAG client's and the injection screener's (verbatim copies), and the platform's assistant prompt; a change here runs the eval gate |
| `loadtest/` | `load.py` (staged closed-loop load, one CSV row per request), `watch.sh` (10-second recorder of demand, replicas, GPU nodes, CPU), `report.py` (scaling timeline, per-minute user view, CPU vs demand, scale-down stages), `policy_demo.py` and `fault_report.py` (Phase 4) |
| `local/` | `kind-up.sh`, `kind-down.sh`, `smoke-test.sh`: the Phase 0 request path on a laptop, no GPU, no AWS bill |
| `scripts/` | `up.sh` / `down.sh` (whole environment), `destroy-demo.sh` (staged destroy: cluster, leaked CNI interfaces, network), `k8s-platform.sh up/down` (Karpenter, device plugin, NodePool; removes GPU nodes before destroy), `vllm-smoke.sh` (Phase 2 gate), `deploy-gateway.sh` (gateway on EKS, `--policy fallback|wait`), `phase3-run.sh` (Phase 3 gate), `phase4-policy.sh` / `phase4-fault.sh` / `phase4-capacity.sh` / `phase4-clients.sh` (Phase 4 gate), `pin-model.sh`, `nat-bytes.sh` (what went through the NAT gateway, from CloudWatch), `mirror_model.py` (used by the mirror workflow), `eval-vllm.sh` (the golden sets on the production 7B in a GPU session), `observability.sh up|grafana|backfill|down` (Phase 6 stack), `eval_history.py` (every accepted baseline as OpenMetrics, for the eval panel), `phase6-load.sh` / `phase6-trace.sh` / `phase6-alert.sh` (Phase 6 gate), `trace_tree.py` (a Tempo trace as a span tree), `phase7-redteam.sh` (the red-team through the gateway and the fallback-cap flood, no GPU), `cost-report.sh` / `cost_report.py` (the break-even, and the bill from Cost Explorer), `whats-running.sh` (anything left billing: instances in any state, every disk and public IP; `--all-regions`) |
| `.github/workflows/` | `test.yml` (gateway tests + image build; Phase 6 alert tests and dashboard query checks); `terraform.yml` (plan on PR, manual apply/destroy); `mirror.yml` (manual: the vLLM image and pinned weights into ECR and S3, from GitHub's side); `eval-gate.yml` (golden sets on Qwen2.5-1.5B CPU and Claude per PR, score table on the PR, fails on a regression); `deploy.yml` in a later phase |
| `docs/` | Build plan, architecture, ADRs, incidents, evidence (screenshots, raw outputs) |

## Verified results

> Nothing below is filled in until it has actually happened. Paste real
> output, not expected output. If a number is from a single run, say so.

Phase 0, local (kind on an Apple Silicon Mac, 2026-11-19). Full output:
[`docs/evidence/phase-0.md`](docs/evidence/phase-0.md).

```
POST /v1/chat (local Qwen2.5-0.5B, CPU) → 200, x-served-by: self_hosted, 0.25s
POST /v1/chat (model scaled to zero)    → 200, x-served-by: anthropic,
                                           x-fallback-reason: connect_timeout, 3.08s
                                           (was ~30s then HTTP 400 before incidents #2, #3)
gateway_fallbacks_total{reason="connect_timeout"} → 1
```

Phase 1, AWS foundation (us-east-1, 2026-11-23). Full output:
[`docs/evidence/phase-1.md`](docs/evidence/phase-1.md).

```
PR plan (read-only OIDC role)          → Plan: 56 to add, posted as a PR comment
terraform apply (manual, aws-demo env) → Apply complete! Resources: 56 added (17 min run)
kubectl get nodes (from CI and Mac)    → 2 × Ready, v1.37.1, private subnets, one per AZ
terraform destroy + make running       → Verified: nothing billable by the hour
AWS access keys stored in GitHub       → none (two role ARNs, as secrets)
Cost of the phase                      → ~$0.30 estimated (77 cluster-minutes); network charges that day $0.16 (Cost Explorer)
```

Phase 2, self-hosted model on a GPU (us-east-1, 2026-11-24). Full output:
[`docs/evidence/phase-2.md`](docs/evidence/phase-2.md).

```
Zero GPU nodes → vLLM answering        → 7m21s cold start (node Ready in 48s, image pull 2m49s)
GPU node                               → g6.xlarge, NVIDIA L4, driver 580.178.04, On-Demand (no Spot capacity)
Qwen2.5-7B-Instruct bf16, single stream → 17.6 tokens/s (~88% of the L4's memory-bandwidth ceiling)
4 concurrent requests                  → 69.0 tokens/s aggregate (3.9×)
Scale vLLM to zero                     → GPU node removed by Karpenter after 9m21s
Cost of the phase                      → ~$2 estimated; network charges alone were $2.79 (48 GB through the NAT: incident #14)
```

Phase 3, autoscaling on demand, not CPU (us-east-1, 2026-11-26). Full output:
[`docs/evidence/phase-3.md`](docs/evidence/phase-3.md).

```
KEDA on gateway demand, 0 → 1 → 2 → 0  → first self-hosted answer 445 s after the first request
Users during the cold start (fallback)  → all answered by Claude, ~1.1 s median (499 requests)
Cold start with the wait policy         → first user waited 403 s, 0 Claude requests, 0 errors
vLLM CPU, idle vs 8 concurrent clients  → ~14m vs mean 359m: not a usable scaling signal
One L4 replica, 4 → 8 clients           → p50 7.5 s → 7.6 s (target of 4/replica is too low)
Last request → no GPU                   → 22 m 11 s = 2 m window + 10 m cooldown + 2 m Karpenter + 7–8 m EC2 terminating the GPU
Cost of the phase                       → ~$2.40 estimated; network charges alone were $3.95 (70 GB through the NAT: incident #14)
```

Phase 4, the gateway as a platform (us-east-1, 2026-12-04). Full output:
[`docs/evidence/phase-4.md`](docs/evidence/phase-4.md).

```
vLLM pod deleted mid-load              → 0 client-visible errors; 212 of 736 answered by Claude, all during the 4-min outage
classification:TS during that outage   → 0 sent to Claude; waited for the replacement (longest 231 s)
TS asking for Claude / TS too big      → 403 / 413, by policy, before any backend is called
quota-demo, 10 concurrent requests     → 7 × 200, 3 × 429 with Retry-After; shared across gateway replicas in Valkey
One L4, 1 → 96 concurrent requests     → 18.5 → 1,073 output tokens/s, p50 7.3 s → 11.5 s, no knee, 0 errors
KEDA target per replica                → 4 → 24 (p95 within 20% of a single request)
Cost per M output tokens, self-hosted  → $12.09 at 1 client, $0.63 at 24, $0.21 at 96 (Claude Haiku: $0.50)
RAG /ask with a TS chunk in context    → pinned to self-hosted, grounded answer citing both passages
Injection screener on Qwen2.5-7B       → 3/3 hand-written cases right under U and TS (not yet a measurement)
Cost of the phase                      → $18.00 actual (Cost Explorer) vs ~$2.90 estimated: $14.05 of it data through the NAT and across zones
```

**What Phases 1–4 actually cost: $28.18, against $7.60 estimated.** 71% was
data movement: every vLLM cold start pulled the model and the image through
the NAT gateway, often across zones as well. Incident #14 has the breakdown,
ADR 0015 the fix (S3 endpoint, weights in S3, image in ECR, node-disk cache).

```
Fix verified (2026-12-05)              → cold start + restart: 0.39 GB through the NAT (was 48–211 GB per GPU session)
"EC2 - Other" for the day              → $0.11 (Phase 4's: $14.38)
Model weights, S3 → node               → 15 GB in 73 s; a restart on the same node copies nothing (1 s)
Cold start from zero                   → 478 s: no faster; the 10 GB image pull (3 min) is now the longest step
```

Phase 5, the eval gate (GitHub Actions, 2026-12-06). Full output:
[`docs/evidence/phase-5.md`](docs/evidence/phase-5.md).

```
Citation instruction removed (PR #11)  → blocked: citation accuracy 1.000 → 0.643 (Claude), 0.286 → 0.000 (Qwen 1.5B)
Answer-then-cite prompt (PR #12)       → passed; Qwen 1.5B RAG score 0.025 → 0.250, Claude unchanged within noise
Unchanged prompts, CPU target          → identical scores in all 6 runs
Unchanged prompts, Claude              → RAG score 0.800–0.875 over 4 runs: tolerance set to 0.10
Claude fallback, first scored run      → 77 of 180 answers empty: thinking used max_tokens (incident #15, fixed)
Cost per PR                            → ~2¢ of Claude, ~10 minutes
```

Phase 6, observability (us-east-1, 2026-12-08). Full output:
[`docs/evidence/phase-6.md`](docs/evidence/phase-6.md).

```
48 clients, 2 GPUs (KEDA scaled 1 → 2)  → p50 4.75 s, p95 4.95 s, 885 tokens/s; time to first token p50 ~120 ms; KV cache < 8%
One /ask, RAG client → gateway → vLLM   → one trace, 6 spans, 2 services, 550 ms (325 ms in vLLM)
vLLM pod deleted under load             → alert firing in 2 min, resolved 2.5 min after recovery; 0 client errors
Unplanned: replica scaled to 0 by a script → the alert caught it; 44 of 48 simultaneous fallbacks hit the
                                          Claude API's concurrency limit (502): the fallback has a ceiling (incident #17)
Qwen2.5-7B as injection screener        → catches 40% of attacks (80 public examples), 2.5% false alarms
```

Phase 7, red-team and teardown (us-east-1, 2026-12-10, no GPU). Full output:
[`docs/evidence/phase-7.md`](docs/evidence/phase-7.md).

```
Red-team, gateway routing (PyRIT, 29 cases) → main: 15 ways to get TS-marked text answered by the Claude API
                                              (misspelled, look-alike or missing labels); after ADR 0017: 0
Same 29 cases on EKS, real Claude API      → 0 breaches; API calls by the gateway's counters: 4 = the report's 4
48 clients all falling back for 3 min      → 949 answered, 0 errors (Phase 6, no cap: 44 x 502)
Break-even, one always-on L4 vs Haiku      → 284,047 chat requests/day (39% of its measured peak)
AWS spend for the whole build              → $33.74 (two-thirds of it incident #14's NAT traffic)
terraform state list (envs/demo)           → 0
```

### Self-hosted vs API: the actual numbers

| Metric | Self-hosted (vLLM 0.34, Qwen2.5-7B-Instruct bf16, `g6.xlarge` / L4) | Claude API (Claude Haiku 5.5) |
|---|---|---|
| p50 latency, ≤128-token answer | 7.3 s alone; 8.6 s at 24 concurrent; 11.5 s at 96 | ~1.1 s (Phase 3, during cold starts) |
| p95 latency | 7.4 s alone; 8.7 s at 24 concurrent | not measured separately |
| Throughput, one GPU | 18.5 tokens/s per stream; 1,073 tokens/s total at 96 concurrent | per-account rate limits, not hardware |
| Cost per 1K output tokens | $0.0121 at 1 client, $0.00063 at 24, $0.00021 at 96 (On-Demand, busy GPU only) | $0.0005 |
| Cold start from zero | ~8 min (GPU node, image from ECR, weights from S3, load); ~2.5 min for a restart on the same node | n/a |
| Eval score (golden sets: RAG / refusal / injection) | 0.650 / 0.867 / 0.688 (injection: catches 40% of attacks) | 0.850 / 0.917 / 0.812 |

Self-hosting's cost depends on load: below ~30 concurrent requests per GPU
it costs more per token than Claude Haiku, and idle or cold-start GPU time
isn't in these numbers at all (ADR 0006). Its other reason, keeping
classified text in the cluster, holds at any load (ADR 0013).

Methodology and raw outputs: [`docs/evidence/`](docs/evidence/). The
break-even, from `scripts/cost-report.sh` (measured throughput, the
policy's prices; not estimated): one always-on L4 costs less than Claude
Haiku from **284,047 chat requests a day**, 39% of its measured peak, or
393,459 if the cluster exists only for it. For RAG-sized prompts the API
price per request is higher, so the break-even is lower (128,768/day), but
whether one GPU can serve that many long prompts wasn't measured. On cost
alone, then, a single GPU wins only when it's kept busy; the reason to
self-host at any load is keeping classified text in the cluster.

### What this actually cost to build

Cost Explorer, 2026-11-19 to 2026-12-10, this project's services only
(`scripts/cost-report.sh`; [Phase 7 evidence](docs/evidence/phase-7.md)):

| Item | Amount |
|---|---|
| GPU node hours: 7.4 h (g5.xlarge 2.6, g6.xlarge 2.6, g6.2xlarge 2.1, g5.2xlarge 0.1) | $6.70 |
| System nodes: t3.medium 21.8 h, t3.large 4.0 h | $1.24 |
| EKS control plane (~14 cluster-hours) | $1.41 |
| NAT, data transfer and EBS ("EC2 - Other"); $14.38 of it on one day, before incident #14's fix | $23.88 |
| ECR, S3, VPC (public IPv4) | $0.36 |
| Cost Explorer queries | $0.16 |
| **AWS total** | **$33.74** |
| Claude API: fallback, evals, red-team (December; November's not captured) | $0.22 |

Two-thirds of the AWS bill was one mistake: weights downloaded through the
NAT on every cold start, and crossing zones. After the fix (ADR 0015) a full
GPU session's networking cost about $0.20.

## Honestly, what it took to get here

<!-- One bullet per incident once they exist, linking to docs/incidents.md.
     Group them by category the way the throughline section does. -->
Nineteen incidents, documented in full in [`docs/incidents.md`](docs/incidents.md):

- Request models defined inside the FastAPI app factory were silently read
  as missing query parameters, because of postponed annotations. Caught by
  the test suite before anything was deployed.
- The first real fallback test failed with a 400: the Claude API now rejects
  `temperature` for the fallback model. Mocked tests couldn't see it. It also
  showed the gateway discarding the upstream error text and blaming the
  client for a gateway fault; both fixed.
- With the model gone, requests hung for the full 30-second timeout before
  failing over, because one timeout covered both "can't connect" and "still
  generating." Split into a 2-second connect timeout and a separate generation
  timeout.
- The first PR plan couldn't sign in to AWS: GitHub now issues immutable
  OIDC subjects (`repo:owner@id/repo@id:…`), and the trust policy expected
  the older name-based form. Found by comparing CloudTrail's rejected
  attempts with the role's trust policy; fixed by trusting the immutable
  form, which also blocks repo-name squatting.
- The first apply failed creating the SSO role's cluster access: I had
  stripped the role's IAM path, a rule for the old `aws-auth` ConfigMap that
  is wrong for access entries. My mocked tests asserted the same wrong rule,
  so they passed.
- The cost-check script said "nothing billable" while every AWS call behind
  it was failing on an expired SSO token. It now verifies credentials first,
  and a failed check can never read as "none."
- The first Phase 2 apply failed creating Karpenter's IAM policy: with this
  project's long resource names it exceeded IAM's 6,144-character limit for
  managed policies. Switched to an inline policy (10,240), the remedy the
  module itself documents.
- vLLM crash-looped at the end of startup: Kubernetes injects
  `<SERVICE>_PORT` variables, and the Service named `vllm` produced
  `VLLM_PORT`, one of vLLM's own settings. Fixed with
  `enableServiceLinks: false`; the smoke test now fails fast on a crash loop.
- A destroy failed after 35 minutes because one orphaned VPC CNI network
  interface still held a subnet and security group. Destroys are now staged:
  node group first, then leaked interfaces, then everything else. (The first
  version of the fix targeted the whole EKS module, which owns the security
  groups too, and failed the same way; 9b.)
- The first Phase 3 run never got a GPU: KEDA scaled vLLM correctly, but
  every launch hit empty capacity, Spot and On-Demand, with only one GPU
  family in two zones. The Claude fallback answered all 1,586 requests for
  those 18 minutes. Now four zones and two GPU families.
- The cost check said "nothing billable" for a year over another project's
  stopped instance and its attached disk: it looked for running instances
  and unattached volumes. It now lists every instance in any state, every
  disk and every public IP.
- A missing Claude key reached clients as their own 401: the gateway passed
  a backend's auth failure through as if the client's token were bad. Only
  statuses that describe the request pass through now.
- Four ways the Phase 4 scripts failed on their first real run (macOS bash
  3.2, the API server unable to reach pods on port 8000, a log tail, a
  Mac clock running fast), none of which changed a result.
- The NAT gateway cost four times the GPU: every cold start downloaded 15 GB
  of weights through it, across zones. Weights now come from S3 through a
  free gateway endpoint, images from ECR: $14.38 a day became $0.11.
- Claude Haiku 5.5 thinks by default, and thinking counts against
  `max_tokens`: 77 of 180 fallback answers came back empty. Fixed in the
  gateway, where clients would have hit it too.
- Handing vLLM back to KEDA with no demand scaled it to zero at once,
  under 48 clients. The new alert caught it.
- 48 clients falling back at once hit the Claude API's concurrency limit:
  44 × 502. Now a capped queue: 949 answered, 0 errors.
- A trace across the Mac and the cluster said 58 s for a 550 ms request: the
  Mac's clock was a minute fast.
- The platform's central promise, "classified text never reaches the API",
  held for the documented label and failed for 15 other spellings of it,
  found by red-teaming the gateway. Labels now fail closed (ADR 0017).

## Running it

```bash
# Local (no GPU, no AWS bill). Needs Docker Desktop, kind, kubectl, jq.
export ANTHROPIC_API_KEY=sk-ant-...   # optional: enables the fallback path
make test          # gateway unit tests
make local-up      # kind cluster + gateway + small CPU model
make smoke         # the Phase 0 gate: self-hosted answer, then fallback
make local-down

# AWS (costs ~$0.31/hour while up). First time: infra/terraform/README.md
export AWS_PROFILE=llm-platform
make up            # VPC + EKS + ECR in us-east-1
make down          # always; then lists anything still billing
make running       # double-check
```

## What I'd add next

<!-- Fill from real limitations found during the build, the same way
     incident #11 in log-anomaly-platform became a "next" item. -->
- **Serve a LoRA adapter for the self-hosted model.** The portfolio's
  fine-tuning pipeline trains a DistilBERT classifier, and vLLM can only
  serve adapters trained on the model it serves. A QLoRA run on
  Qwen2.5-7B (one L4 is enough) would make the gateway's second "model"
  real.
- **Deny by default for clients that handle classified data.** Today a TS
  chunk the client forgets to tag is routed like unclassified text (ADR
  0013); a client-level pin with an explicit opt-out per request would make
  the safe path the default.
- **Don't screen injections with the 7B alone.** It catches 40% of the
  public set (Phase 6's eval). Layer it, or route screening to a model that
  measures better, and gate it with the eval like any other prompt.
- **Port the improved RAG prompt to `enterprise-rag-platform`, and have the
  clients load prompts from here.** The gate measures copies; PR #12's
  prompt is better than the client's own, which the gate can't see.
- **A judge for claims the passages don't support.** The RAG scorer checks
  the answer string and the citation; an extra unsupported sentence passes.
  ADR 0005 has the plan: a judge scored against hand labels first.
- **Re-measure capacity with RAG-sized prompts.** Phase 4's curve used
  ~40-token prompts; real `/ask` prompts with four retrieved chunks are
  1,000+ tokens, which costs prefill time and KV-cache memory per request.
  KEDA's target of 24 is a guess at that headroom until it's measured.
- **Keep the GPU type in every measurement.** The NodePool allows L4 and
  A10G, which differ ~2× in decode speed; Phase 4's fault test ran on an
  A10G without anyone choosing it. Scripts now print it; reports should
  carry it as a column.
- ~~**Set the KEDA target from measured capacity, not a guess.**~~ Done in
  Phase 4: no knee up to 96 concurrent; target 4 → 24 on a latency budget.
- ~~**Cold-start policy per client, not per gateway.**~~ Done in Phase 4:
  per client or per tag in `policy.json`; classified text waits, everything
  else falls back.
- ~~**Measure what the caller waits, not just the backend that answered.**~~
  Done in Phase 3: `total_latency_ms` in every response and the
  `gateway_request_duration_seconds{served_by,fallback}` histogram.
