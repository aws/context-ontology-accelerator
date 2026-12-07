#!/usr/bin/env bash
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
#
# deploy-tf-dev (ci/terraform-dev.yml): deploys the Terraform roots as one environment, the way
# terraform/README.md describes it, then checks that a second plan of every root is empty.
#
#   1. builds what the roots read at plan time: the packages and the frontend
#      (packages/web-app/dist), and the Lambda zips (terraform/scripts/build-lambda-assets.mjs,
#      with the CDK context the apply's values amount to);
#   2. inits each root against the S3 state bucket and applies it, in apply order;
#   3. plans each root again with -detailed-exitcode and fails if any plans a change.
#
# The environment is the tfvars file (resource_prefix, env, aws_region and the deploy-dev
# values); the per-commit inputs come in as TF_VAR_* (tf-dev-images: the image URIs and the ECR
# repository). Optional, read as deploy-dev reads them: OOPS_ENDPOINT, SERVE_GUARDRAILS_DISABLED.
# Writes tf-dev.env (API_ENDPOINT) for the integration test jobs. Needs terraform, node and pnpm
# with the workspace installed, python3 and the AWS CLI with credentials.
#
# JDBC peering: when the test-databases stack (<prefix>-integ-test-databases) exists, its VPC is
# passed to the network and serve roots as jdbc_peer_vpc_id / jdbc_peer_cidrs, as deploy-dev
# passes them, so a later run keeps the peering tf-dev-fixtures-peering made. Optional:
#   TF_DEV_ROOTS="network serve"  apply and re-plan only these roots, with no build step: the
#                                 Lambda zips are deploy-tf-dev's (its artifact);
#   TF_DEV_REQUIRE_PEERING=true   fail unless the test-databases stack has the peer outputs.
set -euo pipefail

REPO_ROOT="$(cd "$(dirname "$0")/../.." && pwd)"
TFVARS="${TF_DEV_TFVARS:-${REPO_ROOT}/terraform/envs/tf-dev.tfvars}"
: "${TF_STATE_BUCKET:?TF_STATE_BUCKET must name the Terraform state bucket}"

# Apply order: every producer before its consumers (terraform/README.md, "Conventions across
# roots"), eni-warm before every root with a VPC Lambda, edge-waf before web.
ROOTS=(network eni-warm auth storage authnz edge-waf guardrail vkg namespace serve sources ontology
  mcp api metric-service data-layer web)
# The roots whose stacks bundle Lambda code (terraform/README.md, "Deploying a stack").
ZIP_STACKS=(namespace serve sources ontology api metric-service data-layer)

if [ -n "${TF_DEV_ROOTS:-}" ]; then
  selected=()
  for root in "${ROOTS[@]}"; do
    [[ " ${TF_DEV_ROOTS} " == *" ${root} "* ]] && selected+=("$root")
  done
  for root in $TF_DEV_ROOTS; do
    [[ " ${ROOTS[*]} " == *" ${root} "* ]] || { echo "ERROR: TF_DEV_ROOTS names no root ${root}" >&2; exit 1; }
  done
  ROOTS=("${selected[@]}")
fi

for var in TF_VAR_ecr_repository_arn TF_VAR_ecr_repository_name TF_VAR_vkg_image_uri \
  TF_VAR_context_manager_image_uri TF_VAR_ontology_engine_image_uri \
  TF_VAR_sources_db_enrichment_image_uri TF_VAR_sources_preprocessing_image_uri \
  TF_VAR_sources_kg_build_image_uri; do
  if [ -z "${!var:-}" ]; then
    echo "ERROR: ${var} is not set (expected from the tf-dev-images dotenv)" >&2
    exit 1
  fi
done

# The tfvars file's `key = value` lines, as key=value. It holds scalars only.
# Parsed into a variable first: a failing process substitution would not stop the script.
parsed="$(python3 - "$TFVARS" <<'PY'
import re, sys
for line in open(sys.argv[1]):
    m = re.match(r'\s*(\w+)\s*=\s*(.+?)\s*(#.*)?$', line)
    if m:
        value = m.group(2)
        if value.startswith("["):
            sys.exit(f"{m.group(1)}: lists are not supported here")
        print(f"{m.group(1)}={value.strip(chr(34))}")
