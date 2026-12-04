#!/usr/bin/env bash
# Phase 4 gate: delete the vLLM pod mid-load; no client may see an error.
#
#   ./scripts/phase4-fault.sh [--force]
#
# Two kinds of traffic at once, against one warm replica:
#   - 4 ordinary clients (fallback policy): during the outage they must be
#     answered by Claude, then move back to vLLM when the new pod is Ready.
#   - 1 client sending classification:TS (pinned to self-hosted, wait policy):
#     it must never reach Claude, and must not fail either: its requests wait
#     for the replacement pod (up to SELF_HOSTED_WAIT_S, 600 s).
# The pod is deleted 120 s in (graceful: SIGTERM, 30 s grace; --force: no
# grace, the harder case), and load runs 12 more minutes, past the
# replacement's ~7 min cold start. Gateway counters are snapshotted before
# and after, summed across gateway pods.
# Runs under macOS's bash 3.2: an empty array is "unbound" there under
# set -u, so it's expanded as ${A[@]+"${A[@]}"} (Linux bash 4.4+ doesn't care).
# shellcheck source-path=SCRIPTDIR source=_phase4.sh
source "$(dirname "$0")/_phase4.sh"
FORCE=()
[[ "${1:-}" == "--force" ]] && FORCE=(--grace-period=0 --force)
PROFILE="120:4,720:4"
PROFILE_TS="120:1,720:1"

preflight
vllm_warm
trap 'stop_port_forward; vllm_release' EXIT
port_forward

metrics_snapshot "$RUN-metrics-before.txt"
echo "== Load: 4 clients (fallback) + 1 classification:TS client (pinned, wait)"
"$PY" "$ROOT/loadtest/load.py" --profile "$PROFILE" --url "$URL" --out "$RUN-fault.csv" > "$RUN-fault.txt" &
LOAD=$!
"$PY" "$ROOT/loadtest/load.py" --profile "$PROFILE_TS" --url "$URL" --client rag-platform \
  --tags classification:TS --out "$RUN-fault-ts.csv" > "$RUN-fault-ts.txt" &
LOAD_TS=$!

sleep 120
OLD=$(kubectl -n "$NS" get pods -l app=vllm -o jsonpath='{.items[0].metadata.name}')
KILLED_AT=$(date -u +%s)
echo "== $(date -u +%H:%M:%SZ) deleting $OLD ${FORCE[*]+${FORCE[*]}}"
kubectl -n "$NS" delete pod "$OLD" --wait=false ${FORCE[@]+"${FORCE[@]}"}

READY_AT=""
while kill -0 "$LOAD" 2>/dev/null; do
  if [[ -z "$READY_AT" ]] && [[ "$(kubectl -n "$NS" get pods -l app=vllm \
       -o jsonpath='{range .items[*]}{.metadata.name} {.status.containerStatuses[0].ready}{"\n"}{end}' \
       | grep -v "^$OLD " | awk '$2=="true"' | wc -l)" -ge 1 ]]; then
    READY_AT=$(date -u +%s)
    echo "== $(date -u +%H:%M:%SZ) replacement vLLM pod Ready, $((READY_AT - KILLED_AT)) s after the delete"
  fi
  sleep 10
done
wait "$LOAD_TS"
metrics_snapshot "$RUN-metrics-after.txt"

{
  echo "== Fault injection: deleted $OLD at $(date -u -d "@$KILLED_AT" +%H:%M:%SZ 2>/dev/null || date -u -r "$KILLED_AT" +%H:%M:%SZ)${FORCE[*]+ (forced)}"
  if [[ -n "$READY_AT" ]]; then
    echo "   replacement Ready after: $((READY_AT - KILLED_AT)) s"
  else
    echo "   replacement Ready after: not within the run"
  fi
  # Same GPU node after the old pod's grace period, or a second node from
  # Karpenter (the NodePool allows 2 GPUs): record which.
  kubectl -n "$NS" get pods -l app=vllm -o wide --no-headers | awk '{print "   vLLM pod now: " $1 " on " $7}'
  kubectl get nodeclaims -l karpenter.sh/nodepool=gpu --no-headers 2>/dev/null | awk '{print "   GPU NodeClaim: " $1 " " $2 " " $4}'
  echo
  echo "== Ordinary clients (fallback policy)"
  cat "$RUN-fault.txt"
  echo
  echo "== classification:TS client (pinned to self-hosted, wait policy)"
  cat "$RUN-fault-ts.txt"
  echo
  "$PY" "$ROOT/loadtest/fault_report.py" "$KILLED_AT" "${READY_AT:-0}" "$RUN-fault.csv" "$RUN-fault-ts.csv"
  echo
  echo "== Gateway counters during the run (all gateway pods)"
  metrics_delta "$RUN-metrics-before.txt" "$RUN-metrics-after.txt"
} | tee "$RUN-fault-report.txt"
echo
echo "Files: $RUN-fault{,-ts}.csv, $RUN-fault-report.txt, $RUN-metrics-{before,after}.txt"
