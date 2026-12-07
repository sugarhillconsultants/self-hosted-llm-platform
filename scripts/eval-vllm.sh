#!/usr/bin/env bash
# Phase 5: score the production model, Qwen2.5-7B on vLLM, with the same
# golden sets the PR gate runs on CPU and Claude.
#
#   ./scripts/eval-vllm.sh            # compare with evals/baselines/vllm-qwen7b.json
#   ./scripts/eval-vllm.sh --accept   # and write this run as that baseline
#
# Needs a cluster with the platform up (the terraform apply workflow) and
# the vLLM mirror (ADR 0015); the gateway isn't needed: requests go straight
# to vLLM, built by the gateway's own provider code. Warms one replica if
# vLLM is at zero (~8 min), runs ~180 items (a few minutes at concurrency 4),
# then hands vLLM back to KEDA. Without --accept, nothing in the repo changes.
# shellcheck source-path=SCRIPTDIR source=_phase4.sh
source "$(dirname "$0")/_phase4.sh"
ACCEPT=0
[[ "${1:-}" == "--accept" ]] && ACCEPT=1
"$PY" -c 'import httpx, pydantic' 2>/dev/null || { echo "Python needs the gateway's packages: pip install -r gateway/requirements.txt"; exit 1; }

vllm_warm
VPF=""
trap 'kill "$VPF" 2>/dev/null; pkill -P "${VPF:-0}" 2>/dev/null; vllm_release' EXIT
( while :; do kubectl -n "$NS" port-forward svc/vllm 18000:8000 >/dev/null 2>&1; sleep 1; done ) &
VPF=$!
for _ in $(seq 1 30); do curl -sf http://127.0.0.1:18000/health >/dev/null && break; sleep 1; done
curl -sf http://127.0.0.1:18000/health >/dev/null || { echo "port-forward to vLLM failed"; exit 1; }

cd "$ROOT" || exit 1
EVAL_VLLM_URL=http://127.0.0.1:18000 "$PY" -m evals.run --target vllm-qwen7b --out "$RUN-eval-vllm-qwen7b.json"
args=(--report "$RUN-eval-vllm-qwen7b.json" --baselines evals/baselines --markdown "$RUN-eval-vllm-qwen7b.md")
(( ACCEPT )) && args+=(--write-candidates evals/baselines)
"$PY" -m evals.gate "${args[@]}"
code=$?
(( ACCEPT )) && echo "Wrote evals/baselines/vllm-qwen7b.json: review with git diff, then commit."
echo "Files: $RUN-eval-vllm-qwen7b.{json,md}"
exit "$code"
