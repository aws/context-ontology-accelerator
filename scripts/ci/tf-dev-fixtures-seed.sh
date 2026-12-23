#!/usr/bin/env bash
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

# Seeds the JDBC engines of a test-databases stack: the loaders tests/cdk/scripts/seed-all.sh runs,
# except the Glue S3 catalog (tf-dev-fixtures-test-databases seeds it). Each loader runs with
# --skip-if-seeded, so an engine whose tables already have rows is left alone, and runs under
# `uv run` for the workspace's PyYAML (the PostgreSQL loader parses its manifest with it). Every
# loader runs unless its marker (below) shows its database is already seeded. The script fails if a
# loader that ran failed.
#
# The loaders reach their database through the stack's bastion, which every new AMI replaces, and a new
# bastion installs its patches for over an hour before SSM can open a session to it. The databases
# outlive the bastion, so after a loader succeeds this script records the database's identity (an RDS
# resource id, or the running Oracle task) in SSM at /<prefix>/fixtures/jdbc-seeded/<loader>, and a
# later run that finds the same identity skips that loader and never touches the bastion. A rebuilt
# database has a new identity and is seeded again. When the identity can't be read, the loader runs.
# The marker doesn't notice rows deleted from a database that still exists: delete the parameter to
# make the next run check it.
#
# Usage: tf-dev-fixtures-seed.sh <stack-name> <region>

set -euo pipefail

STACK_NAME="${1:?usage: $0 <stack-name> <region>}"
REGION="${2:?usage: $0 <stack-name> <region>}"
SCRIPTS="$(cd "$(dirname "${BASH_SOURCE[0]}")/../../tests/cdk/scripts" && pwd)"

LOADERS=(load-pc-insurance-data.sh load-mysql-data.sh load-sqlserver-data.sh load-redshift-data.sh load-oracle-data.sh)

PREFIX="${STACK_NAME%-integ-test-databases}"
OUTPUTS="$(aws cloudformation describe-stacks --stack-name "$STACK_NAME" --region "$REGION" --query 'Stacks[0].Outputs' --output json 2>/dev/null)" || OUTPUTS='[]'
output() { jq -r --arg k "$1" '.[] | select(.OutputKey == $k) | .OutputValue' <<<"$OUTPUTS"; }

# lookup CMD...: the command's output, or nothing when it fails or finds nothing.
lookup() {
  local value
  value="$("$@" 2>/dev/null)" || return 0
  [ "$value" = None ] || printf '%s' "$value"
}

# An Aurora cluster endpoint and an RDS instance endpoint both start with the resource's identifier.
rds_cluster_id() {
  [ -n "$1" ] || return 0
  lookup aws rds describe-db-clusters --db-cluster-identifier "${1%%.*}" --region "$REGION" --query 'DBClusters[0].DbClusterResourceId' --output text
}
rds_instance_id() {
  [ -n "$1" ] || return 0
  lookup aws rds describe-db-instances --db-instance-identifier "${1%%.*}" --region "$REGION" --query 'DBInstances[0].DbiResourceId' --output text
}
# An empty cluster name would make ECS list the account's default cluster, so both outputs are required.
oracle_task_arn() {
  local cluster service
  cluster="$(output OracleEcsCluster)"
  service="$(output OracleEcsService)"
  [ -n "$cluster" ] && [ -n "$service" ] || return 0
  lookup aws ecs list-tasks --cluster "$cluster" --service-name "$service" --desired-status RUNNING --region "$REGION" --query 'taskArns[0]' --output text
}

# identity LOADER: what the loader's data lives in, which changes when the database is rebuilt. Empty
# for Redshift, whose loader reaches it through the Data API and needs no bastion, and when unknown.
identity() {
  case "$1" in
    load-pc-insurance-data.sh) rds_cluster_id "$(output PgClusterEndpoint)" ;;
    load-mysql-data.sh) rds_cluster_id "$(output MysqlClusterEndpoint)" ;;
    load-sqlserver-data.sh) rds_instance_id "$(output SqlServerEndpoint)" ;;
    load-oracle-data.sh) oracle_task_arn ;;
  esac
}

failed=()
for loader in "${LOADERS[@]}"; do
  echo "=== ${loader}"
  id="$(identity "$loader")"
  param="/${PREFIX}/fixtures/jdbc-seeded/${loader}"
  echo "    database identity: ${id:-unknown}"
  if [ -n "$id" ] && [ "$(lookup aws ssm get-parameter --name "$param" --region "$REGION" --query Parameter.Value --output text)" = "$id" ]; then
    echo "==> ${param} holds this database's identity (${id}): seeded by an earlier run, skipping."
    continue
  fi
  if uv run --no-sync "${SCRIPTS}/${loader}" --stack-name "$STACK_NAME" --region "$REGION" --skip-if-seeded; then
    if [ -n "$id" ]; then
      aws ssm put-parameter --name "$param" --value "$id" --type String --overwrite --region "$REGION" >/dev/null \
        || echo "WARNING: could not record ${param}; the next run reaches the database through the bastion again." >&2
    fi
  else
    failed+=("$loader")
  fi
done

if [ "${#failed[@]}" -gt 0 ]; then
  echo "ERROR: these loaders failed: ${failed[*]}" >&2
  exit 1
fi
echo "Every JDBC engine of ${STACK_NAME} is seeded."
