# ADR 0016: Observability runs inside the demo cluster, and leaves with it

- **Status:** Accepted
- **Date:** 2026-12-08

## Context
Phase 6 needs one dashboard that answers "is it fast, is it cheap, is it
still good", traces from the RAG client through the gateway to the model,
and an alert that fires during a test. The cluster exists for a few hours
per session (ADR 0008) and is destroyed after; nothing may keep billing
once it's gone (incidents #11 and #14 were both things that did).

## Options considered
- **Amazon Managed Prometheus + Amazon Managed Grafana + X-Ray.** No pods to
  run, history outlives the cluster. But Managed Grafana bills per user per
  month whether or not a cluster exists, the workspaces are long-lived
  resources outside the session, and the collector still runs in the
  cluster. More to tear down, more to forget.
- **Grafana Cloud (free tier).** Off-cluster history at no cost, but an
  external account, an API key in the cluster, and the portfolio's numbers
  in a third party's tenant.
- **In the cluster, per session:** kube-prometheus-stack (Prometheus,
  Alertmanager, Grafana, kube-state-metrics) and Tempo, no persistent
  volumes, no load balancers.

## Decision
In the cluster, per session (`scripts/observability.sh`, `k8s/observability/`).

- **Nothing outlives the cluster.** Prometheus and Tempo use `emptyDir`, so
  there is no PVC, so no EBS volume to leak past `terraform destroy`.
  Grafana is reached by port-forward, so there is no load balancer either.
- **History that matters is rebuilt, not kept.** The one long-lived series,
  the eval score of every accepted baseline, already lives in git
  (`evals/baselines/`). `scripts/eval_history.py` turns each commit into a
  sample at that commit's time, and promtool writes them into Prometheus'
  storage when the stack starts (retention 3650 days, capped at 1.5 GB).
  Everything else is about this session's load and faults, which is what
  the evidence captures.
- **Two t3.large system nodes instead of two t3.medium** (+$0.08/hour while
  the cluster is up; ~$0.31/hour in all). Prometheus, Grafana, Tempo and the
  operator request ~1 GiB of memory beside Karpenter, KEDA, the gateway
  and Valkey, and t3.medium has ~3.3 GiB allocatable and 17 pods per node.
- **One alert, chosen to mean something:** `GatewayFallbackRateHigh`, more
  than 20% of answers from the Claude API for a minute, with real traffic,
  and only when a vLLM pod was Ready in the last 15 minutes. That last
  condition excludes cold starts from zero, when every request falls back
  by design (ADR 0004); a promtool unit test shows the alert would fire on
  every cold start without it. The default kube-prometheus-stack rules are
  off: on EKS they alert on control-plane components that can't be scraped.
- **Tracing is optional everywhere.** The gateway exports OTLP only when
  `OTEL_EXPORTER_OTLP_ENDPOINT` is set (deploy-gateway.sh sets it when Tempo
  is installed); the RAG client's tracing is a no-op without the packages.
  Spans carry counts, labels and routing decisions, never prompt or answer
  text, the same rule as the metrics' labels.

## Consequences
- Each session pays ~1 GB of image pulls through the NAT for the stack
  (~$0.05), and the dashboard is empty until traffic arrives.
- No cross-session latency or cost history in Prometheus. The evidence
  files and `loadtest/results/` remain the record; the eval panel is the
  exception, by construction.
- The $ panels price the GPU from a dashboard variable (On-Demand for the
  chosen instance type), not from the bill: Spot nodes cost less than shown.
  Cost Explorer stays the source of truth (Phase 7).
- vLLM is scraped for its own metrics (time to first token, queue, KV
  cache) but doesn't emit spans: the gateway's HTTP span is the model call.
  vLLM's OpenTelemetry support needs packages its image doesn't carry; worth
  revisiting if the trace needs vLLM's queue and prefill as separate spans.
