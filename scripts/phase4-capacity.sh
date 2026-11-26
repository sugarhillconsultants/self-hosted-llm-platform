#!/usr/bin/env bash
# Phase 4: what one vLLM replica (one L4) really sustains, to set KEDA's
# per-replica target from a measurement (Phase 3 used 4 and was too low).
#
#   ./scripts/phase4-capacity.sh [--profile 120:1,120:2,120:4,120:8,120:12,120:16,120:24]
#
# Closed loop, no think time, backend=self_hosted (no fallback, so saturation
# shows up as latency instead of being hidden by Claude). ~14 min of load,
# plus ~7 min to warm vLLM if it is at zero. Output per stage: p50/p95
# latency and output tokens/s. The knee is where tokens/s stops rising and
# p95 starts climbing; KEDA's target is the concurrency just below it.
# shellcheck source-path=SCRIPTDIR source=_phase4.sh
source "$(dirname "$0")/_phase4.sh"
PROFILE="120:1,120:2,120:4,120:8,120:12,120:16,120:24"
[[ "${1:-}" == "--profile" ]] && PROFILE="${2:?profile}"

preflight
vllm_warm
trap 'stop_port_forward; vllm_release' EXIT
port_forward

echo "== Capacity: $PROFILE (backend=self_hosted, think 0)"
"$PY" "$ROOT/loadtest/load.py" --profile "$PROFILE" --url "$URL" --backend self_hosted --think 0 \
  --max-tokens 128 --out "$RUN-capacity.csv" | tee "$RUN-capacity.txt"
kubectl -n "$NS" get pods -l app=vllm -o wide | tee -a "$RUN-capacity.txt"
echo
echo "Files: $RUN-capacity.{csv,txt}"