PY
)"
declare -A TFV
while IFS='=' read -r key value; do
  TFV[$key]="$value"
done <<<"$parsed"
PREFIX="${TFV[resource_prefix]:?}"
ENV="${TFV[env]:?}"
REGION="${TFV[aws_region]:?}"
# TF_DEV_REGION (ci/terraform-dev.yml) and the tfvars must agree; neither overrides the other.
if [ -n "${TF_DEV_REGION:-}" ] && [ "$REGION" != "$TF_DEV_REGION" ]; then
  echo "ERROR: ${TFVARS} has aws_region ${REGION}, but TF_DEV_REGION is ${TF_DEV_REGION}" >&2
  exit 1
fi
export AWS_REGION="$REGION" AWS_DEFAULT_REGION="$REGION"
ACCOUNT="$(aws sts get-caller-identity --query Account --output text)"
echo "=== ${PREFIX}-${ENV} in ${REGION}, state in ${TF_STATE_BUCKET} ==="

# Values that are per account or come from CI variables, as deploy-dev passes them.
TEST_DATA_BUCKET="${PREFIX}-integ-dbs-structured-${ACCOUNT}"
export TF_VAR_metric_api_data_buckets="[\"${TEST_DATA_BUCKET}\"]"
# Named as integ-test-databases-stack.ts names it: the stack id, lowercased, with
# every character outside [a-z0-9_] turned into "_".
TEST_GLUE_DATABASE="$(printf '%s' "${PREFIX}-integ-test-databases" | tr '[:upper:]' '[:lower:]' | tr -c 'a-z0-9_' '_')_s3_catalog"
export TF_VAR_metric_api_glue_databases="[\"${TEST_GLUE_DATABASE}\"]"
export TF_VAR_oops_endpoint="${OOPS_ENDPOINT:-}"
EXTRA_CONTEXT=(
  -c "metric_api_data_buckets=${TEST_DATA_BUCKET}"
  -c "metric_api_glue_databases=${TEST_GLUE_DATABASE}"
  -c "oops_endpoint=${TF_VAR_oops_endpoint}"
)
# Assigned first: a failing command substitution inside `read` would not stop the script.
peer="$("${REPO_ROOT}/scripts/ci/tf-dev-jdbc-peer.sh" "${PREFIX}-integ-test-databases" "$REGION")"
if [ -n "$peer" ]; then
  read -r peer_vpc_id peer_cidrs <<<"$peer"
  export TF_VAR_jdbc_peer_vpc_id="$peer_vpc_id"
  # The context value is comma-separated; the roots take a list.
  TF_VAR_jdbc_peer_cidrs="$(python3 -c 'import json, sys; print(json.dumps([c.strip() for c in sys.argv[1].split(",") if c.strip()]))' "$peer_cidrs")"
  export TF_VAR_jdbc_peer_cidrs
  EXTRA_CONTEXT+=(-c "jdbc_peer_vpc_id=${peer_vpc_id}" -c "jdbc_peer_cidrs=${peer_cidrs}")
  echo "=== JDBC peering: ${PREFIX}-${ENV} VPC -> ${peer_vpc_id} (${peer_cidrs}) ==="
elif [ "${TF_DEV_REQUIRE_PEERING:-}" = "true" ]; then
  echo "ERROR: no VpcId/VpcCidr from ${PREFIX}-integ-test-databases, and TF_DEV_REQUIRE_PEERING is set" >&2
  exit 1
