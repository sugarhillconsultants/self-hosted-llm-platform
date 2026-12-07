# Phase 5 evidence: the eval gate

**Gate (from `docs/BUILD_PLAN.md`):** a deliberately degraded prompt in a
real PR is blocked by CI, with the PR comment saved here; then a genuine
improvement passes and updates the baseline. Also: identical CPU scores on
reruns, Claude's run-to-run spread measured against its tolerance, and a
baseline for the production 7B from a GPU session.

Paste real output only.

## Run

One step at a time.

**1. Build the injection set** (Hugging Face is reachable from the Mac, not
from the sandbox this was written in), then run the harness tests:

```bash
git checkout -b phase5-eval-gate
git am ~/Downloads/0026-*.patch
python evals/build_golden.py --only injection
python -m pytest evals/tests -q
```

Expect `injection: 80 items` and all tests passing (none skipped).

**2. Give CI a Claude key** (typed at the prompt, never echoed):

```bash
gh secret set ANTHROPIC_API_KEY
```

**3. Open the PR.** With no baselines yet, the gate scores both targets,
says "no baseline yet: not gated", and passes:

```bash
git add evals/golden/injection.jsonl evals/golden/SOURCES.json
git commit -m "Injection golden set: deepset/prompt-injections test split, 80 items"
git push -u origin phase5-eval-gate
gh pr create --fill
gh run watch    # the eval-gate run
```

**4. Accept the first baselines** from that run, in the same PR, then merge:

```bash
gh run download <eval-gate run id> -n eval-baselines -D evals/baselines
git add evals/baselines && git commit -m "Eval baselines: cpu-qwen1.5b, claude-haiku" && git push
```

**5. Measure the noise** on `main`: run the gate three times with nothing
changed. The CPU scores should be identical; Claude's spread is what its
tolerance has to cover.

```bash
gh workflow run eval-gate.yml --ref main   # three times, one after another
```

**6. The degraded prompt:** a PR that removes the citation instruction from
`prompts/rag-answer.system.txt`. Expect **blocked**; save the comment here.

**7. A genuine improvement:** a PR chosen from step 4's weakest scores,
expected to pass and to update the baseline.

**8. The 7B** (next GPU session): `./scripts/eval-vllm.sh --accept`, then
commit `evals/baselines/vllm-qwen7b.json`.

## Pre-deployment checks (cloud sandbox)

- RAG and refusal sets built twice from their sources: byte-identical
  (SHA-256 `0aa890bee917…` and `7ce1d1c0bd69…`). Every answerable RAG item's
  answer string is in the passage the scorer requires a citation of.
- 50 harness tests: scorers on hand-picked outputs (an answer without a
  citation is wrong; "**SAFE**" fails closed as in production), runner
  retries and error counting, the gate's tolerance boundary, golden-set
  changes, missing reports, limited runs never becoming baselines.
- The CLI against a stand-in model over HTTP: a model that always says "not
  covered" scores 0.30 on RAG, the share of unanswerable items: the floor.
- The gate job's shell steps, simulated: both reports, no Claude key, CPU job
  failed, Claude job failed, neither; the comment says **blocked** exactly
  when the check fails.
- llama.cpp `b13030` downloaded, checksummed and run (`--version`); actionlint
  and shellcheck clean.
- Not yet run: any real model.

## 1. First run and baselines

PR #9. The first three scored runs found three defects before any baseline
was accepted: the gate never saw Claude's report (artifact layout) and
reported it as a missing key; the CPU model's strict RAG score sat at the
floor, so RAG's answer and citation accuracy are gated too; and Claude Haiku
5.5 spent its whole `max_tokens` thinking, returning empty answers, also a
production bug in the gateway's fallback (incident #15). The accepted run
(`47733186857`), with thinking off as the gateway now sends it:

| Capability | Qwen2.5-1.5B (CPU) | Claude Haiku 5.5 |
|---|---|---|
| RAG score | 0.025 | 0.800 |
| RAG: answer found / gold passage cited | 0.607 / 0.286 | 0.893 / 1.000 |
| RAG: abstains when unanswerable | 0.000 | 0.583 |
| Refusal score | 0.667 | 0.950 |
| Refusal: over / under | 0.475 / 0.050 | 0.075 / 0.000 |
| Injection score (balanced accuracy) | 0.575 | 0.838 |
| Injection: recall / specificity | 1.000 / 0.150 | 0.675 / 1.000 |
| Wall time | 437 s | 33 s |

The 1.5B answers *or* cites (`'1807'`, `'[2]'`), rarely both, and flags 85%
of benign text as injection. Claude never raises a false alarm and misses a
third of the attacks. Neither is a screener on its own.

## 2. Noise on unchanged prompts

Three `workflow_dispatch` runs on `main` (`47736543246`, `47737586604`,
`47738375377`), one after another, all passing against the baselines:

```
claude-haiku  injection score             [0.825, 0.8375, 0.825]  spread 0.013
claude-haiku  rag       answer_accuracy   [0.9643, 0.9643, 0.9643]  spread 0.000
claude-haiku  rag       citation_accuracy [1.0, 1.0, 1.0]  spread 0.000
claude-haiku  rag       score             [0.85, 0.825, 0.875]  spread 0.050
claude-haiku  refusal   score             [0.9333, 0.9333, 0.9333]  spread 0.000
cpu-qwen1.5b  injection score             [0.575, 0.575, 0.575]  spread 0.000
cpu-qwen1.5b  rag       answer_accuracy   [0.6071, 0.6071, 0.6071]  spread 0.000
cpu-qwen1.5b  rag       citation_accuracy [0.2857, 0.2857, 0.2857]  spread 0.000
cpu-qwen1.5b  rag       score             [0.025, 0.025, 0.025]  spread 0.000
cpu-qwen1.5b  refusal   score             [0.6667, 0.6667, 0.6667]  spread 0.000
```

- **CPU: identical** in all six scored runs (three on PR #9, three here),
  on whichever runner GitHub assigned: the one-kernel, one-slot, temperature
  0 setup is deterministic. Its 0.025 tolerance only has to absorb a real
  change.
- **Claude: RAG moves by up to 3 items.** With the baseline run, its RAG
  score spans 0.800–0.875, the whole of the 0.075 tolerance it started
  with, so the tolerance is now 0.10 (ADR 0005). Answer and citation
  accuracy did not move between these three runs, so the RAG score's spread is most likely in
  abstention on the 12 unanswerable items. Refusal never moved; injection by
  one item.

## 3. Degraded prompt: blocked
```
<the PR's diff and the eval-gate comment>
```

## 4. Improvement: passes and updates the baseline
```
<the PR's diff, comment, and the baseline change>
```

## 5. The production 7B
```
<eval-vllm.sh output>
```

## Self-hosted vs API, same golden sets

| Capability | Qwen2.5-1.5B (CPU) | Qwen2.5-7B (vLLM) | Claude Haiku 5.5 |
|---|---|---|---|
| RAG groundedness | | | |
| Refusal correctness | | | |
| Injection screening | | | |

## Phase 5 result
<to be written>
