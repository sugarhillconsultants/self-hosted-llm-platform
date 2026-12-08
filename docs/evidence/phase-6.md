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

## 1. The 7B baseline
```
<eval-vllm.sh output>
```

## 2. The dashboard under load
<screenshot: docs/evidence/img/phase6-dashboard-load.png>
```
<phase6-load.sh output>
```

## 3. The trace
<screenshot: docs/evidence/img/phase6-trace.png>
```
<phase6-trace.sh output: the span tree from Tempo>
```

## 4. The alert firing
<screenshot: docs/evidence/img/phase6-alert.png>
```
<phase6-alert.sh output: pending, firing, resolved, with times>
```

## Phase 6 result
<to be written>
