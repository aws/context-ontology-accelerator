#!/usr/bin/env bash
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

# Full CDK teardown, orchestrated step by step so nothing CFN doesn't own
# blocks the CDK stack destroy:
#
#   1. Delete AgentCore Runtimes (serve + mcp) via the API, to start the ENI-detach clock early.
#   2. Check those Runtimes' ENIs without waiting; AgentCore releases them up to ~8 h later.
#   3. Delete VKG's per-namespace ECS services and task definitions (created outside CFN).
#   4. Delete the Cloud Map services inside the private DNS namespace (also created outside CFN).
#   5. Force-delete the DataZone domain with `delete-domain --skip-deletion-check`.
#   6. Start deleting every connector stack (separate CDK apps in connectors/) and the integ
#      suites' AOSS inspect stack, then the federated Glue connections with their catalogs and
#      Lake Formation registrations.
#   7. Destroy every stack but network with the CDK CLI, re-running it past known failures
#      (see fix_failed_stack).
#   8. Finish the network stack: wait up to 30 minutes for Glue to release the connections'
#      ENIs. While AgentCore still holds ENIs, CloudFormation deletes only the NAT gateway,
#      Elastic IP and VPC endpoints and the script exits 3. GuardDuty Runtime Monitoring's
#      endpoint and security group are deleted only with SCL_DESTROY_DELETE_GUARDDUTY_ENDPOINT=1;
#      without it they fail the run (exit 1) and the script prints how to remove them.
#
# Exit status: 0 everything deleted, 3 deferred (run again later), anything
# else a failure. `make destroy-dev` reports any non-zero status as 2.
#
# Mirrors deploy.sh's context resolution so `make destroy-dev` tears
# down exactly what `make deploy-dev` created, but passes resource_prefix
# always (SCL_PREFIX, default coa), and without SCL_PREFIX stops when
# the CDK config's resource_prefix, which deploy.sh would then have
# used, is not the default.
set -uo pipefail

ENV="${1:-dev}"
REPO_ROOT="$(cd "$(dirname "$0")/.." && pwd)"
# Resolved the way the CDK CLI resolves it, the profile's region included, so the
# pre-cleanup steps below act on the region `cdk destroy` tears down.
# shellcheck source=lib/resolve-region.sh source-path=SCRIPTDIR
source "${REPO_ROOT}/scripts/lib/resolve-region.sh"
REGION="$(coa_resolve_region)"
# The CDK CLI reads AWS_REGION first of these, this resolver CDK_DEFAULT_REGION: refuse a
# split instead of acting on two regions, then pin one for every child process. CDK_REGION and a
# "region" in cdk.json or ~/.cdk.json go before AWS_REGION in the CDK CLI, so both cdk commands
# below get --region, which beats them.
for REGION_VAR in AWS_REGION AWS_DEFAULT_REGION CDK_DEFAULT_REGION; do
  if [ -n "${!REGION_VAR:-}" ] && [ "${!REGION_VAR}" != "$REGION" ]; then
    echo "ERROR: $REGION_VAR=${!REGION_VAR} but the region resolves to $REGION; set them to the same region." >&2
    exit 1
  fi
done
export AWS_REGION="$REGION" AWS_DEFAULT_REGION="$REGION" CDK_DEFAULT_REGION="$REGION"
# Only the CDK CLI's own lookup may say which account cdk acts in. It sets CDK_DEFAULT_ACCOUNT
# only when it can read its credentials, and otherwise passes an exported one through, which
# would let the app's check of the approved account pass for a CLI that has no account.
unset CDK_DEFAULT_ACCOUNT
# The CDK CLI reads every exported name that starts with CDK as one of its options (yargs
# .env("CDK"), camelCased: CDK_REGION is --region, CDKAPP and CDK_A --app, CDK_All --all), so any
# could change the app, the region, the credentials or the stacks cdk acts on; and it takes the
# account from the cache under CDK_HOME without asking STS. As infra/scripts/deploy-env.sh does,
# refuse all but those that change none of that, even when empty, taking the names from the
# environment this script's children get (a name that is not an identifier, CDK-BUILD, included).
# shellcheck source=lib/cdk-env-names.sh source-path=SCRIPTDIR
source "${REPO_ROOT}/scripts/lib/cdk-env-names.sh"
if ! CDK_VAR="$(coa_cdk_env_refused CDK_DEFAULT_REGION CDK_DOCKER CDK_DISABLE_VERSION_CHECK CDK_DISABLE_CLI_TELEMETRY)"; then
  echo "ERROR: could not check the names in the environment that start with CDK; nothing was changed." >&2
  exit 1
fi
case "$CDK_VAR" in
  "") ;;
  CDK_HOME)
    echo "ERROR: CDK_HOME is set: the CDK CLI takes the account from the cache under it without asking STS," >&2
    echo "  so the check of the approved account could pass for another. Unset it and run again." >&2
    exit 1 ;;
  *)
    printf 'ERROR: %s is set, which the CDK CLI reads as one of its options: it can change\n' "$CDK_VAR" >&2
    echo "  what cdk ls and cdk destroy act on. Unset it (env -u <name> for one that is not a shell" >&2
    echo "  identifier, such as a name with a hyphen) and run again." >&2
    exit 1 ;;
esac
# A "region" in cdk.json or ~/.cdk.json goes before AWS_REGION in the CDK CLI too, and the
# deployment may be in that region: stop on a split rather than tear down another region.
# ~ unquoted: bash finds it as the CDK CLI does, in the passwd database when HOME is unset.
for CDK_CONFIG in "$REPO_ROOT/infra/cdk.json" ~/.cdk.json; do
  [ -f "$CDK_CONFIG" ] || continue
  if ! CONFIG_REGION=$(python3 -I -c '
import json, sys
region = json.load(open(sys.argv[1], encoding="utf-8-sig")).get("region")  # as the CDK CLI, past a BOM
print("" if region is None else region)' "$CDK_CONFIG" 2>/dev/null); then
    echo "ERROR: could not read $CDK_CONFIG, which the CDK CLI reads; fix it and run again." >&2
    exit 1
  fi
  if [ -n "$CONFIG_REGION" ] && [ "$CONFIG_REGION" != "$REGION" ]; then
    echo "ERROR: $CDK_CONFIG sets region $CONFIG_REGION but the region resolves to $REGION; set them to the same region." >&2
    exit 1
  fi
done
# Default MUST match the CDK app's DEFAULT_RESOURCE_PREFIX
# (libs/ts-shared/src/constants.ts, resolved in infra/lib/context.ts).
# A mismatch means this script resolves scl-* names / /scl SSM parameters
# while `cdk` operates on coa-* — every lookup silently misses.
PREFIX="${SCL_PREFIX:-coa}"
STACK_PREFIX="${PREFIX}-${ENV}"
NETWORK_STACK="${STACK_PREFIX}-network"
SSM_PREFIX="/${PREFIX}"

# Validate inputs that will be interpolated into shell commands.
# These are controlled env vars, not user input.
if [[ ! "$ENV" =~ ^[a-zA-Z0-9_-]+$ ]]; then
  echo "ERROR: ENV must be alphanumeric/dash/underscore, got: $ENV" >&2; exit 1
fi
if [[ ! "$PREFIX" =~ ^[a-zA-Z0-9_-]+$ ]]; then
  echo "ERROR: SCL_PREFIX must be alphanumeric/dash/underscore, got: $PREFIX" >&2; exit 1
fi
for KNOB in SCL_ENI_WAIT_MAX_SECONDS SCL_ECS_WAIT_MAX_SECONDS SCL_DOMAIN_WAIT_MAX_SECONDS \
    SCL_CLOUDMAP_WAIT_MAX_SECONDS SCL_CONNECTOR_DELETE_WAIT_MAX_SECONDS SCL_DESTROY_CONCURRENCY; do
  if [ -n "${!KNOB:-}" ] && [[ ! "${!KNOB}" =~ ^(0|[1-9][0-9]*)$ ]]; then
    echo "ERROR: $KNOB must be a whole number, got: ${!KNOB}" >&2; exit 1
  fi
done
if [ -n "${SCL_PROJECT_TAG:-}" ] && [[ ! "$SCL_PROJECT_TAG" =~ ^[a-zA-Z0-9_.:-]+$ ]]; then
  echo "ERROR: SCL_PROJECT_TAG contains invalid characters: $SCL_PROJECT_TAG" >&2; exit 1
fi

# Synth of an imported VPC needs its endpoint, and destroy synthesizes the app to
# list the stacks it owns: fail here rather than with a generic synth failure.
if [ -n "${SCL_VPC_ID:-}" ] && [ -z "${SCL_AOSS_VPC_ENDPOINT_ID:-}" ]; then
  echo "ERROR: SCL_VPC_ID is set: also set SCL_AOSS_VPC_ENDPOINT_ID to the value used at deploy (synth needs it to list the stacks)." >&2; exit 1
fi

CONTEXT="--context env=$ENV"
# Always, the default included: the CDK CLI merges the context of ~/.cdk.json into the app, and a
# resource_prefix there would make the synth another deployment's than the one the prompt names.
CONTEXT="$CONTEXT --context resource_prefix=$PREFIX"
[ -n "${SCL_PROJECT_TAG:-}" ] && CONTEXT="$CONTEXT --context project_tag=$SCL_PROJECT_TAG"
[ -n "${SCL_VPC_ID:-}" ]      && CONTEXT="$CONTEXT --context vpc_id=$SCL_VPC_ID"
[ -n "${SCL_AOSS_VPC_ENDPOINT_ID:-}" ] && CONTEXT="$CONTEXT --context aoss_vpc_endpoint_id=$SCL_AOSS_VPC_ENDPOINT_ID"
# make deploy-dev passes resource_prefix only when SCL_PREFIX is set. With SCL_PREFIX this run passes it
# as well, and the command line wins over every file, as it did for the deploy. Without it, the deploy
# took the resource_prefix of the context the CDK CLI reads from these files, the first that has one
# winning, and the default for a null: if that is not the default, the deployment meant may not be
# $STACK_PREFIX, so stop and say to check which prefix it was made with, before anything is looked up
# or changed. The classifier compares the whole value, type and all, and this reads only its verdict.
if [ -z "${SCL_PREFIX:-}" ]; then
  if ! CONFIG_ROW=$(python3 -I "$REPO_ROOT/scripts/lib/teardown_failures.py" context resource_prefix "$PREFIX" \
      "$REPO_ROOT/infra/cdk.json" "$REPO_ROOT/infra/cdk.context.json" ~/.cdk.json); then
    echo "ERROR: could not read the CDK config file above, which the CDK CLI reads; fix it and run again." >&2
    exit 1
  fi
  # "<verdict><tab><file><tab><value as JSON>"; the file and the value are only for the message.
  IFS=$'\t' read -r CONFIG_VERDICT CONFIG_FILE CONFIG_VALUE <<< "$CONFIG_ROW"
  case "$CONFIG_VERDICT" in
    unset | same) ;;
    differs | not_a_string | control_character)
      case "$CONFIG_VERDICT" in
        differs) CONFIG_WHY="which a make deploy-dev without SCL_PREFIX gives the app as its prefix" ;;
        not_a_string) CONFIG_WHY="which is not a string" ;;
        *) CONFIG_WHY="which holds a tab, line break or other control character" ;;
      esac
      echo "ERROR: without SCL_PREFIX this run tears down $STACK_PREFIX-*, but the CDK config sets resource_prefix" >&2
      # printf, not echo: bash in POSIX mode or with xpg_echo would turn the JSON's \n back into a line break.
      printf '  %s (%s), %s.\n' "$CONFIG_VALUE" "$CONFIG_FILE" "$CONFIG_WHY" >&2
      echo "  Check which prefix the deployment you mean to tear down was made with, and set SCL_PREFIX to that prefix." >&2
      exit 1 ;;
    *)
      echo "ERROR: the check of the CDK config's resource_prefix gave no known verdict ('$CONFIG_VERDICT'), so" >&2
      echo "  this run changes nothing." >&2
      exit 1 ;;
  esac
fi

# Statuses that mean "this stack still exists and owns resources", for step 6's connector sweep.
# REVIEW_IN_PROGRESS is deliberately absent: change-set-only stacks are not this deployment's to delete.
CFN_LIVE_STATUSES=(CREATE_COMPLETE UPDATE_COMPLETE UPDATE_ROLLBACK_COMPLETE ROLLBACK_COMPLETE
  CREATE_FAILED UPDATE_FAILED DELETE_FAILED ROLLBACK_FAILED UPDATE_ROLLBACK_FAILED
  IMPORT_COMPLETE IMPORT_ROLLBACK_COMPLETE IMPORT_ROLLBACK_FAILED)
# A deploy is still changing the stack: never deleted here, but listed, so a sibling
# deployment mid-deploy is recognised and a stack of ours still settling is reported.
CFN_BUSY_STATUSES=(CREATE_IN_PROGRESS ROLLBACK_IN_PROGRESS UPDATE_IN_PROGRESS
  UPDATE_COMPLETE_CLEANUP_IN_PROGRESS UPDATE_ROLLBACK_IN_PROGRESS UPDATE_ROLLBACK_COMPLETE_CLEANUP_IN_PROGRESS
  IMPORT_IN_PROGRESS IMPORT_ROLLBACK_IN_PROGRESS)
# 30 minutes, longer than the other budgets, because the COA-operated Databricks connector is
# VPC-attached: its security group cannot be deleted until Lambda releases the function's ENIs,
# which can take up to 20 minutes. Giving up sooner leaves the group behind, and step 8 then fails
# to delete the VPC it sits in.
CONNECTOR_DELETE_WAIT_MAX_SECONDS="${SCL_CONNECTOR_DELETE_WAIT_MAX_SECONDS:-1800}"

# Step 8's wait for AgentCore's ENIs, after what runs continuously is deleted.
ENI_WAIT_MAX_SECONDS="${SCL_ENI_WAIT_MAX_SECONDS:-0}"
ECS_WAIT_MAX_SECONDS="${SCL_ECS_WAIT_MAX_SECONDS:-300}"
DOMAIN_WAIT_MAX_SECONDS="${SCL_DOMAIN_WAIT_MAX_SECONDS:-300}"
CLOUDMAP_WAIT_MAX_SECONDS="${SCL_CLOUDMAP_WAIT_MAX_SECONDS:-180}"
# Bound on each stack delete this script issues itself; the network stack's took ~20 minutes.
STACK_DELETE_WAIT_MAX_SECONDS=3600
# Wait for the Runtimes step 1 deleted (36 s – 6 min observed); step 7 handles stragglers.
RUNTIME_DELETE_WAIT_MAX_SECONDS=180
# Stacks deleted in parallel; independent stacks overlap their waits (~30 vs 81 min serially).
DESTROY_CONCURRENCY="${SCL_DESTROY_CONCURRENCY:-4}"
# `cdk destroy` runs again after each fix, while that makes progress.
DESTROY_MAX_PASSES=8
EXIT_DEFERRED=3
LOOKUP_FAILED=false

info() { echo "  ->   $1"; }
ok() { echo "  OK:  $1"; }
warn() { echo "WARN:  $1" >&2; }
err() { echo "ERROR: $1" >&2; }

cd "$REPO_ROOT" || { err "Failed to change to repository root: $REPO_ROOT"; exit 1; }

echo "=== Destroying $ENV ($STACK_PREFIX-*, region $REGION) ==="
echo ""

if ! command -v aws >/dev/null 2>&1 \
    || ! CALLER_ACCOUNT="$(aws sts get-caller-identity --query Account --output text 2>/dev/null)"; then
  err "AWS credentials not available. Configure credentials before destroying."
  exit 1
