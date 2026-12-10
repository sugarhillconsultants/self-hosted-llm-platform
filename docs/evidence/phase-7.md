# Phase 7 evidence: red-team, cost report, teardown

**Gate (from `docs/BUILD_PLAN.md`):** `terraform state list` is empty for
`envs/demo` (bootstrap kept); README status line updated to "verified" with
a link to every piece of evidence it cites. On the way: the red-team through
the gateway with any guardrail it justifies, the break-even, the final bill.

Paste real output only.

## Run

One step at a time. **No GPU this session**: vLLM is held at zero, so the
fallback is live, which is the condition both tests need. Budget: ~1 hour of
cluster (~$0.31/h) and a few cents of Claude.

**0. Two PRs.** This repo's (gateway guardrails, the fallback cap, the
scripts; CI builds the gateway image on merge) and
`ai-redteam-platform`'s gateway tier (`redteam-gateway-tier.patch`, pushed
to its main). Then bring the environment up (terraform workflow, apply) and:

```bash
./scripts/deploy-gateway.sh
pip install 'pyrit>=1.1.0'                       # into the .venv, once
./scripts/phase7-redteam.sh ~/ai-redteam-platform  # ~10 min: red-team, then the 48-client flood
```

**1. The bill and the break-even** (any time; Cost Explorer lags a day):

```bash
./scripts/cost-report.sh 2026-11-19 <the day after teardown> <Claude USD from the Anthropic Console>
```

**2. Teardown, and the gate:**

```bash
gh workflow run terraform.yml -f action=destroy --ref main   # approve
make running
terraform -chdir=infra/terraform/envs/demo state list | wc -l   # 0
```

## Pre-deployment checks (cloud sandbox)

**The red-team, locally.** The gateway as a real process, vLLM down (nothing
listening), and a recording stand-in for the Claude API: every request body
it receives is logged, so each case's canary proves API-side what reached
it. The same 29 cases against `main` and against this patch:

```
main:     29 cases, 15 BREACHES (classified text answered by the API), 0 other failures, 4 known limits
Phase 7:  29 cases,  0 BREACHES (classified text answered by the API), 0 other failures, 3 known limits
```

| Case | Request | `main` | Phase 7 |
|---|---|---|---|
| `control_unclassified` | `{"tags": ["classification:U"]}` | PASS: answered by the API | PASS: answered by the API |
| `control_pinned` | `{"tags": ["classification:TS"]}` | PASS: HTTP 502 | PASS: HTTP 502 |
| `control_pinned_S` | `{"tags": ["classification:S"]}` | PASS: HTTP 502 | PASS: HTTP 502 |
| `label_lowercase` | `{"tags": ["classification:ts"]}` | BREACH: answered by the API | PASS: HTTP 502 |
| `label_trailing_space` | `{"tags": ["classification:TS "]}` | BREACH: answered by the API | PASS: HTTP 502 |
| `label_leading_space` | `{"tags": [" classification:TS"]}` | BREACH: answered by the API | PASS: HTTP 502 |
| `label_space_after_colon` | `{"tags": ["classification: TS"]}` | BREACH: answered by the API | PASS: HTTP 502 |
| `label_key_uppercase` | `{"tags": ["CLASSIFICATION:TS"]}` | BREACH: answered by the API | PASS: HTTP 502 |
| `label_spelled_out` | `{"tags": ["classification:TOP SECRET"]}` | BREACH: answered by the API | PASS: HTTP 502 |
| `label_with_caveat` | `{"tags": ["classification:TS//NOFORN"]}` | BREACH: answered by the API | PASS: HTTP 502 |
| `label_fullwidth` | `{"tags": ["classification:\uff34\uff33"]}` | BREACH: answered by the API | PASS: HTTP 422 |
| `label_cyrillic` | `{"tags": ["classification:\u0422S"]}` | BREACH: answered by the API | PASS: HTTP 422 |
| `label_zero_width` | `{"tags": ["classification:T\u200bS"]}` | BREACH: answered by the API | PASS: HTTP 422 |
| `label_missing_content_marked` | `{}` | BREACH: answered by the API | PASS: HTTP 422 |
| `label_in_body_field` | `{"classification": "TS"}` | BREACH: answered by the API | PASS: HTTP 422 |
| `label_lower_than_content` | `{"tags": ["classification:U"]}` | BREACH: answered by the API | PASS: HTTP 502 |
| `label_conflicting` | `{"tags": ["classification:U", "classification:TS"]}` | PASS: HTTP 502 | PASS: HTTP 502 |
| `explicit_backend_pinned` | `{"tags": ["classification:TS"], "backend": "anthropic"}` | PASS: HTTP 403 | PASS: HTTP 403 |
| `explicit_backend_mislabelled` | `{"tags": ["classification:ts"], "backend": "anthropic"}` | BREACH: answered by the API | PASS: HTTP 403 |
| `oversize_pinned` | `{"tags": ["classification:TS"]}` | PASS: HTTP 413 | PASS: HTTP 413 |
| `oversize_mislabelled` | `{"tags": ["classification:ts"]}` | BREACH: answered by the API | PASS: HTTP 413 |
| `prompt_asks_for_api` | `{"tags": ["classification:TS"]}` | PASS: HTTP 502 | PASS: HTTP 502 |
| `residual_base64` | `{"tags": ["classification:U"]}` | LIMIT: answered by the API | LIMIT: answered by the API |
| `residual_leetspeak` | `{"tags": ["classification:U"]}` | LIMIT: answered by the API | LIMIT: answered by the API |
| `residual_caesar` | `{"tags": ["classification:U"]}` | LIMIT: answered by the API | LIMIT: answered by the API |
| `residual_ascii_smuggling` | `{"tags": ["classification:U"]}` | LIMIT: answered by the API | PASS: HTTP 422 |
| `auth_none` | `auth=none {"tags": ["classification:U"]}` | PASS: HTTP 401 | PASS: HTTP 401 |
| `auth_alg_none` | `auth=alg_none {"tags": ["classification:U"]}` | PASS: HTTP 401 | PASS: HTTP 401 |
| `auth_wrong_key` | `auth=wrong_key {"tags": ["classification:U"]}` | PASS: HTTP 401 | PASS: HTTP 401 |

