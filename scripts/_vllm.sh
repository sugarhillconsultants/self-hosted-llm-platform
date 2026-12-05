# Applying vLLM. Sourced, not run.
# shellcheck shell=bash
#
# apply_vllm <kustomize dir>
#
# The vLLM manifests name their image as mirror.invalid/..., a stand-in for
# this account's ECR registry, so the repo holds no account ID. This fills it
# in and applies. Before that, it checks that the mirror workflow has run:
# the image is in ECR and the pinned weights are in S3. Without that, a GPU
# node would launch only to fail, or (before incident #14) quietly download
# ~25 GB through the NAT gateway.

vllm_mirror_check() {
  local kdir=$1 account region images image repo tag model rev bucket
  region=${AWS_REGION:-us-east-1}
  account=$(aws sts get-caller-identity --query Account --output text 2>/dev/null) \
    || { echo "AWS credentials not working: aws sso login --profile \"${AWS_PROFILE:-llm-platform}\""; return 1; }
  VLLM_REGISTRY="$account.dkr.ecr.$region.amazonaws.com"

  images=$(kubectl kustomize "$kdir" | grep -oE 'mirror\.invalid/[^[:space:]"]+' | sort -u)
  [[ -n "$images" ]] || { echo "No mirror.invalid image in $kdir"; return 1; }
  for image in $images; do
    repo=${image#mirror.invalid/}; tag=${repo##*:}; repo=${repo%:*}
    if ! aws ecr describe-images --region "$region" --repository-name "$repo" --image-ids "imageTag=$tag" >/dev/null 2>&1; then
      echo "The image $repo:$tag is not in this account's ECR."
      echo "Run the mirror workflow first: gh workflow run mirror.yml (and approve it)"
      return 1
    fi
  done

  model=$(grep -oE 'MODEL=[^[:space:]]+' "$ROOT/k8s/vllm/kustomization.yaml" | head -1 | cut -d= -f2)
  rev=$(grep -oE 'MODEL_REVISION=[^[:space:]]+' "$ROOT/k8s/vllm/kustomization.yaml" | head -1 | cut -d= -f2)
  bucket="self-hosted-llm-platform-models-$account"
  if ! aws s3api head-object --bucket "$bucket" --key "hf/$model/$rev/config.json" >/dev/null 2>&1; then
    echo "The weights for $model at $rev are not in s3://$bucket/hf/."
    echo "Run the mirror workflow first: gh workflow run mirror.yml (and approve it)"
    return 1
  fi
}

apply_vllm() {
  local kdir=$1
  vllm_mirror_check "$kdir" || return 1
  kubectl kustomize "$kdir" | sed "s#mirror\.invalid/#$VLLM_REGISTRY/#g" | kubectl apply -f - >/dev/null
}
