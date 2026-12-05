#!/usr/bin/env bash
# How much went through the demo VPC's NAT gateway: the measurement for
# incident #14, available within minutes (Cost Explorer lags a day).
#
#   ./scripts/nat-bytes.sh [hours]     # default: the last 3 hours
#
# Sums CloudWatch's BytesOutToDestination (uploads) and BytesInFromDestination
# (downloads) for the environment's NAT gateway, and prices them at the NAT's
# $0.045/GB processing fee. Cross-zone charges ($0.01/GB each way) aren't in
# CloudWatch; Cost Explorer's DataTransfer-Regional-Bytes shows them a day later.
set -euo pipefail
export AWS_PAGER=""
HOURS=${1:-3}
VPC_NAME=self-hosted-llm-platform-demo

nats=$(aws ec2 describe-nat-gateways \
  --filter "Name=tag:Name,Values=$VPC_NAME-*" "Name=state,Values=available,deleting,deleted" \
  --query 'NatGateways[].NatGatewayId' --output text 2>/dev/null) || {
  echo "AWS credentials not working: aws sso login --profile \"${AWS_PROFILE:-llm-platform}\""; exit 2; }
[[ -n "$nats" ]] || { echo "No NAT gateway tagged $VPC_NAME-* in ${AWS_REGION:-us-east-1}"; exit 1; }

start=$(perl -MPOSIX -e "print strftime('%Y-%m-%dT%H:%M:%SZ', gmtime(time - $HOURS*3600))")
end=$(perl -MPOSIX -e "print strftime('%Y-%m-%dT%H:%M:%SZ', gmtime(time))")

total=0
for nat in $nats; do
  for metric in BytesInFromDestination BytesOutToDestination; do
    bytes=$(aws cloudwatch get-metric-statistics --namespace AWS/NATGateway --metric-name "$metric" \
      --dimensions "Name=NatGatewayId,Value=$nat" --start-time "$start" --end-time "$end" \
      --period 3600 --statistics Sum --query 'sum(Datapoints[].Sum)' --output text)
    [[ "$bytes" == "None" || -z "$bytes" ]] && bytes=0
    printf '%s %-24s %10.3f GB\n' "$nat" "$metric" "$(awk "BEGIN { print $bytes / 1e9 }")"
    total=$(awk "BEGIN { print $total + $bytes }")
  done
done
awk -v b="$total" -v h="$HOURS" 'BEGIN {
  printf "Through the NAT gateway in the last %s h: %.3f GB, about $%.2f at $0.045/GB\n", h, b / 1e9, b / 1e9 * 0.045 }'
