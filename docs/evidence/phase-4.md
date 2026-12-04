# Phase 4 evidence: routing, quotas, cost, and a pod killed mid-load

**Gate (from `docs/BUILD_PLAN.md`):** (1) fault injection: zero
client-visible errors, the fallback share from the gateway's counters, no
`classification:TS` request reaching Claude; (2) the pin, 403, 413 and a
quota `429` with `Retry-After`; (3) the capacity knee, and KEDA's target set
from it; (4) a real request from each portfolio client in the gateway logs.

Paste real output only. Trim account IDs to the last four digits.

## Run

One step at a time; each waits for the previous one.

```bash
export AWS_PROFILE=llm-platform && aws sso login
source .venv/bin/activate
export ANTHROPIC_API_KEY=sk-ant-...     # your real key, typed or pasted locally only
git checkout main && git pull           # the apply builds the image for this commit

gh workflow run terraform.yml -f action=apply     # approve; wait for success
gh run watch
aws eks update-kubeconfig --region us-east-1 --name self-hosted-llm-platform-demo
./scripts/deploy-gateway.sh             # 2 gateway replicas, Valkey, policy ConfigMap

./scripts/phase4-policy.sh              # warms vLLM (~7 min), then <1 min of requests
./scripts/phase4-fault.sh               # ~14 min: pod deleted at +120 s
./scripts/phase4-capacity.sh            # ~14 min: concurrency 1 -> 24
./scripts/phase4-clients.sh ../enterprise-rag-platform ../multi-agent-security-platform   # ~2 min

gh workflow run terraform.yml -f action=destroy   # approve; separately
gh run watch && make running-all
```

`phase4-clients.sh` needs both client repos cloned next to this one with
their gateway patches applied, and the RAG service's light web deps in
`.venv`; it prints the `pip install` line if they're missing.

Run the four scripts back to back: vLLM stays warm between them (each
pauses KEDA at one replica and hands it back at the end), so only the first
pays the cold start. Expected cost (estimate): cluster ~1.5 h (~$0.35), one
`g6.xlarge` ~0.9 h (~$0.75), Claude fallback during the fault test (a few
hundred short answers, cents at Haiku 5.5 prices).

## Pre-deployment checks (cloud sandbox, no AWS access)

- Gateway: 117 tests (58 before this phase). New: routing precedence (pins
  beat explicit choices and preferences in any tag order; 403, 413), quota
  windows, rollback of refused reservations, settle and refund, concurrent
  reservations can't overspend, fail-open on a store outage, the Redis store
  against fakeredis and a real `redis-server` (including key expiry and a
  0.5 s timeout to an unreachable Redis), a TS request with vLLM down never
  reaching the API provider, a pod dropped mid-request (`disconnected`).
- Regression caught while wiring it up: a policy file's default cold-start
  silently overrode `COLD_START_POLICY`, which would have broken
  `deploy-gateway.sh --policy wait`. Now the file overrides it only where a
  client or tag says so; tested.
- Local end to end: two real gateway processes, a real `redis-server`, a
  fake vLLM and a fake Claude API.
  - `policy_demo.py`: 7/7 as expected; the fake Claude API received exactly
    one request (the oversized unclassified one).
  - Shared quota: 10 concurrent `quota-demo` requests split across both
    gateways: 7 allowed in total (2,000 tokens/min ÷ ~284 reserved each), not
    7 per gateway.
  - Fault injection (fake vLLM SIGKILLed mid-load, restarted 25 s later):
    0 client-visible errors; the 4 requests in flight fell back with
    `disconnected`; the TS request in flight waited 32 s and was answered
    by self-hosted; 0 TS requests reached the fake Claude API.
- Manifests: all overlays render (kustomize 5.7.1) and validate
  (kubeconform, strict); the EKS overlay adds the policy ConfigMap, Valkey,
  its NetworkPolicy and a PodDisruptionBudget, with 2 gateway replicas.
- Not yet done: anything on EKS.

## 1. Gateway deploy

```
<deploy-gateway.sh output; kubectl -n llm get pods -o wide>
```

## 2. Policy and quota (`phase4-policy.sh`)

```
<policy_demo.py output, counter deltas, gateway log lines>
```

## 3. Fault injection (`phase4-fault.sh`)

```
<fault report: per-minute tables, in-flight requests, Gate lines, counter deltas>
```

## 4. Capacity of one replica (`phase4-capacity.sh`)

```
<stage table with out_tok/s>
```

Knee: <concurrency>. KEDA target changed from 4 to <n> in
`k8s/keda/vllm-scaledobject.yaml`; self-hosted price updated in
`k8s/gateway/policy.json` from <tokens/s at the knee>.

## 5. Portfolio clients

```
<phase4-clients.sh output: screener verdicts per label, the two /ask results, gateway log lines>
```

Before AWS, both clients ran against two local gateway processes (real
Redis, fake vLLM and fake Claude API):
- RAG `/ask` with unclassified context: `classification=U`, served by
  self-hosted, `route=default`; with a TS chunk in the context:
  `classification=TS`, `route=pin:classification:TS`; 0 calls to the fake
  Claude API.
- Injection screener, 3 documents × U/TS: each request tagged with its
  label, every TS one `pin:classification:TS`. With the fake vLLM killed,
  the U document fell back to the fake Claude API (1 call) and the TS one
  waited out the wait window (~55 s with the local 60 s setting), got 502,
  and was excluded: fail closed, nothing classified sent out.
- Found on the way, in the client repos: the injection screener had been
  sending authorized S/TS documents to the Claude API to screen them
  (multi-agent incident #15), and the RAG service's unpinned FastAPI
  would have broken its Space on the next rebuild (RAG incident #8).

## 6. Teardown

```
<destroy run, make running>
```

## Cost of this phase

| Item | Window (UTC) | Hours | Rate | Est. cost |
|---|---|---|---|---|
| Cluster | | | ~$0.23/h | |
| GPU node | | | | |
| Claude API | | | | |
