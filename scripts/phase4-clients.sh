#!/usr/bin/env bash
# Phase 4 gate, part 4: a real request from each portfolio client, in the
# gateway's logs, each tagged with its data's classification.
#
#   ./scripts/phase4-clients.sh ~/code/enterprise-rag-platform ~/code/multi-agent-security-platform
#
# Both repos need their gateway patches applied (RAG: POST /ask; multi-agent:
# gateway_injection_classifier). Runs from your Mac against the EKS gateway
# through a port-forward:
#   - multi-agent: tests/manual_check_gateway_classifier.py, 3 documents x U/TS
#   - RAG: started locally (TF-IDF mode, no model download) on :17860, one U
#     and one TS document ingested, /ask with U-only and with TS context
# then prints the gateway's log lines for client=injection-screener and
# client=rag-platform. Needs one warm vLLM replica (~7 min from zero).
# shellcheck source-path=SCRIPTDIR source=_phase4.sh
source "$(dirname "$0")/_phase4.sh"
RAG=${1:?usage: phase4-clients.sh <enterprise-rag-platform dir> <multi-agent-security-platform dir>}
MA=${2:?usage: phase4-clients.sh <enterprise-rag-platform dir> <multi-agent-security-platform dir>}
RAG=$(cd "$RAG" && pwd); MA=$(cd "$MA" && pwd)
[[ -f "$RAG/app/generation.py" ]] || { echo "$RAG has no app/generation.py: apply the RAG /ask patch first"; exit 1; }
grep -q gateway_injection_classifier "$MA/guardrails/injection_screening.py" 2>/dev/null \
  || { echo "$MA has no gateway_injection_classifier: apply the multi-agent patch first"; exit 1; }
"$PY" -c 'import fastapi, jose, passlib, multipart, sklearn, numpy' 2>/dev/null || {
  echo "The RAG service's web deps are missing from this Python. Install the light set (no model libraries):"
  echo "  pip install 'fastapi[standard]==0.115.6' 'python-jose[cryptography]' 'passlib[bcrypt]' bcrypt==4.0.1 python-multipart scikit-learn numpy"
  exit 1; }
ENV_FILE="$ROOT/local/.env.eks"
# shellcheck disable=SC1090
source "$ENV_FILE"
: "${RAG_PLATFORM_SECRET:?missing in $ENV_FILE: run ./scripts/deploy-gateway.sh}" "${INJECTION_SCREENER_SECRET:?}"

preflight
# A RAG service left running from an earlier run holds the port, and the new
# one fails to bind while the old one answers (Phase 6: one from Dec 4).
if lsof -nP -iTCP:17860 -sTCP:LISTEN >/dev/null 2>&1; then
  echo "Port 17860 is in use (an earlier RAG service?):"; lsof -nP -iTCP:17860 -sTCP:LISTEN
  echo "Stop it (kill <PID>) and run this again."; exit 1
fi
vllm_warm
RAG_PID=""
trap 'kill $RAG_PID 2>/dev/null; stop_port_forward; vllm_release' EXIT
port_forward
OUT="$RUN-clients.txt"
mark_logs

{
  echo "== multi-agent-security-platform: injection screener through the gateway"
  (cd "$MA" && LLM_GATEWAY_URL=$URL LLM_GATEWAY_CLIENT_SECRET=$INJECTION_SCREENER_SECRET \
     "$PY" tests/manual_check_gateway_classifier.py)

  echo
  echo "== enterprise-rag-platform: /ask through the gateway"
  (cd "$RAG" && exec env USE_REAL_MODELS=false LLM_GATEWAY_URL="$URL" LLM_GATEWAY_CLIENT_SECRET="$RAG_PLATFORM_SECRET" \
     DEMO_PASSWORD=phase4-demo "$PY" -m uvicorn app.main:app --port 17860 --log-level warning) > "$RUN-rag.log" 2>&1 &
  RAG_PID=$!
  for _ in $(seq 1 60); do curl -sf -o /dev/null localhost:17860/health && break; sleep 0.5; done
  T=$(curl -sf -X POST localhost:17860/token -d "username=analyst&password=phase4-demo" | jq -r .access_token)
  H="Authorization: Bearer $T"
  ingest() { curl -sf -X POST localhost:17860/ingest -H "$H" -H 'content-type: application/json' \
    -d "{\"source_id\":\"$1\",\"text\":\"$2\",\"visibility\":\"$3\"}" >/dev/null; }
  ask() { curl -s -X POST localhost:17860/ask -H "$H" -H 'content-type: application/json' \
    -d "{\"query\":\"$1\",\"top_k\":$2,\"max_tokens\":120}" \
    | jq -r '"  classification=\(.classification) served_by=\(.served_by) route=\(.route) cost_usd=\(.cost_usd) cited=\([.citations[].visibility]|join(","))\n  answer: \(.answer|.[0:200]|gsub("\n";" "))"'; }
  ingest runbook "Rotate leaked API keys within one hour of discovery and revoke the old key." U
  echo "-- question with unclassified context only:"
  ask "How fast must leaked API keys be rotated?" 1
  ingest op-x "Operation X: the leaked build-server API keys were used against host db-07 on 2026-11-30." TS
  echo "-- same topic, context now includes a TS document:"
  ask "What happened with the leaked API keys?" 2

  echo
  echo "== Gateway log lines from both clients (all gateway pods)"
  logs_since_mark \
    | grep -E 'client=(rag-platform|injection-screener)' | cut -c1-260
} 2>&1 | tee "$OUT"
echo
echo "File: $OUT"
