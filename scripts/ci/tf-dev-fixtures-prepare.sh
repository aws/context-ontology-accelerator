#!/usr/bin/env bash
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
#
# Before tf-dev-fixtures-test-databases (ci/terraform-dev.yml) deploys the test-database stack in
# the tf-dev region. Idempotent; touches only what is named here:
#
# 1. The region's CDK deploy role becomes a Lake Formation data lake admin, as the stack's
#    federated Glue catalog needs (Lake Formation admins are per region). Every other admin and
#    setting is kept.
# 2. A stack left in a failed state by an earlier run (DELETE_FAILED, ROLLBACK_FAILED,
#    ROLLBACK_COMPLETE) is deleted so the deploy can create it again. Detached network
#    interfaces left in the stack's own VPC, which block its subnet and security group delete,
#    are removed first. Any other stack, or a stack in another state, is left alone.
#
#   tf-dev-fixtures-prepare.sh <stack-name> <region>

set -euo pipefail

STACK="${1:?stack name}"
REGION="${2:?region}"
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

ACCOUNT="$(aws sts get-caller-identity --query Account --output text)"
PARTITION="$(aws sts get-caller-identity --query Arn --output text | cut -d: -f2)"
QUALIFIER="${CDK_BOOTSTRAP_QUALIFIER:-hnb659fds}"
EXEC_ROLE="arn:${PARTITION}:iam::${ACCOUNT}:role/cdk-${QUALIFIER}-cfn-exec-role-${ACCOUNT}-${REGION}"

echo "== Lake Formation admin in ${REGION}: ${EXEC_ROLE}"
current="$(aws lakeformation get-data-lake-settings --region "$REGION" --query DataLakeSettings --output json)"
merged="$(python3 "${HERE}/lf_admins.py" "$EXEC_ROLE" <<<"$current")"
if [ -n "$merged" ]; then
  aws lakeformation put-data-lake-settings --region "$REGION" --data-lake-settings "$merged"
  echo "added as a data lake admin"
else
  echo "already a data lake admin"
fi

status="$(aws cloudformation describe-stacks --region "$REGION" --stack-name "$STACK" \
  --query 'Stacks[0].StackStatus' --output text 2>/dev/null || echo NONE)"
echo "== Stack ${STACK}: ${status}"
case "$status" in
  DELETE_FAILED | ROLLBACK_FAILED | ROLLBACK_COMPLETE) ;;
  *) exit 0 ;;
esac

vpc="$(aws cloudformation describe-stack-resources --region "$REGION" --stack-name "$STACK" \
  --query "StackResources[?ResourceType=='AWS::EC2::VPC'].PhysicalResourceId | [0]" --output text)"
if [ -n "$vpc" ] && [ "$vpc" != None ]; then
  for eni in $(aws ec2 describe-network-interfaces --region "$REGION" \
      --filters "Name=vpc-id,Values=${vpc}" "Name=status,Values=available" \
      --query 'NetworkInterfaces[].NetworkInterfaceId' --output text); do
    aws ec2 delete-network-interface --region "$REGION" --network-interface-id "$eni"
    echo "deleted detached network interface ${eni} in ${vpc}"
  done
fi

aws cloudformation delete-stack --region "$REGION" --stack-name "$STACK"
if ! aws cloudformation wait stack-delete-complete --region "$REGION" --stack-name "$STACK"; then
  echo "ERROR: ${STACK} did not delete; its events:" >&2
  aws cloudformation describe-stack-events --region "$REGION" --stack-name "$STACK" \
    --query "StackEvents[?ResourceStatus=='DELETE_FAILED'].[LogicalResourceId,ResourceStatusReason]" \
    --output text >&2 || true
  exit 1
fi
echo "deleted ${STACK}"
