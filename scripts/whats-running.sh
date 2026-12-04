#!/usr/bin/env bash
# List anything in the region that keeps billing while nobody uses it:
# compute, NAT, load balancers, disks, public IPs. Checks the whole region,
# not just Terraform state: a leaked load balancer created by Kubernetes isn't
# in state, and neither is something from another project.
#
#   ./scripts/whats-running.sh                 # $AWS_REGION (default us-east-1)
#   ./scripts/whats-running.sh --all-regions   # every enabled region
#
# A STOPPED instance counts: its disk bills by the GB-month. The first
# version only looked for running instances and unattached disks, and said
# "nothing billable" over a stopped instance's 50 GB disk for months.
# Snapshots are listed for information but don't fail the check: they're
# usually kept on purpose.
#
# Exit codes: 0 = verified nothing billable, 1 = billable resources found,
# 2 = could not check. A check that fails is never reported as "none"
# (incident #6: an expired SSO token once produced a false all-clear).
set -uo pipefail
export AWS_PAGER=""

if [[ "${1:-}" == "--all-regions" ]]; then
  regions=$(aws ec2 describe-regions --query 'Regions[].RegionName' --output text 2>&1) || {
    echo "Cannot check: AWS credentials are not working (could not list regions)."
    echo "  $regions" | grep -v '^  $'
    echo "Run: aws sso login --profile \"${AWS_PROFILE:-llm-platform}\""
    exit 2; }
  worst=0
  for r in $regions; do
    AWS_REGION=$r "$0" > /tmp/whats-running.$$ 2>&1
    rc=$?
    # Only regions with something to say are printed in full.
    if (( rc != 0 )); then cat /tmp/whats-running.$$; echo; else echo "ok $r"; fi
    (( rc == 2 && worst == 0 )) && worst=2
    (( rc == 1 )) && worst=1
  done
  rm -f /tmp/whats-running.$$
  echo
  case $worst in
    0) echo "Verified: nothing left billing in any enabled region." ;;
    1) echo "Billable resources found (see the regions printed above)." ;;
    2) echo "Some regions could not be checked: NOT an all-clear." ;;
  esac
  exit $worst
fi

export AWS_REGION="${AWS_REGION:-us-east-1}"
found=0
failed=0

if ! who=$(aws sts get-caller-identity --query Arn --output text 2>&1); then
  echo "Cannot check: AWS credentials are not working."
  echo "  $who"
  echo "Run: aws sso login --profile \"${AWS_PROFILE:-llm-platform}\""
  exit 2
fi
echo "Checking $AWS_REGION as ${who##*/}"
echo

check() { # $1 label, then the aws command
  local label=$1 out
  shift
  if ! out=$("$@" 2>&1); then
    echo "?? $label: CHECK FAILED"
    while IFS= read -r line; do echo "     $line"; done <<< "$out"
    failed=1
    return
  fi
  if [[ -n "$out" && "$out" != "None" ]]; then
    echo "!! $label:"
    while IFS= read -r line; do echo "     $line"; done <<< "$out"
    found=1
  else
    echo "ok $label: none"
  fi
}

check "EKS clusters" aws eks list-clusters --query 'clusters[]' --output text
check "NAT gateways" aws ec2 describe-nat-gateways --filter Name=state,Values=pending,available \
  --query 'NatGateways[].NatGatewayId' --output text
# shellcheck disable=SC2016  # backticks are JMESPath literals, not shell
check "EC2 instances (running or stopped)" aws ec2 describe-instances \
  --filters Name=instance-state-name,Values=pending,running,stopping,stopped \
  --query 'Reservations[].Instances[].[InstanceId,InstanceType,State.Name,Tags[?Key==`Name`]|[0].Value]' --output text
check "Load balancers" aws elbv2 describe-load-balancers --query 'LoadBalancers[].LoadBalancerName' --output text
check "EBS volumes (attached or not)" aws ec2 describe-volumes \
  --query 'Volumes[].[VolumeId,Size,State,Attachments[0].InstanceId]' --output text
# Every public IPv4 address bills hourly now, attached or not.
check "Elastic IPs" aws ec2 describe-addresses --query 'Addresses[].[PublicIp,InstanceId]' --output text

snaps=$(aws ec2 describe-snapshots --owner-ids self --query 'length(Snapshots)' --output text 2>/dev/null)
gb=$(aws ec2 describe-snapshots --owner-ids self --query 'sum(Snapshots[].VolumeSize)' --output text 2>/dev/null)
if [[ -n "$snaps" && "$snaps" != "0" ]]; then
  echo "-- EBS snapshots: $snaps, from volumes totalling $gb GB (billed per GB-month of data actually stored; not counted as a failure)"
fi

echo
if (( found )); then
  echo "Billable resources found in $AWS_REGION (see !! above)."
  exit 1
fi
if (( failed )); then
  echo "Could not verify $AWS_REGION: some checks failed (see ?? above). This is NOT an all-clear."
  exit 2
fi
echo "Verified: no instances, disks, NAT, load balancers, public IPs or clusters in $AWS_REGION."
