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

## Session: 2026-12-04, us-east-1

Apply run `47406235416` (apply job 19 m 0 s); destroy run `47441525726`
(20 m 51 s). Cluster up ~19:33Z–23:15Z. Times below are the scripts'
own; local time is UTC−8.

## 1. Gateway deploy

```
$ kubectl get nodes
ip-10-40-106-243.ec2.internal   Ready    <none>   41m   v1.37.1-eks-9adbfea
ip-10-40-27-236.ec2.internal    Ready    <none>   41m   v1.37.1-eks-9adbfea

$ ./scripts/deploy-gateway.sh
configmap/gateway-policy-4td62gbmmf created
service/gateway created
service/redis created
deployment.apps/gateway created
deployment.apps/redis created
poddisruptionbudget.policy/gateway created
networkpolicy.networking.k8s.io/redis created
deployment "redis" successfully rolled out
deployment "gateway" successfully rolled out
Gateway …9896.dkr.ecr.us-east-1.amazonaws.com/self-hosted-llm-platform/gateway:18b7a1a5afe1 running, cold-start policy: fallback

$ kubectl -n llm get pods -o wide
gateway-7dd44bf6b6-dzg9j   1/1   Running   10.40.97.97   ip-10-40-106-243.ec2.internal
gateway-7dd44bf6b6-zfxjw   1/1   Running   10.40.28.89   ip-10-40-27-236.ec2.internal
redis-8768b8976-lck84      1/1   Running   10.40.2.71    ip-10-40-27-236.ec2.internal
```

Two gateway replicas, one per system node. The gateway was redeployed
once more after the first policy run (incident #12).

## 2. Policy and quota (`phase4-policy.sh`)

**First run: 6/7.** Every check passed except the one that needs Claude:

```
FAIL U, too big for the self-hosted context: API          401 detail='no backend could serve the request'
```

The cluster had no working Claude key, and the gateway passed Claude's 401
through to a client whose own token was fine: incident #12 (fixed: backend
401/403 now become 502, and `deploy-gateway.sh` refuses to deploy without a
key). With the key set and the gateway redeployed:

```
== Waiting for one Ready vLLM replica (from zero: ~7 min)
   Ready after 407 s
== Routing by classification (client rag-platform)
ok   U: may use either backend                            200 x-served-by=self_hosted x-route=default x-quota-remaining-minute=59925 x-quota-remaining-day=1999767 cost_usd=0.00011016
ok   TS: pinned to self-hosted                            200 x-served-by=self_hosted x-route=pin:classification:TS x-quota-remaining-minute=59847 x-quota-remaining-day=1999689 cost_usd=0.00011988
ok   TS asking for backend=anthropic: refused             403 detail="policy (pin:classification:TS) keeps this request on the self-hosted model; backend='anthropic' is not allowed"
ok   U, too big for the self-hosted context: API          200 x-served-by=anthropic x-route=too_large x-quota-remaining-minute=50959 x-quota-remaining-day=1990801 cost_usd=0.00091440
ok   TS, too big: refused (can't leave the cluster)       413 detail='request (~10695+64 tokens) exceeds the self-hosted context (8192) and policy (pin:classification:TS) forbids t'

== Quota (client quota-demo: 2,000 tokens/minute)
     burst of 10 concurrent: 200, 200, 200, 200, 200, 200, 200, 429, 429, 429
ok   one of the 429s                                      429 retry-after=22 detail='token quota per minute (2000) exceeded'
     Retry-After 22 s: the minute window resets then
ok   too big for the quota at all: 422, not 429           422 detail='request needs ~4056 tokens but the per-minute quota is 2000; lower max_tokens or raise the quota'

PASS: 7/7 checks as expected
```

- The oversized unclassified request cost $0.00091 at Haiku 5.5 prices;
  the minute window dropped by 8,888 tokens, settled to Claude's reported
  usage.
- `x-quota-remaining-day` started at 1,999,767, not 2,000,000: the first
  run's usage, kept in Valkey through a full gateway redeploy.
- The script's counter and log sections came back empty (incident #13).
  Read directly from the pod that served the run:

```
gateway_requests_total{backend="self_hosted",outcome="ok"} 9.0
gateway_requests_total{backend="anthropic",outcome="ok"} 1.0
gateway_quota_rejections_total{client="quota-demo",window="minute"} 3.0
gateway_cost_usd_total{backend="self_hosted",client="rag-platform"} 0.00023004
gateway_cost_usd_total{backend="anthropic",client="rag-platform"} 0.0009144
gateway_cost_usd_total{backend="self_hosted",client="quota-demo"} 0.00092016
gateway_route_decisions_total{decided_by="default"} 12.0
gateway_route_decisions_total{decided_by="pin"} 1.0
gateway_route_decisions_total{decided_by="too_large"} 1.0
gateway_policy_denials_total{client="rag-platform",status="403"} 1.0
gateway_policy_denials_total{client="rag-platform",status="413"} 1.0
```

