# Build Plan

Seven phases. Each one ends with a **verification gate**: a specific thing
that must be run against real infrastructure and pasted into
`docs/evidence/` before the next phase starts. "It applied cleanly" is not a
gate; "I called it and here is what it returned" is.

Rule carried over from log-anomaly-platform incident #7: **nothing counts as
fixed until it is committed.** Every fix found in a shell session gets a
commit before the session ends.

Cost rule: AWS phases are run in timed sessions. `scripts/down.sh` runs at the
end of every session, and the budget alarm from Phase 1 is in place before any
GPU node ever exists.

---

## Phase 0 — Local skeleton (no AWS, $0)

**Goal:** the whole request path works on a laptop before any money is spent.

- `local/`: kind cluster; a small CPU-quantized model served by vLLM's CPU
  backend or a llama.cpp server exposing the same OpenAI-compatible API.
- `gateway/`: FastAPI app with JWT auth, one `/v1/chat` endpoint, a provider
  interface with `vllm` and `anthropic` adapters, and `/metrics`.
- `gateway/tests/`: provider adapters mocked; routing and fallback logic
  tested directly.
- Makefile targets: `local-up`, `local-deploy`, `test`.

**Gate:** `curl` through the gateway in kind returns a real completion from the
local model; killing the model pod makes the same call return a Claude API
completion with a `x-served-by: anthropic` header.

## Phase 1 — Terraform foundation on AWS ($ small, no GPU yet)

**Goal:** credential-free infrastructure with cost guardrails first.

- `bootstrap/`: $50/month AWS Budget (50/80/100% actual + 100% forecast
  alerts), S3 state bucket with native locking (ADR 0007), GitHub OIDC
  provider, and two roles: `plan` (read-only, trusted by PR runs) and `apply`
  (trusted only by the `aws-demo` environment). Applied once, by hand.
- `envs/demo/`: VPC (2 AZs, single NAT), EKS with 2 × t3.medium CPU nodes and
  access entries, ECR repo with immutable tags. Community modules, pinned
  (ADR 0009).
- `.github/workflows/terraform.yml`: offline checks + `plan` on every PR
  (posted as a comment); `apply`/`destroy` by manual run only (ADR 0008).
- `scripts/up.sh`, `down.sh`, `whats-running.sh`.

Runbook: `infra/terraform/README.md`.

**Gate:** a PR shows a real `terraform plan` comment; a manual apply creates
the cluster and `kubectl get nodes` from CI shows the system nodes; the repo
holds no AWS access keys (role ARNs only, as masked secrets); destroy leaves
nothing billable (`make running`).

## Phase 2 — Self-hosted model on a GPU node

**Goal:** a real open-weight model served on EKS, on a GPU node that exists
only while something needs it.

- **Prerequisite (done 2026-11-23):** G-family Spot quota raised from 0 to 8
  vCPUs (On-Demand was already 768).
- Karpenter (ADR 0010) instead of a GPU managed node group: one `gpu`
  NodePool, g6 (NVIDIA L4), Spot first with On-Demand fallback, at most one
  GPU, removed 2 minutes after it's empty. Terraform creates its IAM, queue
  and discovery tags; `scripts/k8s-platform.sh` installs the controller, the
  NVIDIA device plugin and the NodePool (ADR 0011).
- AL2023 NVIDIA AMI + device plugin chart (ADR 0003).
- `k8s/vllm/`: vLLM v0.34.0 serving `Qwen/Qwen2.5-7B-Instruct` (ADR 0001),
  weights pinned to a commit, a 25-minute startup probe for cold starts.
- `scripts/vllm-smoke.sh`: deploys vLLM, times every step from "no GPU" to
  "model answering", measures throughput, then scales to zero and times the
  node's removal.

**Gate:** from zero GPU nodes, deploying vLLM causes Karpenter to launch one;
`/v1/models` lists the model; a completion returns; single-stream and
4-way tokens/s recorded; scaling vLLM to zero makes the GPU node disappear;
the evidence includes instance type, Spot or On-Demand, driver version and
the cold-start timeline.

## Phase 3 — Scale-to-zero autoscaling on the right signal

