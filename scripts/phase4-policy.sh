#!/usr/bin/env bash
# Phase 4 gate, policy half: classification routing, refusals, quota 429,
# and the cost and route counters it leaves behind.
#
#   ./scripts/phase4-policy.sh
#
# Needs one warm vLLM replica (warmed here if at zero, ~7 min); the
# requests themselves take under a minute.
# shellcheck source-path=SCRIPTDIR source=_phase4.sh
source "$(dirname "$0")/_phase4.sh"

preflight
vllm_warm
trap 'stop_port_forward; vllm_release' EXIT
port_forward

metrics_snapshot "$RUN-metrics-before.txt"
SINCE=$(date -u +%Y-%m-%dT%H:%M:%SZ)
"$PY" "$ROOT/loadtest/policy_demo.py" --url "$URL" | tee "$RUN-policy.txt"
status=${PIPESTATUS[0]}
metrics_snapshot "$RUN-metrics-after.txt"
{
  echo
  echo "== Gateway counters during the run (all gateway pods)"
  metrics_delta "$RUN-metrics-before.txt" "$RUN-metrics-after.txt"
  echo
  echo "== Gateway log lines for these requests"
  # --tail=-1: with a label selector kubectl logs keeps only 10 lines per pod.
  kubectl -n "$NS" logs -l app=gateway --since-time="$SINCE" --tail=-1 --prefix \
    | grep -E 'client=(rag-platform|quota-demo)' | tail -20 | cut -c1-260
} | tee -a "$RUN-policy.txt"
echo
echo "File: $RUN-policy.txt"
exit "$status"
