#!/usr/bin/env bash
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
#
# The JDBC peer of tf-dev: prints "<VpcId> <VpcCidr>" of the test-databases stack, the two
# outputs deploy-dev passes as jdbc_peer_vpc_id and jdbc_peer_cidrs (ci/mainline.yml). Prints
# nothing when the stack does not exist or has neither output (a failed first create), so
# tf-dev-deploy.sh applies the network root without peering. Any other describe error fails.
#
#   tf-dev-jdbc-peer.sh <stack name> <region>
set -euo pipefail

stack="${1:?usage: tf-dev-jdbc-peer.sh <stack name> <region>}"
region="${2:?usage: tf-dev-jdbc-peer.sh <stack name> <region>}"

# One "key value" line per output, in the stack's order; "None" for a stack without outputs.
if ! out="$(aws cloudformation describe-stacks --region "$region" --stack-name "$stack" \
  --query "Stacks[0].Outputs[?OutputKey=='VpcId' || OutputKey=='VpcCidr'].[OutputKey,OutputValue]" \
  --output text 2>&1)"; then
  if grep -q "does not exist" <<<"$out"; then
    echo "No ${stack} in ${region}: no JDBC peering" >&2
    exit 0
  fi
  echo "$out" >&2
  exit 1
fi

cidr="" vpc=""
while read -r key value; do
  case "$key" in
    VpcCidr) cidr="$value" ;;
    VpcId) vpc="$value" ;;
  esac
done <<<"$out"
if [ -z "$vpc" ] || [ -z "$cidr" ]; then
  echo "${stack} has no VpcId/VpcCidr outputs: no JDBC peering" >&2
  exit 0
fi
echo "${vpc} ${cidr}"
