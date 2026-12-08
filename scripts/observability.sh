#!/usr/bin/env bash
# Phase 6: metrics, dashboard, traces and the alert, inside the demo cluster.
#
#   ./scripts/observability.sh up        # install (~5 min), backfill eval history
#   ./scripts/observability.sh grafana   # port-forward Grafana to localhost:3000
#   ./scripts/observability.sh backfill  # reload eval history (after a new baseline)
#   ./scripts/observability.sh down      # remove (optional: destroy removes it too)
#
# kube-prometheus-stack (Prometheus, Alertmanager, Grafana, kube-state-metrics)
# and Tempo, all on the system nodes, none with a persistent volume or a load
# balancer: nothing here outlives the cluster or bills on its own (ADR 0016).
# Images come from public registries through the NAT, ~1 GB once per session.
# shellcheck source-path=SCRIPTDIR source=_common.sh
source "$(dirname "$0")/_common.sh"

KPS_CHART_VERSION=94.5.0      # Prometheus 3.16, Grafana 13.3, operator 0.95
TEMPO_CHART_VERSION=3.2.1     # Tempo 3.1, grafana-community (moved from grafana/helm-charts)
NS=monitoring
OBS="$ROOT/k8s/observability"
ENV_FILE="$ROOT/local/.env.eks"
TEMPO_OTLP=http://tempo.$NS.svc.cluster.local:4318
PY=${PYTHON:-python3}

command -v helm >/dev/null || { echo "missing: helm (brew install helm)"; exit 1; }

kubeconfig() {
  tf_init
  aws eks update-kubeconfig --region "$AWS_REGION" \
    --name "$(terraform -chdir="$DEMO_DIR" output -raw cluster_name)" >/dev/null
}

prometheus_pod() {
  kubectl -n "$NS" get pods -l app.kubernetes.io/name=prometheus -o jsonpath='{.items[0].metadata.name}'
}

# Every accepted eval baseline, with its commit date, written into Prometheus'
# own storage by promtool (in the Prometheus image; no tar or shell needed).
# Prometheus picks the new blocks up within a minute, without a restart.
backfill() {
  local pod
  pod=$(prometheus_pod)
  [[ -n "$pod" ]] || { echo "No Prometheus pod: run '$0 up' first."; exit 1; }
  echo "== Eval history -> $pod"
  "$PY" "$ROOT/scripts/eval_history.py" \
    | kubectl -n "$NS" exec -i "$pod" -c prometheus -- \
        /bin/promtool tsdb create-blocks-from openmetrics /dev/stdin /prometheus >/dev/null
  echo "   $("$PY" "$ROOT/scripts/eval_history.py" | grep -c '^llm_eval_score') samples; visible in Grafana within ~1 min"
}

# The gateway exports traces only when it has an OTLP endpoint (app/tracing.py).
gateway_tracing() {
  kubectl -n llm get deploy gateway >/dev/null 2>&1 || { echo "   (gateway not deployed yet: deploy-gateway.sh turns tracing on)"; return; }
  if [[ "$1" == on ]]; then
    kubectl -n llm set env deploy/gateway OTEL_EXPORTER_OTLP_ENDPOINT="$TEMPO_OTLP" OTEL_SERVICE_NAME=llm-gateway >/dev/null
  else
    kubectl -n llm set env deploy/gateway OTEL_EXPORTER_OTLP_ENDPOINT- OTEL_SERVICE_NAME- >/dev/null
  fi
  kubectl -n llm rollout status deploy/gateway --timeout=180s >/dev/null
  echo "   gateway tracing: $1"
}

up() {
  kubeconfig
  # Grafana's admin password: generated once, kept with the gateway's secrets.
  [[ -f "$ENV_FILE" ]] || { mkdir -p "$(dirname "$ENV_FILE")"; : > "$ENV_FILE"; chmod 600 "$ENV_FILE"; }
  grep -q '^GRAFANA_ADMIN_PASSWORD=' "$ENV_FILE" || echo "GRAFANA_ADMIN_PASSWORD=$(openssl rand -hex 16)" >> "$ENV_FILE"
  # shellcheck disable=SC1090
  source "$ENV_FILE"
  kubectl create namespace "$NS" --dry-run=client -o yaml | kubectl apply -f - >/dev/null
  kubectl -n "$NS" create secret generic grafana-admin \
    --from-literal=admin-user=admin --from-literal=admin-password="$GRAFANA_ADMIN_PASSWORD" \
    --dry-run=client -o yaml | kubectl apply -f - >/dev/null

  echo "== kube-prometheus-stack $KPS_CHART_VERSION"
  helm repo add prometheus-community https://prometheus-community.github.io/helm-charts --force-update >/dev/null
  helm upgrade --install kps prometheus-community/kube-prometheus-stack \
    --version "$KPS_CHART_VERSION" --namespace "$NS" \
    -f "$OBS/kube-prometheus-stack-values.yaml" \
    --wait --timeout 10m

  echo "== Tempo $TEMPO_CHART_VERSION"
  helm upgrade --install tempo oci://ghcr.io/grafana-community/helm-charts/tempo \
    --version "$TEMPO_CHART_VERSION" --namespace "$NS" \
    -f "$OBS/tempo-values.yaml" \
    --wait --timeout 5m

  echo "== PodMonitors, the alert, the dashboard"
  kubectl apply -k "$OBS"
  # The operator creates Prometheus after Helm returns: wait for the pod itself.
  local t0=$SECONDS
  until [[ -n "$(prometheus_pod 2>/dev/null)" ]]; do
    (( SECONDS - t0 > 300 )) && { echo "No Prometheus pod after 5 min"; kubectl -n "$NS" get pods; exit 1; }
    sleep 5
  done
  # On a re-run, a values change rolls the pod: wait for the new one, so the
  # backfill doesn't land in a pod that's about to be replaced.
  kubectl -n "$NS" rollout status "$(kubectl -n "$NS" get statefulset -l app.kubernetes.io/name=prometheus -o name)" \
    --timeout=5m >/dev/null
  kubectl -n "$NS" wait --for=condition=Ready "pod/$(prometheus_pod)" --timeout=5m >/dev/null
  backfill
  gateway_tracing on
  echo
  kubectl -n "$NS" get pods -o wide
  echo
  echo "Grafana: $0 grafana, then http://localhost:3000 (admin / GRAFANA_ADMIN_PASSWORD in local/.env.eks)"
}

grafana() {
  kubeconfig
  echo "Grafana on http://localhost:3000 (admin; password: grep GRAFANA_ADMIN_PASSWORD local/.env.eks). Ctrl-C to stop."
  echo "Dashboard: Dashboards > LLM platform: fast, cheap, still good. Traces: Explore > Tempo."
  kubectl -n "$NS" port-forward svc/grafana 3000:80
}

down() {
  kubeconfig
  gateway_tracing off
  helm uninstall tempo -n "$NS" --ignore-not-found --wait
  helm uninstall kps -n "$NS" --ignore-not-found --wait
  kubectl delete namespace "$NS" --ignore-not-found --wait=true
}

case "${1:-}" in
  up) up ;;
  grafana) grafana ;;
  backfill) kubeconfig; backfill ;;
  down) down ;;
  *) echo "usage: $0 up|grafana|backfill|down"; exit 2 ;;
esac
