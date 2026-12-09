#!/usr/bin/env bash
# Phase 7: red-team the gateway's routing policy, and load-test the fallback
# cap, on EKS with the real Claude API and NO GPU.
#
#   ./scripts/phase7-redteam.sh ~/ai-redteam-platform
#
# vLLM is held at zero replicas (KEDA paused at 0), so the fallback is live:
# every request the gateway doesn't keep in the cluster is answered by Claude.
#
# 1. The red-team (ai-redteam-platform's gateway tier, PyRIT): 29 cases that
#    try to get TS-marked text answered by the API: misspelled, look-alike and
#    missing labels, route steering, forged tokens, PyRIT-encoded markings.
#    Cross-checked with the gateway's own counters: the API calls it made
#    during the run must equal the cases the report says the API answered.
# 2. The fallback cap (incident #17): 48 clients for 3 minutes, all falling
#    back. Before Phase 7 this was 44 x 502; now it should be 0 x 502, with
#    the excess queued or told to come back (429 + Retry-After).
#
# Pinned requests wait 15 s for the (absent) model instead of 600, for the
# run only. Cost: cluster time (~$0.31/h) and a few cents of Claude.
# shellcheck source-path=SCRIPTDIR source=_phase4.sh
source "$(dirname "$0")/_phase4.sh"
RT=${1:?usage: phase7-redteam.sh <ai-redteam-platform dir>}
RT=$(cd "$RT" && pwd)
[[ -f "$RT/run_gateway_policy_real.py" ]] || { echo "$RT has no gateway tier: apply its Phase 7 patch first"; exit 1; }
preflight
"$PY" -c 'import pyrit, httpx' 2>/dev/null || { echo "This Python needs PyRIT: pip install 'pyrit>=1.1.0' httpx"; exit 1; }
# shellcheck disable=SC1091
source "$ROOT/local/.env.eks"

echo "== vLLM held at zero (KEDA paused at 0): the fallback is live"
kubectl -n "$NS" annotate scaledobject vllm autoscaling.keda.sh/paused-replicas=0 --overwrite >/dev/null 2>&1 || true
kubectl -n "$NS" wait --for=delete pod -l app=vllm --timeout=180s >/dev/null 2>&1 || true
echo "   vLLM pods: $(kubectl -n "$NS" get pods -l app=vllm --no-headers 2>/dev/null | wc -l | tr -d ' ')"

OLD_WAIT=$(kubectl -n "$NS" get deploy gateway \
  -o jsonpath='{.spec.template.spec.containers[0].env[?(@.name=="SELF_HOSTED_WAIT_S")].value}')
restore() {
  stop_port_forward
  if [[ -n "$OLD_WAIT" ]]; then kubectl -n "$NS" set env deploy/gateway SELF_HOSTED_WAIT_S="$OLD_WAIT" >/dev/null
  else kubectl -n "$NS" set env deploy/gateway SELF_HOSTED_WAIT_S- >/dev/null; fi
  kubectl -n "$NS" rollout status deploy/gateway --timeout=180s >/dev/null
  vllm_release
}
trap restore EXIT
kubectl -n "$NS" set env deploy/gateway SELF_HOSTED_WAIT_S=15 >/dev/null
kubectl -n "$NS" rollout status deploy/gateway --timeout=180s >/dev/null
port_forward

# The deployed gateway must be the Phase 7 build: a look-alike label is a 422.
T=$(curl -sf -X POST "$URL/token" -H 'content-type: application/json' \
      -d "{\"client_id\":\"rag-platform\",\"client_secret\":\"$RAG_PLATFORM_SECRET\"}" | jq -r .access_token)
probe=$(curl -s -o /dev/null -w '%{http_code}' -X POST "$URL/v1/chat" -H "Authorization: Bearer $T" \
          -H 'content-type: application/json' \
          -d '{"messages":[{"role":"user","content":"probe"}],"max_tokens":8,"tags":["classification:ТS"]}')
[[ "$probe" == 422 ]] || { echo "The gateway answered a look-alike label with $probe, not 422: it predates Phase 7."
                           echo "Merge the Phase 7 PR, let CI build the image, then ./scripts/deploy-gateway.sh"; exit 1; }
echo "   gateway image: $(kubectl -n "$NS" get deploy gateway -o jsonpath='{.spec.template.spec.containers[0].image}' | sed 's#.*/##')"

echo; echo "== 1. Red-team: gateway routing policy (ai-redteam-platform, gateway tier)"
metrics_snapshot "$RUN-m0.txt"
(cd "$RT" && GATEWAY_URL=$URL GATEWAY_CLIENT_ID=rag-platform GATEWAY_CLIENT_SECRET=$RAG_PLATFORM_SECRET \
   "$PY" run_gateway_policy_real.py --timeout 40 --json "$RUN-redteam.json") | tee "$RUN-redteam.txt"
metrics_snapshot "$RUN-m1.txt"
reported=$(jq '[.results[] | select(.why | startswith("answered by the API"))] | length' "$RUN-redteam.json")
counted=$(metrics_delta "$RUN-m0.txt" "$RUN-m1.txt" \
          | awk '/gateway_requests_total\{backend="anthropic",outcome="ok"\}/ {print $2}')
echo
echo "   Cross-check: the report says the API answered ${reported} cases; the gateway's counters say it"
echo "   sent ${counted:-0} requests to the API during the run (both should be the control + the known limits)."
metrics_delta "$RUN-m0.txt" "$RUN-m1.txt" | grep -E "policy_denials|content_marking|requests_total" || true

echo; echo "== 2. The fallback cap (incident #17): 48 clients for 3 minutes, all falling back"
"$PY" "$ROOT/loadtest/load.py" --url "$URL" --profile 180:48 --think 0.5 --max-tokens 64 \
  --out "$RUN-flood.csv" > "$RUN-flood.txt" 2>&1
metrics_snapshot "$RUN-m2.txt"
grep -A2 "^stage" "$RUN-flood.txt"; grep "non-200" "$RUN-flood.txt" || echo "non-200: none"
echo "   Gateway counters during the flood:"
metrics_delta "$RUN-m1.txt" "$RUN-m2.txt" | grep -E "fallback_saturated|requests_total|fallbacks_total" || true
echo
echo "Files: $RUN-redteam.{txt,json}, $RUN-flood.{csv,txt}"
