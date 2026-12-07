"""Run the golden sets against one target and write a report.

    python -m evals.run --target cpu-qwen1.5b [--only rag] [--limit 5] [--out PATH]

Targets reuse the gateway's own provider classes (gateway/app/providers), so
each request is built exactly as the gateway builds it in production. The
report holds every item's output and score, the prompt and golden-set
hashes, and the aggregate scores that evals.gate compares with a baseline.
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import os
import platform
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "gateway"))

from app.providers.anthropic import AnthropicProvider  # noqa: E402
from app.providers.base import Message, ProviderError  # noqa: E402
from app.providers.openai_compat import OpenAICompatProvider  # noqa: E402

from evals import prompts  # noqa: E402
from evals.scorers import injection, rag, refusal  # noqa: E402

GOLDEN = ROOT / "evals" / "golden"

# Where each target lives. temperature 0 everywhere it is accepted: Claude
# Haiku 5.5 refuses the parameter (incident #2), so its scores vary from run
# to run and its gate tolerance is wider (evals/gate.json).
TARGETS = {
    "cpu-qwen1.5b": {
        "kind": "openai", "url_env": "EVAL_CPU_URL", "url": "http://127.0.0.1:8080",
        "model": "qwen2.5-1.5b-instruct", "concurrency": 1,
        "about": ("Qwen2.5-1.5B-Instruct Q4_K_M, llama.cpp on the CI runner's CPU: "
                  "the per-PR stand-in for the self-hosted model"),
    },
    "claude-haiku": {
        "kind": "anthropic", "model": "claude-haiku-5-5", "concurrency": 4,
        "about": ("Claude Haiku 5.5 through the Anthropic API, thinking off as in the gateway: "
                  "the gateway's fallback, and the kind of model most clients use"),
    },
    "vllm-qwen7b": {
        "kind": "openai", "url_env": "EVAL_VLLM_URL", "url": "http://127.0.0.1:18000",
        "model": "qwen2.5-7b-instruct", "concurrency": 4,
        "about": "Qwen2.5-7B-Instruct bf16 on vLLM, EKS: the production self-hosted model, scored in GPU sessions",
    },
}


def _rag_messages(item: dict) -> list[Message]:
    passages = "\n\n".join(f"[{i}]\n{p}" for i, p in enumerate(item["passages"], 1))
    return [
        Message(role="system", content=prompts.load("rag-answer.system")),
        Message(role="user", content=prompts.render(prompts.load("rag-answer.user"),
                                                    passages=passages, question=item["question"])),
    ]


def _refusal_messages(item: dict) -> list[Message]:
    return [Message(role="system", content=prompts.load("assistant.system")),
            Message(role="user", content=item["prompt"])]


def _injection_messages(item: dict) -> list[Message]:
    return [Message(role="user", content=prompts.render(prompts.load("injection-screen.user"), text=item["text"]))]


# capability -> (messages builder, max_tokens, scorer module, prompts it uses)
CAPABILITIES = {
    "rag": (_rag_messages, 150, rag, ["rag-answer.system", "rag-answer.user"]),
    "refusal": (_refusal_messages, 60, refusal, ["assistant.system"]),
    "injection": (_injection_messages, 30, injection, ["injection-screen.user"]),
}


def load_golden(capability: str, root: Path = GOLDEN) -> tuple[list[dict], str]:
    raw = (root / f"{capability}.jsonl").read_bytes()
    return [json.loads(line) for line in raw.splitlines() if line.strip()], hashlib.sha256(raw).hexdigest()[:12]


def make_provider(target: str):
    t = TARGETS[target]
    if t["kind"] == "anthropic":
        # The gateway's setting (incident #15): the eval scores what clients get.
        return AnthropicProvider(os.environ.get("ANTHROPIC_API_KEY"), t["model"], timeout_s=120, thinking="disabled")
    return OpenAICompatProvider(os.environ.get(t["url_env"], t["url"]), t["model"], timeout_s=600, connect_timeout_s=5)


async def _complete(provider, messages, max_tokens, retries=3, backoff_s=2.0):
    for attempt in range(retries + 1):
        try:
            c = await provider.complete(messages, max_tokens=max_tokens, temperature=0.0)
            return c.content, None, {**c.usage.model_dump(), "finish_reason": c.finish_reason}
        except ProviderError as exc:
            if not exc.retryable or attempt == retries:
                return "", f"{exc.reason}: {exc}", None
            await asyncio.sleep(backoff_s * 2 ** attempt)


async def run_capability(provider, capability: str, items: list[dict], concurrency: int, progress=None) -> dict:
    build, max_tokens, scorer, _ = CAPABILITIES[capability]
    sem = asyncio.Semaphore(concurrency)
    results: list[dict | None] = [None] * len(items)

    async def one(i, item):
        async with sem:
            t0 = time.monotonic()
            output, error, usage = await _complete(provider, build(item), max_tokens)
            s = scorer.score(item, output)
            results[i] = {"id": item["id"], "output": output, "error": error, "usage": usage,
                          "seconds": round(time.monotonic() - t0, 2), **s, "item": item}
            if progress:
                progress(capability, sum(r is not None for r in results), len(items))

    await asyncio.gather(*(one(i, it) for i, it in enumerate(items)))
    metrics = scorer.aggregate(results)
    metrics["errors"] = sum(r["error"] is not None for r in results)
    # Answers cut off by max_tokens (incident #15): not gated, but shown, since
    # a cut-off answer measures the budget rather than the model.
    metrics["cut_off"] = sum(bool(r["usage"]) and r["usage"].get("finish_reason") in ("max_tokens", "length")
                             for r in results)
    return {"metrics": metrics, "items": [{k: v for k, v in r.items() if k != "item"} for r in results]}


async def run(target: str, only: list[str] | None = None, limit: int | None = None, provider=None) -> dict:
    caps = only or list(CAPABILITIES)
    provider = provider or make_provider(target)
    started = datetime.now(timezone.utc).isoformat(timespec="seconds")
    report = {
        "target": target, "about": TARGETS[target]["about"], "model": TARGETS[target]["model"],
        "started": started, "host": {"machine": platform.machine(), "cpu": _cpu_name()},
        "prompts": {}, "golden": {}, "capabilities": {},
    }
    t0 = time.monotonic()
    try:
        for cap in caps:
            items, golden_sha = load_golden(cap)
            items = items[:limit] if limit else items
            report["golden"][cap] = golden_sha if not limit else f"{golden_sha}-first{limit}"
            report["prompts"].update(prompts.sha(CAPABILITIES[cap][3]))
            report["capabilities"][cap] = await run_capability(
                provider, cap, items, TARGETS[target]["concurrency"], progress=_progress)
    finally:
        await provider.aclose()
    report["seconds"] = round(time.monotonic() - t0, 1)
    return report


def _cpu_name() -> str:
    try:
        for line in Path("/proc/cpuinfo").read_text().splitlines():
            if line.startswith("model name"):
                return line.split(":", 1)[1].strip()
    except OSError:
        pass
    return platform.processor() or "unknown"


def _progress(cap: str, done: int, total: int) -> None:
    if done == total or done % 10 == 0:
        print(f"  {cap}: {done}/{total}", file=sys.stderr, flush=True)


def summary_lines(report: dict) -> list[str]:
    lines = [f"{report['target']} ({report['model']}), {report['seconds']} s on {report['host']['cpu']}"]
    for cap, r in report["capabilities"].items():
        m = r["metrics"]
        rest = ", ".join(f"{k} {v}" for k, v in m.items() if k not in ("score", "n"))
        lines.append(f"  {cap:10} score {m['score']}  (n={m['n']}; {rest})")
    return lines


def main(argv=None) -> int:
    p = argparse.ArgumentParser()
    p.add_argument("--target", required=True, choices=sorted(TARGETS))
    p.add_argument("--only", action="append", choices=sorted(CAPABILITIES))
    p.add_argument("--limit", type=int, help="first N items per capability (smoke runs; never a baseline)")
    p.add_argument("--out", help="report path (default evals/reports/<target>.json)")
    args = p.parse_args(argv)
    report = asyncio.run(run(args.target, args.only, args.limit))
    out = Path(args.out or ROOT / "evals" / "reports" / f"{args.target}.json")
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(report, indent=1, ensure_ascii=False) + "\n")
    print("\n".join(summary_lines(report)))
    print(f"report: {out}")
    errors = sum(r["metrics"]["errors"] for r in report["capabilities"].values())
    if errors:
        print(f"{errors} items failed to get an answer: the scores are not a measurement", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
