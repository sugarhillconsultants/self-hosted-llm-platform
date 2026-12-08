#!/usr/bin/env bash
# Phase 6 gate, part 3: the fallback-rate alert fires during a real fault.
#
#   ./scripts/phase6-alert.sh
#
# Runs Phase 4's fault test (scripts/phase4-fault.sh: the vLLM pod is
# deleted 2 minutes into a 14-minute load; its replacement takes ~4-7
# minutes, during which ordinary clients are answered by Claude) and, beside
# it, asks Prometheus every 15 s for GatewayFallbackRateHigh and the fallback
# ratio. Prints each state change (pending, firing, resolved) with its time,
# then what Alertmanager received. The dashboard shows the same alert as a
# red annotation; screenshot it while it's firing.
# shellcheck source-path=SCRIPTDIR source=_phase4.sh
source "$(dirname "$0")/_phase4.sh"
OUT="$RUN-alert.txt"

kubectl -n monitoring get svc kps-prometheus >/dev/null 2>&1 \
  || { echo "No Prometheus: ./scripts/observability.sh up first."; exit 1; }
( while :; do kubectl -n monitoring port-forward svc/kps-prometheus 19090:9090 >/dev/null 2>&1; sleep 1; done ) &
PPF=$!
( while :; do kubectl -n monitoring port-forward svc/kps-alertmanager 19093:9093 >/dev/null 2>&1; sleep 1; done ) &
APF=$!
trap 'kill $PPF $APF $FAULT 2>/dev/null; pkill -P $PPF 2>/dev/null; pkill -P $APF 2>/dev/null' EXIT
for _ in $(seq 1 30); do curl -sf http://127.0.0.1:19090/-/ready >/dev/null && break; sleep 1; done

state() {
  curl -sf http://127.0.0.1:19090/api/v1/alerts \
    | jq -r '[.data.alerts[] | select(.labels.alertname=="GatewayFallbackRateHigh") | .state] | first // "inactive"'
}
ratio() {
  curl -sf --data-urlencode 'query=gateway:fallback_ratio:rate2m' http://127.0.0.1:19090/api/v1/query \
    | jq -r '.data.result[0].value[1] // "n/a"' \
    | awk '{ if ($1 == "n/a" || $1 == "NaN") print "no traffic yet"; else printf "%.0f%%", $1 * 100 }'
}

"$ROOT/scripts/phase4-fault.sh" > "$RUN-alert-fault.txt" 2>&1 &
FAULT=$!
{
  echo "== $(date -u +%H:%M:%SZ) fault test started (scripts/phase4-fault.sh); polling Prometheus every 15 s"
  last=""
  while kill -0 "$FAULT" 2>/dev/null; do
    s=$(state || echo "unreachable")
    if [[ "$s" != "$last" ]]; then
      echo "   $(date -u +%H:%M:%SZ)  GatewayFallbackRateHigh: $s  (fallback ratio $(ratio))"
      if [[ "$s" == firing ]]; then
        echo "   Alertmanager has:"
        curl -sf http://127.0.0.1:19093/api/v2/alerts \
          | jq -r '.[] | select(.labels.alertname=="GatewayFallbackRateHigh")
                   | "     \(.labels.alertname) \(.status.state) since \(.startsAt): \(.annotations.summary)"'
      fi
      last=$s
    fi
    sleep 15
  done
  echo "   $(date -u +%H:%M:%SZ)  load finished; alert: $(state) (fallback ratio $(ratio))"
  echo
  grep -E "deleting|replacement|Ready after" "$RUN-alert-fault.txt" || true
} | tee "$OUT"
echo
echo "Files: $OUT, $RUN-alert-fault.txt (and the fault test's own files)."