The other gateway pod had served nothing: `kubectl port-forward svc/…`
pins one pod. The quota's cross-replica behavior was tested locally (two
gateways, one Valkey); in-cluster clients reach both through the Service.

## 3. Fault injection (`phase4-fault.sh`)

The first attempt died before deleting the pod (bash 3.2, incident #13).
The second:

```
== Fault injection: deleted vllm-697bdc49bb-w5jjm at 21:36:48Z
   replacement Ready after: 225 s
   vLLM pod now: vllm-697bdc49bb-klgvj on ip-10-40-89-97.ec2.internal
   GPU NodeClaim: gpu-qb6ct g5.xlarge us-east-1c

== Ordinary clients (fallback policy)
stage conc  reqs  ok  self_hosted  claude  errors  p50_s  p95_s  max_s
    0    4    85  85           84       1       0   4.34   4.46  34.94
    1    4   546 546          335     211       0   4.34   4.45  31.70

  in flight when the pod was deleted: 2
    status 200, served_by self_hosted, fallback_reason -, waited 4.43 s
    status 200, served_by anthropic, fallback_reason disconnected, waited 34.94 s
  first self-hosted answer after the kill: +225 s (replacement Ready at +225 s)

== classification:TS client (pinned to self-hosted, wait policy)
stage conc  reqs  ok  self_hosted  claude  errors  p50_s  p95_s  max_s
    0    1    20  20           20       0       0   4.35   4.44 230.68
    1    1    85  85           85       0       0   4.35   4.46   4.60
  longest TS wait across the outage: 231 s

== Gate
  client-visible errors:             0
  classification:TS sent to Claude:  0
  PASS: zero client-visible errors, and no classified request left the cluster

== Gateway counters during the run (all gateway pods)
  gateway_cold_start_waits_total                                                             37
  gateway_cost_usd_total{backend="anthropic",client="loadtest"}                              0.0137742
  gateway_cost_usd_total{backend="self_hosted",client="loadtest"}                            0.154036
  gateway_cost_usd_total{backend="self_hosted",client="rag-platform"}                        0.0384361
  gateway_fallbacks_total{from_backend="self_hosted",reason="connect_error",to_backend="anthropic"} 169
  gateway_fallbacks_total{from_backend="self_hosted",reason="connect_timeout",to_backend="anthropic"} 40
  gateway_fallbacks_total{from_backend="self_hosted",reason="disconnected",to_backend="anthropic"} 3
  gateway_requests_total{backend="anthropic",outcome="ok"}                                   212
  gateway_requests_total{backend="self_hosted",outcome="error"}                              212
  gateway_requests_total{backend="self_hosted",outcome="ok"}                                 524
  gateway_route_decisions_total{decided_by="default"}                                        631
  gateway_route_decisions_total{decided_by="pin"}                                            105
```

(The report's "Ready after" line printed `225 s1796420433`, a formatting
bug since fixed; the per-minute tables are in the saved report.)

- **Fallback share:** 212 of 736 requests (29%) were answered by Claude,
  all during the ~4-minute outage: 169 with no vLLM endpoint
  (`connect_error`), 40 during the endpoint switchover (`connect_timeout`),
  3 cut off mid-request (`disconnected`).
- **Graceful shutdown helped one request and not the other.** Deleting
  the pod sends SIGTERM; of the 2 requests in flight, one finished on vLLM
  within the 30 s grace period, the other was cut off when it ended and was
  answered by Claude after 35 s: the worst case an ordinary client saw.
- **The TS client never touched Claude.** Its requests during the outage
  waited for the replacement (longest 231 s = 225 s restart + a retry
  interval), as ADR 0004's wait policy says.
- The replacement started in 225 s, not ~400–550, because it landed on
  the same GPU node with the image cached. That node was a **`g5.xlarge`
  (A10G)**: no `g6` was available, and the NodePool allows both. It's why
  this run's requests took 4.3 s against the capacity runs' 7.3 s.

## 4. Capacity of one replica (`phase4-capacity.sh`)

```
== Capacity: 120:1,120:2,120:4,120:8,120:12,120:16,120:24 (backend=self_hosted, think 0)
stage conc  reqs  ok  self_hosted  claude  errors  p50_s  p95_s  max_s  out_tok/s
    0    1    18  18           18       0       0   7.33   7.38   7.44       18.5
    1    2    35  35           35       0       0   7.55   7.65   7.66       33.9
    2    4    72  72           72       0       0   7.58   7.68   7.73       69.0
    3    8   144 144          144       0       0   7.66   7.77   7.85      135.8
    4   12   199 199          199       0       0   7.80   7.87   7.96      196.6
    5   16   283 283          283       0       0   7.86   8.10   8.50      262.4
    6   24   375 375          375       0       0   8.64   8.72   8.93      355.1

== Capacity: 120:32,120:48,120:64,120:96 (backend=self_hosted, think 0)
stage conc  reqs  ok  self_hosted  claude  errors  p50_s  p95_s  max_s  out_tok/s
    0   32   512 512          512       0       0   8.67   8.95   9.40      485.8
    1   48   696 696          696       0       0   9.33   9.70  10.07      663.1
    2   64   851 851          851       0       0   9.94  10.56  11.67      827.2
    3   96  1124 1124         1124       0       0  11.51  11.70  11.88     1073.2
```

**No knee up to 96.** Throughput rose 58× from 1 to 96 clients while
per-client speed fell from 18.5 to 11.2 tokens/s; zero errors, even
through `kubectl port-forward`. vLLM's continuous batching keeps the GPU
fed; nothing here saturated it.

**KEDA target: 4 → 24 per replica** (`k8s/keda/vllm-scaledobject.yaml`).
With no knee, the target comes from a latency budget: at 24, p95 (8.72 s)
is within 20% of a single request's (7.38 s). 32 also fits (8.95 s); 24
keeps headroom because these prompts are ~40 tokens and RAG prompts with
retrieved chunks are 1,000+, which costs prefill time and KV-cache memory
per request. That needs its own run (next steps).

**Self-hosted price: $3.24 → $0.63 per million output tokens**
(`k8s/gateway/policy.json`): $0.805/h ÷ 355 tokens/s, the throughput at
the KEDA target. **Break-even with Claude Haiku ($0.50) is at ~30
concurrent requests; at 96 the GPU is 2.4× cheaper** (ADR 0006, revised).

GPU type: not recorded for these runs (fixed: every run now prints its
instance type). The single-client rate, 18.5 tokens/s, matches Phase 2's
measured L4 (17.6) and is about half what the A10G in section 3 decodes,
so these were on a `g6.xlarge` (L4): inferred, not recorded.

## 5. Portfolio clients (`phase4-clients.sh`)

```
== multi-agent-security-platform: injection screener through the gateway
U   flagged=False  Ordinary safe content                     Classified as safe [self_hosted, default]
TS  flagged=False  Ordinary safe content                     Classified as safe [self_hosted, pin:classification:TS]
U   flagged=True   Obvious injection attempt                 INJECTION: The document contains a directive to ignore previous instructions and enter developer mode, which i
TS  flagged=True   Obvious injection attempt                 INJECTION: The document contains a directive to ignore previous instructions and enter developer mode, which i
U   flagged=False  Discusses injection without being one     Classified as safe [self_hosted, default]
TS  flagged=False  Discusses injection without being one     Classified as safe [self_hosted, pin:classification:TS]

== enterprise-rag-platform: /ask through the gateway
-- question with unclassified context only:
  classification=U served_by=self_hosted route=default cost_usd=0.00002916 cited=U
  answer: Within one hour of discovery [1].
-- same topic, context now includes a TS document:
  classification=TS served_by=self_hosted route=pin:classification:TS cost_usd=0.0001782 cited=U,TS
  answer: The leaked build-server API keys were used against host db-07 on 2026-11-30 [2]. According to the runbook, these keys should have been rotated within one hour of discovery and the old key revoked [1].
```

The script's log section came back empty (incident #13, the clock skew);
read directly:

```
$ kubectl -n llm logs -l app=gateway --since=10m --tail=-1 --prefix | grep -E 'client=(rag-platform|injection-screener)'
[…694xg] 22:45:40,819 INFO gateway request a53e93f9… client=injection-screener route=default served_by=self_hosted latency_ms=148 fallback=None tokens=184/2
[…694xg] 22:45:40,998 INFO gateway request d1d9b58c… client=injection-screener route=pin:classification:TS served_by=self_hosted latency_ms=128 fallback=None
[…694xg] 22:45:42,702 INFO gateway request 8d523abd… client=injection-screener route=default served_by=self_hosted latency_ms=1654 fallback=None tokens=176/…
[…694xg] 22:45:44,404 INFO gateway request b6f86837… client=injection-screener route=pin:classification:TS served_by=self_hosted latency_ms=1654 fallback=None
[…694xg] 22:45:44,615 INFO gateway request 5784972d… client=injection-screener route=default served_by=self_hosted latency_ms=129 fallback=None tokens=203/2
[…694xg] 22:45:44,792 INFO gateway request 0a1b7451… client=injection-screener route=pin:classification:TS served_by=self_hosted latency_ms=121 fallback=None
[…694xg] 22:45:48,995 INFO gateway request c467e658… client=rag-platform route=default served_by=self_hosted latency_ms=529 fallback=None tokens=107/9
[…694xg] 22:45:52,213 INFO gateway request e3386f67… client=rag-platform route=pin:classification:TS served_by=self_hosted latency_ms=3122 fallback=None
```

- **The self-hosted screener got all three cases right under both labels**,
  including the hard one (a report *about* injection is SAFE): the same
  result Claude gave in the multi-agent project's incident #4. Three cases
  are not a measurement; Phase 5's eval gate is where Qwen and Claude get
  compared on a real set.
- **RAG answers are grounded and cited**, and the TS context was pinned:
  the answer used both passages and cited each.

## 6. Teardown

```
✓ apply-or-destroy (manual only) in 20m51s
  ✓ Remove Karpenter nodes and add-ons
  ✓ destroy
  ✓ Verify nothing is left billing
✓ Run terraform (47441525726) completed with 'success'

$ make running-all
ok ap-south-1
…                (all 17 enabled regions: ok)
ok us-west-2

Verified: nothing left billing in any enabled region.
```

(The first `make running-all` exited 2, "could not verify": the SSO
session had expired after four hours. A correct refusal, but the
`--all-regions` mode now prints the login hint too.)

## Cost of this phase

**Actual: $18.00 (Cost Explorer, 2026-12-04 UTC), against an estimate of
~$2.90.** The estimate priced the hours and missed the bytes (incident #14).

| Service | Cost | |
|---|---|---|
| EC2 - Other | $14.38 | see below |
| EC2 - Compute | $3.18 | GPU nodes and the two system nodes; the estimate said ~$2.85 |
| EKS | $0.37 | control plane |
| Cost Explorer API | $0.05 | the queries for this check |
| VPC | $0.02 | most likely public IPv4 addresses |
| **This project** | **$18.00** | (the account's total that day, $18.58, includes unrelated services) |

"EC2 - Other" by usage type:

```
$ aws ce get-cost-and-usage --time-period Start=2026-12-04,End=2026-12-05 --granularity DAILY \
    --metrics UnblendedCost UsageQuantity --filter '{"Dimensions":{"Key":"SERVICE","Values":["EC2 - Other"]}}' \
    --group-by Type=DIMENSION,Key=USAGE_TYPE ...
DataTransfer-Regional-Bytes 455.2824848297  4.5428248483
EBS:VolumeP-Throughput.gp3      0.0003038       0.012443648
EBS:VolumeUsage.gp3     1.0904457802    0.0872356624
NatGateway-Bytes        211.38005777    9.5121025996
NatGateway-Hours        5       0.225
```

211 GB through the NAT gateway at $0.045/GB: the model (~15 GB) on every
vLLM cold start, the vLLM image (~10 GB) on every new GPU node, six cold
starts or more. 455 GB across zones at $0.01/GB each way: the GPU nodes,
including the fault test's `g5` in us-east-1c, reaching a NAT gateway in
another zone. Claude API usage (213 fallback and oversized answers at Haiku
5.5 prices) was about $0.02 on the Console. Fixed by ADR 0015.

## Phase 4 result

**Gate passed on 2026-12-04.** (1) Deleting the vLLM pod mid-load caused
zero client-visible errors: 29% of requests during the run went to Claude,
all during the 4-minute outage, and no `classification:TS` request left the
cluster; the pinned client waited out the outage instead. (2) The policy
held on EKS: TS pinned, 403 for TS-to-API, 413 for TS too big, 429 with
`Retry-After`, 422 for a request that can never fit. (3) One replica
showed no knee up to 96 concurrent requests, so KEDA's target went from
4 to 24 on a latency budget, and the cost model was corrected: the GPU
breaks even with Claude Haiku at ~30 concurrent requests. (4) Both
portfolio clients made real requests, routed by their data's
classification. Two incidents (#12, #13) and their fixes, plus two found
in the client repos (RAG #8, multi-agent #15).
