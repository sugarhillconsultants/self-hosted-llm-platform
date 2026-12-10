#!/usr/bin/env python3
"""Phase 7 cost report: the bill, and the self-hosted vs API break-even.

    python scripts/cost_report.py breakeven [--json]
    python scripts/cost_report.py bill --start 2026-11-19 --end 2026-12-10 [--claude-usd 1.23]

`breakeven` needs nothing but this repo: Claude's prices from
k8s/gateway/policy.json, the GPU's throughput measured in Phase 4 (one L4,
docs/evidence/phase-4.md), On-Demand prices. For a request of a given size
it answers: how many requests a day must one always-on GPU serve before it
costs less than sending the same requests to Claude Haiku, and can it serve
that many at all?

`bill` asks Cost Explorer (aws ce, $0.01 per call) what the account spent,
by service and by GPU instance type, and splits this project's services
from the account's others (WorkMail, SageMaker...).

Stdlib only.
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
from dataclasses import asdict, dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DAY_H = 24

# One g6.xlarge (L4), Qwen2.5-7B bf16, vLLM 0.34, ~40-token prompts, <=128-token
# answers: total output tokens/s by concurrency (Phase 4, section 4).
MEASURED_TOKENS_PER_S = {1: 18.5, 24: 355.1, 96: 1073.0}
GPU_USD_PER_H = {"g6.xlarge": 0.8048, "g5.xlarge": 1.006}   # On-Demand, us-east-1
# EKS control plane + 2 x t3.large + NAT, while the cluster exists (ADR 0016).
CLUSTER_USD_PER_H = 0.31

# Request shapes: input tokens, output tokens.
MIXES = {
    "chat (Phase 4 load)": (40, 128),
    "RAG answer (Phase 5 eval)": (1000, 100),
    "injection screen": (300, 10),
}

PROJECT_SERVICES = {
    "Amazon Elastic Compute Cloud - Compute", "EC2 - Other", "Amazon Elastic Container Service for Kubernetes",
    "Amazon Virtual Private Cloud", "Amazon EC2 Container Registry (ECR)", "Amazon Simple Storage Service",
    "AmazonCloudWatch", "Amazon Simple Queue Service", "AWS Key Management Service", "Amazon Elastic Load Balancing",
    "Amazon EventBridge", "AWS Cost Explorer",
}


@dataclass
class BreakEven:
    mix: str
    input_tokens: int
    output_tokens: int
    api_usd_per_request: float
    breakeven_requests_per_day_gpu: float       # vs the GPU node alone
    breakeven_requests_per_day_dedicated: float  # GPU + a cluster that exists only for it
    capacity_requests_per_day: dict              # by concurrency; empty when not measured
    verdict: str


def api_prices() -> tuple[float, float]:
    p = json.loads((ROOT / "k8s/gateway/policy.json").read_text())["prices"]["anthropic"]
    return p["input_per_mtok"] / 1e6, p["output_per_mtok"] / 1e6


def breakeven(gpu: str = "g6.xlarge", mixes: dict = MIXES, tokens_per_s: dict = MEASURED_TOKENS_PER_S,
              prices: tuple[float, float] | None = None) -> list[BreakEven]:
    p_in, p_out = prices or api_prices()
    gpu_day = GPU_USD_PER_H[gpu] * DAY_H
    dedicated_day = (GPU_USD_PER_H[gpu] + CLUSTER_USD_PER_H) * DAY_H
    out = []
    for name, (tin, tout) in mixes.items():
        per_req = tin * p_in + tout * p_out
        be_gpu, be_ded = gpu_day / per_req, dedicated_day / per_req
        # Capacity is known only for the shape it was measured with (short
        # prompts, decode-bound). For long prompts prefill dominates and was
        # never measured, so no capacity is claimed for them.
        measured = tin <= 2 * tout
        cap = {c: tps * 3600 * DAY_H / tout for c, tps in tokens_per_s.items()} if measured else {}
        if cap and be_gpu > max(cap.values()):
            verdict = "never: the API is cheaper even with the GPU fully busy all day"
        elif cap:
            verdict = (f"from {be_gpu:,.0f} requests/day ({be_gpu / max(cap.values()):.0%} of the GPU's measured "
                       f"peak); {be_ded:,.0f} if the cluster exists only for this")
        else:
            verdict = (f"from {be_gpu:,.0f} requests/day ({be_ded:,.0f} with a dedicated cluster); whether one "
                       f"GPU can serve that many prompts this long is not measured")
        out.append(BreakEven(name, tin, tout, per_req, be_gpu, be_ded, cap, verdict))
    return out


def print_breakeven(rows: list[BreakEven], gpu: str) -> None:
    p_in, p_out = api_prices()
    print(f"Self-hosted ({gpu}, ${GPU_USD_PER_H[gpu]}/h On-Demand, always on) vs Claude Haiku "
          f"(${p_in * 1e6:.2f} in / ${p_out * 1e6:.2f} out per M tokens)\n")
    print(f"  {'request':28} {'tokens in/out':>13} {'API $/request':>14} {'break-even req/day':>19} "
          f"{'GPU peak req/day':>17}")
    for r in rows:
        peak = (f"{max(r.capacity_requests_per_day.values()):>17,.0f}" if r.capacity_requests_per_day
                else f"{'not measured':>17}")
        print(f"  {r.mix:28} {r.input_tokens:>6}/{r.output_tokens:<6} {r.api_usd_per_request:>14.6f} "
              f"{r.breakeven_requests_per_day_gpu:>19,.0f} {peak}")
    print()
    for r in rows:
        print(f"  {r.mix}: {r.verdict}")
    print("\n  Peak capacity was measured with ~40-token prompts (Phase 4); for long prompts prefill")
    print("  dominates and wasn't measured. Scale-to-zero, cold starts and Spot discounts are not in")
    print("  these numbers: an always-on GPU is the case where self-hosting looks best on cost.")


def ce(args: list[str]) -> dict:
    r = subprocess.run(["aws", "ce", "get-cost-and-usage", "--no-cli-pager", "--output", "json", *args],
                       capture_output=True, text=True)
    if r.returncode != 0:
        # The first real run failed here with AWS's reason swallowed (Phase 7).
        sys.exit(f"aws ce get-cost-and-usage failed: {r.stderr.strip() or r.stdout.strip()}\n"
                 "Signed in? (aws sso login) Dates in the past or today?")
    return json.loads(r.stdout)


def bill(start: str, end: str, claude_usd: float | None) -> int:
    by_service: dict[str, float] = {}
    for period in ce(["--time-period", f"Start={start},End={end}", "--granularity", "MONTHLY",
                      "--metrics", "UnblendedCost", "--group-by", "Type=DIMENSION,Key=SERVICE"])["ResultsByTime"]:
        for g in period["Groups"]:
            by_service[g["Keys"][0]] = by_service.get(g["Keys"][0], 0) + float(g["Metrics"]["UnblendedCost"]["Amount"])
    gpu: dict[str, float] = {}
    for period in ce(["--time-period", f"Start={start},End={end}", "--granularity", "MONTHLY",
                      "--metrics", "UnblendedCost", "UsageQuantity",
                      "--filter", json.dumps({"Dimensions": {"Key": "SERVICE",
                                                             "Values": ["Amazon Elastic Compute Cloud - Compute"]}}),
                      "--group-by", "Type=DIMENSION,Key=INSTANCE_TYPE"])["ResultsByTime"]:
        for g in period["Groups"]:
            k = g["Keys"][0]
            usd, hrs = float(g["Metrics"]["UnblendedCost"]["Amount"]), float(g["Metrics"]["UsageQuantity"]["Amount"])
            prev = gpu.get(k, (0.0, 0.0))
            gpu[k] = (prev[0] + usd, prev[1] + hrs)

    project = {s: v for s, v in by_service.items() if s in PROJECT_SERVICES and v >= 0.005}
    other = {s: v for s, v in by_service.items() if s not in PROJECT_SERVICES and v >= 0.005}
    print(f"AWS spend {start} to {end} (end exclusive), Cost Explorer, unblended\n")
    print("  This project's services:")
    for s, v in sorted(project.items(), key=lambda kv: -kv[1]):
        print(f"    {s:55} ${v:8.2f}")
    total = sum(project.values())
    print(f"    {'total':55} ${total:8.2f}")
    print("\n  EC2 instances by type (hours, $):")
    for k, (usd, hrs) in sorted(gpu.items(), key=lambda kv: -kv[1][0]):
        if usd >= 0.005 or hrs >= 0.5:
            print(f"    {k:20} {hrs:8.1f} h  ${usd:8.2f}")
    if other:
        print("\n  Other services in the account (not this project):")
        for s, v in sorted(other.items(), key=lambda kv: -kv[1]):
            print(f"    {s:55} ${v:8.2f}")
    if claude_usd is not None:
        print(f"\n  Claude API (from the Anthropic Console): ${claude_usd:.2f}")
        print(f"  Project total incl. Claude: ${total + claude_usd:.2f}")
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    b = sub.add_parser("breakeven")
    # Throughput was measured on the L4 (g6.xlarge) only.
    b.add_argument("--gpu", default="g6.xlarge", choices=["g6.xlarge"])
    b.add_argument("--json", action="store_true")
    c = sub.add_parser("bill")
    c.add_argument("--start", required=True)
    c.add_argument("--end", required=True, help="exclusive")
    c.add_argument("--claude-usd", type=float)
    args = ap.parse_args()
    if args.cmd == "breakeven":
        rows = breakeven(args.gpu)
        if args.json:
            print(json.dumps([asdict(r) for r in rows], indent=2))
        else:
            print_breakeven(rows, args.gpu)
        return 0
    return bill(args.start, args.end, args.claude_usd)


if __name__ == "__main__":
    sys.exit(main())
