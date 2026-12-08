#!/usr/bin/env python3
"""Every accepted eval baseline, as OpenMetrics with its commit's date.

    python scripts/eval_history.py > history.om

One sample per commit that changed a file in evals/baselines/, timestamped
with the commit time, plus the working copy of any baseline changed but not
yet committed (e.g. right after `eval-vllm.sh --accept`), timestamped now.
scripts/observability.sh feeds this to promtool, which writes it into
Prometheus as history: the dashboard's "eval score per accepted baseline"
panel then shows every baseline since Phase 5, not just since the cluster
came up this session.

    llm_eval_score{target="cpu-qwen1.5b", capability="rag", metric="score"} 0.25 1765170000

Stdlib only; reads git, writes stdout.
"""

from __future__ import annotations

import json
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
BASELINES = "evals/baselines"
# Counts, not scores: kept out so the panel's 0-1 axis means something.
SKIP = {"n", "n_answerable", "errors", "cut_off"}


def git(*args: str) -> str:
    return subprocess.run(["git", "-C", str(ROOT), *args], check=True, capture_output=True, text=True).stdout


def samples(baseline: dict, ts: float) -> list[tuple[dict, float, float]]:
    out = []
    for cap, metrics in baseline.get("scores", {}).items():
        for name, value in metrics.items():
            if name in SKIP or not isinstance(value, (int, float)) or isinstance(value, bool):
                continue
            out.append(({"target": baseline["target"], "capability": cap, "metric": name}, float(value), ts))
    return out


def history() -> list[tuple[dict, float, float]]:
    rows = []
    files = [line for line in git("ls-files", BASELINES).splitlines() if line.endswith(".json")]
    for path in files:
        # Oldest first; a commit that deleted the file has nothing to show.
        for line in reversed(git("log", "--format=%H %ct", "--", path).splitlines()):
            commit, ts = line.split()
            try:
                rows += samples(json.loads(git("show", f"{commit}:{path}")), float(ts))
            except subprocess.CalledProcessError:
                continue
    changed = git("status", "--porcelain", "--untracked-files=all", BASELINES).splitlines()
    for line in changed:
        path = line[3:].strip()
        if path.endswith(".json") and (ROOT / path).exists():
            rows += samples(json.loads((ROOT / path).read_text()), time.time())
    return rows


def openmetrics(rows: list[tuple[dict, float, float]]) -> str:
    out = ["# HELP llm_eval_score Accepted eval baseline (evals/baselines), at its commit's time.",
           "# TYPE llm_eval_score gauge"]
    # promtool wants each series' samples in time order, and no two at once.
    seen: set[tuple] = set()
    for labels, value, ts in sorted(rows, key=lambda r: (sorted(r[0].items()), r[2])):
        key = (tuple(sorted(labels.items())), int(ts))
        if key in seen:
            continue
        seen.add(key)
        lab = ",".join(f'{k}="{v}"' for k, v in sorted(labels.items()))
        out.append(f"llm_eval_score{{{lab}}} {value} {int(ts)}")
    out.append("# EOF")
    return "\n".join(out) + "\n"


def main() -> int:
    rows = history()
    if not rows:
        print("no baselines in git yet", file=sys.stderr)
        return 1
    sys.stdout.write(openmetrics(rows))
    return 0


if __name__ == "__main__":
    sys.exit(main())