fi
# The same truthy set as deploy-dev; passed only when turning the guardrails off.
guardrails_flag="$(printf '%s' "${SERVE_GUARDRAILS_DISABLED:-}" | tr -d '[:space:]' | tr '[:upper:]' '[:lower:]')"
case "$guardrails_flag" in
  "" | 0 | false | off | no) ;;
  1 | true | on | yes)
    export TF_VAR_serve_guardrails_disabled="true"
    EXTRA_CONTEXT+=(-c serve_guardrails_disabled=true)
    echo "=== WARNING: serve guardrails DISABLED for this deploy (benchmark-only) ===" ;;
  *)
    echo "ERROR: SERVE_GUARDRAILS_DISABLED='${SERVE_GUARDRAILS_DISABLED}' is not one of 1/true/on/yes or 0/false/off/no" >&2
    exit 1 ;;
esac

# ── 1. Build ──────────────────────────────────────────────────────────────────
# The synth that bundles the zips gets the context the apply's values amount to: the tfvars
# (aws_region is the synth's AWS_REGION), the image URIs and ECR repository, the values above.
CONTEXT=()
for key in "${!TFV[@]}"; do
  [ "$key" = "aws_region" ] || CONTEXT+=(-c "${key}=${TFV[$key]}")
done
for var in $(compgen -v TF_VAR_); do
  name="${var#TF_VAR_}"
  case "$name" in
    *_image_uri | ecr_repository_arn | ecr_repository_name) CONTEXT+=(-c "${name}=${!var}") ;;
  esac
done
CONTEXT+=("${EXTRA_CONTEXT[@]}")

cd "$REPO_ROOT"
if [ -z "${TF_DEV_ROOTS:-}" ]; then
  # Also builds packages/web-app/dist (coa-web-app), which the web root uploads.
  pnpm nx run-many -t build
  for stack in "${ZIP_STACKS[@]}"; do
    echo "=== Lambda zips: ${stack} ==="
    node terraform/scripts/build-lambda-assets.mjs "$stack" "${CONTEXT[@]}"
  done
fi

# ── 2. Apply ──────────────────────────────────────────────────────────────────
export TF_IN_AUTOMATION=1
export TF_PLUGIN_CACHE_DIR="${TF_PLUGIN_CACHE_DIR:-${REPO_ROOT}/.terraform-plugin-cache}"
mkdir -p "$TF_PLUGIN_CACHE_DIR"

tf() {
  local root="$1"
  shift
  terraform -chdir="${REPO_ROOT}/terraform/${root}" "$@"
}

for root in "${ROOTS[@]}"; do
  echo "=== apply ${root} ==="
  tf "$root" init -input=false -lockfile=readonly \
    -backend-config="bucket=${TF_STATE_BUCKET}" \
    -backend-config="key=${PREFIX}/${ENV}/${REGION}/${root}.tfstate" \
    -backend-config="region=${REGION}" \
    -backend-config="encrypt=true" \
    -backend-config="use_lockfile=true"
  tf "$root" apply -input=false -auto-approve -lock-timeout=10m -var-file="$TFVARS"
  if [ "$root" = "api" ]; then
    # Written as soon as the API exists, so the test jobs get it even if a later root fails.
    endpoint="$(tf api output -raw api_endpoint)"
    if [ -z "$endpoint" ]; then
      echo "ERROR: the api root has no api_endpoint output" >&2
      exit 1
    fi
    echo "API_ENDPOINT=${endpoint}" >"${REPO_ROOT}/tf-dev.env"
  fi
done

# ── 3. No changes on a second plan ────────────────────────────────────────────
changed=()
failed=()
for root in "${ROOTS[@]}"; do
  echo "=== re-plan ${root} ==="
  rc=0
  tf "$root" plan -input=false -lock-timeout=10m -detailed-exitcode -var-file="$TFVARS" || rc=$?
  case "$rc" in
    0) ;;
    2) changed+=("$root") ;;
    *) failed+=("$root") ;;
  esac
done
if [ "${#failed[@]}" -gt 0 ] || [ "${#changed[@]}" -gt 0 ]; then
  echo "ERROR: the plan after apply is not empty. Changes: ${changed[*]:-none}. Plan errors: ${failed[*]:-none}." >&2
  exit 1
fi
echo "=== Every root plans no changes ==="