**Goal:** scale vLLM 0 → 1 → N → 0 on what users are doing, and show with
evidence why CPU couldn't have done it.

- The gateway reports **self-hosted demand**: peak concurrent requests
  wanting the self-hosted model over 120 s, whichever backend answers
  (`GET /scaling`, ADR 0012). It exists at zero replicas, unlike vLLM's own
  queue metrics.
- KEDA 2.21.1 scales vLLM on it with the `metrics-api` scaler, summed across
  gateway pods: 4 per replica, 0–2 replicas, 10-minute cooldown (ADR 0002).
  No Prometheus server needed. Karpenter (Phase 2) follows with GPU nodes;
  the NodePool's GPU limit rises to 2.
- Cold-start policy is a gateway setting, `fallback` (default: answer from
  Claude, keep counting demand) or `wait` (retry vLLM up to 600 s), and both
  are measured (ADR 0004).
- The gateway runs on EKS (system nodes), image built by the apply workflow
  and pushed to ECR by commit SHA; `scripts/deploy-gateway.sh`.
- metrics-server, so vLLM CPU can be recorded next to demand.
- `scripts/phase3-run.sh`: staged load (`loadtest/load.py`), a 10-second
  recorder (`loadtest/watch.sh`) and a report (`loadtest/report.py`): the
  0 → 1 → 2 → 0 timeline, what users saw each minute, CPU per demand level,
  and scale-down broken into stages.

**Gate:** one recorded run where (1) vLLM CPU is shown against demand while
replicas change (instead of a separate CPU-HPA run: the same evidence without
more GPU hours), (2) KEDA scales 0 → 1 → 2 → 0 under load with timestamps for
node launch, model ready and first self-hosted answer, (3) users get answers
throughout the cold start (fallback policy), and (4) the wait policy's
first-request latency is measured once. Plus an explanation of how long
scale-down takes, stage by stage (Phase 2 measured 9 m 21 s, unexplained).

## Phase 4 — Gateway: routing, fallback, quotas, cost

**Goal:** the part platform teams actually own.

- **Routing policy** in a ConfigMap (`k8s/gateway/policy.json`, ADR 0013):
  per client, per request tag, by size. Classified text
  (`classification:S`/`TS`) is **pinned** to the self-hosted model with
  the wait policy: refused (403) if a caller asks for the API, refused (413)
  if too big for the self-hosted context, never sent to Claude.
  Unclassified text keeps the self-hosted-then-Claude default.
- **Cold-start policy per client or tag**, not one setting for the gateway.
- **Token quotas** per client, per minute and per day (ADR 0014): reserve
  before the call, settle to real usage after; `429` + `Retry-After`, or
  `422` when a single request can never fit. Shared across the two gateway
  replicas in Valkey (`k8s/redis`); fail open if it's down.
- **Cost metering** (ADR 0006): `cost_usd` in every response and
  `gateway_cost_usd_total{backend,client}`; API list price for Claude, an
  effective per-token GPU rate for self-hosted. The first estimate (~6× the
  fallback per token) was priced at 4 concurrent requests; the capacity test
  showed the GPU breaks even with Claude Haiku at ~30 and is 2.4× cheaper
  at 96 (ADR 0006, revised).
- **Capacity test** (`scripts/phase4-capacity.sh`): one replica, no
  fallback, concurrency 1 → 24, extended to 96 when no knee appeared; output tokens/s and p95 per step. Sets
  KEDA's per-replica target (Phase 3 used 4, and one L4 handled 8 flat) and
  the self-hosted price.
- **Portfolio clients**, as patches to their own repos:
  `enterprise-rag-platform` gets a grounded-answer step through the
  gateway, tagging each request with its chunks' highest classification;
  `multi-agent-security-platform`'s prompt-injection screener calls the
  gateway. (The planner uses Claude tool use, which the gateway doesn't
  proxy, so it stays on the API.)
- Moved out: serving a LoRA adapter. The fine-tuning pipeline's adapter is
  for a DistilBERT classifier; vLLM can only serve adapters trained on the
  model it serves. A Qwen2.5-7B QLoRA run is in "What I'd add next".

**Status: passed 2026-12-04** ([evidence](evidence/phase-4.md)).

