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

## 1. Plan on the PR

```
<the plan comment's summary line, and the four resources above>
```

## 2. Bootstrap

```
<terraform plan / apply summary>
```

## 3. Mirror

```
<the run's summary: both images' digests and sizes, files copied, bucket total>
```

## 4. Cold start

```
<vllm-smoke.sh output: timeline, "Model copy from S3", pull events>
```

## 5. Restart on the same node

```
<fetch-model log: "Model ready … N s">
```

## 6. NAT bytes and teardown

```
<nat-bytes.sh output; destroy; make running-all>
```

## 7. Cost Explorer, the next day

```
<EC2 - Other by usage type>
```

## Result

<to be written from the above>
