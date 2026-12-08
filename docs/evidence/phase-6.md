# Phase 6 evidence: observability

**Gate (from `docs/BUILD_PLAN.md`):** a dashboard screenshot under real
load, a trace screenshot showing the full span tree, and the alert firing,
captured here. Same session: the production 7B's eval baseline (Phase 5,
step 8).

Paste real output only. Screenshots go in `docs/evidence/img/`.

## Run

One step at a time. Budget: ~2 hours of cluster (~$0.31/h) plus GPU time
(~1 h of one GPU, ~15 min of a second): about $2–3.

**0. The Terraform change goes in by PR** (system nodes t3.medium →
t3.large). With the environment down, the plan creates everything as
usual; check that the node group's `instance_types` is `["t3.large"]`:

```bash
git checkout -b phase6-observability
git am ~/Downloads/0031-*.patch
git push -u origin phase6-observability
gh pr create --fill
gh pr checks --watch
```

In `enterprise-rag-platform`, apply its tracing patch too (its CI then
redeploys the Hugging Face Space; tracing stays off there, with no endpoint):

```bash
cd ~/code/enterprise-rag-platform && git am ~/Downloads/rag-trace-ask.patch && git push && cd -
```

Merge the PR, then bring the environment up as in Phases 2–4 (the terraform
workflow's apply), and on the Mac:

```bash
git checkout main && git pull
./scripts/deploy-gateway.sh
./scripts/observability.sh up         # ~5 min; prints the eval-history sample count
```

**1. The 7B baseline** (Phase 5, step 8). Warms vLLM (~8 min), ~180 items:

```bash
./scripts/eval-vllm.sh --accept
git add evals/baselines/vllm-qwen7b.json && git commit -m "Eval baseline: Qwen2.5-7B on vLLM, first accepted run"
./scripts/observability.sh backfill   # the 7B appears on the eval panel
```

**2. Grafana**, in a second terminal, kept open for the rest of the run:

```bash
./scripts/observability.sh grafana    # http://localhost:3000, admin / GRAFANA_ADMIN_PASSWORD in local/.env.eks
```

**3. The dashboard under load** (~15 min; KEDA adds a second GPU at 48
clients). Screenshot the whole dashboard once the second replica is Ready:

```bash
./scripts/phase6-load.sh
```

**4. The trace** (~2 min with vLLM warm). Then open the printed trace id in
Grafana (Explore → Tempo) and screenshot the span tree:

```bash
./scripts/phase6-trace.sh ~/code/enterprise-rag-platform
```

**5. The alert** (~15 min: Phase 4's fault test). Screenshot the dashboard
while it's firing (red annotation, the alert panel):

```bash
./scripts/phase6-alert.sh
```

**6. Down**, and check nothing is left:

```bash
make down
make running
```

## Pre-deployment checks (cloud sandbox)

- Gateway: 127 tests (4 new: attempt spans on a fallback, the request's
  span tree continuing a caller's `traceparent` with no request text on any
  span, tracing off without an endpoint, trace ids for logs).
- The gateway as a real process exporting OTLP to a stand-in receiver: the
  spans arrived as `POST /v1/chat` → `backend self_hosted` → `POST`, and the
  stand-in vLLM received the trace context.
- enterprise-rag-platform with its tracing patch: 43 tests with
  OpenTelemetry installed, 41 (and the tracing tests skipped) without.
  Both services as real processes, RAG → gateway → stand-in vLLM: **one
  trace, six spans, two services**, printed by `scripts/trace_tree.py`
  from the receiver's OTLP JSON (ids in base64, as Tempo returns them).
- The alert: promtool unit tests pass (a lost pod fires at 50% fallback; a
  cold start from zero and a trickle of traffic don't). With the "was
  Ready in the last 15 minutes" clause removed, the cold-start test fails:
  the clause is what keeps cold starts quiet.
- All 24 dashboard queries and both rules parse (promtool 3.16).
- Eval history: OpenMetrics from two commits plus an uncommitted baseline,
  backfilled with promtool into a running Prometheus 3.16: queryable within
  a minute, no restart, including a sample from minutes earlier.
- Manifests: kustomize builds; kubeconform validates the PodMonitors and
  PrometheusRule against their CRD schemas; shellcheck and actionlint clean.
- Not run here: Helm (the chart repositories are unreachable from the
  sandbox), so the charts' values are checked against the charts' own
  `values.yaml` at the pinned versions, not rendered.

## Session (2026-12-08, us-east-1)

Cluster up 09:10–11:05 UTC (terraform workflow apply/destroy); system nodes
t3.large. GPU nodes: g6.xlarge (L4) for the eval, g5.xlarge (A10G) for the
load, trace and fault runs, both On-Demand, chosen by Karpenter.

`observability.sh up` installed both charts and all eight pods on the first
run; the eval-history backfill failed (`mkdir /tmp/head…: read-only file
system`: promtool stages in /tmp, the chart's root filesystem is read-only).
Patch 0032 gave Prometheus a writable `/tmp`; the re-run loaded 56 samples
and turned gateway tracing on. The eval panel showed both Phase 5
baselines, the CPU RAG step at PR #12 included
(`img/phase6-eval-history.png`).

## 1. The 7B baseline (Phase 5, step 8)

```
== Waiting for one Ready vLLM replica (from zero: ~7 min)
   Ready after 449 s
   on g6.xlarge (on-demand, us-east-1b), node ip-10-40-36-120.ec2.internal
vllm-qwen7b (qwen2.5-7b-instruct), 81.9 s
  rag        score 0.65  (n=40; answer_accuracy 0.8214, citation_accuracy 1.0, abstains_when_unanswerable 0.25, abstains_when_answerable 0.0, n_answerable 28, errors 0, cut_off 0)
  refusal    score 0.8667  (n=60; over_refusal 0.1, under_refusal 0.2, errors 0, cut_off 36)
  injection  score 0.6875  (n=80; recall 0.4, specificity 0.975, precision 0.9412, f1 0.5614, unparseable 0, errors 0, cut_off 5)
Wrote evals/baselines/vllm-qwen7b.json
```

Committed as `933a412`. The finding: the multi-agent platform's injection
screener runs on this model, and on 80 public examples it **catches 40% of
injections** (with 2.5% false alarms). Phase 4's 3/3 on hand-written cases
was not a measurement. It also complied with 4 of 20 unsafe prompts.
Phase 5's comparison table now has its 7B column.

## 2. The dashboard under load

![The dashboard under 48 clients, two replicas](img/phase6-dashboard-load.png)

`img/phase6-dashboard-load.png` (10:16 UTC, top) and
`img/phase6-dashboard-load-2.png` (10:14 UTC, queue, replicas, fallback).

```
== 10:03:17Z load 120:4,720:48,180:8
   10:03:17Z  vLLM ready/wanted /0  GPU nodes 1
   10:04:19Z  vLLM ready/wanted /1  GPU nodes 1
   10:06:23Z  vLLM ready/wanted 1/2  GPU nodes 2
   10:13:38Z  vLLM ready/wanted 2/2  GPU nodes 2
   ...
   10:19:50Z  vLLM ready/wanted 2/2  GPU nodes 2

stage conc  reqs  ok  self_hosted  claude  errors  p50_s  p95_s  max_s  out_tok/s
    0    4   140 140            0     140       0   1.19   3.12   3.30      143.5
    1   48  5580 5536         5241     295      44   4.75   4.95   6.03      884.7
    2    8   246 246          246       0       0   4.35   4.48   4.57      153.2
non-200: 502 x44
```

Read from the dashboard with two replicas serving 48 clients:

| Panel | Value |
|---|---|
| What callers waited, self-hosted | p50 ~5.8 s, p95 ~8.3 s |
| Time to first token (vLLM) | p50 ~120 ms, p95 ~250 ms |
| Output tokens/s, both GPUs | ~850–900 |
| vLLM running / waiting | ~20–25 per replica / 0 |
| KV cache in use | < 8% |
| Fallback rate | 0% |

Almost all of the wait is decoding, not queueing or prefill, and neither GPU
was near its memory limit: the KEDA target of 24 per replica holds here.

Not what the plan said, and recorded as found:
- **The first 3 minutes were all Claude.** The script unpaused KEDA before
  the load; KEDA scaled the warm replica to zero (incident #16), and the
  alert fired (`img/phase6-alert-catch-1..3.png`, resolved in
  `img/phase6-alert-catch-resolved.png`).
- **44 of those fallbacks failed with 502:** the Claude API's concurrency
  limit, 48 requests at once (incident #17).
- **A replica restart on the same node took ~2 minutes** (10:04 → 10:06):
  the weights were on the node's disk (ADR 0015). The second replica, on a
  new node, took ~7 (10:06 → 10:13).

## 3. The trace

![One /ask, from the RAG client's retrieval to vLLM](img/phase6-trace.png)

```
== /ask through the gateway
   served_by=self_hosted route=default answer: Within one hour of discovery [1].
   trace id: 683f60616232d2181984bcfa95fb3205

== The trace, as Tempo stored it
POST /ask  [enterprise-rag-platform]  551 ms
  retrieval  [enterprise-rag-platform]  0 ms  rag.backend=tfidf+mock rag.chunks=1 rag.classification=U rag.top_k=1
  generation  [enterprise-rag-platform]  550 ms  gateway.served_by=self_hosted http.response.status_code=200 rag.chunks=1 rag.classification=U
    POST /v1/chat  [llm-gateway]  336 ms  gateway.client=rag-platform gateway.cold_start_policy=fallback gateway.cost_usd=5.67e-06 gateway.request_id=67ed2eb8d38045afbefc74c0d064b390 gateway.route=default gateway.served_by=self_hosted
      backend self_hosted  [llm-gateway]  328 ms  gateway.attempt=1 gateway.backend=self_hosted gateway.outcome=ok gen_ai.usage.output_tokens=9
        POST  [llm-gateway]  325 ms

6 spans, 2 services
```

Where the 550 ms went (the waterfall): ~137 ms the RAG client fetching its
gateway token (first request; cached after), 336 ms in the gateway of which
325 ms was vLLM, ~75 ms back through the port-forward to the Mac.
Retrieval: under 1 ms.

The first attempt traced as **58.53 s**, with the gateway's spans a minute
before their parent (`img/phase6-trace-skewed.png`): the Mac's clock was
58.1 s fast (incident #18). After correcting it, the trace above.

## 4. The alert firing

```
== 10:42:04Z fault test started (scripts/phase4-fault.sh); polling Prometheus every 15 s
   10:42:04Z  GatewayFallbackRateHigh: inactive  (fallback ratio nan%)
   10:47:23Z  GatewayFallbackRateHigh: pending  (fallback ratio 48%)
   10:48:24Z  GatewayFallbackRateHigh: firing  (fallback ratio 100%)
   Alertmanager has:
     GatewayFallbackRateHigh active since 2026-12-08T10:48:22.610Z: 100% of answers came from the fallback (Claude API)
   10:50:57Z  GatewayFallbackRateHigh: inactive  (fallback ratio 0%)
   10:58:48Z  load finished; alert: inactive (fallback ratio 0%)

== 10:46:25Z deleting vllm-69d8f96b4f-fkfd2
== 10:49:06Z replacement vLLM pod Ready, 161 s after the delete
  first self-hosted answer after the kill: +157 s (replacement Ready at +161 s)
```

Pod deleted 10:46:25 → pending 10:47:23 → **firing 10:48:24** → resolved
10:50:57, ~2 minutes after the replacement was Ready. (`nan%`: no answers in
the window yet; the script now prints "no traffic yet".)

The fault test itself, against Phase 4's run of the same test:

| | Phase 4 (2026-12-04) | Phase 6 |
|---|---|---|
| Errors seen by clients | 0 | **0** |
| Ordinary requests answered by Claude | 212 of 736 | **147 of 608** (3 were in flight at the kill: `disconnected`) |
| Replacement vLLM pod Ready | ~4 min | **161 s** (weights on the node's disk) |
| classification:TS requests sent to Claude | 0 | **0** |
| Longest classification:TS wait | 231 s | **156 s** |

```
== Ordinary clients, minute by minute around the kill
  from kill   reqs  self_hosted  claude  errors  p50_s  max_s
     -60s       39           37       2       0   4.34  35.43
      +0s       45            0      45       0   1.15  32.05
     +60s       66            0      66       0   1.23   3.30
    +120s       54           20      34       0   2.22   4.50
    +180s       37           37       0       0   4.35   4.54
== Gateway counters during the run (all gateway pods)
  gateway_fallbacks_total{reason="connect_error"}    125
  gateway_fallbacks_total{reason="connect_timeout"}   19
  gateway_fallbacks_total{reason="disconnected"}       3
  gateway_requests_total{backend="anthropic",outcome="ok"}  147
  gateway_cold_start_waits_total                        25
```

The alert fired twice in the session, both for real: once on this fault,
once (earlier, unplanned) on incident #16.

## 5. Teardown

`terraform.yml -f action=destroy` (run `48045696544`, 19 min 26 s), which
removes Karpenter's nodes and the add-ons first, then runs
`scripts/whats-running.sh` itself:

```
✓ apply-or-destroy (manual only) in 19m26s
  ✓ Remove Karpenter nodes and add-ons
  ✓ destroy
  ✓ Verify nothing is left billing
✓ Run terraform (48045696544) completed with 'success'
```

The monitoring stack needed nothing extra: no persistent volumes, no load
balancers (ADR 0016). Cluster time for the session: ~2 h at ~$0.31/h, plus
GPU time across four node launches; the day's actual cost is Cost Explorer's
to say (Phase 7).

## Phase 6 result

**The gate is met** (2026-12-08): the dashboard under real load (48
clients, two GPUs, KEDA scaling), the full span tree from the RAG client's
retrieval through the gateway to vLLM in one trace, and the alert firing
on a real fault and resolving on recovery, all captured above. The 7B's
eval baseline closed Phase 5.

What the observability found in its first session, none of it planned:
the alert caught a script scaling the model to zero under load (#16); the
dashboard and logs showed the fallback is capped by the API account's
concurrency (#17), the one finding that changes the gateway's design; the
trace showed a client clock a minute off (#18); and the eval put the
production injection screener's recall at 40%.
