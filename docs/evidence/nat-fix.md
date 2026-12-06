# Evidence: the model and image without the NAT gateway (incident #14)

**Gate (from `docs/BUILD_PLAN.md`):** one vLLM cold start from zero on the
new path, with `scripts/nat-bytes.sh` showing under 1 GB through the NAT
gateway for the session; the next day, Cost Explorer showing no
`NatGateway-Bytes` or `DataTransfer-Regional-Bytes` beyond cents.

**Before (Cost Explorer, "EC2 - Other"):** Phase 2 48 GB through the NAT,
Phase 3 70 GB, Phase 4 211 GB plus 455 GB across zones ($14.05 of a
$18.00 day).

Paste real output only. Trim account IDs to the last four digits.

## Run

One step at a time; each waits for the previous one.

**1. Merge through a pull request, not straight to `main`,** so the
`terraform` workflow plans the demo environment on the PR. The environment
is destroyed, so the plan shows everything to create; check that it includes
`aws_vpc_endpoint.s3`, `aws_iam_role.vllm`, `aws_iam_role_policy.vllm_models`
and `aws_eks_pod_identity_association.vllm`, and no errors.

**2. Bootstrap** (from the Mac; it holds what outlives the environment):

```bash
export AWS_PROFILE=llm-platform && aws sso login
cd infra/terraform/bootstrap
terraform init -backend-config="bucket=self-hosted-llm-platform-tfstate-$(aws sts get-caller-identity --query Account --output text)"
terraform plan     # expect: 9 to add (the bucket and its 4 settings, 2 ECR repositories with lifecycle policies), 0 to change, 0 to destroy
terraform apply
cd ../../..
```

**3. Mirror** the two images (vLLM, and the AWS CLI for the init container) and the weights (GitHub's runner; no cluster needed,
~20–40 minutes):

```bash
gh workflow run mirror.yml    # approve it in aws-demo
gh run watch
```

**4. A cold start on the new path:**

```bash
gh workflow run terraform.yml -f action=apply    # approve; wait
gh run watch
aws eks update-kubeconfig --region us-east-1 --name self-hosted-llm-platform-demo
./scripts/vllm-smoke.sh --keep
```

**5. The node-disk cache:** replace the pod on the same node.

```bash
kubectl -n llm delete pod -l app=vllm
kubectl -n llm rollout status deploy/vllm --timeout=15m
kubectl -n llm logs -l app=vllm -c fetch-model --tail=2
```

**6. Measure, then tear down:**

```bash
kubectl -n llm scale deployment/vllm --replicas=0
./scripts/nat-bytes.sh 3
gh workflow run terraform.yml -f action=destroy  # approve; separately
gh run watch && make running-all
```

**7. The next day,** Cost Explorer for the session's date:

```bash
AWS_PAGER="" aws ce get-cost-and-usage --time-period Start=<day>,End=<day+1> --granularity DAILY \
  --metrics UnblendedCost UsageQuantity --filter '{"Dimensions":{"Key":"SERVICE","Values":["EC2 - Other"]}}' \
  --group-by Type=DIMENSION,Key=USAGE_TYPE \
  --query 'ResultsByTime[].Groups[?to_number(Metrics.UnblendedCost.Amount) > `0.001`].[Keys[0],Metrics.UsageQuantity.Amount,Metrics.UnblendedCost.Amount]' --output text
```

## Pre-deployment checks (cloud sandbox, no AWS access)

- Terraform formatted (`tofu fmt -check`, same syntax); `validate` and the
  plan run in CI on the PR, since the provider registry isn't reachable here.
- Manifests: `k8s/vllm` and `overlays/vllm-autoscaled` render and validate
  (kustomize, kubeconform strict).
- The init container's script, run with a stand-in `aws`: first start
  copies, a restart on the same node copies nothing, a revision that isn't
  in S3 fails with "run the mirror workflow".
- `apply_vllm` with stand-ins: fills in the account's registry for both
  images; refuses when either isn't in ECR or the weights aren't in S3.
- The init container's AWS CLI image is mirrored too, so a wrong tag fails in
  the mirror workflow, before any GPU session, and its pull avoids the NAT.
- `scripts/mirror_model.py` against moto's S3 and a fake Hugging Face: copies
  everything, a rerun copies nothing, a truncated file is copied again, a
  branch name in place of a commit is refused, a lost upload fails the run.
- `mirror.yml`: actionlint clean; crane pinned by SHA-256.
- `nat-bytes.sh` with a stand-in `aws`: sums both directions, treats "no
  data" as 0, prices at $0.045/GB.

## Session: 2026-12-05, us-east-1

PR #8 merged; bootstrap applied and the mirror run in the morning (no
cluster); one GPU session 22:24Z–23:24Z: apply run `47576428519` (17 m 23 s),
destroy run `47580063991` (19 m 52 s).