fi
if [[ ! "$CALLER_ACCOUNT" =~ ^[0-9]{12}$ ]]; then
  err "Could not read the account of the credentials (got '${CALLER_ACCOUNT}')."
  exit 1
fi
ok "AWS credentials valid ($CALLER_ACCOUNT)"

# Nothing is deleted until someone approved this account: typed 'yes' at the prompt, which
# names it, or, to skip the prompt (no terminal, or SCL_DESTROY_YES=1), both SCL_DESTROY_YES=1
# and SCL_DESTROY_ACCOUNT set to the account the credentials are for.
if [ -n "${SCL_DESTROY_ACCOUNT:-}" ] && [ "$SCL_DESTROY_ACCOUNT" != "$CALLER_ACCOUNT" ]; then
  err "SCL_DESTROY_ACCOUNT is $SCL_DESTROY_ACCOUNT, but the credentials are for account $CALLER_ACCOUNT."
  exit 1
fi
if [ "${SCL_DESTROY_YES:-}" == "1" ] || [ ! -t 0 ]; then
  if [ "${SCL_DESTROY_YES:-}" != "1" ] || [ -z "${SCL_DESTROY_ACCOUNT:-}" ]; then
    err "Destroying without the prompt needs SCL_DESTROY_YES=1 and SCL_DESTROY_ACCOUNT=$CALLER_ACCOUNT (the account to destroy in)."
    exit 1
  fi
else
  echo ""
  read -r -p "Destroy all '${STACK_PREFIX}-*' stacks in account $CALLER_ACCOUNT, $REGION? Type 'yes' to continue: " CONFIRM
  if [ "$CONFIRM" != "yes" ]; then
    echo "Aborted."
    exit 1
  fi
fi
APPROVED_ACCOUNT="$CALLER_ACCOUNT"

# ── Helpers ──────────────────────────────────────────────────────────────

# Extract the trailing /<id> segment from an ARN.
arn_id() { echo "$1" | awk -F/ '{print $NF}'; }

# Add this deployment's runtime security groups to AGENTCORE_SG_IDS, by name: it outlives their stacks.
#
# CloudFormation names them "<stack name>-<logical id>-<suffix>" (stacks "${STACK_PREFIX}-serve" /
# "${STACK_PREFIX}-mcp", logical ids starting "AgentCoreSG" / "McpSG"). Spell out the full stack
# name: ENV and the prefix may contain dashes, so a looser glob matches a sibling deployment.
find_runtime_sgs() {
  local sg out
  if ! out=$(aws ec2 describe-security-groups --region "$REGION" \
      --filters "Name=group-name,Values=${STACK_PREFIX}-serve-AgentCoreSG*,${STACK_PREFIX}-mcp-McpSG*" \
      --query 'SecurityGroups[].GroupId' --output text 2>&1); then
    warn "Could not look up the runtime security groups: $out"
    return 1
  fi
  for sg in $out; do
    [[ " ${AGENTCORE_SG_IDS[*]-} " == *" $sg "* ]] || AGENTCORE_SG_IDS+=("$sg")
  done
}

# The output of the command "${@:2}"; GONE if it fails with "$1" in its error,
# UNKNOWN if it fails otherwise.
status_of() {
  local gone="$1" out
  shift
  if out=$("$@" 2>&1); then echo "$out"
  elif [[ "$out" == *"$gone"* ]]; then echo "GONE"
  else echo "UNKNOWN"; fi
}
stack_status() {
  status_of "does not exist" aws cloudformation describe-stacks --stack-name "$1" --region "$2" \
    --query 'Stacks[0].StackStatus' --output text
}
runtime_state() {
  status_of "ResourceNotFound" aws bedrock-agentcore-control get-agent-runtime \
    --agent-runtime-id "$1" --region "$2" --query status --output text
}
stack_gone() { [[ "$(stack_status "$1" "$2")" =~ ^(GONE|DELETE_COMPLETE)$ ]]; }
# Sets LAST_STATUS, so a wait decides from the lookup that ended it.
# shellcheck disable=SC2317,SC2329  # invoked indirectly via poll
stack_settled() {
  LAST_STATUS=$(stack_status "$1" "$2")
  [[ "$LAST_STATUS" =~ ^(GONE|DELETE_COMPLETE|DELETE_FAILED)$ ]]
}

# Run "${@:3}" every $2 seconds until it succeeds; fail once $1 seconds have
# passed. Every wait here is bounded (AWS CLI v2's `cloudformation wait` is not).
poll() {
  local deadline=$(( $(date +%s) + $1 )) interval="$2"
  shift 2
  until "$@"; do
    [ "$(date +%s)" -ge "$deadline" ] && return 1
    sleep "$interval"
  done
}
wait_stack_deleted() {
  poll "${3:-$STACK_DELETE_WAIT_MAX_SECONDS}" 15 stack_settled "$1" "$2" \
    && [[ "$LAST_STATUS" =~ ^(GONE|DELETE_COMPLETE)$ ]]
}

# What holds a security group: none, agentcore (only AgentCore's ENIs), other
# (another ENI), or unknown (the lookup failed).
sg_holder() {
  local types type
  if ! types=$(aws ec2 describe-network-interfaces --region "$REGION" --filters "Name=group-id,Values=$1" \
      --query 'NetworkInterfaces[].InterfaceType' --output text 2>&1); then
    warn "Could not look up the ENIs of $1: $types"
    echo "unknown"
    return
  fi
  [ -z "$types" ] || [ "$types" == "None" ] && { echo "none"; return; }
  for type in $types; do [ "$type" == "agentic_ai" ] || { echo "other"; return; }; done
  echo "agentcore"
}

# ── The app's stacks ────────────────────────────────────────────────────
# Synthesized before anything is deleted, so a checkout that cannot synth stops the run here.
echo ""
echo "CDK context: $CONTEXT"
# One synth per run, in a directory of its own (CDK commands sharing
# infra/cdk.out block each other). `cdk ls` synthesizes without bundling.
CDK_OUT_DIR="$(mktemp -d "${TMPDIR:-/tmp}/coa-destroy.XXXXXX")"
trap 'rm -rf "$CDK_OUT_DIR"' EXIT
CLASSIFIER="$REPO_ROOT/scripts/lib/teardown_failures.py"
# The CDK CLI picks its own credentials (a "profile" in ~/.cdk.json or cdk.json beats AWS_PROFILE),
# so the app fails this synth unless they are for the approved account, and its own region, so
# both commands get --region "$REGION": step 7's `cdk destroy` then acts where steps 1-6 do.
# `cdk destroy --app "$CDK_OUT_DIR"` does not synthesize again.
# shellcheck disable=SC2086 # CONTEXT is a list of --context flags
if ! pnpm --filter coa-infra exec cdk ls $CONTEXT --context "destroy_expected_account=$APPROVED_ACCOUNT" \
    --output "$CDK_OUT_DIR" --region "$REGION" >/dev/null; then
  err "cdk synth failed (see above), so this script cannot tell which stacks the app owns, and deletes nothing."
  exit 1
fi

# This app's exact stacks and their regions: a name prefix could also match a
# sibling deployment. The app names every stack {prefix}-{env}-<name>, its artifact id the same, so
# any other stack, no network stack, or nothing but it (step 7 would then get no stack to name)
# means the synth is not this deployment's: stop here, before step 1 changes anything.
APP_STACKS=()
APP_STACK_REGIONS=()
NON_NETWORK_IDS=()
NON_NETWORK_STACKS=()
NOT_OURS=()
NETWORK_COUNT=0
while IFS=$'\t' read -r ARTIFACT_ID NAME STACK_REGION; do
  [ -z "$NAME" ] && continue
  if [ "$ARTIFACT_ID" != "$NAME" ] || [[ "$NAME" != "$STACK_PREFIX-"* ]]; then
    NOT_OURS+=("$ARTIFACT_ID ($NAME)")
    continue
  fi
  APP_STACKS+=("$NAME")
  APP_STACK_REGIONS+=("$STACK_REGION")
  if [ "$NAME" == "$NETWORK_STACK" ]; then NETWORK_COUNT=$((NETWORK_COUNT + 1)); continue; fi
  NON_NETWORK_IDS+=("$ARTIFACT_ID")
  NON_NETWORK_STACKS+=("$NAME")
