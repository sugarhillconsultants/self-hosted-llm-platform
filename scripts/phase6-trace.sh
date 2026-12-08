#!/usr/bin/env bash
# Phase 6 gate, part 2: one trace from the RAG client's retrieval, through
# the gateway, to the model.
#
#   ./scripts/phase6-trace.sh ~/code/enterprise-rag-platform
#
# Starts the RAG service on this Mac (as phase4-clients.sh does) with
# OpenTelemetry on, exporting to Tempo through a port-forward; ingests one
# document, asks one question; reads the request's trace id from the
# gateway's log line and fetches that trace back from Tempo, printed as a
# span tree. Open the same trace id in Grafana (Explore > Tempo) for the
# screenshot. Needs a warm vLLM replica (~7 min from zero) and the RAG repo
# with its tracing patch (app/tracing.py).
# shellcheck source-path=SCRIPTDIR source=_phase4.sh
source "$(dirname "$0")/_phase4.sh"
RAG=${1:?usage: phase6-trace.sh <enterprise-rag-platform dir>}
RAG=$(cd "$RAG" && pwd)
[[ -f "$RAG/app/tracing.py" ]] || { echo "$RAG has no app/tracing.py: apply its tracing patch first"; exit 1; }
"$PY" -c 'import fastapi, jose, passlib, multipart, sklearn, numpy, opentelemetry.sdk, opentelemetry.exporter.otlp, opentelemetry.instrumentation.fastapi' 2>/dev/null || {
  echo "The RAG service needs its web deps and OpenTelemetry in this Python:"
  echo "  pip install 'fastapi[standard]==0.115.6' 'python-jose[cryptography]' 'passlib[bcrypt]' bcrypt==4.0.1 python-multipart scikit-learn numpy \\"
  echo "    opentelemetry-sdk==1.46.1 opentelemetry-exporter-otlp-proto-http==1.46.1 opentelemetry-instrumentation-fastapi==0.67b1"
  exit 1; }
kubectl -n monitoring get svc tempo >/dev/null 2>&1 || { echo "No Tempo: ./scripts/observability.sh up first."; exit 1; }
kubectl -n "$NS" get deploy gateway -o jsonpath='{.spec.template.spec.containers[0].env[*].name}' \
  | grep -q OTEL_EXPORTER_OTLP_ENDPOINT || { echo "Gateway tracing is off: ./scripts/observability.sh up turns it on."; exit 1; }
ENV_FILE="$ROOT/local/.env.eks"
# shellcheck disable=SC1090
source "$ENV_FILE"

preflight
# A RAG service left running from an earlier run holds the port, and the new
# one fails to bind while the old one answers (Phase 6: one from Dec 4).
if lsof -nP -iTCP:17860 -sTCP:LISTEN >/dev/null 2>&1; then
  echo "Port 17860 is in use (an earlier RAG service?):"; lsof -nP -iTCP:17860 -sTCP:LISTEN
  echo "Stop it (kill <PID>) and run this again."; exit 1
fi
vllm_warm
RAG_PID=""; TPF=""
trap 'kill $RAG_PID $TPF 2>/dev/null; pkill -P "${TPF:-0}" 2>/dev/null; stop_port_forward; vllm_release' EXIT
port_forward
( while :; do kubectl -n monitoring port-forward svc/tempo 14318:4318 13200:3200 >/dev/null 2>&1; sleep 1; done ) &
TPF=$!
for _ in $(seq 1 30); do curl -sf -o /dev/null http://127.0.0.1:13200/ready && break; sleep 1; done
OUT="$RUN-trace.txt"
mark_logs

(cd "$RAG" && exec env USE_REAL_MODELS=false LLM_GATEWAY_URL="$URL" LLM_GATEWAY_CLIENT_SECRET="$RAG_PLATFORM_SECRET" \
   DEMO_PASSWORD=phase6-demo OTEL_EXPORTER_OTLP_ENDPOINT=http://127.0.0.1:14318 OTEL_SERVICE_NAME=enterprise-rag-platform \
   "$PY" -m uvicorn app.main:app --port 17860 --log-level warning) > "$RUN-rag.log" 2>&1 &
RAG_PID=$!
for _ in $(seq 1 60); do curl -sf -o /dev/null localhost:17860/health && break; sleep 0.5; done
T=$(curl -sf -X POST localhost:17860/token -d "username=analyst&password=phase6-demo" | jq -r .access_token)
curl -sf -X POST localhost:17860/ingest -H "Authorization: Bearer $T" -H 'content-type: application/json' \
  -d '{"source_id":"runbook","text":"Rotate leaked API keys within one hour of discovery and revoke the old key.","visibility":"U"}' >/dev/null
{
  echo "== /ask through the gateway"
  ANS=$(curl -s -X POST localhost:17860/ask -H "Authorization: Bearer $T" -H 'content-type: application/json' \
    -d '{"query":"How fast must leaked API keys be rotated?","top_k":1,"max_tokens":120}')
  jq -e .answer <<<"$ANS" >/dev/null 2>&1 || { echo "   /ask failed: ${ANS:0:300}"; echo "   RAG log: $RUN-rag.log"; exit 1; }
  jq -r '"   served_by=\(.served_by) route=\(.route) answer: \(.answer|.[0:160]|gsub("\n";" "))"' <<<"$ANS"
  sleep 5   # both services export in batches
  TRACE=$(logs_since_mark | grep 'client=rag-platform' | grep -o 'trace=[0-9a-f]\{32\}' | tail -1 | cut -d= -f2)
  [[ -n "$TRACE" ]] || { echo "No trace id in the gateway's log line: is tracing on?"; exit 1; }
  echo "   trace id: $TRACE   (Grafana: Explore > Tempo > paste it)"
  echo
  echo "== The trace, as Tempo stored it"
  for _ in $(seq 1 12); do
    curl -sf "http://127.0.0.1:13200/api/traces/$TRACE" -o "$RUN-trace.json" && break; sleep 5
  done
  "$PY" "$ROOT/scripts/trace_tree.py" "$RUN-trace.json"
} 2>&1 | tee "$OUT"
echo
echo "Files: $OUT, $RUN-trace.json"