## 1. Plan on the PR

```
$ gh pr checks 8
✓  terraform/plan (PR) (pull_request)                    26s
-  terraform/apply-or-destroy (manual only) (pull_request)
✓  terraform/fmt, validate, test (no AWS) (pull_request) 30s

$ gh pr view 8 --comments | grep "Plan:"
Plan: 89 to add, 0 to change, 0 to destroy.

$ gh run view --job=145694811339 --log | grep "will be created" | grep -E "vpc_endpoint.s3|vllm"
  # aws_eks_pod_identity_association.vllm will be created
  # aws_iam_role.vllm will be created
  # aws_iam_role_policy.vllm_models will be created
  # aws_vpc_endpoint.s3 will be created
```

`validate` here was the first check of the new Terraform against the AWS
provider's schema (the sandbox can't reach the registry).

## 2. Bootstrap

```
$ terraform plan
  # aws_s3_bucket.models will be created                       (bucket = "self-hosted-llm-platform-models-…9896", force_destroy = true)
  # aws_s3_bucket_ownership_controls.models will be created     (BucketOwnerEnforced)
  # aws_s3_bucket_policy.models will be created                 (deny without TLS)
  # aws_s3_bucket_public_access_block.models will be created    (all four true)
  # aws_s3_bucket_server_side_encryption_configuration.models will be created (AES256)
  # module.ecr_mirror["aws-cli"].aws_ecr_repository.this will be created      (IMMUTABLE, scan on push)
  # module.ecr_mirror["aws-cli"].aws_ecr_lifecycle_policy.this will be created (keep last 3)
  # module.ecr_mirror["vllm-openai"].aws_ecr_repository.this will be created
  # module.ecr_mirror["vllm-openai"].aws_ecr_lifecycle_policy.this will be created
Plan: 9 to add, 0 to change, 0 to destroy.
```

The existing bootstrap resources (state bucket, OIDC roles, budget) only
refreshed: no change. Then `terraform apply`.

## 3. Mirror

Run `47527752498`, **3 m 0 s** (estimated 20–40 minutes: GitHub's runners
are well connected to both sides).

```
Copying public.ecr.aws/aws-cli/aws-cli:2.43.1 -> self-hosted-llm-platform/mirror/aws-cli:2.43.1
    "bytes": 146548623
Copying docker.io/vllm/vllm-openai:v0.34.0 -> self-hosted-llm-platform/mirror/vllm-openai:v0.34.0
    "bytes": 10036562726
Qwen/Qwen2.5-7B-Instruct@a09a35458c702b33eeacc393d103063234e8bc28: 14 files, 15.24 GB -> s3://self-hosted-llm-platform-models-***/hf/Qwen/Qwen2.5-7B-Instruct/a09a35458c702…
  copied model-00001-of-00004.safetensors (3.95 GB)
  copied model-00002-of-00004.safetensors (3.86 GB)
  copied model-00003-of-00004.safetensors (3.86 GB)
  copied model-00004-of-00004.safetensors (3.56 GB)
  (and 10 small files)
copied 14, already there 0, wrong or missing 0

$ aws s3 ls s3://self-hosted-llm-platform-models-…/hf/ --recursive --summarize | tail -2
Total Objects: 14
   Total Size: 15242807270
$ aws ecr describe-images … (tag, bytes)
v0.34.0 10036562726
2.43.1  146548623
```

The `aws-cli` tag, which couldn't be checked from the sandbox, existed. Held
in AWS for ~$1.35 a month (S3 ~$0.35, ECR ~$1.00).

## 4. Cold start

The first attempt ran while the apply was still creating the cluster
(`Cluster status is CREATING`; "No gpu NodePool"), so nothing started. After
the apply finished:

```
$ ./scripts/vllm-smoke.sh --keep
[22:44:15Z +0s] Deploying vLLM
[22:44:23Z +8s] NodeClaim created: gpu-6rxbw
[22:45:01Z +46s] GPU node Ready: ip-10-40-34-74.ec2.internal, g6.xlarge spot us-east-1b
[22:45:10Z +55s] Pod scheduled: vllm-69d8f96b4f-h5ksk
[22:52:13Z +478s] vLLM Ready (model loaded)

-- Model copy from S3 (init container):
  Model ready in /models/hf/Qwen/Qwen2.5-7B-Instruct/a09a35458c702b33eeacc393d103063234e8bc28: 15G, 73 s
-- Image pull and container start (pod events):
  Pulled: Successfully pulled image "…9896.dkr.ecr.us-east-1.amazonaws.com/self-hosted-llm-platform/mirror/aws-cli:2.43.1" in 5.022s (5.022s including waiting). Image size: 146549990 bytes.
  Pulled: Successfully pulled image "…9896.dkr.ecr.us-east-1.amazonaws.com/self-hosted-llm-platform/mirror/vllm-openai:v0.34.0" in 2m59.666s (2m59.666s including waiting). Image size: 10036573495 bytes.
-- GPU:
  NVIDIA L4, 580.178.04, 19462 MiB, 23034 MiB

== /v1/models
{"id":"qwen2.5-7b-instruct","root":"/models/hf/Qwen/Qwen2.5-7B-Instruct/a09a35458c702b33eeacc393d103063234e8bc28","max_model_len":8192}

== One completion
  2.220395s, 33 tokens: "A Kubernetes readiness probe checks if a container is ready to start accepting traffic, …"

== Single-stream throughput (512 tokens, temperature 0)
  512 tokens in 29.214260s = 17.5 tokens/s (includes prefill)

== 4 concurrent requests (batching)
  2048 tokens in 29.8s = 68.7 tokens/s aggregate
```