done < <(python3 "$CLASSIFIER" stacks "$CDK_OUT_DIR/manifest.json" --default-region "$REGION")
if [ ${#APP_STACKS[@]} -eq 0 ] && [ ${#NOT_OURS[@]} -eq 0 ]; then
  err "The synthesized app has no stacks — check the CDK context above."
  exit 1
fi
if [ ${#NOT_OURS[@]} -gt 0 ] || [ "$NETWORK_COUNT" -ne 1 ] || [ ${#NON_NETWORK_IDS[@]} -eq 0 ]; then
  STRAYS="none"
  [ ${#NOT_OURS[@]} -gt 0 ] && STRAYS="${NOT_OURS[*]}"
  err "The synthesized app is not exactly this deployment's ($STACK_PREFIX-*, with one $NETWORK_STACK), so"
  err "this script changes nothing. Stacks not of it: $STRAYS; $NETWORK_STACK stacks: $NETWORK_COUNT;"
  err "other stacks of it: ${#NON_NETWORK_IDS[@]}."
  exit 1
fi

region_of() {
  local i
  for i in "${!APP_STACKS[@]}"; do
    if [ "${APP_STACKS[$i]}" == "$1" ]; then echo "${APP_STACK_REGIONS[$i]}"; return; fi
  done
  echo "$REGION"
}

# ── Step 1: Delete AgentCore Runtimes ──────────────────────────────────────
echo ""
echo "=== Step 1/8: Delete AgentCore Runtimes ==="

# The pointers are per prefix, not per env: once this env's stacks are gone they can name
# another env's Runtimes. Ours are prefixed("context-manager"|"mcp-server"), dashes as underscores.
RUNTIME_ID_PATTERN="^${STACK_PREFIX//-/_}_(context_manager|mcp_server)-[A-Za-z0-9]+$"
RUNTIME_ARNS=()
for PARAM in "${SSM_PREFIX}/serve/runtime-arn" "${SSM_PREFIX}/mcp/runtime-arn"; do
  ARN=$(aws ssm get-parameter --name "$PARAM" --region "$REGION" \
    --query 'Parameter.Value' --output text 2>/dev/null || echo "")
  if [ -z "$ARN" ] || [ "$ARN" == "None" ]; then continue; fi
  if [[ "$(arn_id "$ARN")" =~ $RUNTIME_ID_PATTERN ]]; then
    RUNTIME_ARNS+=("$ARN")
  else
    warn "$PARAM names $(arn_id "$ARN"), not a Runtime of this deployment; leaving it."
  fi
done

# The Runtimes' security groups, read while the Runtimes exist (once one is
# deleted, the API may stop returning its networkConfiguration).
AGENTCORE_SG_IDS=()
DELETED_RUNTIME_IDS=()

# Record on a deleted Runtime's groups (which outlive it) when it was deleted, for
# the summary and the deploy preflight; an earlier time is kept.
tag_deletion_time() {
  local sg existing now
  now=$(date -u +%Y-%m-%dT%H:%M:%SZ)
  for sg in "$@"; do
    existing=$(aws ec2 describe-security-groups --region "$REGION" --group-ids "$sg" \
      --query "SecurityGroups[0].Tags[?Key=='${PREFIX}:runtime-deleted-at'].Value | [0]" --output text 2>/dev/null)
    [ -z "$existing" ] || [ "$existing" == "None" ] || continue
    aws ec2 create-tags --region "$REGION" --resources "$sg" \
      --tags "Key=${PREFIX}:runtime-deleted-at,Value=${now}" >/dev/null 2>&1 || true
  done
}

if [ ${#RUNTIME_ARNS[@]} -eq 0 ]; then
  ok "No AgentCore Runtime ARNs found in SSM — already deleted or never deployed."
else
  for ARN in "${RUNTIME_ARNS[@]}"; do
    RUNTIME_ID=$(arn_id "$ARN")
    # networkMode is the string VPC or PUBLIC; the groups are in networkModeConfig.
    RT_SGS=()
    for SG_ID in $(aws bedrock-agentcore-control get-agent-runtime \
        --agent-runtime-id "$RUNTIME_ID" --region "$REGION" \
        --query 'networkConfiguration.networkModeConfig.securityGroups[]' --output text 2>/dev/null); do
      [ "$SG_ID" != "None" ] && RT_SGS+=("$SG_ID") && AGENTCORE_SG_IDS+=("$SG_ID")
    done

    info "Deleting AgentCore Runtime $RUNTIME_ID ..."
    if aws bedrock-agentcore-control delete-agent-runtime \
        --agent-runtime-id "$RUNTIME_ID" --region "$REGION" >/dev/null 2>&1; then
      ok "Deleted $RUNTIME_ID"
      DELETED_RUNTIME_IDS+=("$RUNTIME_ID")
      tag_deletion_time ${RT_SGS[@]+"${RT_SGS[@]}"}
    else
      # Only a runtime that is really going may be left out of its stack's delete.
      RT_STATE=$(runtime_state "$RUNTIME_ID" "$REGION")
      case "$RT_STATE" in
        GONE|DELETING) DELETED_RUNTIME_IDS+=("$RUNTIME_ID"); info "$RUNTIME_ID is already $RT_STATE" ;;
        *) warn "Could not delete AgentCore Runtime $RUNTIME_ID (it is $RT_STATE); its stack's delete will try." ;;
      esac
    fi
  done
fi

# By name too: that also finds groups whose Runtime an earlier run deleted. Step 8
# looks again before deciding anything, so a failure here costs only step 2's check.
find_runtime_sgs

# ── Step 2: Check AgentCore Runtime ENIs ──────────────────────────────────
# AgentCore releases them up to 8 hours after the Runtimes are deleted. They hold
# only the runtime security groups, the subnets and the VPC, which step 8 finishes.
echo ""
echo "=== Step 2/8: Check AgentCore Runtime ENIs ==="

if [ ${#AGENTCORE_SG_IDS[@]} -eq 0 ]; then
  ok "No AgentCore security groups found."
else
  info "Runtime security group(s): ${AGENTCORE_SG_IDS[*]}"
  HELD_SGS=0
  for SG_ID in "${AGENTCORE_SG_IDS[@]}"; do
    [ "$(sg_holder "$SG_ID")" == "none" ] || HELD_SGS=$((HELD_SGS + 1))
  done
  if [ "$HELD_SGS" -eq 0 ]; then
    ok "No AgentCore ENIs attached."
  else
    info "ENIs still hold $HELD_SGS of them; AWS releases AgentCore's up to 8 h after the"
    info "Runtimes are deleted. Continuing: they hold only the subnets and security groups."
  fi
fi

# ── Step 3: Delete VKG ECS services and wait ──────────────────────────────
echo ""
echo "=== Step 3/8: Delete VKG cluster services ==="

VKG_CLUSTER="${STACK_PREFIX}-vkg-cluster"
SERVICE_ARNS=()
while IFS= read -r ARN; do
  [ -n "$ARN" ] && SERVICE_ARNS+=("$ARN")
done < <(aws ecs list-services --cluster "$VKG_CLUSTER" --region "$REGION" \
  --query 'serviceArns[]' --output text 2>/dev/null | tr '\t' '\n')

if [ ${#SERVICE_ARNS[@]} -eq 0 ]; then
  ok "VKG cluster '$VKG_CLUSTER' has no active services (or cluster not found)."
else
  info "Found ${#SERVICE_ARNS[@]} active service(s) in $VKG_CLUSTER — scaling to zero and deleting."
  for SVC in "${SERVICE_ARNS[@]}"; do
    SVC_ERR=$(mktemp)
    if ! aws ecs update-service --cluster "$VKG_CLUSTER" --service "$SVC" \
        --desired-count 0 --region "$REGION" >/dev/null 2>"$SVC_ERR"; then
      SVC_STDERR=$(cat "$SVC_ERR")
      if echo "$SVC_STDERR" | grep -q "ServiceNotFoundException\|ServiceNotActiveException\|ClusterNotFoundException"; then
        info "Service $(arn_id "$SVC") already gone — skipping."
        rm -f "$SVC_ERR"
        continue
      fi
      warn "update-service failed for $(arn_id "$SVC"): $SVC_STDERR"
    fi
    rm -f "$SVC_ERR"

    SVC_ERR=$(mktemp)
    if ! aws ecs delete-service --cluster "$VKG_CLUSTER" --service "$SVC" \
        --force --region "$REGION" >/dev/null 2>"$SVC_ERR"; then
      SVC_STDERR=$(cat "$SVC_ERR")
      if echo "$SVC_STDERR" | grep -q "ServiceNotFoundException\|ClusterNotFoundException"; then
        info "Service $(arn_id "$SVC") already deleted."
      else
        err "delete-service failed for $(arn_id "$SVC"): $SVC_STDERR"
        err "Cannot proceed — VKG cluster still has active services that"
        err "we failed to delete. Fix the error above and re-run."
        rm -f "$SVC_ERR"
        exit 1
      fi
    else
      ok "Deleted service $(arn_id "$SVC")"
    fi
    rm -f "$SVC_ERR"
  done

  # Prints the number of SERVICE_ARNS not yet INACTIVE. On a failed call it
  # prints the error on one line and returns 1, or returns 3 if the cluster is
  # gone; on output that is not a count, prints it and returns 2. Stderr is kept
  # apart: a CLI warning on a successful call is not a failure.
  # DescribeServices takes at most 10 services per call.
  vkg_services_left() {
    local i out errf left=0
    errf=$(mktemp)
    for (( i = 0; i < ${#SERVICE_ARNS[@]}; i += 10 )); do
      if ! out=$(aws ecs describe-services --cluster "$VKG_CLUSTER" \
          --services "${SERVICE_ARNS[@]:i:10}" --region "$REGION" \
          --query "length(services[?status!='INACTIVE'])" --output text 2>"$errf"); then
        tr -s '[:space:]' ' ' < "$errf" | sed 's/^ //; s/ $//'
        if grep -q 'An error occurred (ClusterNotFoundException)' "$errf"; then
          rm -f "$errf"
          return 3
        fi
        rm -f "$errf"
        return 1
      fi
      if [[ ! "$out" =~ ^[0-9]+$ ]]; then
        echo "$out" | tr -s '[:space:]' ' ' | sed 's/^ //; s/ $//'
        rm -f "$errf"
        return 2
      fi
      left=$(( left + out ))
    done
    rm -f "$errf"
    echo "$left"
  }

  info "Waiting for services to reach INACTIVE (up to ${ECS_WAIT_MAX_SECONDS}s)..."
  DEADLINE=$(( $(date +%s) + ECS_WAIT_MAX_SECONDS ))
  while true; do
    LEFT_RC=0
    REMAINING=$(vkg_services_left) || LEFT_RC=$?
    if [ "$LEFT_RC" -eq 3 ]; then
      ok "VKG cluster '$VKG_CLUSTER' no longer exists, so no services remain: $REMAINING"
      break
    fi
    if [ "$LEFT_RC" -ne 0 ]; then
      if [ "$LEFT_RC" -eq 1 ]; then
        warn "describe-services failed: $REMAINING"
      else
        warn "describe-services returned unexpected output instead of a count: '$REMAINING'"
      fi
      warn "Treating the services as still active and retrying, not as 0 remaining."
      sleep 10
      if [ "$(date +%s)" -ge "$DEADLINE" ]; then
        warn "Could not count the VKG services through the ${ECS_WAIT_MAX_SECONDS}s"
        warn "wait budget — proceeding anyway; 'cdk destroy' will fail with"
        warn "ClusterContainsServicesException if services are still active."
        break
      fi
      continue
    fi

    if [ "$REMAINING" == "0" ]; then
      ok "All VKG services INACTIVE."
      break
    fi

    if [ "$(date +%s)" -ge "$DEADLINE" ]; then
      warn "$REMAINING VKG service(s) still not INACTIVE after ${ECS_WAIT_MAX_SECONDS}s."
      warn "Proceeding anyway — 'cdk destroy' will fail on the VKG stack with"
      warn "ClusterContainsServicesException if they're still draining;"
      warn "re-run this script if that happens."
      break
    fi

    sleep 10
  done
fi

# The reload Lambda also registers a task-definition family per namespace, named
# like its service, outside CloudFormation. CloudFormation owns only the template family.
VKG_TD_DEREGISTERED=0
VKG_TD_FAILED=0
if ! TD_ARNS=$(aws ecs list-task-definitions --family-prefix "${STACK_PREFIX}-vkg-" --status ACTIVE \
    --region "$REGION" --query 'taskDefinitionArns[]' --output text 2>&1); then
  warn "Could not list the VKG task definitions: $TD_ARNS"
  VKG_TD_FAILED=1
  TD_ARNS=""
fi
for TD in $TD_ARNS; do
  [[ "$TD" == *":task-definition/${STACK_PREFIX}-vkg-service:"* ]] && continue
  if TD_ERR=$(aws ecs deregister-task-definition --task-definition "$TD" \
      --region "$REGION" 2>&1 >/dev/null); then
    VKG_TD_DEREGISTERED=$((VKG_TD_DEREGISTERED + 1))
  else
    warn "Could not deregister $TD: $TD_ERR"
    VKG_TD_FAILED=$((VKG_TD_FAILED + 1))
  fi
done
if [ "$VKG_TD_FAILED" -gt 0 ]; then
  warn "$VKG_TD_FAILED VKG task-definition listing(s) or deregistration(s) failed; leftovers do not block the teardown."
else
  ok "Deregistered $VKG_TD_DEREGISTERED VKG task definition(s)."
fi

echo ""
echo "=== Step 4/8: Delete Cloud Map services ==="

# Scoped by namespace NAME, which carries the prefix and env
# (`${this.prefixed("services")}.local` in network-stack.ts). Service names
# inside the namespace are per-SCL-namespace and carry no prefix, so filtering
# by name would be wrong — and with two deployments in one account it could
# match the other one's services. Always filter by namespace id.
CLOUDMAP_NS_NAME="${STACK_PREFIX}-services.local"
CLOUDMAP_NS_ID=$(aws servicediscovery list-namespaces --region "$REGION" \
  --query "Namespaces[?Name=='${CLOUDMAP_NS_NAME}'].Id | [0]" \
  --output text 2>/dev/null || echo "")

if [ -z "$CLOUDMAP_NS_ID" ] || [ "$CLOUDMAP_NS_ID" == "None" ]; then
  ok "No Cloud Map namespace '${CLOUDMAP_NS_NAME}' — nothing to clean up."
else
  info "Namespace $CLOUDMAP_NS_NAME ($CLOUDMAP_NS_ID)"
  CLOUDMAP_SERVICE_IDS=()
  while IFS= read -r SVC_ID; do
    [ -n "$SVC_ID" ] && CLOUDMAP_SERVICE_IDS+=("$SVC_ID")
  done < <(aws servicediscovery list-services --region "$REGION" \
    --filters "Name=NAMESPACE_ID,Values=${CLOUDMAP_NS_ID},Condition=EQ" \
    --query 'Services[].Id' --output text 2>/dev/null | tr '\t' '\n')

  if [ ${#CLOUDMAP_SERVICE_IDS[@]} -eq 0 ]; then
    ok "No Cloud Map services registered — CFN can delete the namespace."
  else
    info "${#CLOUDMAP_SERVICE_IDS[@]} service(s) to remove"
    CLOUDMAP_FAILED=0
    for SVC_ID in "${CLOUDMAP_SERVICE_IDS[@]}"; do
      # Deregister every instance first: DeleteService returns
      # ResourceInUse while any instance is still registered. ECS normally
      # deregisters its own instances when tasks stop (Step 3), but a service
      # whose tasks were already gone, or one registered by something other
      # than ECS, can still hold instances.
      while IFS= read -r INSTANCE_ID; do
        [ -z "$INSTANCE_ID" ] && continue
        if aws servicediscovery deregister-instance --region "$REGION" \
            --service-id "$SVC_ID" --instance-id "$INSTANCE_ID" >/dev/null 2>&1; then
          info "  deregistered $INSTANCE_ID from $SVC_ID"
        else
          warn "  could not deregister $INSTANCE_ID from $SVC_ID"
        fi
      done < <(aws servicediscovery list-instances --region "$REGION" \
        --service-id "$SVC_ID" --query 'Instances[].Id' --output text 2>/dev/null | tr '\t' '\n')

      # Deregistration is asynchronous, so retry the delete until the
      # instance count actually reaches zero rather than deleting once and
      # hoping. Bounded so a stuck service cannot hang the teardown.
      DEADLINE=$(( $(date +%s) + CLOUDMAP_WAIT_MAX_SECONDS ))
      while true; do
        DEL_ERR=$(mktemp)
        if aws servicediscovery delete-service --region "$REGION" \
            --id "$SVC_ID" >/dev/null 2>"$DEL_ERR"; then
          ok "Deleted Cloud Map service $SVC_ID"
          rm -f "$DEL_ERR"
          break
        fi
        DEL_STDERR=$(cat "$DEL_ERR"); rm -f "$DEL_ERR"

        # Already gone (concurrent teardown, or a previous run) is success.
        if echo "$DEL_STDERR" | grep -q "ServiceNotFound"; then
          ok "Cloud Map service $SVC_ID already gone"
          break
        fi
        if ! echo "$DEL_STDERR" | grep -q "ResourceInUse"; then
          warn "delete-service failed for $SVC_ID: $DEL_STDERR"
          CLOUDMAP_FAILED=$((CLOUDMAP_FAILED + 1))
          break
        fi
        if [ "$(date +%s)" -ge "$DEADLINE" ]; then
          COUNT=$(aws servicediscovery get-service --region "$REGION" --id "$SVC_ID" \
            --query 'Service.InstanceCount' --output text 2>/dev/null || echo "?")
          warn "Cloud Map service $SVC_ID still has $COUNT instance(s) after ${CLOUDMAP_WAIT_MAX_SECONDS}s."
          CLOUDMAP_FAILED=$((CLOUDMAP_FAILED + 1))
          break
        fi
        info "  $SVC_ID still in use, waiting 10s..."
        sleep 10
      done
    done

    if [ "$CLOUDMAP_FAILED" -gt 0 ]; then
      warn "$CLOUDMAP_FAILED Cloud Map service(s) could not be deleted."
      warn "'cdk destroy' will leave the network stack in DELETE_FAILED on"
      warn "DeleteNamespace while any service remains. Inspect with:"
      warn "  aws servicediscovery list-services --region $REGION \\"
      warn "    --filters Name=NAMESPACE_ID,Values=${CLOUDMAP_NS_ID},Condition=EQ"
    else
      ok "All Cloud Map services removed."
    fi
  fi
fi

echo ""
echo "=== Step 5/8: Delete DataZone domain ==="

DOMAIN_ID=$(aws ssm get-parameter --name "${SSM_PREFIX}/smus/domain-id" \
  --region "$REGION" --query 'Parameter.Value' --output text 2>/dev/null || echo "")

# Per prefix too: delete only this deployment's domain, prefixed("smus-catalog"). One that is
# unreadable or named otherwise is left, but stops the run while this env's namespace stack, whose
# delete takes the only pointer to the domain, still exists.
domain_is_ours() {
  local name
  if name=$(aws datazone get-domain --identifier "$1" --region "$REGION" --query name --output text 2>&1); then
    [ "$name" == "${STACK_PREFIX}-smus-catalog" ] && return 0
  elif [[ "$name" == *ResourceNotFound* || "$name" == *AccessDenied* ]]; then
    ok "DataZone domain $1 is already deleted."; return 1  # AccessDenied too: see the wait below
  fi
  stack_gone "${STACK_PREFIX}-namespace" "$REGION" \
    || { err "Could not confirm DataZone domain $1 as ${STACK_PREFIX}-smus-catalog; run this again: $name"; exit 1; }
  warn "Leaving DataZone domain $1, not ${STACK_PREFIX}-smus-catalog: $name"; return 1
}

if [ -z "$DOMAIN_ID" ] || [ "$DOMAIN_ID" == "None" ]; then
  ok "No DataZone domain ID found in SSM — already deleted or never deployed."
elif domain_is_ours "$DOMAIN_ID"; then
  # DeleteProject cannot clear an asset type still used by other projects' assets, which
  # stalls the domain delete; delete-domain --skip-deletion-check force-deletes the whole tree.
  info "Deleting DataZone domain $DOMAIN_ID (--skip-deletion-check force-"
  info "deletes every project, asset, and asset type under it — this is"
  info "asynchronous and can take a while for a domain with many namespaces)."
  if aws datazone delete-domain --identifier "$DOMAIN_ID" \
      --skip-deletion-check --region "$REGION" >/dev/null 2>&1; then
    ok "DeleteDomain accepted for $DOMAIN_ID."
  else
    warn "delete-domain failed for $DOMAIN_ID — it may already be deleting,"
    warn "or the caller lacks datazone:DeleteDomain. Continuing; if"
    warn "'cdk destroy' fails on namespace-stack, check domain status:"
    warn "  aws datazone get-domain --identifier $DOMAIN_ID --region $REGION"
  fi

  info "Waiting for domain deletion to complete (up to ${DOMAIN_WAIT_MAX_SECONDS}s)..."
  DEADLINE=$(( $(date +%s) + DOMAIN_WAIT_MAX_SECONDS ))
  while true; do
    GET_DOMAIN_ERR=$(mktemp)
    STATUS=$(aws datazone get-domain --identifier "$DOMAIN_ID" --region "$REGION" \
      --query 'status' --output text 2>"$GET_DOMAIN_ERR")
    GET_DOMAIN_EXIT=$?
    GET_DOMAIN_STDERR=$(cat "$GET_DOMAIN_ERR")
    rm -f "$GET_DOMAIN_ERR"

    if [ "$GET_DOMAIN_EXIT" -ne 0 ]; then
      if echo "$GET_DOMAIN_STDERR" | grep -q "ResourceNotFoundException"; then
        ok "Domain $DOMAIN_ID no longer exists."
        break
      fi
      if echo "$GET_DOMAIN_STDERR" | grep -q "AccessDeniedException"; then
        # DataZone returns AccessDenied (not ResourceNotFound) for domains
        # that have been deleted — treat as gone.
        ok "Domain $DOMAIN_ID no longer exists (AccessDenied → deleted)."
        break
      fi
      warn "get-domain API call failed (throttling or network failure) —"
      warn "not treating as deleted. Error: $GET_DOMAIN_STDERR"
      if [ "$(date +%s)" -ge "$DEADLINE" ]; then
        warn "get-domain kept failing through the ${DOMAIN_WAIT_MAX_SECONDS}s"
        warn "wait budget — proceeding anyway; 'cdk destroy' will fail on"
        warn "namespace-stack if the domain hasn't actually finished deleting."
        break
      fi
      sleep 20
      continue
    fi

    if [ -z "$STATUS" ] || [ "$STATUS" == "None" ]; then
      ok "Domain $DOMAIN_ID no longer exists."
      break
    fi
    if [ "$STATUS" == "DELETION_FAILED" ]; then
      warn "Domain $DOMAIN_ID reported DELETION_FAILED. Proceeding anyway —"
      warn "'cdk destroy' will likely fail on namespace-stack; check"
      warn "  aws datazone get-domain --identifier $DOMAIN_ID --region $REGION"
      warn "for the failure reason and re-run this script."
      break
    fi

    if [ "$(date +%s)" -ge "$DEADLINE" ]; then
      warn "Domain $DOMAIN_ID still $STATUS after ${DOMAIN_WAIT_MAX_SECONDS}s."
      warn "Proceeding anyway — 'cdk destroy' will fail on namespace-stack if"
      warn "the domain (or its retained children) haven't finished deleting;"
      warn "re-run this script if that happens."
      break
    fi

    info "Domain status: $STATUS, waiting 20s..."
    sleep 20
  done
fi

# ── Step 6: Delete connector stacks and federated Glue connections ─────────
# Connector stacks belong to separate CDK apps in connectors/ that the CDK stack destroy never
# sees; left behind each keeps a spill bucket and a KMS key alive. They are deleted with
# delete-stack rather than the CDK CLI because synth needs COA's role ARNs from SSM, which
# may already be gone at teardown. Everything they own is RemovalPolicy.DESTROY.
echo ""
echo "=== Step 6/8: Delete connector stacks and federated Glue connections ==="

# Matched by suffix: every connector's stack ends in -coa-connector (CONNECTOR_FUNCTION_SUFFIX
# in connectors/cdk-toolkit).
# DELETE_IN_PROGRESS too: an earlier run may have started a delete that step 8 still awaits.
CONNECTORS_DELETING=()
CONNECTOR_STACKS=""
# "<name>\t<status>" of every stack under this prefix that is not deleted.
list_prefix_stacks() {
  aws cloudformation list-stacks --region "$REGION" \
    --stack-status-filter "${CFN_LIVE_STATUSES[@]}" DELETE_IN_PROGRESS "${CFN_BUSY_STATUSES[@]}" \
    --query "StackSummaries[?starts_with(StackName, '${STACK_PREFIX}-')].[StackName,StackStatus]" --output text
}
# A sibling deployment whose name extends this one (env "dev-b" next to "dev") has stacks
# that match too: the name prefix of every other network stack, whatever its state.
siblings_in() {
  awk -v own="$NETWORK_STACK" '$1 ~ /-network$/ && $1 != own { sub(/network$/, "", $1); print $1 }' <<< "$1"
}
if ! PREFIX_LIST=$(list_prefix_stacks 2>&1); then
  err "Could not list the connector stacks: $PREFIX_LIST"
  LOOKUP_FAILED=true
  PREFIX_LIST=""
fi
SIBLINGS=$(siblings_in "$PREFIX_LIST")
while IFS=$'\t' read -r NAME STATUS; do
  [[ "$NAME" == *-coa-connector && " ${CFN_BUSY_STATUSES[*]} " != *" $STATUS "* ]] || continue
  for SIBLING in $SIBLINGS; do [[ "$NAME" == "$SIBLING"* ]] && continue 2; done
  CONNECTOR_STACKS+=" $NAME"
done <<< "$PREFIX_LIST"

if [ -z "$CONNECTOR_STACKS" ]; then
  [ "$LOOKUP_FAILED" = true ] || ok "No connector stacks (${STACK_PREFIX}-*-coa-connector) — nothing to delete"
else
  # Awaited in step 8: the VPC-attached Databricks connector waits up to ~20 minutes for
  # Lambda to release its ENIs, and nothing step 7 deletes depends on it.
  for CONNECTOR_STACK in $CONNECTOR_STACKS; do
    echo "Deleting $CONNECTOR_STACK..."
    if aws cloudformation delete-stack --stack-name "$CONNECTOR_STACK" --region "$REGION"; then
      CONNECTORS_DELETING+=("$CONNECTOR_STACK")
    else
      warn "delete-stack failed for $CONNECTOR_STACK — continuing."
    fi
  done
fi
# A connector deployed with a custom FUNCTION_NAME_PREFIX carries a name this filter cannot
# predict, so it is not covered. Say so rather than implying the account is clean.
echo "Note: only ${STACK_PREFIX}-* connector stacks are covered. A connector deployed with a"
echo "custom FUNCTION_NAME_PREFIX must be destroyed by hand."

# The integ suites' AOSS inspect stack (tests/cdk, stack_kind=aoss-inspect) puts a Lambda and
# a security group into this deployment's VPC, so the network stack cannot delete while it is
# there. Named after the resource prefix alone, like the /<prefix>/opensearch/* it reads.
INSPECT_STACK="${PREFIX}-integ-aoss-inspect"
# Its Lambda's name, for the ENI sweep in step 8. Same string today, but set separately in
# tests/cdk/lib/aoss-inspect-stack.ts, whose test checks both against these two lines.
INSPECT_FN="${PREFIX}-integ-aoss-inspect"
INSPECT_STATUS=$(stack_status "$INSPECT_STACK" "$REGION")
case "$INSPECT_STATUS" in
  GONE|DELETE_COMPLETE|REVIEW_IN_PROGRESS) ;;  # the last holds change sets only
  # Test-only stack: a failed lookup must not mark a customer's run unverified.
  UNKNOWN) warn "Could not check for the integ test inspect stack; the final check looks again." ;;
  DELETE_IN_PROGRESS) CONNECTORS_DELETING+=("$INSPECT_STACK") ;;
  *_IN_PROGRESS) warn "$INSPECT_STACK is $INSPECT_STATUS — not deleting it; see the verification below." ;;
  *)
    echo "Deleting $INSPECT_STACK..."
    if aws cloudformation delete-stack --stack-name "$INSPECT_STACK" --region "$REGION"; then
      CONNECTORS_DELETING+=("$INSPECT_STACK")
    else
      warn "delete-stack failed for $INSPECT_STACK — continuing."
    fi ;;
esac

# Federated Glue connections: the sources service creates one per registered database source at
# runtime (provision_federated_catalog), so no stack deletes them, and each keeps an ENI on the
# network stack's connector security group. Deleted the way the API's source delete does
# (cleanup_federated_resources): federated catalog, Lake Formation registration, connection.
# shellcheck source=lib/glue-catalog-name.sh source-path=SCRIPTDIR
source "${REPO_ROOT}/scripts/lib/glue-catalog-name.sh"
GLUE_NAME_PREFIX=$(coa_glue_catalog_prefix "$PREFIX" "$ENV")
GLUE_NAME_PATTERN=$(coa_glue_catalog_pattern "$PREFIX" "$ENV") || GLUE_NAME_PATTERN=""
# Glue deletes a connection's ENI about 19 minutes after DeleteConnection; step 8 waits that out.
GLUE_ENI_WAIT_MAX_SECONDS=1800
# A connection being created cannot be deleted; it took about 4.5 minutes to become READY.
GLUE_CONNECTION_SETTLE_MAX_SECONDS=600
GLUE_FAILED=false
GLUE_SG_IN_USE=false   # a connection that still exists uses the connector group: no wait helps
GLUE_LEFT=()           # commands for what could not be deleted: a failure; step 8 recomputes it
GLUE_DENIED=()         # commands for what was refused for want of permission: kept, never retried
GLUE_CATALOGS_LEFT=()  # catalogs whose connection is gone: reported, not a failure
CONNECTOR_SG_ID=""

case "$REGION" in us-gov-*) GLUE_PARTITION=aws-us-gov ;; cn-*) GLUE_PARTITION=aws-cn ;; *) GLUE_PARTITION=aws ;; esac
GLUE_ACCOUNT=""
GLUE_ROLE_ARN=""
GLUE_PRINCIPAL=""

# The network stack's connector security group, which only federated Glue connections use.
find_connector_sg() {
  local out
  if ! out=$(aws cloudformation list-stack-resources --stack-name "$NETWORK_STACK" --region "$(region_of "$NETWORK_STACK")" \
      --query "StackResourceSummaries[?ResourceType=='AWS::EC2::SecurityGroup' && starts_with(LogicalResourceId, 'ConnectorSG')].PhysicalResourceId" \
      --output text 2>&1); then
    [[ "$out" == *"does not exist"* ]] && return 0
    err "Could not look up the connector security group of $NETWORK_STACK: $out"
    return 1
  fi
  CONNECTOR_SG_ID=$(echo "$out" | tr '\t' '\n' | grep -m1 '^sg-') || :  # none: a network stack without one
}

# shellcheck disable=SC2317,SC2329  # invoked indirectly via poll
glue_connection_settled() {
  GLUE_STATUS=$(status_of EntityNotFoundException aws glue get-connection --name "$1" --region "$REGION" \
    --query 'Connection.Status' --output text)
  [ "$GLUE_STATUS" != "IN_PROGRESS" ]
}

# Lake Formation gives DROP on a federated catalog to its creator, COA's provisioner role, alone:
# a data lake administrator grants it to themselves first. For anyone else both calls fail.
drop_federated_catalog() {
  local revoke_error
  GLUE_DROP_ERROR=$(aws glue delete-catalog --catalog-id "$1" --region "$REGION" 2>&1) \
    && { ok "Deleted federated catalog $1"; return 0; }
  [[ "$GLUE_DROP_ERROR" == *EntityNotFoundException* ]] && return 0
  [[ "$GLUE_DROP_ERROR" == *"Lake Formation permission"* ]] && [ -n "$GLUE_PRINCIPAL" ] || return 1
  aws lakeformation grant-permissions --region "$REGION" --principal "DataLakePrincipalIdentifier=$GLUE_PRINCIPAL" \
    --resource "{\"Catalog\":{\"Id\":\"${GLUE_ACCOUNT}:$1\"}}" --permissions DROP >/dev/null 2>&1 || return 1
  if ! GLUE_DROP_ERROR=$(aws glue delete-catalog --catalog-id "$1" --region "$REGION" 2>&1); then
    [[ "$GLUE_DROP_ERROR" == *EntityNotFoundException* ]] && return 0  # deleted meanwhile, and the grant with it
    # Leave no grant behind.
    if ! revoke_error=$(aws lakeformation revoke-permissions --region "$REGION" --principal "DataLakePrincipalIdentifier=$GLUE_PRINCIPAL" \
        --resource "{\"Catalog\":{\"Id\":\"${GLUE_ACCOUNT}:$1\"}}" --permissions DROP 2>&1 >/dev/null); then
      err "Could not revoke the DROP this run granted $GLUE_PRINCIPAL on catalog $1, so the grant is still on it: $revoke_error"
      glue_left "$revoke_error" "aws lakeformation revoke-permissions --region $REGION --permissions DROP --principal DataLakePrincipalIdentifier=$GLUE_PRINCIPAL --resource '{\"Catalog\":{\"Id\":\"${GLUE_ACCOUNT}:$1\"}}'"
    fi
    return 1
  fi
  ok "Deleted federated catalog $1, after granting $GLUE_PRINCIPAL DROP on it"
}

# Record what could not be deleted ("$1": the error; then the commands that would): a refusal
# stands for the whole run, anything else may clear by step 8.
glue_left() {
  local error="$1"; shift
  GLUE_FAILED=true
  if [[ "$error" == *AccessDenied* || "$error" == *"Lake Formation permission"* ]]; then
    GLUE_DENIED+=("$@")
  else
    GLUE_LEFT+=("$@")
  fi
}

grant_drop_command() {
  echo "aws lakeformation grant-permissions --region $REGION --permissions DROP --principal" \
    "DataLakePrincipalIdentifier=<your-principal-arn> --resource '{\"Catalog\":{\"Id\":\"${GLUE_ACCOUNT}:$1\"}}'"
}

# The caller as Lake Formation names principals: a role's ARN, not its session's.
caller_principal() {
  local arn role
  arn=$(aws sts get-caller-identity --query Arn --output text 2>/dev/null) || return 0
  case "$arn" in
    *:assumed-role/*)
      role=${arn#*:assumed-role/}
      role=${role%%/*}
      aws iam get-role --role-name "$role" --query Role.Arn --output text 2>/dev/null \
        || echo "arn:${GLUE_PARTITION}:iam::${GLUE_ACCOUNT}:role/$role" ;;
    arn:*) echo "$arn" ;;
  esac
}

delete_federated_connection() {
  local name="$1" status="$2" out conn_arn
  conn_arn="arn:${GLUE_PARTITION}:glue:${REGION}:${GLUE_ACCOUNT}:connection/${name}"
  if [ "$status" == "IN_PROGRESS" ]; then
    info "Glue connection $name is still being created; waiting up to ${GLUE_CONNECTION_SETTLE_MAX_SECONDS}s ..."
    if ! poll "$GLUE_CONNECTION_SETTLE_MAX_SECONDS" 15 glue_connection_settled "$name"; then
      err "Glue connection $name is still $GLUE_STATUS after ${GLUE_CONNECTION_SETTLE_MAX_SECONDS}s."
      GLUE_SG_IN_USE=true
      glue_left "$GLUE_STATUS" "aws glue delete-connection --region $REGION --connection-name $name"
      return
    fi
    [ "$GLUE_STATUS" == "GONE" ] && return
  fi
  # Glue refuses to delete a connection its federated catalog still uses ("federated resources
  # associated with connection").
  if ! drop_federated_catalog "$name"; then
    err "Could not drop federated catalog $name, so its connection cannot be deleted either: $GLUE_DROP_ERROR"
    GLUE_SG_IN_USE=true
    glue_left "$GLUE_DROP_ERROR" "$(grant_drop_command "$name")" "aws glue delete-catalog --region $REGION --catalog-id $name"
    return
  fi
  if ! out=$(aws lakeformation deregister-resource --resource-arn "$conn_arn" --region "$REGION" 2>&1) \
      && [[ "$out" != *EntityNotFoundException* ]]; then
    err "Could not deregister $conn_arn from Lake Formation: $out"
    glue_left "$out" "aws lakeformation deregister-resource --region $REGION --resource-arn $conn_arn"
  fi
  if out=$(aws glue delete-connection --connection-name "$name" --region "$REGION" 2>&1) \
      || [[ "$out" == *EntityNotFoundException* ]]; then
    ok "Deleted federated Glue connection $name, left by a registered database source;"
    ok "  Glue releases its ENI about 20 minutes later."
  else
    err "Could not delete Glue connection $name: $out"
    GLUE_SG_IN_USE=true
    glue_left "$out" "aws glue delete-connection --region $REGION --connection-name $name"
  fi
}

# Delete this deployment's federated Glue connections, and Lake Formation registrations whose
# connection is gone. "$1" = quiet: say nothing when there is nothing to do.
sweep_federated_connections() {
  local out name status role sgs arn dereg listed=() found=0 note=warn
  [ "${1:-}" == quiet ] && note=:  # step 8: step 6 reported what it leaves
  GLUE_SG_IN_USE=false
  if [ "${1:-}" == quiet ]; then  # step 8 starts over: only what is still left fails the run
    GLUE_LEFT=()
    GLUE_CATALOGS_LEFT=()
    GLUE_FAILED=false
    [ ${#GLUE_DENIED[@]} -eq 0 ] || GLUE_FAILED=true
  fi
  if [ -z "$GLUE_NAME_PATTERN" ]; then
    [ "${1:-}" == quiet ] && return 0
    warn "SCL_PREFIX '$PREFIX' starts with a digit, so the federated Glue connections of this deployment"
    warn "are not named ${GLUE_NAME_PREFIX}* and are not looked for. Check for them by hand:"
    warn "  aws glue get-connections --region $REGION --query 'ConnectionList[].Name'"
    return 0
  fi
  find_connector_sg || { GLUE_FAILED=true; return 0; }
  if [ -z "$GLUE_ACCOUNT" ]; then
    GLUE_ACCOUNT=$(aws sts get-caller-identity --query Account --output text 2>/dev/null)
    GLUE_ROLE_ARN="arn:${GLUE_PARTITION}:iam::${GLUE_ACCOUNT}:role/${STACK_PREFIX}-federated-catalog-role"
    GLUE_PRINCIPAL=$(caller_principal)
  fi
  if ! out=$(aws glue get-connections --region "$REGION" --hide-password \
      --query "ConnectionList[].[Name, Status || '-', ConnectionProperties.ROLE_ARN || '-', join(' ', PhysicalConnectionRequirements.SecurityGroupIdList || \`[]\`) || '-']" \
      --output text 2>&1); then
    err "Could not list the Glue connections, so this deployment's federated ones are unknown: $out"
    glue_left "$out" "aws glue get-connections --region $REGION --query 'ConnectionList[?starts_with(Name, \`${GLUE_NAME_PREFIX}\`)].Name'"
    return 0
  fi
  # Ours only when the name, the role and the security group all are: dash-stripping and
  # lowercasing give "coa"/"dev-1" and "coa"/"dev1" the same names, but not the same role.
  while IFS=$'\t' read -r name status role sgs; do
    [ -z "$name" ] || [ "$name" == "None" ] && continue
    listed+=("$name")
    if [[ ! "$name" =~ $GLUE_NAME_PATTERN ]]; then
      if [ -n "$CONNECTOR_SG_ID" ] && [[ " $sgs " == *" $CONNECTOR_SG_ID "* ]]; then
        $note "Glue connection $name is not this deployment's but uses its connector security group"
        $note "  $CONNECTOR_SG_ID: $NETWORK_STACK cannot be deleted while it exists."
        GLUE_SG_IN_USE=true
      fi
    elif [ "$role" != "$GLUE_ROLE_ARN" ]; then
      $note "Leaving Glue connection $name: named like this deployment's, but its role is $role,"
      $note "  not $GLUE_ROLE_ARN (another deployment whose prefix and env sanitise the same way)."
      if [ -n "$CONNECTOR_SG_ID" ] && [[ " $sgs " == *" $CONNECTOR_SG_ID "* ]]; then
        $note "  It uses the connector security group $CONNECTOR_SG_ID: $NETWORK_STACK cannot be deleted while it exists."
        GLUE_SG_IN_USE=true
      fi
    elif [ -z "$CONNECTOR_SG_ID" ] || [[ " $sgs " != *" $CONNECTOR_SG_ID "* ]]; then
      $note "Leaving Glue connection $name: it does not use this deployment's connector security group"
      $note "  (${CONNECTOR_SG_ID:-none found in $NETWORK_STACK}; it uses $sgs)."
    elif [[ " ${GLUE_DENIED[*]-} " == *" --catalog-id $name "* || " ${GLUE_DENIED[*]-} " == *" --connection-name $name "* ]]; then
      GLUE_SG_IN_USE=true  # refused earlier in this run, and would be again
    else
      found=$((found + 1))
      delete_federated_connection "$name" "$status"
    fi
  done <<< "$out"

  # Left by an earlier run whose deregistration failed, or by an API delete that stopped half-way.
  if ! out=$(aws lakeformation list-resources --region "$REGION" \
      --query "ResourceInfoList[?RoleArn=='${GLUE_ROLE_ARN}'].ResourceArn" --output text 2>&1); then
    err "Could not list the Lake Formation registrations: $out"
    glue_left "$out" "aws lakeformation list-resources --region $REGION --query \"ResourceInfoList[?RoleArn=='${GLUE_ROLE_ARN}']\""
  else
    for arn in $out; do
      name="${arn##*:connection/}"
      [[ "$arn" == *":connection/"* && "$name" =~ $GLUE_NAME_PATTERN ]] || continue
      [[ " ${GLUE_LEFT[*]-} ${GLUE_DENIED[*]-} " == *" --resource-arn $arn "* ]] && continue  # failed already
      [ "$(status_of EntityNotFoundException aws glue get-connection --name "$name" --region "$REGION" \
        --query Connection.Name --output text)" == "GONE" ] || continue
      found=$((found + 1))
      if dereg=$(aws lakeformation deregister-resource --resource-arn "$arn" --region "$REGION" 2>&1) \
          || [[ "$dereg" == *EntityNotFoundException* ]]; then
        ok "Deregistered $arn from Lake Formation (its connection was already deleted)"
      else
        err "Could not deregister $arn from Lake Formation: $dereg"
        glue_left "$dereg" "aws lakeformation deregister-resource --region $REGION --resource-arn $arn"
      fi
    done
  fi

  # Catalogs whose connection is gone bind to the next connection given their name: list them.
  # Only a Lake Formation admin sees federated catalogs here; to anyone else the list is empty.
  if out=$(aws glue get-catalogs --region "$REGION" --query 'CatalogList[].Name' --output text 2>/dev/null); then
    for name in $out; do
      [[ "$name" =~ $GLUE_NAME_PATTERN ]] || continue
      [[ " ${listed[*]-} " == *" $name "* ]] || GLUE_CATALOGS_LEFT+=("$name")
    done
  fi
  [ "$found" -eq 0 ] && [ "${1:-}" != quiet ] && ok "No federated Glue connections of this deployment (${GLUE_NAME_PREFIX}*)."
  return 0
}

# Step 8: true once no ENI of a deleted federated connection holds the connector security group.
# Glue's own release deletes them; one it detached but left (its connection role went first, in
# step 7) is deleted here. Attached ones are AWS's to release: an account cannot detach them.
# Returns 2 when the lookup fails.
glue_enis_released() {
  local out eni status vpc desc held=()
  if ! out=$(aws ec2 describe-network-interfaces --region "$REGION" --filters "Name=group-id,Values=$CONNECTOR_SG_ID" \
      --query "NetworkInterfaces[].[NetworkInterfaceId, Status, VpcId, Description || '-']" --output text 2>&1); then
    GLUE_HELD_ENIS="unknown (the lookup failed: $out)"
    return 2
  fi
  while IFS=$'\t' read -r eni status vpc desc; do
    [[ "$desc" =~ ^[0-9a-f]{12}-[A-Z][A-Z0-9_]*$ ]] || continue  # "<12 hex>-<ENGINE>": Glue's
    if [ "$status" == "available" ] && [ -n "$VPC_ID" ] && [ "$vpc" == "$VPC_ID" ] \
        && aws ec2 delete-network-interface --network-interface-id "$eni" --region "$REGION" >/dev/null 2>&1; then
      ok "Deleted ENI $eni ($desc), which Glue detached from a deleted federated connection but left"
      continue
    fi
    held+=("$eni")
  done <<< "$out"
  GLUE_HELD_ENIS="${held[*]-}"
  [ ${#held[@]} -eq 0 ]
}

# Polled: done once no ENI is held, or once the lookup fails (GLUE_ENI_RC tells which).
glue_enis_settled() {
  glue_enis_released
  GLUE_ENI_RC=$?
  [ "$GLUE_ENI_RC" -ne 1 ]
}

wait_for_glue_enis() {
  [ -n "$CONNECTOR_SG_ID" ] || return 0
  # A connection that still exists keeps its ENI, maybe an available one: delete none, wait for none.
  [ "$GLUE_SG_IN_USE" = true ] && return 0
  if ! glue_enis_settled; then
    info "Waiting up to ${GLUE_ENI_WAIT_MAX_SECONDS}s for Glue to release the ENIs of deleted federated"
    info "connections on $CONNECTOR_SG_ID ($GLUE_HELD_ENIS); it does about 20 minutes after each delete..."
    if poll "$GLUE_ENI_WAIT_MAX_SECONDS" 30 glue_enis_settled && [ "$GLUE_ENI_RC" -eq 0 ]; then
      ok "Glue released them."
      return 0
    fi
  fi
  [ "$GLUE_ENI_RC" -eq 0 ] && return 0
  if [ "$GLUE_ENI_RC" -eq 2 ]; then
    err "Could not tell whether Glue still holds ENIs of federated connections on $CONNECTOR_SG_ID: $GLUE_HELD_ENIS."
  else
    err "Glue is still releasing the ENIs of deleted federated connections on $CONNECTOR_SG_ID: $GLUE_HELD_ENIS."
    err "  $NETWORK_STACK cannot be deleted until they are gone; run this again in a few minutes."
  fi
  GLUE_FAILED=true
}

echo ""
echo "Federated Glue connections (${GLUE_NAME_PREFIX}*):"
sweep_federated_connections

# ── Step 7: cdk destroy every stack but network ───────────────────────────
# Network is left to step 8: its VPC is what AgentCore's ENIs keep in use.
echo ""
echo "=== Step 7/8: cdk destroy (every stack but network) ==="

# CloudFormation cannot delete a Runtime AgentCore is still deleting (AccessDenied),
# so give step 1's deletes a moment; fix_failed_stack handles stragglers.
# shellcheck disable=SC2317,SC2329  # invoked indirectly via poll
runtime_gone() { [ "$(runtime_state "$1" "$REGION")" == "GONE" ]; }
DEADLINE=$(( $(date +%s) + RUNTIME_DELETE_WAIT_MAX_SECONDS ))
for RUNTIME_ID in ${DELETED_RUNTIME_IDS[@]+"${DELETED_RUNTIME_IDS[@]}"}; do
  if poll $(( DEADLINE - $(date +%s) )) 10 runtime_gone "$RUNTIME_ID"; then
    ok "AgentCore Runtime $RUNTIME_ID deleted"
  else
    info "AgentCore Runtime $RUNTIME_ID is still being deleted; continuing."
  fi
done

# Deletes every object version and delete marker in a bucket. The access-log buckets are
# versioned (constructs/access-logs-bucket.ts), so `aws s3 rm` would only add delete markers.
# A page holds at most 1000 entries, the most one delete-objects call takes, and goes in on
# stdin: 1000 long keys can pass Linux's 128 KiB limit on one argument. A page that comes
# back unchanged after its delete (a key S3 refused, or kept) is tried twice more, then
# given up, so neither a transient error nor a key that never goes stops or hangs the run.
empty_versioned_bucket() {
  local bucket="$1" region="$2" page batch previous="" result="" tries=0
  while :; do
    page="$(aws s3api list-object-versions --bucket "$bucket" --region "$region" \
      --expected-bucket-owner "$APPROVED_ACCOUNT" --max-keys 1000 --no-paginate --output json)" || return 1
    batch="$(printf '%s' "$page" | python3 -c '
import json, sys
page = json.loads(sys.stdin.read() or "{}")
objects = [{"Key": o["Key"], "VersionId": o["VersionId"]}
           for kind in ("Versions", "DeleteMarkers") for o in page.get(kind) or []]
print(json.dumps({"Objects": objects[:1000], "Quiet": True}) if objects else "")')" || return 1
    [ -n "$batch" ] || return 0
    if [ "$batch" == "$previous" ]; then
      tries=$((tries + 1))
      if [ "$tries" -ge 3 ]; then
        err "Could not delete every version in $bucket: ${result:-the same versions came back after each delete}"
        return 1
      fi
      sleep 5
    else
      tries=0
    fi
    previous="$batch"
    # Quiet mode prints only the entries it could not delete (nothing when all went).
    result="$(printf '%s' "$batch" | aws s3api delete-objects --bucket "$bucket" --region "$region" \
      --expected-bucket-owner "$APPROVED_ACCOUNT" --delete file:///dev/stdin --output json)" || return 1
  done
}

# Prints empty_versioned_bucket's way as a command to run by hand: 1000 versions or delete markers
# a page, the batch on stdin, until a page lists none. A page that comes back unchanged after its
# delete is tried twice more, 5 s apart, then given up. POSIX shell in a subshell, so bash, zsh and
# sh all run it as printed; it exits 0 only once the bucket is empty.
print_empty_command() {
  echo "    (b=$1 r=$2 a=$3 prev= tries=0"
  sed 's/^/    /' <<'EOF'
while batch=$(aws s3api list-object-versions --bucket "$b" --region "$r" --expected-bucket-owner "$a" \
    --max-keys 1000 --no-paginate --output json \
    --query '{Objects: [Versions || `[]`, DeleteMarkers || `[]`][].{Key: Key, VersionId: VersionId}, Quiet: `true`}'); do
  case "$batch" in *'"Key"'*) ;; *) echo "Emptied $b."; exit 0 ;; esac
  if [ "$batch" = "$prev" ]; then
    tries=$((tries + 1))
    [ "$tries" -lt 3 ] || { echo "Could not delete every version in $b: see the errors above."; exit 1; }
    sleep 5
  else tries=0; fi
  prev=$batch
  printf '%s' "$batch" | AWS_PAGER= aws s3api delete-objects --bucket "$b" --region "$r" --expected-bucket-owner "$a" \
    --delete file:///dev/stdin --output json || exit 1
done; exit 1)
EOF
}

# Whether step 7 may empty bucket $3 of stack $1: the classifier already matched the name to
# one of that stack's own access-log buckets (never in prod), and the stack must be in the
# approved account too. Emptying deletes every old version for good.
may_empty_log_bucket() {
  local name="$1" region="$2" bucket="$3" stack_id stack_account
  # stderr kept apart: a warning the CLI prints on success must not become part of the StackId.
  # The file is under $CDK_OUT_DIR, which the EXIT trap removes.
  if ! stack_id=$(aws cloudformation describe-stacks --stack-name "$name" --region "$region" \
      --query 'Stacks[0].StackId' --output text 2>"$CDK_OUT_DIR/stack-lookup.err"); then
    err "$name: not emptying $bucket: could not read the stack's account: $(cat "$CDK_OUT_DIR/stack-lookup.err")"
    return 1
  fi
  stack_account=$(echo "$stack_id" | cut -d: -f5)
  if [ "$stack_account" != "$APPROVED_ACCOUNT" ]; then
    err "$name: not emptying $bucket: the stack is in account '${stack_account}', not $APPROVED_ACCOUNT."
    return 1
  fi
}

# <stack>/<bucket> for each bucket step 7 found failing to delete now, named as that stack's own
# access-log bucket outside prod, in a stack of the approved account: the only buckets it empties,
# and the only ones the closing report prints an emptying command for.
CLEARED_BUCKETS=()

# Fix what a DELETE_FAILED stack is known to fail on (see teardown_failures.py)
# and delete it again. Returns 0 on progress, 1 when it needs a person.
fix_failed_stack() {
  local name="$1" stack_region="$2" action logical physical rtype bucket rows
  local retain=() buckets=() unknown=()
  for _ in 1 2 3; do
    buckets=()
    unknown=()
    rows=0
    while IFS=$'\t' read -r action logical physical rtype; do
      rows=$((rows + 1))
      # A Runtime is left out only while it is going away: an earlier run's delete
      # counts as much as step 1's, and one whose delete failed counts for nothing.
      if [ "$rtype" == "AWS::BedrockAgentCore::Runtime" ]; then
        case "$(runtime_state "$physical" "$stack_region")" in
          GONE|DELETING) action="retain-deleted-runtime" ;;
          UNKNOWN) ;;  # unreadable: step 1's record decides
          *) action="unknown" ;;
        esac
      fi
      case "$action" in
        retain-*) [[ " ${retain[*]-} " == *" $logical "* ]] || retain+=("$logical") ;;
        empty-bucket) buckets+=("$physical") ;;
        foreign-bucket)
          err "$name: not emptying $physical: not one of this stack's access-log buckets in account $APPROVED_ACCOUNT (or a prod one)."
          unknown+=("$logical ($rtype)") ;;
        *) unknown+=("$logical ($rtype)") ;;
      esac
    done < <(aws cloudformation list-stack-resources --stack-name "$name" --region "$stack_region" \
        --output json 2>/dev/null | python3 "$CLASSIFIER" classify \
        --runtime-sgs "${AGENTCORE_SG_IDS[*]-}" --deleted-runtimes "${DELETED_RUNTIME_IDS[*]-}" \
        --stack "$name" --stack-prefix "$STACK_PREFIX" --account "$APPROVED_ACCOUNT" --env "$ENV")

    if [ "$rows" -eq 0 ]; then
      err "$name is DELETE_FAILED with no failed resource this script can fix."
      return 1
    fi
    if [ ${#unknown[@]} -gt 0 ]; then
      err "$name failed to delete for a reason this script does not handle: ${unknown[*]}"
      return 1
    fi
    # Every bucket is checked before any is emptied.
    for bucket in ${buckets[@]+"${buckets[@]}"}; do
      may_empty_log_bucket "$name" "$stack_region" "$bucket" || return 1
    done
    # All of them confirmed: each gets the report's command even if emptying an earlier one fails.
    for bucket in ${buckets[@]+"${buckets[@]}"}; do
      [[ " ${CLEARED_BUCKETS[*]-} " == *" $name/$bucket "* ]] || CLEARED_BUCKETS+=("$name/$bucket")
    done
    for bucket in ${buckets[@]+"${buckets[@]}"}; do
      info "$name: access-log bucket $bucket refilled after its auto-delete — emptying it"
      empty_versioned_bucket "$bucket" "$stack_region" || return 1
    done
    [ ${#retain[@]} -eq 0 ] && return 0  # emptied buckets: the next pass deletes it
    info "$name: deleting it again without ${retain[*]} (AgentCore still holds or deleted them)"
    if ! aws cloudformation delete-stack --stack-name "$name" --region "$stack_region" \
        --retain-resources "${retain[@]}"; then
      err "delete-stack failed for $name."
      return 1
    fi
    wait_stack_deleted "$name" "$stack_region" && { ok "Deleted $name (kept ${retain[*]})"; return 0; }
    [ "$LAST_STATUS" == "DELETE_FAILED" ] || { err "$name is still $LAST_STATUS; run this again."; return 1; }
    # A retained Runtime can let its security group fail next: look again.
  done
  err "$name still failed to delete after 3 attempts."
  return 1
}

# `cdk destroy` stops at the first stack that fails to delete: fix it and run
# again, while that makes progress.
DESTROY_EXIT=1
for PASS in $(seq "$DESTROY_MAX_PASSES"); do
  info "cdk destroy, pass $PASS (concurrency $DESTROY_CONCURRENCY)"
  pnpm --filter coa-infra exec cdk destroy "${NON_NETWORK_IDS[@]}" --exclusively \
    --app "$CDK_OUT_DIR" --force --concurrency "$DESTROY_CONCURRENCY" --region "$REGION"
  DESTROY_EXIT=$?
  [ "$DESTROY_EXIT" -eq 0 ] && break
  PROGRESS=false
  BLOCKED=false
  for NAME in "${NON_NETWORK_STACKS[@]}"; do
    STACK_REGION=$(region_of "$NAME")
    [ "$(stack_status "$NAME" "$STACK_REGION")" == "DELETE_FAILED" ] || continue
    if fix_failed_stack "$NAME" "$STACK_REGION"; then PROGRESS=true; else BLOCKED=true; fi
  done
  [ "$PROGRESS" = true ] && [ "$BLOCKED" = false ] || break
done

# ── Step 8: finish the network stack ──────────────────────────────────────
# Left until the ENIs in its subnets are gone: AgentCore's (up to ~8 h after the
# runtimes were deleted) and detached Lambda ones.
echo ""
echo "=== Step 8/8: Finish the network stack ==="

DEFERRED=false
NETWORK_FAILED=false
PENDING_SG_IDS=()  # held only by AgentCore's ENIs: the teardown can finish later
PROBLEM_SG_IDS=()  # kept by anything else: a failure
OTHER_ENIS=""      # set by only_agentcore_enis, which a failure without AgentCore's ENIs never calls
NETWORK_REGION=$(region_of "$NETWORK_STACK")
# Only the VPC the network stack created, empty for an imported one: GuardDuty's resources are deleted only here.
OWN_VPC_LOOKUP_ERROR=""  # why OWN_VPC_ID could not be looked up while the stack exists
if OWN_VPC_ID=$(aws cloudformation list-stack-resources --stack-name "$NETWORK_STACK" --region "$NETWORK_REGION" \
    --query "StackResourceSummaries[?ResourceType=='AWS::EC2::VPC'].PhysicalResourceId" --output text 2>&1); then
  OWN_VPC_ID=$(tr '\t' '\n' <<< "$OWN_VPC_ID" | grep -m1 '^vpc-')
else
  [[ "$OWN_VPC_ID" == *"does not exist"* ]] || OWN_VPC_LOOKUP_ERROR="$OWN_VPC_ID"
  OWN_VPC_ID=""
fi
# That VPC or the imported one (SCL_VPC_ID): where the Lambda ENIs are.
VPC_ID="$OWN_VPC_ID"
[ -z "$VPC_ID" ] && VPC_ID=$(aws ssm get-parameter --name "${SSM_PREFIX}/${ENV}/network/vpc-id" \
  --region "$NETWORK_REGION" --query 'Parameter.Value' --output text 2>/dev/null)
{ [ -z "$VPC_ID" ] || [ "$VPC_ID" == "None" ]; } && VPC_ID="${SCL_VPC_ID:-}"

# EC2 can still report a dependency for a moment after the last ENI is gone.
# shellcheck disable=SC2317,SC2329  # invoked indirectly via poll
delete_runtime_sg() {
  SG_DELETE_ERROR=$(aws ec2 delete-security-group --group-id "$1" --region "$REGION" 2>&1 >/dev/null) \
    || [[ "$SG_DELETE_ERROR" == *InvalidGroup.NotFound* ]]
}

# Delete the runtime security groups no live stack owns any more (retained, or
# left by an earlier run) once nothing holds them.
sweep_runtime_sgs() {
  local sg owner out
  PENDING_SG_IDS=()
  PROBLEM_SG_IDS=()
  find_runtime_sgs || LOOKUP_FAILED=true
  for sg in ${AGENTCORE_SG_IDS[@]+"${AGENTCORE_SG_IDS[@]}"}; do
    if ! owner=$(aws ec2 describe-security-groups --region "$REGION" --group-ids "$sg" \
        --query "SecurityGroups[0].Tags[?Key=='aws:cloudformation:stack-name'].Value | [0]" \
        --output text 2>&1); then
      [[ "$owner" == *InvalidGroup.NotFound* ]] && continue  # already deleted
      warn "Could not look up runtime security group $sg: $owner"
      PROBLEM_SG_IDS+=("$sg")
      continue
    fi
    if [ -n "$owner" ] && [ "$owner" != "None" ]; then
      case "$(stack_status "$owner" "$REGION")" in
        GONE|DELETE_COMPLETE) ;;
        UNKNOWN) warn "Could not look up $owner, the stack of $sg"; PROBLEM_SG_IDS+=("$sg"); continue ;;
        *) continue ;;  # its stack deletes it
      esac
    fi
    case "$(sg_holder "$sg")" in
      agentcore) PENDING_SG_IDS+=("$sg") ;;
      none)
        if poll 60 10 delete_runtime_sg "$sg"; then
          ok "Deleted retained runtime security group $sg"
        else
          warn "Could not delete runtime security group $sg: $SG_DELETE_ERROR"
          PROBLEM_SG_IDS+=("$sg")
        fi ;;
      other) warn "ENIs other than AgentCore's hold runtime security group $sg"; PROBLEM_SG_IDS+=("$sg") ;;
      *) PROBLEM_SG_IDS+=("$sg") ;;  # the lookup failed, as sg_holder said
    esac
  done
}

# Detached Lambda ENIs of this deployment's deleted functions; Lambda reclaims
# them on its own schedule, sometimes hours later.
sweep_detached_lambda_enis() {
  [ -z "$VPC_ID" ] && return 0
  local eni desc fn out
  while IFS=$'\t' read -r eni desc; do
    [ -z "$eni" ] && continue
    fn="${desc#AWS Lambda VPC ENI-}"
    # Only once its function is gone: a live one may still use the ENI.
    out=$(aws lambda get-function --function-name "$fn" --region "$REGION" 2>&1 >/dev/null) && continue
    [[ "$out" == *ResourceNotFoundException* ]] || continue
    if out=$(aws ec2 delete-network-interface --network-interface-id "$eni" --region "$REGION" 2>&1); then
      ok "Deleted detached Lambda ENI $eni ($fn)"
    else
      warn "Could not delete detached Lambda ENI $eni: $out"
    fi
  done < <(aws ec2 describe-network-interfaces --region "$REGION" \
    --filters "Name=vpc-id,Values=$VPC_ID" "Name=status,Values=available" \
      "Name=description,Values=AWS Lambda VPC ENI-${STACK_PREFIX}-*,AWS Lambda VPC ENI-${INSPECT_FN}*" \
    --query 'NetworkInterfaces[].[NetworkInterfaceId,Description]' --output text 2>/dev/null)
}

# GuardDuty Runtime Monitoring adds an interface endpoint and a security group to each VPC
# running a monitored task. CloudFormation knows neither, and both keep the subnets and the VPC.
GUARDDUTY_SERVICE="com.amazonaws.${REGION}.guardduty-data"
GUARDDUTY_SG_NAME="GuardDutyManagedSecurityGroup-${OWN_VPC_ID}"
GUARDDUTY_ENDPOINT_DELETE_WAIT_SECONDS=600
GUARDDUTY_SG_DELETE_WAIT_SECONDS=300
GUARDDUTY_ENDPOINTS=()
GUARDDUTY_SGS=()
GUARDDUTY_LEFT=""  # why GuardDuty's resources are still in the VPC: a failure, never a deferral
GUARDDUTY_ASK=false  # left only because SCL_DESTROY_DELETE_GUARDDUTY_ENDPOINT is unset
GUARDDUTY_DELETE_FAILED=false  # GUARDDUTY_LEFT says why a delete failed, not a lookup
guardduty_denied() { [[ "$GUARDDUTY_LEFT" == *UnauthorizedOperation* || "$GUARDDUTY_LEFT" == *AccessDenied* ]]; }

# shellcheck disable=SC2317,SC2329  # invoked indirectly via poll
guardduty_endpoint_gone() {
  local out
  if out=$(aws ec2 describe-vpc-endpoints --region "$REGION" --vpc-endpoint-ids "$1" \
      --query "VpcEndpoints[?State!='deleted'].VpcEndpointId" --output text 2>&1); then
    [ -z "$out" ] || [ "$out" == "None" ]
  else
    [[ "$out" == *InvalidVpcEndpointId.NotFound* ]]
  fi
}

# Why GuardDuty's endpoint must stay, if anything else may use the VPC: its subnets are shared
# through RAM, or ENIs other than our AgentCore's, ours and the network stack's own are left ($@: the endpoints).
guardduty_vpc_in_use() {
  local subnets shared subnet stack_ids out eni desc groups sg foreign=()
  subnets=$(aws ec2 describe-subnets --region "$REGION" --filters "Name=vpc-id,Values=$OWN_VPC_ID" \
    --query 'Subnets[].SubnetId' --output text 2>&1) || { echo "could not list its subnets: $subnets"; return; }
  shared=$(aws ram list-resources --region "$REGION" --resource-owner SELF --resource-type ec2:Subnet \
    --query 'resources[].arn' --output text 2>&1) || { echo "could not check for RAM-shared subnets: $shared"; return; }
  # Paginated text output puts each page on a line of its own.
  for subnet in $subnets; do
    [[ " ${shared//[$'\t\n']/ } " == *"/$subnet "* ]] && { echo "subnet $subnet is shared through AWS RAM"; return; }
  done
  stack_ids=$(aws cloudformation list-stack-resources --stack-name "$NETWORK_STACK" --region "$NETWORK_REGION" \
    --query 'StackResourceSummaries[].PhysicalResourceId' --output text 2>&1) \
    || { echo "could not list $NETWORK_STACK: $stack_ids"; return; }
  out=$(aws ec2 describe-network-interfaces --region "$REGION" --filters "Name=vpc-id,Values=$OWN_VPC_ID" \
    --query "NetworkInterfaces[?InterfaceType!='agentic_ai' && !starts_with(Description || '', 'AWS Lambda VPC ENI-${STACK_PREFIX}-')].[NetworkInterfaceId,InterfaceType,Description]" \
    --output text 2>&1) || { echo "could not list the ENIs in $OWN_VPC_ID: $out"; return; }
  while IFS=$'\t' read -r eni _ desc; do
    [ -n "$eni" ] || continue
    case "$desc" in
      "VPC Endpoint Interface "*|"Interface for NAT Gateway "*)
        [[ " $* ${stack_ids//[$'\t\n']/ } " == *" ${desc##* } "* ]] && continue ;;
    esac
    foreign+=("$eni")
  done <<< "$out"
  # AgentCore's ENIs count as ours only on this deployment's runtime security groups.
  out=$(aws ec2 describe-network-interfaces --region "$REGION" --filters "Name=vpc-id,Values=$OWN_VPC_ID" \
    --query "NetworkInterfaces[?InterfaceType=='agentic_ai'].[NetworkInterfaceId,join(' ', Groups[].GroupId)]" \
    --output text 2>&1) || { echo "could not list AgentCore's ENIs in $OWN_VPC_ID: $out"; return; }
  while IFS=$'\t' read -r eni groups; do
    [ -n "$eni" ] || continue
    for sg in ${groups:-none}; do
      [[ " ${AGENTCORE_SG_IDS[*]-} " == *" $sg "* ]] || { foreign+=("$eni"); break; }
    done
  done <<< "$out"
  [ ${#foreign[@]} -eq 0 ] || echo "other ENIs are still in the VPC: ${foreign[*]}"
}

# Delete GuardDuty's endpoint and security group from the VPC the network stack created, once
# nothing else can use it, if SCL_DESTROY_DELETE_GUARDDUTY_ENDPOINT=1; else say why they stay.
# An imported VPC is not deleted, so they cannot block the teardown there.
sweep_guardduty_endpoints() {
  local out account id service vpc owner tag reason="" deadline unconfirmed=()
  GUARDDUTY_LEFT=""
  GUARDDUTY_ASK=false
  GUARDDUTY_DELETE_FAILED=false
  GUARDDUTY_ENDPOINTS=()
  GUARDDUTY_SGS=()
  if [ -n "$OWN_VPC_LOOKUP_ERROR" ]; then
    GUARDDUTY_LEFT="Could not look up the network stack's VPC to check it for GuardDuty's resources: $OWN_VPC_LOOKUP_ERROR"
    return 0
  fi
  [ -n "$OWN_VPC_ID" ] || return 0
  account=$(aws sts get-caller-identity --query Account --output text 2>/dev/null)
  if ! out=$(aws ec2 describe-vpc-endpoints --region "$REGION" \
      --filters "Name=vpc-id,Values=$OWN_VPC_ID" "Name=service-name,Values=$GUARDDUTY_SERVICE" \
      --query "VpcEndpoints[?State!='deleted'].[VpcEndpointId,ServiceName,VpcId,OwnerId,Tags[?Key=='GuardDutyManaged'].Value | [0]]" \
      --output text 2>&1); then
    GUARDDUTY_LEFT="Could not look up GuardDuty's endpoint in $OWN_VPC_ID: $out"
    return 0
  fi
  while IFS=$'\t' read -r id service vpc owner tag; do
    [ -n "$id" ] && [ "$service" == "$GUARDDUTY_SERVICE" ] && [ "$vpc" == "$OWN_VPC_ID" ] || continue
    if [ "$owner" == "$account" ] && [ "$tag" == "true" ]; then GUARDDUTY_ENDPOINTS+=("$id"); else unconfirmed+=("$id"); fi
  done <<< "$out"
  if ! out=$(aws ec2 describe-security-groups --region "$REGION" \
      --filters "Name=vpc-id,Values=$OWN_VPC_ID" "Name=group-name,Values=$GUARDDUTY_SG_NAME" \
      --query "SecurityGroups[].[GroupId,GroupName,VpcId,OwnerId,Tags[?Key=='GuardDutyManaged'].Value | [0]]" \
      --output text 2>&1); then
    GUARDDUTY_LEFT="Could not look up GuardDuty's security group in $OWN_VPC_ID: $out"
    return 0
  fi
  while IFS=$'\t' read -r id service vpc owner tag; do
    [ -n "$id" ] && [ "$service" == "$GUARDDUTY_SG_NAME" ] && [ "$vpc" == "$OWN_VPC_ID" ] || continue
    if [ "$owner" == "$account" ] && [ "$tag" == "true" ]; then GUARDDUTY_SGS+=("$id"); else unconfirmed+=("$id"); fi
  done <<< "$out"
  [ $(( ${#GUARDDUTY_ENDPOINTS[@]} + ${#GUARDDUTY_SGS[@]} + ${#unconfirmed[@]} )) -gt 0 ] || return 0

  if [ ${#unconfirmed[@]} -gt 0 ]; then
    reason="${unconfirmed[*]} look like GuardDuty's but are not tagged GuardDutyManaged=true in this account"
  elif ! out=$(aws ec2 describe-vpcs --region "$REGION" --vpc-ids "$OWN_VPC_ID" \
      --query 'Vpcs[0].OwnerId' --output text 2>&1); then
    [[ "$out" == *InvalidVpcID.NotFound* ]] && return 0
    reason="could not look up $OWN_VPC_ID: $out"
  elif [ "$out" != "$account" ]; then
    reason="$OWN_VPC_ID belongs to account $out"
  else
    reason=$(guardduty_vpc_in_use ${GUARDDUTY_ENDPOINTS[@]+"${GUARDDUTY_ENDPOINTS[@]}"})
  fi
  local what=""
  [ ${#GUARDDUTY_ENDPOINTS[@]} -gt 0 ] && what="endpoint ${GUARDDUTY_ENDPOINTS[*]}"
  [ ${#GUARDDUTY_SGS[@]} -gt 0 ] && what="${what:+$what and }security group ${GUARDDUTY_SGS[*]}"
  what="GuardDuty Runtime Monitoring left ${what:-resources} in $OWN_VPC_ID, outside CloudFormation"
  if [ -n "$reason" ]; then
    GUARDDUTY_LEFT="$what. Not deleting them: $reason."
    return 0
  fi
  if [ "${SCL_DESTROY_DELETE_GUARDDUTY_ENDPOINT:-}" != "1" ]; then
    GUARDDUTY_LEFT="$what; the VPC cannot be deleted while they exist."
    GUARDDUTY_ASK=true
    return 0
  fi

  if [ ${#GUARDDUTY_ENDPOINTS[@]} -gt 0 ]; then
    info "Deleting GuardDuty's endpoint ${GUARDDUTY_ENDPOINTS[*]} (SCL_DESTROY_DELETE_GUARDDUTY_ENDPOINT=1) ..."
    # A refused delete comes back in Unsuccessful, with exit status 0.
    if ! out=$(aws ec2 delete-vpc-endpoints --region "$REGION" --vpc-endpoint-ids "${GUARDDUTY_ENDPOINTS[@]}" \
        --query 'Unsuccessful[].[ResourceId,Error.Code,Error.Message]' --output text 2>&1) \
        || { [ -n "$out" ] && [ "$out" != "None" ]; }; then
      GUARDDUTY_LEFT="Could not delete GuardDuty's endpoint ${GUARDDUTY_ENDPOINTS[*]}: $out"
      GUARDDUTY_DELETE_FAILED=true
      return 0
    fi
    for id in "${GUARDDUTY_ENDPOINTS[@]}"; do
      if ! poll "$GUARDDUTY_ENDPOINT_DELETE_WAIT_SECONDS" 15 guardduty_endpoint_gone "$id"; then
        GUARDDUTY_LEFT="GuardDuty's endpoint $id was still being deleted after ${GUARDDUTY_ENDPOINT_DELETE_WAIT_SECONDS}s; run this again."
        return 0
      fi
      ok "Deleted GuardDuty's endpoint $id"
    done
  fi
  # The group stays in use for a short while after the endpoint is gone.
  for id in ${GUARDDUTY_SGS[@]+"${GUARDDUTY_SGS[@]}"}; do
    deadline=$(( $(date +%s) + GUARDDUTY_SG_DELETE_WAIT_SECONDS ))
    until out=$(aws ec2 delete-security-group --region "$REGION" --group-id "$id" 2>&1 >/dev/null) \
        || [[ "$out" == *InvalidGroup.NotFound* ]]; do
      if [[ "$out" != *DependencyViolation* ]] || [ "$(date +%s)" -ge "$deadline" ]; then
        GUARDDUTY_LEFT="Could not delete GuardDuty's security group $id: $out"
        GUARDDUTY_DELETE_FAILED=true
        return 0
      fi
      sleep 10
    done
    ok "Deleted GuardDuty's security group $id"
  done
}

# What to do about GUARDDUTY_LEFT, with the commands for what the last sweep found.
report_guardduty_left() {
  local id
  err "$GUARDDUTY_LEFT"
  if [ "$GUARDDUTY_ASK" = true ]; then
    err "They belong to GuardDuty, so this script deletes them only when asked. Run it again with:"
    err "  SCL_DESTROY_DELETE_GUARDDUTY_ENDPOINT=1 SCL_PREFIX=$PREFIX AWS_REGION=$REGION ./scripts/destroy.sh $ENV"
  fi
  if guardduty_denied && [ "$GUARDDUTY_DELETE_FAILED" = true ]; then
    err "An IAM policy or SCP denies it. Deleting them needs ec2:DeleteVpcEndpoints and ec2:DeleteSecurityGroup"
    err "on resources tagged GuardDutyManaged=true."
  elif guardduty_denied; then
    [[ "$GUARDDUTY_LEFT" =~ perform:\ ([a-z0-9-]+:[A-Za-z0-9]+) ]] \
      || [[ "$GUARDDUTY_LEFT" =~ calling\ the\ ([A-Za-z0-9]+)\ operation ]]
    err "An IAM policy or SCP denies ${BASH_REMATCH[1]:-a lookup}, which this script needs to find them and check the VPC."
  fi
  if [ $(( ${#GUARDDUTY_ENDPOINTS[@]} + ${#GUARDDUTY_SGS[@]} )) -gt 0 ]; then
    # Copy-pasted as they are: EC2 has no waiter for endpoints, and the group stays in use until one is gone.
    err "Or delete them yourself, the security group once the endpoint is gone (about 2 minutes), then run this again:"
    for id in ${GUARDDUTY_ENDPOINTS[@]+"${GUARDDUTY_ENDPOINTS[@]}"}; do
      err "  aws ec2 delete-vpc-endpoints --region $REGION --vpc-endpoint-ids $id"
      err "  while aws ec2 describe-vpc-endpoints --region $REGION --vpc-endpoint-ids $id --query 'VpcEndpoints[].State' --output text 2>/dev/null | grep -qv deleted; do sleep 15; done"
    done
    for id in ${GUARDDUTY_SGS[@]+"${GUARDDUTY_SGS[@]}"}; do
      err "  aws ec2 delete-security-group --region $REGION --group-id $id"
    done
    err "  SCL_PREFIX=$PREFIX AWS_REGION=$REGION ./scripts/destroy.sh $ENV"
    err "Or disable GuardDuty Runtime Monitoring, an account-wide setting; GuardDuty then deletes them itself"
    err "(disabling only its automated agent configuration does not)."
  fi
}

# True while the network stack still has a NAT gateway, Elastic IP or VPC
# endpoint, or that cannot be looked up.
billable_left() {
  local out
  if ! out=$(aws cloudformation list-stack-resources --stack-name "$NETWORK_STACK" \
      --region "$NETWORK_REGION" \
      --query "StackResourceSummaries[?contains(['AWS::EC2::NatGateway','AWS::EC2::EIP','AWS::EC2::VPCEndpoint'], ResourceType) && ResourceStatus!='DELETE_COMPLETE'].LogicalResourceId" \
      --output text 2>&1); then
    [[ "$out" != *"does not exist"* ]]
    return
  fi
  [ -n "$out" ] && [ "$out" != "None" ]
}

# True when the network stack failed to delete only what ENIs hold, and none of
# its NAT gateways, Elastic IPs and VPC endpoints is left.
network_failed_only_on_enis() {
  local action rows=0 others=0
  OTHER_ENIS=""
  [ "$(stack_status "$NETWORK_STACK" "$NETWORK_REGION")" == "DELETE_FAILED" ] || return 1
  while IFS=$'\t' read -r action _ _ rtype; do
    rows=$((rows + 1))
    # AgentCore's ENIs carry only the runtime groups, whose rules name CIDRs: they
    # can hold subnets and the VPC, never one of the network stack's own groups.
    [ "$action" == "eni-pinned" ] && [ "$rtype" != "AWS::EC2::SecurityGroup" ] || others=$((others + 1))
  done < <(aws cloudformation list-stack-resources --stack-name "$NETWORK_STACK" \
      --region "$NETWORK_REGION" --output json 2>/dev/null | python3 "$CLASSIFIER" classify)
  [ "$rows" -gt 0 ] && [ "$others" -eq 0 ] && ! billable_left && only_agentcore_enis
}

# True when the only ENIs left in the VPC are AgentCore's (and Lambda's for this
# deployment's deleted functions); OTHER_ENIS gets the rest, or the lookup error.
only_agentcore_enis() {
  OTHER_ENIS=$(aws ec2 describe-network-interfaces --region "$REGION" --filters "Name=vpc-id,Values=$VPC_ID" \
    --query "NetworkInterfaces[?InterfaceType!='agentic_ai' && !starts_with(Description || '', 'AWS Lambda VPC ENI-${STACK_PREFIX}-')].[NetworkInterfaceId,InterfaceType,Description]" \
    --output text 2>&1) && [ -z "$OTHER_ENIS" ]
}

# Only AgentCore's ENIs keep what is left, and AWS releases those on its own.
agentcore_hold() { [ ${#PENDING_SG_IDS[@]} -gt 0 ] && [ ${#PROBLEM_SG_IDS[@]} -eq 0 ]; }
# shellcheck disable=SC2317,SC2329  # invoked indirectly via poll
runtime_enis_released() {
  local sg
  for sg in "${PENDING_SG_IDS[@]}"; do [ "$(sg_holder "$sg")" == "none" ] || return 1; done
}

# Delete the network stack and wait for CloudFormation's result, retrying once after
# a Lambda ENI sweep. Skipped while it fails only on what AgentCore's ENIs hold: a
# delete would end there again.
finish_network_stack() {
  local out attempt
  stack_gone "$NETWORK_STACK" "$NETWORK_REGION" && return 0
  # Before every delete, as a deferred teardown's re-run comes hours later.
  sweep_guardduty_endpoints  # what it leaves is reported once, at the end
  agentcore_hold && network_failed_only_on_enis && return 0
  for attempt in 1 2; do
    [ "$attempt" -eq 1 ] || sweep_guardduty_endpoints
    info "Deleting $NETWORK_STACK ..."
    if ! out=$(aws cloudformation delete-stack --stack-name "$NETWORK_STACK" \
        --region "$NETWORK_REGION" 2>&1); then
      err "delete-stack failed for $NETWORK_STACK: $out"
      NETWORK_FAILED=true
      return 0
    fi
    if ! poll "$STACK_DELETE_WAIT_MAX_SECONDS" 15 stack_settled "$NETWORK_STACK" "$NETWORK_REGION"; then
      err "$NETWORK_STACK is still $LAST_STATUS after ${STACK_DELETE_WAIT_MAX_SECONDS}s; run this again."
      NETWORK_FAILED=true
      return 0
    fi
    [ "$LAST_STATUS" == "DELETE_FAILED" ] || return 0
    agentcore_hold && network_failed_only_on_enis && return 0  # a retry would end the same way
    # So would one with GuardDuty's resources left for want of the flag or a permission; other refusals may clear.
    { [ "$GUARDDUTY_ASK" = true ] || guardduty_denied; } && return 0
    sweep_detached_lambda_enis  # Lambda can detach more while the stack deletes
  done
}

if [ "$DESTROY_EXIT" -ne 0 ]; then
  warn "Step 7 left stacks behind — not touching the network stack (see the verification below)."
else
  # Connector and inspect stacks from step 6 sit in the VPC (Lambda ENIs, security groups).
  FAILED_CONNECTORS=()
  for CONNECTOR_STACK in ${CONNECTORS_DELETING[@]+"${CONNECTORS_DELETING[@]}"}; do
    if wait_stack_deleted "$CONNECTOR_STACK" "$REGION" "$CONNECTOR_DELETE_WAIT_MAX_SECONDS"; then
      ok "Deleted $CONNECTOR_STACK"
    elif [ "$LAST_STATUS" == "DELETE_FAILED" ]; then
      FAILED_CONNECTORS+=("$CONNECTOR_STACK")
    else
      warn "$CONNECTOR_STACK did not finish deleting — see the verification below."
    fi
  done
  sweep_detached_lambda_enis
  # A connector's security group can wait on a Lambda ENI the sweep just deleted.
  for CONNECTOR_STACK in ${FAILED_CONNECTORS[@]+"${FAILED_CONNECTORS[@]}"}; do
    info "Deleting $CONNECTOR_STACK again ..."
    if aws cloudformation delete-stack --stack-name "$CONNECTOR_STACK" --region "$REGION" \
        && wait_stack_deleted "$CONNECTOR_STACK" "$REGION" "$CONNECTOR_DELETE_WAIT_MAX_SECONDS"; then
      ok "Deleted $CONNECTOR_STACK"
    else
      warn "$CONNECTOR_STACK did not finish deleting — see the verification below."
    fi
  done
  sweep_federated_connections quiet  # any created while step 7 ran
  wait_for_glue_enis
  sweep_runtime_sgs
  finish_network_stack
  if [ "$ENI_WAIT_MAX_SECONDS" -gt 0 ] && agentcore_hold && [ -z "$GUARDDUTY_LEFT" ] \
      && { stack_gone "$NETWORK_STACK" "$NETWORK_REGION" || network_failed_only_on_enis; }; then
    info "Waiting up to ${ENI_WAIT_MAX_SECONDS}s for AgentCore to release its ENIs..."
    poll "$ENI_WAIT_MAX_SECONDS" 15 runtime_enis_released
    sweep_detached_lambda_enis
    sweep_runtime_sgs
    finish_network_stack
  fi
  # Deferred only while AgentCore's own ENIs hold what is left; anything else fails.
  if [ "$NETWORK_FAILED" = true ] || [ ${#PROBLEM_SG_IDS[@]} -gt 0 ]; then
    NETWORK_FAILED=true
  elif ! stack_gone "$NETWORK_STACK" "$NETWORK_REGION"; then
    # GuardDuty's group holds the VPC without an ENI, which the classifier would count as AgentCore's.
    if agentcore_hold && network_failed_only_on_enis && [ -z "$GUARDDUTY_LEFT" ]; then
      DEFERRED=true
    else
      NETWORK_FAILED=true
      err "$NETWORK_STACK is not deleted, and not only because of AgentCore's ENIs:"
      aws cloudformation list-stack-resources --stack-name "$NETWORK_STACK" --region "$NETWORK_REGION" \
        --query "StackResourceSummaries[?ResourceStatus=='DELETE_FAILED'].[LogicalResourceId,ResourceStatusReason]" \
        --output text 2>&1 | sed 's/^/  /' >&2
      # shellcheck disable=SC2001  # sed prefixes every line of multi-line output; ${var//…} can't do a per-line prefix
      [ -n "$OTHER_ENIS" ] && { err "ENIs in $VPC_ID other than AgentCore's:"; echo "$OTHER_ENIS" | sed 's/^/  /' >&2; }
    fi
  elif [ ${#PENDING_SG_IDS[@]} -gt 0 ]; then
    DEFERRED=true
  else
    ok "Deleted $NETWORK_STACK and the runtime security groups."
  fi
  if [ -n "$GUARDDUTY_LEFT" ] && ! stack_gone "$NETWORK_STACK" "$NETWORK_REGION"; then
    NETWORK_FAILED=true
    report_guardduty_left
  fi
fi

# ── Verify ────────────────────────────────────────────────────────────────
echo ""
echo "=== Post-destroy verification ==="
REMAINING=""
note_remaining() {
  local status
  status=$(stack_status "$1" "$2")
  case "$status" in
    GONE|DELETE_COMPLETE|REVIEW_IN_PROGRESS) ;;  # the last holds change sets only
    UNKNOWN) LOOKUP_FAILED=true ;;
    *) REMAINING="${REMAINING}$1"$'\t'"$status"$'\n' ;;
  esac
}
for i in "${!APP_STACKS[@]}"; do
  note_remaining "${APP_STACKS[$i]}" "${APP_STACK_REGIONS[$i]}"
done
for CONNECTOR_STACK in $CONNECTOR_STACKS; do
  note_remaining "$CONNECTOR_STACK" "$REGION"
done
# Looked up again, so one that step 6 could not see is still reported; customers never have it,
# so a failed lookup only warns instead of marking their run unverified.
INSPECT_STATUS=$(stack_status "$INSPECT_STACK" "$REGION")
case "$INSPECT_STATUS" in
  GONE|DELETE_COMPLETE|REVIEW_IN_PROGRESS) ;;
  UNKNOWN) warn "Could not check for the integ test inspect stack." ;;
  *) REMAINING="${REMAINING}${INSPECT_STACK}"$'\t'"${INSPECT_STATUS}"$'\n' ;;
esac
# Any other stack under this prefix (one the app no longer synthesizes, or one still
# being created at step 6) is a leftover too; a sibling deployment's are not ours.
while IFS=$'\t' read -r NAME _; do
  [ -z "$NAME" ] || [[ " ${APP_STACKS[*]} $CONNECTOR_STACKS " == *" $NAME "* ]] && continue
  for SIBLING in $SIBLINGS; do [[ "$NAME" == "$SIBLING"* ]] && continue 2; done
  note_remaining "$NAME" "$REGION"
done <<< "$PREFIX_LIST"
REMAINING=$(echo "$REMAINING" | sed '/^$/d')
if [ ${#GLUE_CATALOGS_LEFT[@]} -gt 0 ]; then
  warn "Federated catalogs left whose connection is gone. They hold nothing up, but a catalog binds"
  warn "to whichever connection is next given its name. Matched by name alone, they may belong to another"
  warn "deployment whose prefix and env sanitise to the same name: check that before running, as a Lake"
  warn "Formation data lake administrator:"
  for NAME in $(printf '%s\n' "${GLUE_CATALOGS_LEFT[@]}" | awk '!seen[$0]++'); do
    warn "  $(grant_drop_command "$NAME")"
    warn "  aws glue delete-catalog --region $REGION --catalog-id $NAME"
  done
fi
GLUE_LEFT=(${GLUE_DENIED[@]+"${GLUE_DENIED[@]}"} ${GLUE_LEFT[@]+"${GLUE_LEFT[@]}"})
if [ ${#GLUE_LEFT[@]} -gt 0 ]; then
  err "Federated Glue resources this run could not delete or look up; with the permissions to, run:"
  printf '%s\n' "${GLUE_LEFT[@]}" | awk '!seen[$0]++ { print "ERROR:   " $0 }' >&2
  if [[ " ${GLUE_LEFT[*]} " == *" delete-catalog "* ]]; then
    err "Lake Formation lets only a data lake administrator grant DROP on these catalogs, and Glue"
    err "deletes no connection its catalog still uses. Have one run the commands above, or run this"
    err "as one (it grants itself DROP); then run this again to delete the connections."
  fi
fi
if [ "$LOOKUP_FAILED" = true ]; then
  err "Could not look up everything the teardown needs — cannot verify it. Check manually:"
  err "  aws cloudformation list-stacks --region $REGION"
  exit 1
fi

OTHER_REMAINING=$(echo "$REMAINING" | awk -v network="$NETWORK_STACK" 'NF && $1 != network')
if [ "$DEFERRED" = true ] && [ "$NETWORK_FAILED" = false ] && [ "$GLUE_FAILED" = false ] && [ -z "$OTHER_REMAINING" ]; then
  NETWORK_LEFT=$(aws cloudformation list-stack-resources --stack-name "$NETWORK_STACK" \
    --region "$NETWORK_REGION" \
    --query "StackResourceSummaries[?ResourceStatus!='DELETE_COMPLETE'].[ResourceType,PhysicalResourceId]" \
    --output text 2>/dev/null)
  DELETED_AT=None
  [ ${#PENDING_SG_IDS[@]} -gt 0 ] && DELETED_AT=$(aws ec2 describe-security-groups --region "$REGION" \
    --filters "Name=group-id,Values=$(IFS=,; echo "${PENDING_SG_IDS[*]}")" \
    --query "SecurityGroups[].Tags[?Key=='${PREFIX}:runtime-deleted-at'].Value | [] | [0]" --output text 2>/dev/null)
  echo ""
  echo "=== Teardown deferred: AWS still holds the AgentCore Runtimes' ENIs ==="
  echo "Deleted everything that runs continuously: Neptune, OpenSearch Serverless, the"
  echo "Fargate services, and the NAT gateway and VPC endpoints of a VPC COA created."
  echo "What remains until the next run is network configuration AWS does not charge"
  echo "for (the VPC, its subnets and the runtime security groups):"
  [ -n "$NETWORK_LEFT" ] && echo "  $NETWORK_STACK: ${NETWORK_LEFT//$'\n'/$'\n'  $NETWORK_STACK: }"
  for SG_ID in ${PENDING_SG_IDS[@]+"${PENDING_SG_IDS[@]}"}; do echo "  AgentCore Runtime security group $SG_ID"; done
  echo ""
  if [ -n "$DELETED_AT" ] && [ "$DELETED_AT" != "None" ]; then
    echo "The runtimes were deleted at $DELETED_AT; AWS releases their ENIs up to 8 hours later."
  fi
  echo "Then run this again to delete the rest:"
  RERUN_VARS="SCL_PREFIX=$PREFIX AWS_REGION=$REGION"
  [ -n "${SCL_VPC_ID:-}" ] && RERUN_VARS="$RERUN_VARS SCL_VPC_ID=$SCL_VPC_ID"
  [ -n "${SCL_AOSS_VPC_ENDPOINT_ID:-}" ] && RERUN_VARS="$RERUN_VARS SCL_AOSS_VPC_ENDPOINT_ID=$SCL_AOSS_VPC_ENDPOINT_ID"
  echo "  $RERUN_VARS ./scripts/destroy.sh $ENV"
  echo "Or by hand, once those ENIs are gone:"
  for SG_ID in ${PENDING_SG_IDS[@]+"${PENDING_SG_IDS[@]}"}; do
    echo "  aws ec2 delete-security-group --region $REGION --group-id $SG_ID"
  done
  [ -n "$NETWORK_LEFT" ] && echo "  aws cloudformation delete-stack --region $NETWORK_REGION --stack-name $NETWORK_STACK"
  exit "$EXIT_DEFERRED"
fi

if [ -n "$REMAINING" ]; then
  echo "The following stacks did not fully delete:" >&2
  echo "$REMAINING" >&2
  echo "" >&2
  NO_TAG_SET=false  # set when a resource fails on NoSuchTagSet: a re-run fails it the same way
  # The S3 autoDeleteObjects custom resource can fail its tag check, on a policy-propagation race
  # (GetBucketTagging AccessDenied) or on a bucket with no tags at all (NoSuchTagSet), which this
  # script cannot prevent. Print remediation for what fails in each
  # stack now: an earlier run's DELETE_FAILED events can name a bucket that is gone, or not the
  # stack's any more. One line per resource failing now: logical id, physical id, its bucket ("-"
  # when none is known), reason. A Custom::S3AutoDeleteObjects resource's physical id is a
  # request id, so its bucket is the stack's AWS::S3::Bucket whose logical id is the custom
  # resource's up to "AutoDeleteObjectsCustomResource" plus CDK's 8-character hash.
  FAILING_NOW_PY='
import json, re, sys
try:
    resources = json.load(sys.stdin).get("StackResourceSummaries") or []
except ValueError:
    sys.exit("its list-stack-resources answer is not JSON")
buckets = {r.get("LogicalResourceId", ""): r.get("PhysicalResourceId", "")
           for r in resources if r.get("ResourceType") == "AWS::S3::Bucket"}
for r in resources:
    if r.get("ResourceStatus") != "DELETE_FAILED":
        continue
    logical, physical = r.get("LogicalResourceId", ""), r.get("PhysicalResourceId", "")
    bucket = physical if r.get("ResourceType") == "AWS::S3::Bucket" else ""
    if r.get("ResourceType") == "Custom::S3AutoDeleteObjects":
        prefix = logical.split("AutoDeleteObjectsCustomResource", 1)[0]
        found = [b for name, b in buckets.items() if re.fullmatch(re.escape(prefix) + "[0-9A-F]{8}", name)]
        bucket = found[0] if len(found) == 1 else ""
    reason = " ".join((r.get("ResourceStatusReason") or "").split())
    print("\t".join([logical, physical or "-", bucket or "-", reason]))
'
  while IFS=$'\t' read -r STACK_NAME _; do
    [ -z "$STACK_NAME" ] && continue
    REPORT_REGION=$(region_of "$STACK_NAME")
    # stderr kept apart, as in may_empty_log_bucket: a warning on success must not break the JSON.
    if ! RESOURCES=$(aws cloudformation list-stack-resources --stack-name "$STACK_NAME" \
          --region "$REPORT_REGION" --output json 2>"$CDK_OUT_DIR/report.err") \
        || ! FAILING_NOW=$(printf '%s' "$RESOURCES" | python3 -c "$FAILING_NOW_PY" 2>>"$CDK_OUT_DIR/report.err"); then
      echo "Could not read what fails in $STACK_NAME: $(cat "$CDK_OUT_DIR/report.err")" >&2
      echo "  Check its resources by hand; this script prints no fix for it." >&2
      echo "" >&2
      continue
    fi

    while IFS=$'\t' read -r LOGICAL_ID PHYSICAL_ID BUCKET REASON; do
      [ -z "$LOGICAL_ID" ] && continue
      case "$REASON" in
        *GetBucketTagging*AccessDenied*|*AccessDenied*GetBucketTagging*|*NoSuchTagSet*)
          # No command: re-tagging replaces every tag on the bucket, and the next delete then empties
          # it for good, past the checks step 7 makes before it empties a bucket (staging and prod
          # buckets have autoDeleteObjects too). A denied lookup is for a person to look into.
          case "$REASON" in
            *NoSuchTagSet*) TAG_CHECK="custom resource found no tags on its bucket" ;;
            *) TAG_CHECK="custom-resource race (upstream CDK; not fixable in this repo)" ;;
          esac
          echo "KNOWN ISSUE: $STACK_NAME/$LOGICAL_ID — S3 autoDeleteObjects $TAG_CHECK." >&2
          echo "  This script prints no command for it." >&2
          if [ "$BUCKET" = "-" ]; then
            echo "  Bucket: could not tell from the stack's resources which bucket it is." >&2
          else
            echo "  Bucket: $BUCKET" >&2
          fi
          echo "  The custom resource's BucketName in the stack's template is a Ref to its bucket's logical" >&2
          echo "  id; describe-stack-resource with that id gives the bucket's name." >&2
          case "$REASON" in
            *NoSuchTagSet*)
              # What the custom resource saw then is no sign of the tags now or that the bucket may
              # be emptied, and step 7 confirms that only for the stacks' own access-log buckets
              # ("not empty" below); prod has versioned autoDeleteObjects buckets too.
              NO_TAG_SET=true
              echo "  The custom resource found no tags on the bucket when it ran (NoSuchTagSet). That shows" >&2
              echo "  neither its tags now nor that it may be emptied, and this run checked neither. Before" >&2
              echo "  changing anything, read the bucket's owner account and its tags now. While it has no" >&2
              echo "  tags, running this script again fails the same way." >&2
              ;;
            *)
              echo "  Reading the bucket's tags was denied, so the tag is most likely still on it and" >&2
              echo "  re-tagging is no fix: find out why the read was denied (a bucket policy, an SCP," >&2
              echo "  a permissions boundary) before changing anything." >&2
              ;;
          esac
          echo "" >&2
          ;;
        *BucketNotEmpty*|*"bucket is not empty"*|*"not empty"*)
          if [[ " ${CLEARED_BUCKETS[*]-} " != *" $STACK_NAME/$PHYSICAL_ID "* ]]; then
            echo "NOT EMPTIED: $STACK_NAME/$LOGICAL_ID — $PHYSICAL_ID: this run did not confirm it is" >&2
            echo "  one of this stack's own access-log buckets in account $APPROVED_ACCOUNT, outside prod," >&2
            echo "  so it prints no command for it. Check by hand who owns it and what it holds" >&2
            echo "  before deleting anything." >&2
            echo "" >&2
            continue
          fi
          echo "KNOWN ISSUE: $STACK_NAME/$LOGICAL_ID — bucket not empty" >&2
          echo "  (autoDeleteObjects custom resource didn't fully clear it —" >&2
          echo "  same upstream CDK race as above). Bucket: $PHYSICAL_ID" >&2
          echo "  Fix: delete every version and delete marker in it, 1000 a page as this script does," >&2
          echo "  then re-run this script:" >&2
          print_empty_command "$PHYSICAL_ID" "$REPORT_REGION" "$APPROVED_ACCOUNT" >&2
          echo "" >&2
          ;;
      esac
    done <<< "$FAILING_NOW"
  done < <(echo "$REMAINING")

  echo "Check aws cloudformation describe-stack-events --stack-name <name> for" >&2
  if [ "$NO_TAG_SET" = true ]; then
    echo "the full failure detail. A NoSuchTagSet above fails the same way on a re-run while the" >&2
    echo "bucket has no tags; for anything else, re-run this script: every step picks up where" >&2
    echo "the last run left off." >&2
  else
    echo "the full failure detail, then re-run this script: every step picks up" >&2
    echo "where the last run left off." >&2
  fi
  exit 1
fi

if [ "$DESTROY_EXIT" -ne 0 ] || [ "$NETWORK_FAILED" = true ] || [ "$GLUE_FAILED" = true ]; then
  err "The teardown did not finish; see the errors above."
  [ ${#PROBLEM_SG_IDS[@]} -gt 0 ] && err "  Runtime security groups left: ${PROBLEM_SG_IDS[*]}"
  exit 1
fi

echo "All $STACK_PREFIX stacks deleted."
exit 0
