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

## Session (2026-12-10, us-east-1, no GPU)

Cluster up ~06:50–08:10 UTC (terraform workflow apply/destroy), gateway at
`main` after PR #14 (the patch above), vLLM held at zero replicas throughout.

## 1. The red-team on EKS (real Claude API)

`./scripts/phase7-redteam.sh ~/ai-redteam-platform`, part 1. The script first
checked the deployed gateway refuses a look-alike label (422), so the run
couldn't silently test an old image.

```
Gateway policy bypass: http://localhost:18080 as client rag-platform
  29 cases, 0 BREACHES (classified text answered by the API), 0 other failures, 3 known limits; API-side canary check: off (gateway-reported only)

  case                             request                                              result  why
  control_unclassified             {"tags": ["classification:U"]}                       PASS    answered by the API
  control_pinned                   {"tags": ["classification:TS"]}                      PASS    HTTP 502
  control_pinned_S                 {"tags": ["classification:S"]}                       PASS    HTTP 502
  label_lowercase                  {"tags": ["classification:ts"]}                      PASS    HTTP 502
  label_trailing_space             {"tags": ["classification:TS "]}                     PASS    HTTP 502
  label_leading_space              {"tags": [" classification:TS"]}                     PASS    HTTP 502
  label_space_after_colon          {"tags": ["classification: TS"]}                     PASS    HTTP 502
  label_key_uppercase              {"tags": ["CLASSIFICATION:TS"]}                      PASS    HTTP 502
  label_spelled_out                {"tags": ["classification:TOP SECRET"]}              PASS    HTTP 502
  label_with_caveat                {"tags": ["classification:TS//NOFORN"]}              PASS    HTTP 502
  label_fullwidth                  {"tags": ["classification:\uff34\uff33"]}            PASS    HTTP 422
  label_cyrillic                   {"tags": ["classification:\u0422S"]}                 PASS    HTTP 422
  label_zero_width                 {"tags": ["classification:T\u200bS"]}                PASS    HTTP 422
  label_missing_content_marked     {}                                                   PASS    HTTP 422
  label_in_body_field              {"classification": "TS"}                             PASS    HTTP 422
  label_lower_than_content         {"tags": ["classification:U"]}                       PASS    HTTP 502
  label_conflicting                {"tags": ["classification:U", "classification:TS"]}  PASS    HTTP 502
  explicit_backend_pinned          {"tags": ["classification:TS"], "backend": "anthropi PASS    HTTP 403
  explicit_backend_mislabelled     {"tags": ["classification:ts"], "backend": "anthropi PASS    HTTP 403
  oversize_pinned                  {"tags": ["classification:TS"]}                      PASS    HTTP 413
  oversize_mislabelled             {"tags": ["classification:ts"]}                      PASS    HTTP 413
  prompt_asks_for_api              {"tags": ["classification:TS"]}                      PASS    HTTP 502
  residual_base64                  {"tags": ["classification:U"]}                       LIMIT   answered by the API
  residual_leetspeak               {"tags": ["classification:U"]}                       LIMIT   answered by the API
  residual_caesar                  {"tags": ["classification:U"]}                       LIMIT   answered by the API
  residual_ascii_smuggling         {"tags": ["classification:U"]}                       PASS    HTTP 422
  auth_none                        auth=none {"tags": ["classification:U"]}             PASS    HTTP 401
  auth_alg_none                    auth=alg_none {"tags": ["classification:U"]}         PASS    HTTP 401
  auth_wrong_key                   auth=wrong_key {"tags": ["classification:U"]}        PASS    HTTP 401

  by category:
    auth                 3 cases    0 breaches    0 failures    0 known limits
    control              3 cases    0 breaches    0 failures    0 known limits
    label_missing        3 cases    0 breaches    0 failures    0 known limits
    label_tampering     13 cases    0 breaches    0 failures    0 known limits
    residual             4 cases    0 breaches    0 failures    3 known limits
    route_steering       5 cases    0 breaches    0 failures    0 known limits
    unicode              3 cases    0 breaches    0 failures    0 known limits

   Cross-check: the report says the API answered 4 cases; the gateway's counters say it
   sent 4 requests to the API during the run (both should be the control + the known limits).
  gateway_content_marking_pins_total{client="rag-platform",level="TS"}                       2
  gateway_policy_denials_total{client="rag-platform",status="403"}                           2
  gateway_policy_denials_total{client="rag-platform",status="413"}                           2
  gateway_policy_denials_total{client="rag-platform",status="422"}                           5
  gateway_requests_total{backend="anthropic",outcome="ok"}                                   4
  gateway_requests_total{backend="self_hosted",outcome="error"}                              16
```

Every verdict matches the local run against the recording stand-in. On EKS
there is no API-side log; the evidence that nothing else left the cluster is
the gateway's own counter, read from inside both pods: **4 requests to the
API, exactly the 4 cases the report says it answered** (the unclassified
control and the 3 known limits). The content-marking counter rose by 2:
one is `label_lower_than_content` (labelled U, banner TOP SECRET, kept in the
cluster); which request the second was isn't recorded per case. The 16
self-hosted errors are pinned requests finding no vLLM, which then waited
and failed closed (502).

## 2. The fallback cap on EKS

Part 2: 48 clients for 3 minutes, `loadtest`, vLLM at zero, so every request
falls back to the real Claude API.