- **Served from the local copy** (`root` is the node path) and offline, at
  the same speed as Phase 2 (17.6 and 69.0 tokens/s there): same model,
  same L4.
- **First Spot GPU of the project:** every earlier launch found no Spot
  capacity for `g5`/`g6`.
- **The cold start is no faster: 478 s, against 441 s in Phase 2.** The fix
  saves money, not time. Node 46 s, aws-cli image 5 s, model copy from S3
  73 s (~210 MB/s), vLLM image from ECR 3 m 0 s, loading and compiling the
  remaining ~2 m 45 s. The image pull is now the longest step.

## 5. Restart on the same node

```
$ kubectl -n llm delete pod -l app=vllm
$ kubectl -n llm rollout status deploy/vllm --timeout=15m
deployment "vllm" successfully rolled out
$ kubectl -n llm logs -l app=vllm -c fetch-model --tail=2
Model ready in /models/hf/Qwen/Qwen2.5-7B-Instruct/a09a35458c702b33eeacc393d103063234e8bc28: 15G, 1 s
$ kubectl -n llm get pod -l app=vllm -o jsonpath='{…creationTimestamp} {…Ready lastTransitionTime}'
2026-12-05T22:54:31Z 2026-12-05T22:56:55Z
```

**Cache hit: nothing copied, Ready in 144 s.** The same case in Phase 4's
fault test (a replaced pod on the same node) took 225 s and downloaded
15 GB through the NAT again.

## 6. NAT bytes and teardown

```
$ kubectl -n llm scale deployment/vllm --replicas=0
$ ./scripts/nat-bytes.sh 3
nat-023643873d7ac743b BytesInFromDestination        0.386 GB
nat-023643873d7ac743b BytesOutToDestination         0.004 GB
Through the NAT gateway in the last 3 h: 0.390 GB, about $0.02 at $0.045/GB

$ gh run watch   (destroy)
✓ apply-or-destroy (manual only) in 19m52s
  ✓ Remove Karpenter nodes and add-ons
  ✓ destroy
  ✓ Verify nothing is left billing
$ make running-all
ok ap-south-1
…                (all 17 enabled regions: ok)
Verified: nothing left billing in any enabled region.
```

What's left through the NAT is the cluster's add-on images (Karpenter,
KEDA, the device plugin, metrics-server) and API calls.

## 7. Cost Explorer, the next day

```
$ aws ce get-cost-and-usage --time-period Start=2026-12-05,End=2026-12-06 … (EC2 - Other, by usage type)
DataTransfer-Regional-Bytes        0.7636753309    0.0076367534
NatGateway-Bytes        0.3645935385    0.0164067093
NatGateway-Hours        2       0.09
```

| "EC2 - Other" | Phase 4 (Dec 4) | This session (Dec 5) |
|---|---|---|
| `NatGateway-Bytes` | 211 GB, $9.51 | **0.36 GB, $0.016** |
| `DataTransfer-Regional-Bytes` | 455 GB, $4.54 | **0.76 GB, $0.008** |
| `NatGateway-Hours` | 5 h, $0.23 | 2 h, $0.09 |
| **Total** | **$14.38** | **$0.11** |

CloudWatch's 0.39 GB and Cost Explorer's 0.36 GB agree.

## Result

**Gate passed on 2026-12-06.** A vLLM cold start from zero moved **0.39 GB
through the NAT gateway** (gate: under 1 GB), against 48 GB in Phase 2,
70 GB in Phase 3 and 211 GB in Phase 4; Cost Explorer puts the day's
"EC2 - Other" at **$0.11**, against $14.38 for Phase 4. The weights came
from S3 in 73 s, the image from ECR, both through the free endpoint; a pod
replaced on the same node copied nothing (1 s) and was Ready in 144 s.
Serving speed is unchanged (17.5 tokens/s single-stream, 68.7 with 4
concurrent). The cold start itself is not faster (478 s): the 10 GB image
pull, now 3 minutes, is the next thing to cut if cold starts matter.
