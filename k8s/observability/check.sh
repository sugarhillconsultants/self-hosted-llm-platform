#!/usr/bin/env bash
# Offline checks for k8s/observability: the alert's unit tests, and every
# PromQL expression in the dashboard and rules parses. Needs promtool (from a
# Prometheus release; CI downloads it) and Python with PyYAML.
#   PROMTOOL=/path/to/promtool k8s/observability/check.sh
set -euo pipefail
DIR="$(cd "$(dirname "$0")" && pwd)"
PROMTOOL=${PROMTOOL:-promtool}
PY=${PYTHON:-python3}
TMP=$(mktemp -d); trap 'rm -rf "$TMP"' EXIT

# The PrometheusRule's groups as a plain rules file, for promtool.
"$PY" - "$DIR/alerts.yaml" "$TMP/rules.yml" <<'PY'
import sys, yaml
rule = next(d for d in yaml.safe_load_all(open(sys.argv[1])) if d and d.get("kind") == "PrometheusRule")
yaml.safe_dump({"groups": rule["spec"]["groups"]}, open(sys.argv[2], "w"))
PY
"$PROMTOOL" check rules "$TMP/rules.yml"
cp "$DIR/alerts.test.yaml" "$TMP/"
(cd "$TMP" && "$PROMTOOL" test rules alerts.test.yaml)

# Grafana variables replaced with values so each query parses as PromQL.
"$PY" - "$DIR/dashboards/llm-platform.json" <<'PY' > "$TMP/exprs.txt"
import json, sys
d = json.load(open(sys.argv[1]))
exprs = [t["expr"] for p in d["panels"] for t in p.get("targets", [])]
exprs += [a["expr"] for a in d["annotations"]["list"] if "expr" in a]
for e in exprs:
    print(e.replace("$__rate_interval", "1m").replace("$gpu_hourly_usd", "0.8048").replace("\n", " "))
PY
n=0
while IFS= read -r q; do
  "$PROMTOOL" --experimental promql format "$q" >/dev/null || { echo "does not parse: $q"; exit 1; }
  n=$((n + 1))
done < "$TMP/exprs.txt"
echo "dashboard: $n queries parse"
