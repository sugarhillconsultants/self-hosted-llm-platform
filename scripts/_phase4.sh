# Shared by the Phase 4 run scripts. Sourced, not run.
# shellcheck shell=bash
set -uo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
NS=llm
PY=${PYTHON:-python}
URL=http://localhost:18080
# shellcheck disable=SC2034  # used by the scripts that source this
RUN="$ROOT/loadtest/results/$(date -u +%Y%m%dT%H%M%SZ)"
# shellcheck source-path=SCRIPTDIR source=_vllm.sh
source "$ROOT/scripts/_vllm.sh"
mkdir -p "$ROOT/loadtest/results"

preflight() {
  for tool in kubectl jq curl "$PY"; do command -v "$tool" >/dev/null || { echo "missing: $tool"; exit 1; }; done
  "$PY" -c 'import httpx' 2>/dev/null || { echo "Python needs httpx: source .venv/bin/activate"; exit 1; }
  kubectl -n "$NS" rollout status deploy/gateway --timeout=10s >/dev/null 2>&1 \
    || { echo "Gateway not running: ./scripts/deploy-gateway.sh"; exit 1; }
  kubectl -n "$NS" get configmap -o name | grep -q gateway-policy \
    || { echo "No gateway-policy ConfigMap: redeploy with ./scripts/deploy-gateway.sh (Phase 4 gateway)"; exit 1; }
}

# One warm vLLM replica that KEDA leaves alone: the ScaledObject is paused at 1
# (autoscaling.keda.sh/paused-replicas), so a test can't be undone by a
# scale-down, and a deleted pod is replaced by the Deployment, not by KEDA.
vllm_warm() {
  apply_vllm "$ROOT/k8s/overlays/vllm-autoscaled" || exit 1
  kubectl -n "$NS" annotate scaledobject vllm autoscaling.keda.sh/paused-replicas=1 --overwrite >/dev/null
  echo "== Waiting for one Ready vLLM replica (from zero: ~7 min)"
  local t0=$SECONDS
  until [[ "$(kubectl -n "$NS" get deploy vllm -o jsonpath='{.status.readyReplicas}' 2>/dev/null)" == "1" ]]; do
    (( SECONDS - t0 > 1500 )) && { echo "vLLM not Ready after 25 min"; kubectl -n "$NS" get pods -l app=vllm; exit 1; }
    sleep 10
  done
  echo "   Ready after $((SECONDS - t0)) s"
  # Which GPU this run measured: the NodePool allows g6 (L4) and g5 (A10G),
  # and they differ ~2x in decode speed. Phase 4's capacity runs didn't
  # record it; the fault run happened to (g5.xlarge).
  local node
  node=$(kubectl -n "$NS" get pods -l app=vllm -o jsonpath='{.items[0].spec.nodeName}')
  kubectl get node "$node" --no-headers \
    -o custom-columns='T:.metadata.labels.node\.kubernetes\.io/instance-type,C:.metadata.labels.karpenter\.sh/capacity-type,Z:.metadata.labels.topology\.kubernetes\.io/zone' \
    | awk -v n="$node" '{print "   on " $1 " (" $2 ", " $3 "), node " n}'
}

# Log lines since a point measured by the CLUSTER's clock. --since-time with
# a timestamp from this machine's clock silently dropped every line when the
# Mac ran ~40 s ahead of the nodes (Phase 4 clients run).
mark_logs() { LOG_MARK=$SECONDS; }
logs_since_mark() {
  kubectl -n "$NS" logs -l app=gateway --since="$(( SECONDS - LOG_MARK + 30 ))s" --tail=-1 --prefix
}

# Hand vLLM back to KEDA. KEDA's cooldown counts from the last time it SAW
# demand: if no request went through the gateway while vLLM was paused (an
# eval talks to vLLM directly; a trace sends one request), KEDA scales it to
# zero within one poll, not after 10 minutes (incident #16). KEEP_WARM=1
# leaves it paused at one replica, for a next step that needs it warm; it
# then keeps billing until a later run, or you, unpause it:
#   kubectl -n llm annotate scaledobject vllm autoscaling.keda.sh/paused-replicas-
vllm_release() {
  if [[ "${KEEP_WARM:-}" == 1 ]]; then
    echo "KEEP_WARM=1: vLLM stays at one replica, still billing. Unpause when done:"
    echo "  kubectl -n $NS annotate scaledobject vllm autoscaling.keda.sh/paused-replicas-"
    return
  fi
  kubectl -n "$NS" annotate scaledobject vllm autoscaling.keda.sh/paused-replicas- >/dev/null 2>&1 || true
  echo "KEDA unpaused: with demand in the last few minutes vLLM stays ~10 min; with none it goes to zero now."
}

# Unpause only once the gateway reports demand (its /scaling endpoint, which
# KEDA reads), so KEDA's first look sees traffic and keeps the warm replica
# (incident #16: unpaused before the load, it scaled to zero and 48 clients
# fell back to Claude). Needs the gateway port-forward.
vllm_handover_when_busy() {
  local t0=$SECONDS d
  until d=$(curl -sf "$URL/scaling" | jq -r '.self_hosted_demand // 0' 2>/dev/null) && [[ "${d%.*}" -gt 0 ]]; do
    (( SECONDS - t0 > 120 )) && { echo "   no demand seen in 2 min; unpausing anyway"; break; }
    sleep 2
  done
  # KEDA polls every 15 s: let it see the demand before it may act on it.
  sleep 20
  vllm_release
}

port_forward() {
  ( while :; do kubectl -n "$NS" port-forward svc/gateway 18080:8000 >/dev/null 2>&1; sleep 1; done ) &
  PF=$!
  for _ in $(seq 1 30); do curl -sf "$URL/health" >/dev/null && return; sleep 1; done
  echo "port-forward to the gateway failed"; exit 1
}

stop_port_forward() { kill "${PF:-}" 2>/dev/null; pkill -P "${PF:-0}" 2>/dev/null || true; }

# Gateway counters summed over every gateway pod (each has its own /metrics;
# a port-forward reaches only one). Read from inside each pod with kubectl
# exec: the API server's pod proxy can't reach port 8000 on EKS (the control
# plane may only reach nodes on a few ports) and hung for minutes per pod.
metrics_snapshot() {
  local out=$1 pod
  : > "$out"
  for pod in $(kubectl -n "$NS" get pods -l app=gateway --field-selector=status.phase=Running \
                 -o jsonpath='{.items[*].metadata.name}'); do
    kubectl -n "$NS" exec "$pod" --request-timeout=20s -- python -c \
      "import urllib.request as u; print(u.urlopen('http://localhost:8000/metrics', timeout=5).read().decode())" \
      2>/dev/null \
      | grep -E '^gateway_(requests|fallbacks|cost_usd|quota_rejections|quota_store_errors|route_decisions|policy_denials|cold_start_waits|content_marking_pins|fallback_saturated)_total' >> "$out" \
      || echo "   (could not read counters from $pod)" >&2
  done
}

# Print the change in each counter between two snapshots, summed across pods.
metrics_delta() {
  awk 'NR==FNR { a[$1] += $2; next } { b[$1] += $2 }
       END { for (k in b) if (b[k] - a[k] != 0) printf "  %-90s %g\n", k, b[k] - a[k] }' "$1" "$2" | sort
}
