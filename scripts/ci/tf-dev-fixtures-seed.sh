#!/usr/bin/env bash
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

# Seeds the JDBC engines of a test-databases stack: the loaders tests/cdk/scripts/seed-all.sh runs,
# except the Glue S3 catalog (tf-dev-fixtures-test-databases seeds it). Each loader runs with
# --skip-if-seeded, so an engine whose tables already have rows is left alone, and runs under
# `uv run` for the workspace's PyYAML (the PostgreSQL loader parses its manifest with it). Every
# loader runs; the script fails if any failed.
#
# Usage: tf-dev-fixtures-seed.sh <stack-name> <region>

set -euo pipefail

STACK_NAME="${1:?usage: $0 <stack-name> <region>}"
REGION="${2:?usage: $0 <stack-name> <region>}"
SCRIPTS="$(cd "$(dirname "${BASH_SOURCE[0]}")/../../tests/cdk/scripts" && pwd)"

LOADERS=(load-pc-insurance-data.sh load-mysql-data.sh load-sqlserver-data.sh load-redshift-data.sh load-oracle-data.sh)

failed=()
for loader in "${LOADERS[@]}"; do
  echo "=== ${loader}"
  if ! uv run --no-sync "${SCRIPTS}/${loader}" --stack-name "$STACK_NAME" --region "$REGION" --skip-if-seeded; then
    failed+=("$loader")
  fi
done

if [ "${#failed[@]}" -gt 0 ]; then
  echo "ERROR: these loaders failed: ${failed[*]}" >&2
  exit 1
fi
echo "Every JDBC engine of ${STACK_NAME} is seeded."
