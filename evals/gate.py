"""Compare eval reports with the accepted baselines; fail on a regression.

    python -m evals.gate --report R.json [--report R2.json] --baselines DIR \
        [--markdown OUT.md] [--write-candidates DIR]

--baselines is the base branch's evals/baselines/, so a pull request is
judged against what was accepted before it, and can't pass by editing its
own baseline. A capability fails when its score falls more than the
target's tolerance (evals/gate.json) below the baseline, and so does a
gated sub-metric (gate.json "metrics", e.g. RAG citation accuracy) that
falls more than the tolerance or one item's worth, whichever is larger.
Exit 1 on any failure.

Not gated, and said so in the table: a target with no baseline yet, and a
capability whose golden set changed (its old score no longer means the same
thing). --write-candidates writes this run's scores as baseline files; a
person accepts them by committing them (ADR 0005).
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
GATE = json.loads((ROOT / "evals" / "gate.json").read_text())


def baseline_from(report: dict) -> dict:
    return {
        "target": report["target"], "model": report["model"], "about": report["about"],
        "created": report["started"], "host": report["host"],
        "prompts": report["prompts"], "golden": report["golden"],
        "scores": {cap: r["metrics"] for cap, r in report["capabilities"].items()},
    }


def item_tolerance(metrics: dict, count_key: str, tolerance: float) -> float:
    """The target's tolerance, or one item's worth of this metric if larger."""
    n = metrics.get(count_key) or 0
    return max(tolerance, 1 / n) if n else tolerance


def drops(cap: str, new_m: dict, base_m: dict, tolerance: float) -> list[str]:
    """Gated metrics that fell beyond their tolerance, as 'name 0.286→0.000'."""
    out = []
    for name, count_key in GATE["metrics"].get(cap, {"score": "n"}).items():
        new, base = new_m.get(name), base_m.get(name)
        if new is None or base is None:
            continue  # not measured on one side (e.g. an older baseline)
        if new < base - item_tolerance(new_m, count_key, tolerance) - 1e-9:
            out.append(f"{name} {base:.3f}→{new:.3f}")
    return out


def compare(report: dict, baseline: dict | None, tolerance: float) -> list[dict]:
    rows = []
    for cap, r in report["capabilities"].items():
        new = r["metrics"]["score"]
        row = {"target": report["target"], "capability": cap, "new": new, "base": None, "delta": None,
               "tolerance": tolerance, "status": "", "metrics": r["metrics"]}
        if r["metrics"].get("errors"):
            row["status"] = f"FAIL: {r['metrics']['errors']} items got no answer; rerun"
        elif baseline is None:
            row["status"] = "no baseline yet: not gated"
        elif cap not in baseline["scores"]:
            row["status"] = "new capability: not gated"
        elif baseline["golden"].get(cap) != report["golden"][cap]:
            row["base"] = baseline["scores"][cap]["score"]
            row["status"] = "golden set changed: not gated; update the baseline"
        else:
            base = baseline["scores"][cap]["score"]
            row.update(base=base, delta=round(new - base, 4))
            dropped = drops(cap, r["metrics"], baseline["scores"][cap], tolerance)
            row["status"] = (f"FAIL: dropped more than the tolerance: {', '.join(dropped)}" if dropped
                             else "improved" if new > base + 1e-9 else "pass")
        rows.append(row)
    return rows


def changed_prompts(report: dict, baseline: dict | None) -> list[str]:
    if not baseline:
        return []
    return sorted(n for n, h in report["prompts"].items() if baseline["prompts"].get(n) not in (None, h))


def markdown(rows: list[dict], reports: list[dict], baselines: dict, skipped: list[str]) -> str:
    fmt = lambda v: "—" if v is None else f"{v:.3f}"  # noqa: E731
    sign = lambda v: "—" if v is None else f"{v:+.3f}"  # noqa: E731
    failed = any(r["status"].startswith("FAIL") for r in rows)
    out = ["<!-- eval-gate -->",
           f"### Eval gate: {'**blocked**' if failed else 'passed'}", "",
           "| Capability | Target | Baseline | This PR | Δ | Tolerance | Status |",
           "|---|---|---|---|---|---|---|"]
    for r in rows:
        out.append(f"| {r['capability']} | {r['target']} | {fmt(r['base'])} | {fmt(r['new'])} | "
                   f"{sign(r['delta'])} | {r['tolerance']:.3f} | {r['status']} |")
    out.append("")
    for rep in reports:
        b = baselines.get(rep["target"])
        ch = changed_prompts(rep, b)
        out.append(f"**{rep['target']}**: {rep['about']}. {rep['seconds']} s"
                   + (f"; prompts changed since the baseline: {', '.join(ch)}" if ch else ""))
        for cap, r in rep["capabilities"].items():
            m = {k: v for k, v in r["metrics"].items() if k not in ("score",)}
            out.append(f"- {cap}: " + ", ".join(f"{k} {v}" for k, v in m.items()))
    for s in skipped:
        out.append(f"\n_{s}_")
    out.append("\nScores are deterministic string checks, not a judge model (ADR 0005). To accept this "
               "run's scores as the new baselines, download the `eval-baselines` artifact into "
               "`evals/baselines/` and commit it in this PR; the gate keeps comparing with the base "
               "branch's baselines until it merges.")
    return "\n".join(out) + "\n"


def main(argv=None) -> int:
    p = argparse.ArgumentParser()
    p.add_argument("--report", action="append")
    p.add_argument("--baselines", required=True)
    p.add_argument("--markdown")
    p.add_argument("--write-candidates")
    p.add_argument("--skipped", action="append", default=[], help="a note for a target that didn't run")
    p.add_argument("--required", action="append", default=[],
                   help="a target that must have a report; a missing one fails the gate")
    args = p.parse_args(argv)

    reports = [json.loads(Path(r).read_text()) for r in args.report or []]
    baselines = {}
    for rep in reports:
        f = Path(args.baselines) / f"{rep['target']}.json"
        baselines[rep["target"]] = json.loads(f.read_text()) if f.exists() else None

    rows = []
    for rep in reports:
        rows += compare(rep, baselines[rep["target"]], GATE["tolerance"][rep["target"]])
    have = {rep["target"] for rep in reports}
    for target in args.required:
        if target not in have:
            rows.append({"target": target, "capability": "(all)", "new": None, "base": None, "delta": None,
                         "tolerance": GATE["tolerance"][target], "metrics": {},
                         "status": "FAIL: no report; the job that scores this target failed"})
    md = markdown(rows, reports, baselines, args.skipped)
    print(md)
    if args.markdown:
        Path(args.markdown).write_text(md)
    if args.write_candidates:
        out = Path(args.write_candidates)
        out.mkdir(parents=True, exist_ok=True)
        for rep in reports:
            if any(len(str(g)) > 12 for g in rep["golden"].values()):
                continue  # a --limit run is never a baseline
            (out / f"{rep['target']}.json").write_text(json.dumps(baseline_from(rep), indent=2) + "\n")
    return 1 if any(r["status"].startswith("FAIL") for r in rows) else 0


if __name__ == "__main__":
    sys.exit(main())
