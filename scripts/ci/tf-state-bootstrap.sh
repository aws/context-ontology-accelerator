#!/usr/bin/env bash
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
#
# Creates or completes the Terraform state bucket (terraform/README.md, "State backend"), as
# `cdk bootstrap` creates the CDK assets bucket. Idempotent. It sets only versioning, default
# SSE-KMS encryption, Block Public Access and a TLS-only policy statement, and leaves the bucket's
# other settings and policy statements as they are.
#
#   TF_STATE_BUCKET=<name> TF_STATE_REGION=<region> scripts/ci/tf-state-bootstrap.sh
#
# Run by the manual tf-state-bootstrap job (ci/terraform-dev.yml). Needs the AWS CLI and python3.
set -euo pipefail

BUCKET="${TF_STATE_BUCKET:?TF_STATE_BUCKET must name the state bucket}"
REGION="${TF_STATE_REGION:?TF_STATE_REGION must name the bucket region}"
SID="DenyInsecureTransport"

IDENTITY_ARN="$(aws sts get-caller-identity --query Arn --output text)"
ACCOUNT="$(aws sts get-caller-identity --query Account --output text)"
PARTITION="$(cut -d: -f2 <<<"$IDENTITY_ARN")"
echo "State bucket ${BUCKET} in ${REGION}, account ${ACCOUNT}"

# --expected-bucket-owner: a bucket of that name in another account answers 403, never adopted.
if head_err="$(aws s3api head-bucket --bucket "$BUCKET" --expected-bucket-owner "$ACCOUNT" 2>&1)"; then
  location="$(aws s3api get-bucket-location --bucket "$BUCKET" --query LocationConstraint --output text)"
  # us-east-1 buckets report no location constraint.
  [ "$location" = "None" ] && location="us-east-1"
  if [ "$location" != "$REGION" ]; then
    echo "ERROR: ${BUCKET} exists in ${location}, not ${REGION}" >&2
    exit 1
  fi
  echo "Exists: completing its settings"
elif grep -q '404' <<<"$head_err"; then
  echo "Creating ${BUCKET}"
  if [ "$REGION" = "us-east-1" ]; then
    aws s3api create-bucket --bucket "$BUCKET" --region "$REGION" >/dev/null
  else
    aws s3api create-bucket --bucket "$BUCKET" --region "$REGION" \
      --create-bucket-configuration "LocationConstraint=${REGION}" >/dev/null
  fi
  aws s3api wait bucket-exists --bucket "$BUCKET" --expected-bucket-owner "$ACCOUNT"
else
  echo "ERROR: cannot use ${BUCKET} (owned by another account, or no access): ${head_err}" >&2
  exit 1
fi

aws s3api put-bucket-versioning --bucket "$BUCKET" --expected-bucket-owner "$ACCOUNT" \
  --versioning-configuration Status=Enabled
echo "Versioning: Enabled"

# An existing SSE-KMS configuration (a customer managed key, say) is kept; anything weaker is
# replaced by SSE-KMS with the AWS managed aws/s3 key (no KMSMasterKeyID). Only a missing
# configuration reads as none: on any other error, ours could replace a customer managed key.
if ! algorithm="$(aws s3api get-bucket-encryption --bucket "$BUCKET" --expected-bucket-owner "$ACCOUNT" \
  --query 'ServerSideEncryptionConfiguration.Rules[0].ApplyServerSideEncryptionByDefault.SSEAlgorithm' \
  --output text 2>/tmp/get-bucket-encryption.err)"; then
  if ! grep -q ServerSideEncryptionConfigurationNotFoundError /tmp/get-bucket-encryption.err; then
    cat /tmp/get-bucket-encryption.err >&2
    exit 1
  fi
  algorithm=""
fi
case "$algorithm" in
  aws:kms | aws:kms:dsse)
    echo "Encryption: ${algorithm} already, kept" ;;
  *)
    aws s3api put-bucket-encryption --bucket "$BUCKET" --expected-bucket-owner "$ACCOUNT" \
      --server-side-encryption-configuration \
      '{"Rules":[{"ApplyServerSideEncryptionByDefault":{"SSEAlgorithm":"aws:kms"},"BucketKeyEnabled":true}]}'
    echo "Encryption: aws:kms (aws/s3)" ;;
esac

aws s3api put-public-access-block --bucket "$BUCKET" --expected-bucket-owner "$ACCOUNT" \
  --public-access-block-configuration \
  BlockPublicAcls=true,IgnorePublicAcls=true,BlockPublicPolicy=true,RestrictPublicBuckets=true
echo "Block Public Access: all four on"

# The TLS-only statement replaces only a statement with the same Sid; the others stay.
# Only a missing policy reads as empty: on any other error, putting ours would drop the others.
if ! current="$(aws s3api get-bucket-policy --bucket "$BUCKET" --expected-bucket-owner "$ACCOUNT" \
  --query Policy --output text 2>/tmp/get-bucket-policy.err)"; then
  if ! grep -q NoSuchBucketPolicy /tmp/get-bucket-policy.err; then
    cat /tmp/get-bucket-policy.err >&2
    exit 1
  fi
  current=""
fi
policy="$(python3 "$(dirname "$0")/tf_state_policy.py" "$BUCKET" "$PARTITION" "$SID" <<<"$current")"
aws s3api put-bucket-policy --bucket "$BUCKET" --expected-bucket-owner "$ACCOUNT" --policy "$policy"
echo "Bucket policy: ${SID} in place"