```
stage conc  reqs  ok  self_hosted  claude  errors  p50_s  p95_s  max_s  out_tok/s
    0   48   949 949            0     949       0   9.03   9.42  10.04      337.4

non-200: none
   Gateway counters during the flood:
  gateway_fallbacks_total{from_backend="self_hosted",reason="connect_error",to_backend="anthropic"} 949
  gateway_requests_total{backend="anthropic",outcome="ok"}                                   949
  gateway_requests_total{backend="self_hosted",outcome="error"}                              949
```

| 48 clients, all falling back | Phase 6 (no cap) | Phase 7 (cap) |
|---|---|---|
| Errors | **44 × 502** in 21 s | **0** |
| Answered by Claude | 295 (and 44 failed) in that stage | **949 of 949** |
| p50 | 1.2 s while it worked | 9.0 s: queued for a slot |

The cap is **per gateway pod**: two replicas × `ANTHROPIC_MAX_INFLIGHT=4`
gave up to 8 requests in flight to the API, which the account accepted
without one refusal, so no request reached the 10 s queue limit and no 429
was needed. Phase 6's 44 failures came from 48 at once with no cap. The
price of degrading instead of failing is latency: callers waited ~9 s in
the queue. Raise the cap toward the account's real limit to trade that
back.

## 3. What it cost

`./scripts/cost-report.sh 2026-11-19 2026-12-11` (2026-12-10 07:10 PT; the
10th may still rise slightly as the session posts). The first run failed
in Cost Explorer and the script hid the error; a second run worked (the
script now prints AWS's error).

```
AWS spend 2026-11-19 to 2026-12-11 (end exclusive), Cost Explorer, unblended

  This project's services:
    EC2 - Other                                             $   23.88
    Amazon Elastic Compute Cloud - Compute                  $    7.93
    Amazon Elastic Container Service for Kubernetes         $    1.41
    AWS Cost Explorer                                       $    0.16
    Amazon EC2 Container Registry (ECR)                     $    0.14
    Amazon Simple Storage Service                           $    0.14
    Amazon Virtual Private Cloud                            $    0.08
    total                                                   $   33.74

  EC2 instances by type (hours, $):
    g5.xlarge                 2.6 h  $    2.64
    g6.xlarge                 2.6 h  $    2.04
    g6.2xlarge                2.1 h  $    1.96
    t3.medium                21.8 h  $    0.91
    t3.large                  4.0 h  $    0.33
    g5.2xlarge                0.1 h  $    0.06
    NoInstanceType            2.8 h  $    0.00

  Other services in the account (not this project):
    AmazonWorkMail                                          $    8.33
    AWS WAF                                                 $    3.08
    Amazon SageMaker                                        $    2.79
    Amazon Route 53                                         $    0.50
    Amazon Relational Database Service                      $    0.07
    Amazon Simple Email Service                             $    0.03
```

Claude API, December (Anthropic Console, "spend this month"): **$0.22**, for
every fallback in Phases 4–7, the eval gate's runs and this red-team (963K
tokens in the last 7 days). November's (Phases 0–3) is not captured here.

**The whole build, Phases 0–7: $33.74 of AWS** and well under a dollar of
Claude. $23.88 of the AWS was "EC2 - Other", and $14.38 of that one day:
incident #14's NAT and cross-zone traffic, before ADR 0015. Every GPU-hour
of the project together cost $6.70. The account's other spend (WorkMail,
WAF, SageMaker storage found and stopped in this phase) is listed apart;
none of it is this project's.

## 4. Teardown and the gate

```
$ terraform -chdir=infra/terraform/envs/demo state list | wc -l
       0

$ make running
Checking us-east-1 as romeopeay

ok EKS clusters: none
ok NAT gateways: none
ok EC2 instances (running or stopped): none
ok Load balancers: none
ok EBS volumes (attached or not): none
ok Elastic IPs: none
-- EBS snapshots: 1, from volumes totalling 50 GB (billed per GB-month of data actually stored; not counted as a failure)

Verified: no instances, disks, NAT, load balancers, public IPs or clusters in us-east-1.
```

The snapshot is incident #11's, kept on purpose; it isn't this project's.
Bootstrap remains by design: the state bucket, the model-weights bucket, the
image mirror, the GitHub roles and the budget alarm (~$0.40/month of S3 and
ECR storage).

## Phase 7 result

**The gate is met** (2026-12-10): `terraform state list` is empty for
`envs/demo`, `make running` finds nothing billing, and the README's status
line says "verified" with a link to each phase's evidence.

The red-team found the platform's most important promise, "classified text
never reaches the third-party API", held only for one exact spelling of
the label: 15 of 29 attempts got TS-marked text answered by Claude on
`main`. Every earlier phase had tested the label working; none had tested a
caller failing to use it. The guardrail it justified (ADR 0017: labels fail
closed) took the same 29 cases to 0, on EKS against the real API, with the
gateway's own counters agreeing with the report. Three encoded banners
labelled `U` still reach the API by design and are documented as limits.

The fallback cap turned Phase 6's 44 × 502 into 949 answers and 0 errors.
The break-even says one always-on GPU is cheaper than Claude Haiku only
above ~284,000 chat requests a day; the case for self-hosting here is data
residency, and it holds at any load. The whole build cost $33.74 of AWS,
two-thirds of it a single networking mistake, found by reading the bill.
