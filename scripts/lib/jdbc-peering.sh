# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
# shellcheck shell=bash

# The VPC peering context a deploy passes for the integration test databases, resolved in ONE place so the full
# deploy (deploy.sh) and the serve-only deploy (deploy-serve.sh) cannot drift apart: serve-stack.ts reads
# jdbc_peer_cidrs for its cross-VPC JDBC egress rules, and the network stack reads both keys.
#
# SCL_JDBC_PEER_VPC_ID and SCL_JDBC_PEER_CIDRS win when set; otherwise each is read from the outputs (VpcId,
# VpcCidr) of the optional "${SCL_PREFIX:-coa}-integ-test-databases" stack. Returns 0 with both set, so the caller
# passes them as --context jdbc_peer_vpc_id=... and jdbc_peer_cidrs=...; otherwise says why it skips and returns 1.
#
# "Skipping" is the wrong intuition, hence the warning. CDK context is not persisted between deploys: with these
# keys absent, serve-stack and the connector SGs compute an EMPTY remote-CIDR set and CloudFormation deletes any
# cross-VPC egress rules a previous deploy created. The next JDBC query then hangs 60s on a silently dropped SYN,
# and the stack diff shows only security group rules being removed, nothing naming peering. Recovering needs the
# test stack present, a redeploy, and tests/cdk/scripts/connect-cross-network.sh.
#
# CI does not have this failure mode: ci/mainline.yml's deploy-dev resolves the same outputs but `exit 1`s when
# they are missing, and `needs: deploy-test-stack` guarantees they exist. Only the human-facing scripts continue.
#
# Sourced, not run. Plain bash 3.2, since the scripts also run on macOS:
#   source "${REPO_ROOT}/scripts/lib/jdbc-peering.sh"
#   if coa_jdbc_peering; then CONTEXT+=(--context "jdbc_peer_cidrs=$SCL_JDBC_PEER_CIDRS" ...); fi

# One output of the test stack into _COA_STACK_OUTPUT: empty when the stack does not exist. Any other failure
# (throttling, an expired token, no endpoint) stops the deploy: going on without the peering context would remove the
# cross-VPC JDBC egress rules an earlier deploy created.
_coa_test_stack_output() {  # stack, output key
  local out errors
  errors=$(mktemp)
  if out=$(aws cloudformation describe-stacks \
    --stack-name "$1" \
    --query "Stacks[0].Outputs[?OutputKey=='$2'].OutputValue" \
    --output text 2>"$errors"); then
    rm -f "$errors"
    _COA_STACK_OUTPUT=$out  # stdout only: a CLI warning on stderr is not part of the value
    return 0
  fi
  out=$(cat "$errors")
  rm -f "$errors"
  case "$out" in
    *"does not exist"*)
      _COA_STACK_OUTPUT=""
      return 0
      ;;
  esac
  echo "ERROR: could not read output $2 of stack $1: $out" >&2
  echo "       Not deploying: without the peering context the deploy would remove the cross-VPC JDBC egress rules." >&2
  exit 1
}

coa_jdbc_peering() {
  # Prefix default matches the CDK app (see DEFAULT_RESOURCE_PREFIX).
  local stack="${SCL_PREFIX:-coa}-integ-test-databases"
  if [ -z "${SCL_JDBC_PEER_VPC_ID:-}" ]; then
    _coa_test_stack_output "$stack" VpcId
    SCL_JDBC_PEER_VPC_ID=$_COA_STACK_OUTPUT
  fi
  if [ -z "${SCL_JDBC_PEER_CIDRS:-}" ]; then
    _coa_test_stack_output "$stack" VpcCidr
    SCL_JDBC_PEER_CIDRS=$_COA_STACK_OUTPUT
  fi
  if [ -n "${SCL_JDBC_PEER_VPC_ID:-}" ] && [ "$SCL_JDBC_PEER_VPC_ID" != "None" ] \
    && [ -n "${SCL_JDBC_PEER_CIDRS:-}" ] && [ "$SCL_JDBC_PEER_CIDRS" != "None" ]; then
    echo "Peering into test VPC ${SCL_JDBC_PEER_VPC_ID} (${SCL_JDBC_PEER_CIDRS})"
    return 0
  fi
  # The stack is optional, so skipping is normal, but say so: silence here is indistinguishable from a prefix
  # mismatch resolving the wrong stack name, which is how this went unnoticed while the default was 'scl'.
  echo "No JDBC peering context (stack ${stack} not found or has no VPC outputs) — skipping"
  echo "  WARNING: this REMOVES any cross-VPC JDBC egress rules an earlier deploy created."
  echo "           Deploy ${stack} first if this environment runs JDBC integ tests."
  return 1
}
