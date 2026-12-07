#!/usr/bin/env bash
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
#
# First step of every tf-dev integration job (ci/terraform-dev.yml, .integ-test-tf): prints which
# deployment the suite is about to test and fails fast unless it is the Terraform one. The
# network root's /<prefix>/<env>/network/vpc-id parameter is Terraform-only (the CDK writes no
# /<prefix>/<env>/... parameter), so finding it in this region proves the target.

set -euo pipefail

: "${RESOURCE_PREFIX:?RESOURCE_PREFIX is not set}"
: "${ENV_NAME:?ENV_NAME is not set}"
: "${AWS_REGION:?AWS_REGION is not set}"
PARAM="/${RESOURCE_PREFIX}/${ENV_NAME}/network/vpc-id"

account="$(aws sts get-caller-identity --query Account --output text)"
echo "== tf-dev target: prefix=${RESOURCE_PREFIX} env=${ENV_NAME} region=${AWS_REGION} account=${account}"

if ! vpc="$(aws ssm get-parameter --region "$AWS_REGION" --name "$PARAM" --query Parameter.Value --output text 2>&1)"; then
  echo "ERROR: ${PARAM} not found in ${AWS_REGION}: this is not the Terraform deployment (${vpc})" >&2
  exit 1
fi
echo "== Terraform deployment confirmed: ${PARAM} = ${vpc}"
