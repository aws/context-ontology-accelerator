#!/usr/bin/env bash
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
# Synthesize, digest and deploy one environment's stacks.
#   deploy-env.sh synth <out dir>                          synth with the environment's context
#   deploy-env.sh digest <out dir>                         print the exact and the normalized digest
#   deploy-env.sh deploy <out dir> <normalized digest> [cdk deploy args...]
# The deployment is named by the environment, never by this file:
#   COA_DEPLOY_PROFILE, COA_DEPLOY_REGION  synth and deploy: the AWS profile every AWS call names, and the region
#   COA_DEPLOY_ACCOUNT                     deploy: the account the profile must resolve to
#   COA_DEPLOY_CONTEXT                     synth: the context file (default: contexts/local/$COA_DEPLOY_ENV.json,
#                                          COA_DEPLOY_ENV defaulting to coa-dev; contexts/example.json shows the switches at their defaults)
# deploy refuses, before any AWS call, an assembly whose normalized digest is not the reviewed one or in which a
# public SSM parameter feeds a property whose change replaces the resource (ssm_refs_check.py), then checks
# the account and deploys that same assembly (cdk deploy --app <out dir>): the region, and the edge WAF stack in
# us-east-1. deploy passes on to cdk deploy only the arguments that change how the reviewed assembly is deployed:
# --exclusively/-e, --concurrency <n>, --progress bar|events, --verbose/-v, --debug, --ci and --no-color. It refuses,
# first, any other argument (a second --app, --build, -p/--plugin, --parameters, -c/--context, --role-arn, a stack
# name, ...), every variable whose name starts with CDK but CDK_DEFAULT_ACCOUNT, CDK_DEFAULT_REGION, CDK_DOCKER,
# CDK_DISABLE_VERSION_CHECK and CDK_DISABLE_CLI_TELEMETRY (cdk reads each option from a CDK-prefixed variable
# too: CDK_ROLE_ARN, CDK_BUILD, CDKPARAMETERS, ...; and it takes the account from the cache under CDK_HOME
# without asking STS), and a user
# ~/.cdk.json (cdk merges its plugins, tags and toolkit stack): each would change what is deployed, or with what,
# past the reviewed digest and the SSM check.
set -euo pipefail
INFRA="$(cd "$(dirname "$0")/.." && pwd)"
# shellcheck source=../../scripts/lib/cdk-env-names.sh
source "$INFRA/../scripts/lib/cdk-env-names.sh"

need() {
  for v in "$@"; do
    [ -n "${!v:-}" ] || { echo "$0: set $v" >&2; exit 2; }
  done
}

# Each context value as cdk reads it: a JSON boolean as true/false, a number as written. Any other type, or a newline
# (the line split below would make it extra cdk arguments), is refused with exit 2 before cdk runs.
contexts() {
  python3 -I -c '
import json, sys
for key, value in json.load(open(sys.argv[1])).items():
    if isinstance(value, bool):
        value = "true" if value else "false"
    elif isinstance(value, (int, float)):
        value = json.dumps(value)
    elif not isinstance(value, str):
        sys.stderr.write(f"deploy-env.sh: context {key} must be a string, number or boolean, not {json.dumps(value)}\n")
        sys.exit(2)
    if "\n" in value or "\r" in value or "\n" in key:
        sys.stderr.write(f"deploy-env.sh: context {key} holds a newline, which would become extra cdk arguments\n")
        sys.exit(2)
    print(f"-c\n{key}={value}")
' "$1"
}

# The context file's VPC CIDR must be the deployed platform VPC's: vpc_cidr is not kept between deploys, and a different
# one replaces the VPC and everything in it. The same guard as deploy.sh (scripts/lib/deploy-context.sh), with the
# context's own values; an absent vpc_cidr means the default 10.0.0.0/16.
vpc_cidr_guard() {
  local fields prefix env vpc_id vpc_cidr
  fields="$(python3 -I -c '
import json, sys
c = json.load(open(sys.argv[1]))
for key, default in (("resource_prefix", "coa"), ("env", "dev"), ("vpc_id", ""), ("vpc_cidr", "")):
    print(c.get(key) or default)
' "$1")" || exit 2
  # $(...) drops the trailing empty lines, so the last reads may meet the end of input.
  { read -r prefix; read -r env; read -r vpc_id || true; read -r vpc_cidr || true; } <<< "$fields"
  # shellcheck source=../../scripts/lib/deploy-context.sh
  ( source "$INFRA/../scripts/lib/deploy-context.sh"
    SCL_PREFIX=$prefix SCL_VPC_ID=$vpc_id SCL_VPC_CIDR=${vpc_cidr:-10.0.0.0/16}
    AWS_PROFILE=$COA_DEPLOY_PROFILE AWS_REGION=$COA_DEPLOY_REGION coa_vpc_cidr_guard "$env" ) || exit $?
}

