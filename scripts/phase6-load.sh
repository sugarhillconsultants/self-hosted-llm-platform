#!/usr/bin/env bash
# Phase 6 gate, part 1: the dashboard under real load, KEDA in charge.
#
#   ./scripts/phase6-load.sh
#
# Warms one vLLM replica, hands it back to KEDA, then runs ~15 minutes of
# load: 4 clients, then 48 (demand 48 at KEDA's target of 24 per replica
# asks for a second replica, so a second GPU node cold-starts mid-run), then
# 8. Open Grafana while it runs (./scripts/observability.sh grafana, in
# another terminal) and screenshot "LLM platform: fast, cheap, still good"
# during the 48-client stage, once the second replica is Ready.
# Cost: a second GPU for ~15 minutes, ~$0.25 on demand.
# shellcheck source-path=SCRIPTDIR source=_phase4.sh
source "$(dirname "$0")/_phase4.sh"
PROFILE="${PROFILE:-120:4,720:48,180:8}"

preflight
kubectl -n monitoring get svc kps-prometheus >/dev/null 2>&1 \
  || { echo "No Prometheus: ./scripts/observability.sh up first."; exit 1; }
vllm_warm
trap 'stop_port_forward; vllm_release' EXIT
port_forward

echo "== $(date -u +%H:%M:%SZ) load $PROFILE (Grafana: ./scripts/observability.sh grafana)"
"$PY" "$ROOT/loadtest/load.py" --profile "$PROFILE" --url "$URL" --out "$RUN-phase6-load.csv" \
  > "$RUN-phase6-load.txt" &
LOAD=$!
# From here KEDA decides the replica count, but only once it can see the
# load: unpausing first scaled the warm replica to zero (incident #16).
vllm_handover_when_busy
while kill -0 "$LOAD" 2>/dev/null; do
  printf '   %s  vLLM ready/wanted %s/%s  GPU nodes %s\n' "$(date -u +%H:%M:%SZ)" \
    "$(kubectl -n "$NS" get deploy vllm -o jsonpath='{.status.readyReplicas}' 2>/dev/null || echo 0)" \
    "$(kubectl -n "$NS" get deploy vllm -o jsonpath='{.spec.replicas}' 2>/dev/null)" \
    "$(kubectl get nodes -l node-role=gpu --no-headers 2>/dev/null | wc -l | tr -d ' ')"
  sleep 60
done
wait "$LOAD"
cat "$RUN-phase6-load.txt" | tee "$RUN-phase6-load-report.txt"
echo "Files: $RUN-phase6-load.{csv,txt}. KEDA scales vLLM to zero ~10 min after the load stops."
