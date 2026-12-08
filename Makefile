.PHONY: obs-up obs-down grafana obs-check test tf-check local-up local-down smoke up down running running-all platform-up platform-down pin-model gpu-smoke deploy-gateway phase3 eval-test eval-vllm loadtest cost

test:          ; cd gateway && python -m pytest -q
tf-check:      ; terraform fmt -recursive -check infra/terraform && for m in cluster-admins github-oidc; do terraform -chdir=infra/terraform/modules/$$m init -input=false >/dev/null && terraform -chdir=infra/terraform/modules/$$m test || exit 1; done
local-up:      ; ./local/kind-up.sh
local-down:    ; ./local/kind-down.sh
smoke:         ; ./local/smoke-test.sh
up:            ; ./scripts/up.sh
down:          ; ./scripts/down.sh
running:       ; ./scripts/whats-running.sh
running-all:   ; ./scripts/whats-running.sh --all-regions
platform-up:   ; ./scripts/k8s-platform.sh up
platform-down: ; ./scripts/k8s-platform.sh down
pin-model:     ; ./scripts/pin-model.sh
gpu-smoke:     ; ./scripts/vllm-smoke.sh
deploy-gateway: ; ./scripts/deploy-gateway.sh
phase3:        ; ./scripts/phase3-run.sh
eval-test:     ; python -m pytest evals/tests -q
eval-vllm:     ; ./scripts/eval-vllm.sh
obs-up:        ; ./scripts/observability.sh up
obs-down:      ; ./scripts/observability.sh down
grafana:       ; ./scripts/observability.sh grafana
obs-check:     ; k8s/observability/check.sh && python -m pytest scripts/tests -q
loadtest:      ; ./scripts/phase3-run.sh
cost:          ; @echo "Phase 7: scripts/cost-report.sh"