cmd="${1:-}"; out="${2:-}"
[ -n "$cmd" ] && [ -n "$out" ] || { echo "usage: $0 synth|digest|deploy <out dir> [digest]"; exit 2; }
case "$cmd" in
  synth)
    need COA_DEPLOY_PROFILE COA_DEPLOY_REGION
    context="${COA_DEPLOY_CONTEXT:-$INFRA/contexts/local/${COA_DEPLOY_ENV:-coa-dev}.json}"
    [ -f "$context" ] || { echo "$0: no context file $context" >&2; exit 2; }
    vpc_cidr_guard "$context"
    ctx_lines="$(contexts "$context")" || exit $?
    ctx=()
    if [ -n "$ctx_lines" ]; then
      while IFS= read -r line; do ctx+=("$line"); done <<< "$ctx_lines"  # bash 3.2 has no mapfile
    fi
    cd "$INFRA"
    AWS_PROFILE=$COA_DEPLOY_PROFILE AWS_REGION=$COA_DEPLOY_REGION CDK_DEFAULT_REGION=$COA_DEPLOY_REGION \
      npx cdk synth --profile "$COA_DEPLOY_PROFILE" -o "$out" ${ctx[@]+"${ctx[@]}"} -q
    ;;
  digest)
    exact="$(python3 -I "$INFRA/scripts/cdkout_digest.py" exact "$out")" || exit $?
    normalized="$(python3 -I "$INFRA/scripts/cdkout_digest.py" normalized "$out")" || exit $?
    echo "exact      $exact"
    echo "normalized $normalized"
    ;;
  deploy)
    need COA_DEPLOY_PROFILE COA_DEPLOY_REGION COA_DEPLOY_ACCOUNT
    [ $# -ge 3 ] || { echo "usage: $0 deploy <out dir> <normalized digest> [cdk deploy args...]" >&2; exit 2; }
    want="$3"; shift 3
    # compgen -e lists only names that are valid shell identifiers, but bash (4.1 and later) still passes a name
    # such as CDK-BUILD on to child processes. So the check reads the environment the children get, not compgen -e.
    name="$(coa_cdk_env_refused CDK_DEFAULT_ACCOUNT CDK_DEFAULT_REGION CDK_DOCKER CDK_DISABLE_VERSION_CHECK CDK_DISABLE_CLI_TELEMETRY)" ||
      { echo "$0: deploy could not check the names in the environment that start with CDK" >&2; exit 2; }
    case "$name" in
      "") ;;
      CDK_HOME) echo "$0: deploy refuses CDK_HOME in the environment: cdk takes the account from the cache under it without asking STS (see external-docs/content/deploying.md, 'Deploying a reviewed assembly')" >&2; exit 2 ;;
      *) printf "%s: deploy refuses %s in the environment: it would change the reviewed assembly past its checks (see external-docs/content/deploying.md, 'Deploying a reviewed assembly')\n" "$0" "$name" >&2; exit 2 ;;
    esac
    [ ! -e "${HOME:-}/.cdk.json" ] || { echo "$0: deploy refuses ${HOME:-}/.cdk.json: cdk would merge its plugins, tags and toolkit stack (see external-docs/content/deploying.md, 'Deploying a reviewed assembly')" >&2; exit 2; }
    refuse() { echo "$0: deploy refuses $*: only --exclusively, --concurrency <n>, --progress bar|events, --verbose, --debug, --ci and --no-color pass (see external-docs/content/deploying.md, 'Deploying a reviewed assembly')" >&2; exit 2; }
    args=("$@")
    for ((i = 0; i < ${#args[@]}; i++)); do
      arg="${args[i]}"
      case "$arg" in
        --exclusively | -e | --verbose | -v | --debug | --ci | --no-color) ;;
        --concurrency=*) [[ "${arg#*=}" =~ ^[1-9][0-9]*$ ]] || refuse "$arg" ;;
        --progress=*) [[ "${arg#*=}" =~ ^(bar|events)$ ]] || refuse "$arg" ;;
        --concurrency | --progress)
          value="${args[i + 1]:-}"; i=$((i + 1))
          if [ "$arg" = --concurrency ]; then [[ "$value" =~ ^[1-9][0-9]*$ ]] || refuse "$arg $value"
          else [[ "$value" =~ ^(bar|events)$ ]] || refuse "$arg $value"; fi ;;
        *) refuse "$arg" ;;
      esac
    done
    got="$(python3 -I "$INFRA/scripts/cdkout_digest.py" normalized "$out")"
    [ "$got" = "$want" ] || { echo "assembly $out has normalized digest $got, not the reviewed $want"; exit 3; }
    python3 -I "$INFRA/scripts/ssm_refs_check.py" "$out" || exit $?
    acct="$(aws sts get-caller-identity --profile "$COA_DEPLOY_PROFILE" --query Account --output text)"
    [ "$acct" = "$COA_DEPLOY_ACCOUNT" ] || { echo "profile $COA_DEPLOY_PROFILE is account $acct, not $COA_DEPLOY_ACCOUNT"; exit 4; }
    cd "$INFRA"
    AWS_PROFILE=$COA_DEPLOY_PROFILE AWS_REGION=$COA_DEPLOY_REGION AWS_DEFAULT_REGION=$COA_DEPLOY_REGION \
      CDK_DEFAULT_REGION=$COA_DEPLOY_REGION \
      npx cdk deploy --app "$out" --all --profile "$COA_DEPLOY_PROFILE" --require-approval never "$@"
    ;;
  *) echo "unknown command $cmd"; exit 2 ;;
esac
