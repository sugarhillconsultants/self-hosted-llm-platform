#!/usr/bin/env bash
# Phase 7: the break-even (no AWS needed) and, with dates, the bill.
#
#   ./scripts/cost-report.sh                                   # break-even only
#   ./scripts/cost-report.sh 2026-11-19 2026-12-10 [claude-usd] # plus Cost Explorer for those dates
#
# See scripts/cost_report.py for where every number comes from.
set -euo pipefail
cd "$(dirname "$0")/.."
PY=${PYTHON:-python3}
"$PY" scripts/cost_report.py breakeven
if [[ $# -ge 2 ]]; then
  echo
  "$PY" scripts/cost_report.py bill --start "$1" --end "$2" ${3:+--claude-usd "$3"}
fi
