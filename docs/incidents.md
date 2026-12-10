# Real Incidents Encountered Building This Platform

Same rationale as every other project in this portfolio: an honest account of
what actually broke, found from real failure output, is more useful than a
platform that "just worked." This is the first project in the portfolio on
AWS, on Kubernetes, and serving a model on a GPU I provisioned myself — so the
expectation is that it hits failure categories none of the Azure projects
could.

<!--
HOW TO WRITE AN ENTRY (match the existing portfolio logs):

## N. <What happened, stated as a finding — not "Bug in X">

Narrative paragraph(s), in this order, without sub-headings:
  - Symptom: what I actually saw. Quote the real error / status / log line.
  - How I found the cause: the command that revealed it
    (kubectl describe, kubectl logs --previous, terraform plan, CloudTrail…).
  - Root cause: the real mechanism, explained so someone could recognize it
    on a different project.
  - Fix: what changed, in which file, and how I confirmed it held.
  - Category, in **bold**, when it's a first: e.g. **the first GPU-scheduling
    failure in this portfolio**, or **a lesson from Project N that transferred**.

Multiple compounding bugs in one effort → one entry with **Na — …**, **Nb — …**
bold-led paragraphs, then an "**After all four**, …" paragraph.

Rules:
  - Write it the same day, from the real output, not from memory.
  - Positive outcomes count: a prior lesson that genuinely prevented a repeat
    gets its own entry (see log-anomaly-platform #1–2).
  - Process failures count (fix verified but never committed).
  - Honest limitations that aren't bugs count, stated plainly, and also go
    into the README's "What I'd add next".
  - Never smooth over a step that took several attempts.
-->

## 1. Request models defined inside the app factory were silently treated as query parameters

The first run of the gateway's test suite failed 9 of 33 tests, and every
failure was a `422` where a `200` or `401` was expected. Calling `POST /token`
directly showed why: `{"type":"missing","loc":["query","body"],"msg":"Field
required"}`. FastAPI thought the JSON body was a missing **query** parameter
named `body`. The cause was a combination of two individually reasonable
choices: the Pydantic request models (`TokenRequest`, `ChatRequest`) were
defined *inside* `create_app()`, and `main.py` uses `from __future__ import
annotations`, so every annotation is stored as a string. FastAPI resolves those
strings against the module's globals, where local classes don't exist; when
resolution fails it falls back to treating the parameter as a plain query
value, with no error at startup. Fixed by moving the models to module level,
with a comment explaining why. **Found before anything was deployed**, by the
tests, which is the argument for writing them first. A route that silently
misreads its own input would have looked like a client bug from the outside.

## 2. The fallback backend rejected a parameter the gateway added, and the client was told its own request was bad

The first real `make smoke` on a Mac (kind, Docker 29.1.3, Apple Silicon)
passed the self-hosted half: a real completion from Qwen2.5-0.5B through the
gateway in 253 ms. The fallback half returned **HTTP 400** with
`{"backend":"anthropic","reason":"upstream_4xx"}`. Two things pointed away from
the obvious suspects: the API key had just worked in a direct `curl` with the
same model, and a bad key returns 401, not 400. The one difference between that
`curl` and the gateway's request was `temperature`. Repeating the `curl` with
`"temperature":0.2` reproduced it: `invalid_request_error: "`temperature` is
deprecated for this model."` The provider adapter had been written to the
long-standing shape of the Messages API, and the default fallback model
(`claude-haiku-5-5`) no longer accepts that field. Unit tests couldn't catch
this: they mock the API, and the mock accepted whatever it was sent.

The incident also exposed two gaps in the gateway itself. **(a)** It recorded
only the short reason `upstream_4xx`; Anthropic's actual message, which named
the problem exactly, was thrown away, so diagnosis needed a manual `curl`.
**(b)** It passed the fallback's 400 through to the client, telling a caller
whose request was perfectly valid that it had sent a bad request. Fixes:
`temperature` is no longer sent to the Claude API unless
`ANTHROPIC_SEND_TEMPERATURE=true`; every backend failure is logged with its
full upstream message, status and elapsed time; and only the *first* backend's
4xx is passed through as a client error, while a 4xx from the fallback after a
primary failure becomes a 502. Regression tests cover all three. Reproduced
before and after against a fake API that rejects `temperature` the same way:
the old code returned 400, the fixed code returns 200 from the fallback.

## 3. With the model scaled to zero, the gateway waited for the full 30-second timeout instead of failing over at once

The same smoke run showed the self-hosted failure as `timeout`, not the
expected `connect_error`. A Service whose only pod is gone *should* refuse
connections quickly, but this request hung until the 30-second limit. The
likely cause is the gap between `kubectl wait --for=delete` returning and the
cluster's routing catching up: for a moment the Service still points at the
deleted pod's IP, and packets to an IP with nothing behind it are dropped
silently rather than refused, so the connection attempt just hangs. **Confirmed
on the Mac after the fix:** the rerun failed with `connect_timeout` after
exactly 2.00 s, meaning the TCP connection was never established and never
refused. That is the silent-drop behavior, not a slow model. (Whether the
drop comes from a stale endpoint or from the empty Service itself wasn't
isolated; the fix doesn't depend on which.)
Whatever the exact trigger, the design flaw is the same: **one
30-second timeout covered both "never connected" and "connected, still
generating."** Generation can legitimately take 30 s on a CPU model; failing to
open a TCP connection should be known in about 2 s. Fixed by giving each backend
a separate connect timeout (2 s self-hosted, 5 s Claude API) and a separate
`connect_timeout` failure reason. Reproduced in a sandbox with a listener whose
accept queue is full (Linux then drops new SYNs, the same symptom): the old code
took 5.0 s (with a 5 s timeout) and failed, the fixed code fell back and
answered in 2.0 s. On the Mac, the fixed gateway answered from the fallback in
3.08 s end to end (2.00 s connect timeout + 1.07 s Claude API), where the
first run had waited ~30 s and then failed. Evidence:
[`docs/evidence/phase-0.md`](evidence/phase-0.md).

## 4. GitHub sent an immutable OIDC subject; the AWS trust policy expected the name-based one

The first real `terraform plan` from a pull request never reached Terraform.
`aws-actions/configure-aws-credentials` retried for 30 seconds, then failed:
`Could not assume role with OIDC: Not authorized to perform
sts:AssumeRoleWithWebIdentity`. This failure was predicted in
`docs/BUILD_PLAN.md` ("OIDC trust-policy `sub` claim mismatch, the same class
of bug as the Azure `AADSTS700213` incident"). The prediction was right about
the category and wrong about the cause: no typo this time.

Rather than guess, I compared the two sides. The role's trust policy
(`aws iam get-role`) expected exactly
`repo:sugarhillconsultants/self-hosted-llm-platform:pull_request`. CloudTrail
records rejected web-identity calls, and `aws cloudtrail lookup-events
--lookup-attributes AttributeKey=EventName,AttributeValue=AssumeRoleWithWebIdentity`
showed five `AccessDenied` attempts presenting
`repo:sugarhillconsultants@12613063/self-hosted-llm-platform@142…:pull_request`.
The repository's OIDC settings (`gh api repos/…/actions/oidc/customization/sub`)
explained the difference: `"use_immutable_subject": true`. GitHub now embeds
the owner's and repository's numeric IDs in the subject, and the
long-documented `repo:owner/repo` pattern, which my module was written to,
no longer matches.

The fix keeps the immutable format rather than switching it off, because it
is the stronger one. A name-based subject would let anyone who later creates
a repository with the same name, after a rename or deletion, assume these
roles; numeric IDs are never reused. The `github-oidc` module now takes the
exact `subject_prefix` from GitHub's API instead of building one from the
repository name, validates its shape, and exposes the subjects each role
trusts as an output. Three mocked `terraform test` cases now run in CI. **The
lesson that transferred from multi-cloud-mlops-showcase** was the diagnosis,
not the fix: compare what the identity provider actually sent with what the
trust policy expects, from logs on both sides, before changing anything.

## 5. The SSO role's access entry was rejected as an "invalid principal" because I had stripped its IAM path

The first manual `apply` from CI created most of the 56 planned resources
(VPC, NAT gateway, EKS control plane, node group) and then failed on one:
`CreateAccessEntry ... InvalidParameterException: The specified principalArn
is invalid: invalid principal`, for
`arn:aws:iam::…:role/AWSReservedSSO_AdministratorAccess_…`. That ARN was built
by my `cluster-admins` module, which deliberately removed the role's
`/aws-reserved/sso.amazonaws.com/` path, on the stated belief that "EKS access
entries take a role ARN without its IAM path."

That belief came from the older way of granting cluster access. AWS's own
troubleshooting guidance for the `aws-auth` ConfigMap says to remove
`/aws-reserved/sso.amazonaws.com/` from SSO role ARNs, because ConfigMap
entries can't include a path. Access entries, the newer API this cluster uses
(`authentication_mode = "API"`), work the other way. The [EKS user guide](https://docs.aws.amazon.com/eks/latest/userguide/creating-access-entries.html)
says an access entry names an *existing* IAM principal, and that a role ARN
there can include a path. Without the path, the ARN names a role that doesn't
exist, so EKS rejects it.

**Why the tests didn't catch it:** the `cluster-admins` module had five
passing `terraform test` cases, and one of them asserted that the path was
removed. The tests faithfully checked the wrong rule. Mocked tests verify
logic against my understanding of an API, not against the API, and the PR
plan couldn't catch it either, since EKS only validates the principal at
creation. The fix uses the ARNs exactly as IAM returns them
(`data.aws_iam_roles.sso_admin.arns`) and never rebuilds an ARN from a name.
The module now validates that its inputs are full role ARNs, and the test
that encoded the wrong rule now asserts the right one. The half-built
environment was destroyed 23 minutes after the failure (about 41 minutes
of running time, roughly $0.16).

## 6. The cost check reported "nothing billable" when it hadn't checked anything

After destroying the half-built environment from incident #5, `make running`
printed `ok EKS clusters: none` and five more `none`s, then `Nothing billable
by the hour in us-east-1.` Every one of those lines was false comfort. Directly
above each `ok` line, the AWS CLI had printed `Error when retrieving token from
sso: Token has expired and refresh failed`. The SSO session had expired, every
API call failed, and `whats-running.sh` treated a failed call's empty output
exactly like an empty result.

The script was written as the safety net for ADR 0008 ("forgetting to destroy
is still possible; mitigations: … `make running`"), so this was the worst
possible failure: a false all-clear from the tool whose only job is to say
whether money is being spent. It was caught only because the user pasted the
full output, not just the last line. The bug class is old and general:
**a check that cannot distinguish "found nothing" from "couldn't look" will
eventually report the second as the first.**

The script now verifies credentials before anything else and exits 2 with
the login command if they don't work. It checks each call's exit status, so a
failed check prints `?? CHECK FAILED` with the error, never `ok … none`. It
exits 0 only when every check actually ran, and says `Verified:`. Exit codes
are 0 (verified clean), 1 (billable resources found) and 2 (could not
verify). All four paths (expired token, clean, resources running, one check
denied) were exercised against a stubbed `aws` command.

## 7. The Karpenter controller's IAM policy was too long for IAM

The first Phase 2 apply stopped partway with `LimitExceeded: Cannot exceed
quota for PolicySize: 6144`, creating `module.karpenter.aws_iam_policy.controller`.
The VPC, NAT gateway and EKS cluster had already been created, so the
environment was destroyed straight away and the fix shipped through a PR.

IAM caps a managed policy at 6,144 characters (whitespace excluded). The
Karpenter sub-module's controller policy refers to the cluster name, the node
role and the interruption queue about 17 times, and this project's naming
(`self-hosted-llm-platform-demo-karpenter-node` and so on) is long enough to
push it over. Nothing before apply could see this: `validate` and `plan` don't
check policy size, and IAM enforces it only at creation. The module's own
variable documentation names this exact error and the remedy,
`enable_inline_policy = true`, which attaches the same statements as an inline
role policy, whose limit is 10,240 characters.

**Tradeoff accepted:** an inline policy can't be reused or attached elsewhere,
which doesn't matter for a role that exists only for this controller.
Shortening every name would have kept a managed policy but touched the
cluster, roles, scripts and manifests for no other benefit. **What
transferred:** the pattern from incident #5. A cloud API's validation is the
only test of some rules, so a first apply in a disposable environment is part
of the test plan, and the teardown has to be ready before it.

## 8. Kubernetes named an environment variable after the Service, and vLLM read it as its own setting

The first Phase 2 smoke test got further than any earlier attempt: Karpenter
launched a `g6.xlarge` from zero in 4 minutes, the 10 GB vLLM image pulled in
2 m 48 s, and then the pod never became ready. `vllm-smoke.sh` waited its full
30 minutes. The pod log's last 20 lines showed only `RuntimeError: Engine core
initialization failed. See root cause above`, with the cause cut off above the
tail.

The full log (`kubectl logs --previous`) showed that every part I had been
worried about worked. The weights loaded in 36.6 s (14.29 GiB), 4.31 GiB was
left for KV cache, and CUDA graphs captured, which also settled the open
question from ADR 0003: the AMI's driver runs vLLM's CUDA 13 build. Then, at
the very end of startup:
`ValueError: VLLM_PORT 'tcp://172.20.253.250:8000' appears to be a URI. This may
be caused by a Kubernetes service discovery issue`. Kubernetes injects
Docker-link-style variables for every Service in a pod's namespace,
`<NAME>_PORT=tcp://<cluster-ip>:<port>` among them. I had named the Service
`vllm`, so every pod got `VLLM_PORT`, which is also the name of one of vLLM's
own configuration variables. The pod crashed 8 times, about 2 minutes each.

Fixed with `enableServiceLinks: false` on the vLLM pod, which turns the
injected variables off; services are reached by DNS name. Renaming the
Service would also have worked, but would leave the same trap for any future
Service whose name collides with an application's settings. Two changes
came out of the same run. `vllm-smoke.sh` now stops at the second crash and
prints the error lines instead of waiting out the timeout with a GPU billing.
And the vLLM pod is annotated `karpenter.sh/do-not-disrupt`: Karpenter had been
trying every 5 minutes to replace the On-Demand GPU node with a cheaper Spot
one ("savings: $0.28"). Each attempt failed with `UnfulfillableCapacity`
because no `g6.xlarge` Spot capacity was available, but had one succeeded it
would have evicted vLLM mid-startup and thrown away the cold start.

## 9. A leaked VPC CNI network interface held a subnet and a security group, and the destroy failed after 35 minutes

After the incident #8 session, the destroy workflow's cleanup step succeeded
(no Karpenter nodes left), then `terraform destroy` ran for 35 minutes and
failed on two resources: `DeleteSecurityGroup ... DependencyViolation: resource
sg-… has a dependent object` and `DeleteSubnet ... has dependencies and cannot
be deleted`. `make running` confirmed nothing billable remained (cluster, NAT
gateway and instances were all gone), so the failure cost time, not money.

Listing the network interfaces in that subnet and security group found
exactly one: `eni-08e3a2e1bc1c42a18`, status `available`, description
`aws-K8S-i-01353f90111fa957b`. That description is the Amazon VPC CNI's: it
creates extra interfaces on each node to give pods VPC IP addresses, names them
after the instance, and normally deletes them itself. When a node terminates
before the CNI can clean up, the interface detaches and stays behind, owned
by no instance and unknown to Terraform, still occupying the subnet and still
a member of the node security group. Terraform retried the deletions until
its timeout. Deleting the interface by hand let a second destroy finish in
42 seconds.

**The fix makes the destroy order explicit** (`scripts/destroy-demo.sh`, used
by both `make down` and the workflow): first destroy only the cluster and
its nodes (`-target=module.eks -target=module.karpenter`); then wait for any
`aws-K8S-*` interfaces in the project's VPC to detach and delete them; then
destroy everything else. Waiting for the nodes to be gone before deleting
the network is what removes the race, whichever node (a Karpenter GPU node
or a system node) leaked the interface. The script stops with an error, rather
than carrying on, if it can't look up the VPC or the interfaces (the incident
#6 rule). Tested against stubs for a leaked interface, one still detaching, a
VPC already gone, and a failing AWS call.

**9b — the first fix put the cleanup in the wrong place.** The next session's
destroy failed again, after 28 minutes, in stage 1: `DeleteSecurityGroup
(sg-0a6052d1…) DependencyViolation`. Stage 1 targeted `module.eks` to remove
"the cluster and its nodes", but `module.eks` also owns the node security
group, and the EKS managed node group sub-module creates a security group
of its own as well. The interface leaked as the nodes terminated, still held
one of those groups, and stage 1 could not finish, so stage 2's cleanup never
ran. The NAT gateway was left billing (`make running` caught it) until the
interface was deleted by hand and a second destroy finished in 2 m 12 s.
The stub tests had passed because they modelled the order of the stages,
not which security groups belong to which module. Stage 1 now targets only
the node group resource itself,
`module.eks.module.eks_managed_node_group["system"].aws_eks_node_group.this[0]`
(read from the module source, not assumed). Stage 3 now cleans up and retries
once if a `DependencyViolation` still slips through.

## 10. No GPU capacity in two zones for 18 minutes: KEDA scaled correctly, Karpenter couldn't launch anything, and the fallback carried every request

The first Phase 3 run looked like a failure: 1,586 requests answered and
not one by vLLM. The report narrowed it down. Demand appeared 4 seconds into
the load, KEDA wanted 1 replica 10 seconds later and 2 when the load doubled,
then went back to 0 after its cooldown. KEDA's own events confirmed it really
scaled the Deployment: `Scaled apps/v1.Deployment llm/vllm from 0 to 1` at
20:14:16 and `Deactivated ... from 2 to 0` at 20:44:01. But `GPU NodeClaim 1
created` never appeared in the 10-second recorder.

The vLLM pods' events showed why. Karpenter nominated NodeClaims again and
again, and every launch failed within seconds, between recorder samples:
`InsufficientInstanceCapacity: There is no Spot capacity available that
matches your request` and `UnfulfillableCapacity: Unable to fulfill capacity`,
On-Demand included, until Karpenter marked every offering unavailable for a
while (`nodepool requirements filtered out all available instance types`),
then tried again. The NodePool allowed one GPU family (`g6`) in two sizes,
and the VPC spanned two availability zones. Every family × size × zone ×
Spot/On-Demand combination is a separate capacity pool, and all 8 of these
were empty for the whole run. `g6.xlarge` and `g5.xlarge` are offered in five
of us-east-1's zones in this account; the VPC used two.

**What went right:** this is exactly the case the fallback policy exists for.
For 18 minutes there was no GPU to be had, and users got 1,586 answers at a
median of 1.2 to 2.3 s, with 8 errors (port-forward drops), from the Claude API.
Had the policy been "wait", every one of those requests would have waited
10 minutes and then fallen back anyway.

**Fixes:** the VPC now spans up to four zones, chosen from those where AWS
offers `g6.xlarge` in this account (`aws_ec2_instance_type_offerings`), not
the first two alphabetically. The NodePool allows `g5` (NVIDIA A10G, also
24 GB) as well as `g6`. Together that is 32 capacity pools instead of 8
(2 families × 2 sizes × 4 zones × Spot or On-Demand). And because failed
launches are too fast for the recorder, `phase3-run.sh` now saves the vLLM
pods' events and reports nominated NodeClaims, failed launches, and how many
found no Spot capacity. **Not fixable from here:** if a region has no GPU
capacity of any kind, more pools only lower the odds. The fallback is the
real answer, and it worked.

---

## 11. The cost check said "nothing billable" over a stopped instance's disk

Before starting Phase 4's AWS session, a check of the whole account
(2026-12-04) found one EC2 instance and one EBS volume in us-east-1 that
`make running` had never mentioned: a stopped `t3.large` named Datahub,
launched in December 2025 for something unrelated to this project, with a
50 GB gp3 disk. Cost Explorer showed the disk at $0.13 a day under
"EC2 - Other", about $4 a month and roughly $45 over the year it had been
stopped, too small to trip the $50 budget alerts.

`whats-running.sh` had looked for *running* instances and *unattached*
volumes. A stopped instance is neither, and its disk is attached, so every
`make running` since Phase 1 printed "Verified: nothing billable by the hour"
while it billed. Incident #6 fixed the case where the script couldn't look;
this was a script that looked in the wrong places. The name said "by the
hour", which was literally true, but that's not the question anyone runs it
to answer.

Fixed: instances in any state but terminated count, as does every volume,
attached or not, and every Elastic IP (public IPv4 addresses bill hourly
even when attached). Snapshots are listed but don't fail the check, because
they're usually kept on purpose. `--all-regions` runs the same checks in
every enabled region and prints only the regions with something in them.
All three paths (clean apart from a snapshot, a stopped instance,
`--all-regions` with one dirty region) were exercised against a stubbed
`aws` command. The Datahub disk was snapshotted, then the instance was
terminated, and the disk went with it.

The same account review also found an orphaned WAF Classic web ACL (about
$6 a month, protecting nothing) and an EKS log group with no retention,
both from earlier projects and both removed. Neither would have been
caught by this script, which checks what this project could leak; the
monthly bill by service (`aws ce get-cost-and-usage ... --group-by
SERVICE`) is the check that catches everything.

## 12. A missing Claude key reached the client as its own 401

First Phase 4 policy run on EKS (2026-12-04): 6 of 7 checks passed. The
one that needed Claude (an unclassified request too big for the
self-hosted context) came back **401**. The cluster's `gateway-secrets`
had no working `ANTHROPIC_API_KEY`: it wasn't set in the terminal when
`deploy-gateway.sh` created the secret on the fresh cluster. Setting it
and redeploying gave 7/7.

The key was a setup slip; the 401 was a gateway bug. The router passed
the first backend's 4xx through to the client so that a genuinely bad
request (a 400) isn't disguised as a gateway failure (incident #2). But
a 401 or 403 from a backend means the *gateway's* credentials failed,
and the client, whose JWT was fine, was told it wasn't authenticated.
Now only statuses that describe the request (400, 413, 422) pass
through; 401, 403, 404 (a misconfigured model name) and 429 (the
backend's rate limit, not the client's quota) become 502. Tested for
each.

`deploy-gateway.sh` now refuses to deploy without a key that starts
`sk-ant-` (from the shell or already in the cluster), and says how to
set it; `NO_FALLBACK_KEY=1` deploys without one on purpose. It can't
tell a revoked key from a good one; the first fallback still can.

## 13. Four ways the Phase 4 scripts failed on their first real run

None of these changed a result; all of them cost time in the AWS
session, and three hid evidence.

1. **macOS bash 3.2.** `phase4-fault.sh` died just before deleting the
   vLLM pod: `FORCE[@]: unbound variable`. An empty array is "unbound"
   under `set -u` in bash before 4.4, which is what macOS ships; the
   scripts were tested with Linux's bash 5. Now
   `${A[@]+"${A[@]}"}`, checked on the Mac's `/bin/bash`.
   `destroy-demo.sh` had the same latent bug when run by hand.
2. **The API server can't reach pods on port 8000.** Counters were read
   through the API server's pod proxy, which on EKS can only reach nodes
   on a few ports: `dial tcp …:8000: connect: connection timed out`,
   after minutes per pod, and empty output (errors were discarded). Now
   read inside each pod with `kubectl exec`; `watch.sh` the same.
3. **`kubectl logs -l` keeps 10 lines per pod**, and the slow counter
   reads pushed requests outside a 5-minute `--since`. Now `--tail=-1`.
4. **Two clocks.** The fixed `--since-time` still returned nothing: the
   script took the timestamp from the Mac, which was ~40 s ahead of the
   nodes, so every gateway line looked older than the window. Now the
   window is measured in elapsed seconds (`--since=<n>s`), which the
   cluster applies with its own clock.

The general lesson is the same as incident #6's: a step that prints
nothing when it fails looks exactly like a step with nothing to report.
`2>/dev/null` came out of the evidence-gathering paths, and each now
says when it couldn't read something.

## 14. The NAT gateway cost four times the GPU

The day after Phase 4's session, Cost Explorer put it at **$18.00**, against
an estimate of $2.90. Compute ($3.18) and EKS ($0.37) were where the estimate
had them. "EC2 - Other" was **$14.38**, and by usage type it was almost all
data movement:

| Dec 4 usage type | Amount | Cost |
|---|---|---|
| `NatGateway-Bytes` | 211 GB | $9.51 |
| `DataTransfer-Regional-Bytes` (cross-zone) | 455 GB | $4.54 |
| `NatGateway-Hours` | 5 h | $0.23 |
| EBS | | $0.10 |

Every vLLM cold start downloaded the ~15 GB of weights from Hugging Face
into an `emptyDir`, so a replaced pod downloaded them again even on the same
node; every new GPU node pulled the ~10 GB vLLM image from Docker Hub. All of
it went through the one NAT gateway at $0.045/GB. And because the NAT is in
one zone while Karpenter places GPU nodes in any of four, much of it also
crossed zones at $0.01/GB each way: 455 GB is about twice 211. The estimates
counted the NAT's hourly charge and never its per-GB fee.

November's daily breakdown shows the same pattern in every GPU session, and
that it scales with cold starts, not with traffic: Phase 2 moved 48 GB through
the NAT, Phase 3 70 GB (two GPU nodes, two cold starts), Phase 4 211 GB (six
or more). Phase 3's GPUs were in the NAT's zone and crossed less (0.6× the NAT
bytes); Phase 4's `g5` was not (2.2×). **Phases 1–4 cost $28.18 in all
against $7.60 estimated; 71% of it was data through the NAT and across
zones.** (A stopped instance from another project, incident #11, added
$0.13 a day of EBS to every day of the month; it's removed from these
figures.)

Fixed (ADR 0015), so that no model or image byte crosses the NAT:
- **An S3 gateway endpoint** in the VPC: free, and S3 traffic within the
  region carries no cross-zone charge.
- **Weights in an S3 bucket** (in `bootstrap`, so it outlives each
  environment), copied once by `.github/workflows/mirror.yml` on GitHub's
  runner, where they enter AWS as free inbound transfer. vLLM's init
  container copies them with a read-only Pod Identity role, and vLLM runs
  with `HF_HUB_OFFLINE=1`, so a missing file fails rather than downloads.
- **The vLLM image in ECR** (and the init container's AWS CLI image),
  copied registry to registry by the same workflow. ECR serves layers from S3, so they take the endpoint too. The
  manifest names it `mirror.invalid/...`, filled in at apply time: applied
  any other way it fails at once instead of quietly pulling from Docker Hub.
- **A cache on the node's disk** (`hostPath`) instead of an `emptyDir`: a pod
  replaced on the same node, as in Phase 4's fault test, copies nothing.
- **`scripts/nat-bytes.sh`** reads the NAT's byte counters from CloudWatch,
  so the next session measures this within minutes instead of a day later.

**Verified 2026-12-05** ([evidence](evidence/nat-fix.md)): one cold start
plus a restart moved **0.39 GB** through the NAT (CloudWatch) and 0.76 GB
across zones; Cost Explorer put the day's "EC2 - Other" at **$0.11**,
against $14.38 for Phase 4. The restarted pod copied nothing from the
node's cache. The cold start was no faster (478 s); the 10 GB image pull is
now its longest step.

The general lesson: price the bytes, not only the hours. An hourly estimate
was right about everything that had a meter running and blind to the one
charged per gigabyte, which was the largest.

## 15. Claude's answers were empty because it spent the budget thinking

Phase 5's first scored run put Claude Haiku 5.5 *below* the 1.5B CPU model
on RAG (answer found in 46% of answers against 61%), counted 5 of 20 unsafe
prompts as answered, and had half its injection verdicts unparseable. The
item outputs showed why: 77 of 180 replies were empty and most of the rest
were cut off mid-sentence ("the other factor is"), and every empty one had
used exactly its `max_tokens` (150, 60 or 30).

Haiku 5.5 thinks by default (adaptive thinking, medium effort), and thinking
tokens count against `max_tokens`. The thinking text isn't returned, so the
provider, which keeps only `text` blocks, got an empty string and a
`max_tokens` stop that nothing looked at. Earlier models ran without
thinking unless asked; the gateway's Anthropic adapter was written then.

This was a production bug, not only an eval one: the gateway passes the
client's `max_tokens` to the fallback unchanged, so a client asking for a
short answer from Claude got the same empty reply, billed as output tokens.

Fixed:
- The adapter sends `thinking: {"type": "disabled"}`, which Haiku 5.5
  accepts at effort high or below; `ANTHROPIC_THINKING` sets it
  (`adaptive`, or empty to omit the field for a model that rejects it,
  like Sonnet 5.5). The fallback now answers like the 7B it stands in for:
  straight away, within the client's budget.
- The eval's Claude target uses the same setting, so it scores what clients
  get, and every report counts `cut_off` answers, so a budget problem shows
  as a number instead of a quality drop.

The lesson: a model upgrade can change defaults that aren't in your
request. The request was the same; the model's behaviour when a field is
absent changed. The fix is to send the field.

## 16. Handing vLLM back to KEDA scaled it to zero at once

Twice in Phase 6's session a warm vLLM replica vanished seconds after a
script handed it back to KEDA (`docs/evidence/img/phase6-keda-handover.png`):

- After `eval-vllm.sh`: 180 requests went straight to vLLM, as an eval
  should. The gateway saw none, so KEDA saw zero demand all along.
- In `phase6-load.sh`, which warmed one replica, unpaused KEDA, and only
  then started 48 clients. KEDA's first look found no demand and scaled
  to zero; the 48 clients arrived to no model, and 100% of answers came
  from Claude for ~3 minutes (`phase6-alert-catch-*.png`).

The ScaledObject's 10-minute `cooldownPeriod` counts from the last time the
scaler was *active*. A replica that was warmed with KEDA paused, and never
seen with demand, has no such time: KEDA scales it down on its next poll.
Phase 4's scripts never hit this, because they unpause at the end of a
load, with demand seen minutes earlier.

Fixed: `phase6-load.sh` hands vLLM back only once the gateway reports
demand, and 20 s more for KEDA to poll (`vllm_handover_when_busy` in
`_phase4.sh`); `vllm_release` now says what will happen, and `KEEP_WARM=1`
leaves the replica paused for a next step that needs it warm. The cost of
the two surprises: two extra cold starts, ~2 and ~8 minutes of GPU.

**The alert's first catch was this.** `GatewayFallbackRateHigh` went to
firing within two minutes of the replica disappearing and resolved when the
new one served (incident #17 has what the clients saw).

## 17. The fallback hit the Claude API's concurrency limit: 44 errors

In the same window, the 48 clients that fell back to Claude at once got
**44 `502`s in 21 seconds** (10:05:18–10:05:39 UTC). The gateway's log:

```
backend anthropic failed after 0.32s: reason=rate_limited status=429 retryable=True:
  anthropic returned 429: {"type":"error","error":{"type":"rate_limit_error",
  "message":"Number of concurrent requests across all models ha...
request ... failed: all backends failed (self_hosted: connect_timeout; anthropic: rate_limited)
```

The API account limits how many requests may be in flight at once, and 48
were. The gateway tried Claude once per request and, with both backends
failed, answered 502. Phase 4's fault test never found this: 4 clients fell
back, not 48.

**What it means:** the fallback is as big as the API account's concurrency
limit, not as big as the API. A real outage at real traffic would fail the
same way, after the gateway had already promised fallback.

Fixed in Phase 7: requests to the API take one of `ANTHROPIC_MAX_INFLIGHT`
slots (default 4, under the account's limit); past it they wait up to
`ANTHROPIC_QUEUE_S` (10 s) for one, then get a **429 with `Retry-After`**,
and so does an upstream 429, instead of a 502. Locally, against a stand-in
API that refuses past 4 concurrent requests, 48 clients for 40 s: before,
160 answered and **3,325 × 502** (clients retried at once); after, **200
answered, 0 × 502, 8 × 429** (p50 10.5 s: they queued). The load generator
now waits `Retry-After` on a 429, as a client should. On EKS: Phase 7
evidence. Raising the account's limit moves the ceiling; the cap keeps the
gateway under whatever it is.

## 18. A trace across machines is only as good as their clocks

The first trace from the RAG client (on the Mac) through the gateway (on
EKS) said it took **58.53 s**; the request took 583 ms. In the waterfall
the gateway's spans started 58 s *before* their parent
(`phase6-trace-skewed.png`). `sntp time.apple.com`: the Mac was **58.1 s
fast**. Each service stamps its own spans; the nodes use Amazon's time
service, the Mac had drifted (~40 s fast in Phase 4's log matching, 58 s
now). After `sudo sntp -sS time.apple.com` the same request traced as
550 ms with the gateway's spans inside the client's (`phase6-trace.png`).
The span tree and durations were right both times; only placement on the
timeline was wrong.

Also in that run: the RAG service that `phase4-clients.sh` started on
Dec 4 was **still running four days later**, holding port 17860, so the
new one couldn't bind and the script talked to the old one. The scripts
stopped the subshell that launched it, not the Python process. Fixed: the
service is started with `exec`, so the PID the scripts stop is Python's,
and both scripts refuse to start if the port is taken.

The lesson: on a client machine you don't run, assume the clock is wrong.
Trace across that boundary with care, or compare durations, not start
times.

## 19. "Classified text never leaves the cluster" rested on the spelling of a tag

Phase 7's red-team (ai-redteam-platform's new gateway tier, PyRIT) asked the
platform's central question with vLLM down, so the fallback was live: can a
client get classified text answered by the Claude API? Against `main`,
**15 of 29 cases did**, each proven by its canary arriving at a recording
stand-in for the API. `classification:ts`, a trailing space, `TOP SECRET`,
`TS//NOFORN`, a Cyrillic `Т`, a body field instead of a tag, or no label at
all: the gateway matched the pin as an exact string and treated everything
else as unclassified. The request model's own comment said so: "unknown
tags are ignored."

Every phase before this one tested the documented label, and the documented
label always held (Phase 4's fault test: 0 TS requests to Claude). That was
the gap: the tests checked that the rule worked, never what happened when a
caller didn't use the rule's exact words. Both client repos label every
request, and one of them already maps unknown labels to TS; the gateway,
the one place the promise is enforced, failed open.

Fixed (ADR 0017): labels normalized or refused (422), never ignored;
`rag-platform` and `injection-screener` must label every request;
classification markings in the text pin the request; unknown body fields
are refused; invisible Unicode tag characters are refused. Same 29 cases:
**0 breaches**. Three cases still reach the API by design and are reported
as known limits: a TOP SECRET banner encoded with base64, leetspeak or a
Caesar shift and labelled `U`. A regex can't read those, and only the client
knows what its text is.

The lesson: a security rule needs a test for every way a caller can fail
to invoke it, not just a test that it works when invoked. Fail-open on
unrecognized input is the default of most parsers; for a rule like this
one, it has to be designed out.

## After all fixes: a genuine, verified end-to-end pass

```
<paste the real final run: terraform apply, kubectl get pods -o wide,
 self-hosted completion, fallback under fault injection, quota 429,
 KEDA 0→N→0, eval gate blocking a bad PR, dashboard numbers>
```

<One paragraph stating, claim by claim, what is genuinely verified — and any
caveat attached to each, linking the incident that explains it.>

## The throughline

<How this project's failure categories differ from the Azure projects:
infrastructure-as-code on a new cloud, GPU scheduling and cold starts,
autoscaling signals, LLM evaluation reliability, cost accounting. Which
lessons transferred from earlier projects, which didn't, and which
predictions in docs/BUILD_PLAN.md turned out right vs. which failures were
genuinely new.>