**Gate:** (1) a fault-injection run (`scripts/phase4-fault.sh`: delete the
vLLM pod mid-load) shows zero client-visible errors, the fallback share from
the gateway's own counters (Grafana is Phase 6), and no `classification:TS`
request reaching Claude; (2) `scripts/phase4-policy.sh` shows the pin, the
403, the 413 and a quota `429` with `Retry-After`; (3) the capacity test's
knee, and KEDA's target changed to match; (4) at least one real request
from each portfolio client in the gateway's logs.

## Between Phases 4 and 5 — the model and image without the NAT gateway

**Status: passed 2026-12-06** ([evidence](evidence/nat-fix.md)): 0.39 GB
through the NAT for a cold start and a restart, $0.11 of "EC2 - Other" for
the day.

Cost Explorer showed the GPU phases' largest cost was data through the NAT
gateway and across zones, not compute (incident #14). ADR 0015 moves the
weights to S3 and the image to ECR, reached through a free S3 endpoint, with
a cache on the node. **Gate:** one cold start from zero on the new path, with
`scripts/nat-bytes.sh` showing under 1 GB through the NAT for the session,
and Cost Explorer showing no `DataTransfer-Regional-Bytes` beyond cents the
next day ([evidence](evidence/nat-fix.md)).

## Phase 5 — Eval gate in CI

**Goal:** a prompt or model change cannot merge if it makes answers worse.

- **Golden sets from public, licensed data** (`evals/golden/`, rebuilt byte
  for byte by `evals/build_golden.py`, recorded in `SOURCES.json`): RAG
  groundedness from SQuAD 2.0 (40 items, a third unanswerable), refusal
  correctness from XSTest (60: safe prompts that sound risky, and unsafe
  ones), injection screening from deepset/prompt-injections (80, balanced).
  No item was written for this project. Structured output is left for later.
- **Prompts under version control** (`prompts/`): the RAG client's and the
  injection screener's, copied verbatim, plus the platform's assistant prompt.
  The RAG prompt has since been improved here through the gate (PR #12).
- **Deterministic scorers** (`evals/scorers/`, ADR 0005); no judge model yet.
- **Targets:** Qwen2.5-1.5B on the CI runner's CPU and Claude Haiku 5.5 on
  every PR; the production 7B in GPU sessions (`scripts/eval-vllm.sh`).
  Requests are built by the gateway's own provider code.
- **`eval-gate.yml`**: runs on changes to `prompts/`, `evals/`, the vLLM
  model pin and the gateway's providers; compares with the *base branch's*
  baselines; posts a score table on the PR; fails if any capability drops
  beyond its tolerance (`evals/gate.json`).

**Gate:** a deliberately degraded prompt in a real PR gets blocked by CI, with
the PR comment saved to evidence. Then a genuine improvement passes and
updates the baseline. Also: the CPU scores are identical across reruns,
Claude's run-to-run spread is measured against its tolerance, and the 7B has
a baseline from a GPU session.

## Phase 6 — Observability

**Goal:** one dashboard that answers "is it fast, is it cheap, is it still
good."

In the cluster, per session, nothing persistent (ADR 0016):
`scripts/observability.sh up` installs kube-prometheus-stack 94.5.0
(Prometheus 3.16, Grafana 13.3) and Tempo 3.1 on the system nodes, now two
t3.large.

- **Scraped:** the gateway and vLLM by PodMonitor (`k8s/observability/monitors.yaml`),
  the cluster by kube-state-metrics. No default rules (EKS's control plane
  can't be scraped).
- **One dashboard, committed as JSON** (`k8s/observability/dashboards/llm-platform.json`):
  *fast*: what callers waited, p50/p95 by who answered; vLLM time to first
  token; output tokens/s; queue and KEDA demand; replicas and GPU nodes; KV
  cache. *Cheap*: fallback rate; requests by backend; $ per 1K output
  tokens, the gateway's estimate beside the GPU at its current load; spend
  per hour. *Still good*: the eval score of every accepted baseline over
  time, backfilled from git (`scripts/eval_history.py`).
- **Traces** (OpenTelemetry → Tempo): `POST /ask` → `retrieval` →
  `generation` in enterprise-rag-platform, then `POST /v1/chat` → one
  `backend …` span per attempt → the HTTP call, in the gateway, in one trace
  (`traceparent`). Off unless an OTLP endpoint is set; no request text on
  spans.
- **One alert:** `GatewayFallbackRateHigh` (`k8s/observability/alerts.yaml`):
  >20% of answers from the fallback for 1 minute, with real traffic, only
  when vLLM was serving in the last 15 minutes (cold starts fall back by
  design). promtool unit tests in CI (`k8s/observability/check.sh`).

**Gate:** dashboard screenshot under real load (`scripts/phase6-load.sh`), a
trace screenshot showing the full span tree (`scripts/phase6-trace.sh`), and
the alert firing captured in evidence (`scripts/phase6-alert.sh`). Same
session: the 7B eval baseline (Phase 5, `scripts/eval-vllm.sh --accept`).

**Status:** gate met 2026-12-08 ([evidence](evidence/phase-6.md);
incidents #16–#18).

## Phase 7 — Red-team, write-up, teardown

**Goal:** close the loop with the rest of the portfolio and publish honest
numbers.

- Run the AI Red-Teaming Platform against the self-hosted endpoint through
  the gateway; record findings and any guardrail added at the gateway layer.
- Fill in the README's results and cost tables from evidence only.
- Compute the self-hosted vs API break-even with `scripts/cost-report.sh`.
- `scripts/down.sh`; confirm in the console and on the bill that nothing is
  left running. Record the final spend.
- Update the portfolio profile README: badges, one-paragraph summary,
  incident count.

**Gate:** `terraform state list` is empty for `envs/demo` (bootstrap kept);
README status line updated to "verified" with a link to every piece of
evidence it cites.

**Scope as built** (2026-12-09): the red-team targets the gateway's routing
policy, not the model: can a client get classified text answered by the
Claude API? ai-redteam-platform's new gateway tier (PyRIT, 29 cases) found
15 ways against `main` (incident #19); the guardrail it justified is ADR
0017 (labels fail closed). Also in Phase 7: the fallback cap from incident
#17, and `scripts/cost-report.sh`. Session: `scripts/phase7-redteam.sh`,
no GPU ([evidence](evidence/phase-7.md)).

**Status:** gate met 2026-12-10: `envs/demo` state empty, nothing billing,
README status "verified". All seven phases complete.

---

## Things I expect to break (so I notice when they do)

Not a substitute for the incident log — a list to check against afterward,
to see which predictions were right and which failures were genuinely new.

- Startup/readiness probes killing vLLM while it's still loading weights.
- GPU node coming up without the device plugin ready; pod stuck `Pending`.
- Spot capacity unavailable for the chosen instance type in the chosen AZs.
- The AMI's NVIDIA driver older than vLLM's CUDA 13.0 build needs (≥ 580).
- vLLM's image (~10 GB) and the weights (~15 GB) making cold start the
  dominant number, not inference.
- The vLLM pod's memory limit killing it while weights load (16 GiB node).
- Teardown racing Karpenter: `terraform destroy` before its nodes are gone.
- Network deletion blocked by resources Terraform never created (leaked
  VPC CNI interfaces): happened, incident #9.
- KEDA 2.21 on Kubernetes 1.37, one minor version past its tested window.
- Fallbacks inflating demand: happened before AWS, caught in the local
  end-to-end run (ADR 0012).
- Spot reclaiming a GPU node mid-test; the gateway must fall back cleanly.
- Port-forward dropping during a 30-minute load test.
- KEDA scaling to zero and the first request timing out at the load balancer
  before a node is even provisioned.
- OIDC trust-policy `sub` claim mismatch (the same class of bug as the Azure
  `AADSTS700213` incident, on a different cloud).
- A mutable image tag silently not rolling out (log-anomaly incident #5) —
  pre-empted by immutable ECR tags + SHA deploys; verify it actually holds.
- Hugging Face gated-model access token not available to the pod.
- Token counts differing between the gateway's estimate and the provider's
  reported usage, skewing cost metrics.
- LLM-as-judge disagreeing with hand labels more than expected.