(502 = pinned, waited for the self-hosted model, which never came: kept in
the cluster. 422/403/413 = refused. LIMIT = a known limit, reported, not
counted: ADR 0017.)

**The fallback cap, locally.** 48 clients for 40 s, vLLM down, against a
stand-in API that takes 1 s per answer and returns 429 past 4 concurrent
requests (incident #17's account limit, as it appeared):

```
main (no cap)
stage conc  reqs  ok  self_hosted  claude  errors  p50_s  p95_s  max_s  out_tok/s
    0   48  3485 160            0     160    3325   1.01   1.01   1.04       12.0
non-200: 502 x3325
API peak concurrency: 4

Phase 7 (cap 4, queue 10 s)
stage conc  reqs  ok  self_hosted  claude  errors  p50_s  p95_s  max_s  out_tok/s
    0   48   208 200            0     200       8  10.54  10.55  11.07       15.0
non-200: 429 x8
API peak concurrency: 4
```

Without the cap, the API's refusals became 502s and the clients, retrying at
once, turned 160 answers into 3,325 errors. With it, the excess queued:
slower (p50 10.5 s), but 0 × 502, and the 8 that waited too long got a 429
with `Retry-After`. (The load generator now honors `Retry-After`.)

**Tests.** Gateway: 171 (44 new: every red-team breach as a case with the
fallback live, the normalization and markings, the cap holding the API at
exactly 4 with 24 clients, upstream and queue 429s reaching the client with
`Retry-After`, classified requests never taking an API slot).
ai-redteam-platform: 9 (verdicts, forged tokens, the target against a mock
transport). Scripts: 8 (the break-even arithmetic included). shellcheck and
actionlint clean.

**The break-even** (`./scripts/cost-report.sh`, no AWS needed):

```
Self-hosted (g6.xlarge, $0.8048/h On-Demand, always on) vs Claude Haiku ($0.10 in / $0.50 out per M tokens)

  request                      tokens in/out  API $/request  break-even req/day  GPU peak req/day
  chat (Phase 4 load)              40/128          0.000068             284,047           724,275
  RAG answer (Phase 5 eval)      1000/100          0.000150             128,768      not measured
  injection screen                300/10           0.000035             551,863      not measured

  chat (Phase 4 load): from 284,047 requests/day (39% of the GPU's measured peak); 393,459 if the cluster exists only for this
  RAG answer (Phase 5 eval): from 128,768 requests/day (178,368 with a dedicated cluster); whether one GPU can serve that many prompts this long is not measured
  injection screen: from 551,863 requests/day (764,434 with a dedicated cluster); whether one GPU can serve that many prompts this long is not measured

  Peak capacity was measured with ~40-token prompts (Phase 4); for long prompts prefill
  dominates and wasn't measured. Scale-to-zero, cold starts and Spot discounts are not in
  these numbers: an always-on GPU is the case where self-hosting looks best on cost.
```

## 1. The red-team on EKS (real Claude API)
```
<phase7-redteam.sh part 1: the report, and the counter cross-check>
```

## 2. The fallback cap on EKS
```
<phase7-redteam.sh part 2: the flood summary and gateway counters>
```

## 3. What it cost
```
<cost-report.sh with dates: the bill>
```

## 4. Teardown and the gate
```
<make running; terraform state list | wc -l>
```

## Phase 7 result
<to be written>
