# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
# shellcheck shell=bash

# The CDK context a deploy passes for its SCL_* settings, built in ONE place so the full deploy (deploy.sh) and the
# serve-only deploy (deploy-serve.sh) cannot drift apart. `cdk deploy <serve stack>` synthesizes the whole app, and
# the serve stack's base reads keys of its own (project_tag tags every resource; vpc_id decides the network it
# imports), so a serve-only deploy that passed fewer keys would synthesize a different app.
#
# Sourced, not run. Plain bash 3.2, since the scripts also run on macOS. Appends to the caller's CONTEXT array:
#   source "${REPO_ROOT}/scripts/lib/deploy-context.sh"
#   coa_context_from_env

# A retired switch set on only warns: the feature is on anyway. Set off, it stops the deploy before the always-on
# resources are added, as the CDK refuses the retired context keys (assertNoRetiredContextKeys).
coa_retired_switch() {  # variable name, what replaced it
  local value="${!1:-}" normalized
  [ -n "$value" ] || return 0
  normalized="$(printf '%s' "$value" | tr -d '[:space:]' | tr '[:upper:]' '[:lower:]')"
  case "$normalized" in
    0 | false | off | no)
      echo "ERROR: $1=$value was removed: $2. Unset it; to keep the feature off, stay on the earlier release." >&2
      return 1 ;;
  esac
  echo "WARNING: $1 is no longer read: $2." >&2
}

coa_context_from_env() {
  [ -n "${SCL_PREFIX:-}" ]        && CONTEXT+=(--context "resource_prefix=$SCL_PREFIX")
  [ -n "${SCL_PROJECT_TAG:-}" ]   && CONTEXT+=(--context "project_tag=$SCL_PROJECT_TAG")
  [ -n "${SCL_VPC_ID:-}" ]        && CONTEXT+=(--context "vpc_id=$SCL_VPC_ID")
  [ -n "${SCL_VPC_CIDR:-}" ]      && CONTEXT+=(--context "vpc_cidr=$SCL_VPC_CIDR")
  [ -n "${SCL_AOSS_VPC_ENDPOINT_ID:-}" ] && CONTEXT+=(--context "aoss_vpc_endpoint_id=$SCL_AOSS_VPC_ENDPOINT_ID")
  [ -n "${SCL_METRIC_API_DATA_BUCKETS:-}" ] && CONTEXT+=(--context "metric_api_data_buckets=$SCL_METRIC_API_DATA_BUCKETS")
  [ -n "${SCL_METRIC_API_GLUE_DATABASES:-}" ] && CONTEXT+=(--context "metric_api_glue_databases=$SCL_METRIC_API_GLUE_DATABASES")
  [ -n "${SCL_GRAPH_SOURCE_NEPTUNE_CLUSTERS:-}" ] && CONTEXT+=(--context "graph_source_neptune_clusters=$SCL_GRAPH_SOURCE_NEPTUNE_CLUSTERS")
  [ -n "${SCL_METRIC_GRANT_REPORT_UNTIL:-}" ] && CONTEXT+=(--context "metric_grant_report_until=$SCL_METRIC_GRANT_REPORT_UNTIL")
  [ -n "${SCL_UI_DOMAIN:-}" ]     && CONTEXT+=(--context "ui_domain=$SCL_UI_DOMAIN")
  [ -n "${SCL_UI_CERT_ARN:-}" ]   && CONTEXT+=(--context "ui_cert_arn=$SCL_UI_CERT_ARN")
  [ -n "${SCL_API_DOMAIN:-}" ]    && CONTEXT+=(--context "api_domain=$SCL_API_DOMAIN")
  [ -n "${SCL_API_CERT_ARN:-}" ]  && CONTEXT+=(--context "api_cert_arn=$SCL_API_CERT_ARN")
  [ -n "${SCL_HOSTED_ZONE_ID:-}" ] && CONTEXT+=(--context "hosted_zone_id=$SCL_HOSTED_ZONE_ID")
  # Private deployment mode (#1769; external-docs/content/deploying-private.md).
  [ -n "${SCL_DEPLOYMENT_MODE:-}" ] && CONTEXT+=(--context "deployment_mode=$SCL_DEPLOYMENT_MODE")
  [ -n "${SCL_INGRESS_CIDRS:-}" ] && CONTEXT+=(--context "ingress_cidrs=$SCL_INGRESS_CIDRS")
  [ -n "${SCL_PRIVATE_ZONE_ID:-}" ] && CONTEXT+=(--context "private_zone_id=$SCL_PRIVATE_ZONE_ID")
  [ -n "${SCL_PRIVATE_WAF:-}" ] && CONTEXT+=(--context "private_waf=$SCL_PRIVATE_WAF")
  [ -n "${SCL_AGENTCORE_VPC_ENDPOINT_ID:-}" ] && CONTEXT+=(--context "agentcore_vpc_endpoint_id=$SCL_AGENTCORE_VPC_ENDPOINT_ID")
  [ -n "${SCL_DB_SCAN_ENRICHMENT_TIMEOUT_MINUTES:-}" ] && CONTEXT+=(--context "dbScanEnrichmentTimeoutMinutes=$SCL_DB_SCAN_ENRICHMENT_TIMEOUT_MINUTES")
  [ -n "${SCL_TIER1_METRIC_TIMEOUT_SECONDS:-}" ] && CONTEXT+=(--context "tier1_metric_timeout_s=$SCL_TIER1_METRIC_TIMEOUT_SECONDS")
  [ -n "${SCL_TIER1_LLM_MATCHER:-}" ] && CONTEXT+=(--context "serve_tier1_llm_matcher=$SCL_TIER1_LLM_MATCHER")
  [ -n "${SCL_DEEP_REASONING_TIME_BUDGET_SECONDS:-}" ] && CONTEXT+=(--context "deep_reasoning_time_budget_s=$SCL_DEEP_REASONING_TIME_BUDGET_SECONDS")
  [ -n "${SCL_DEEP_REASONING_SUFFICIENCY_MIN_CONFIDENCE:-}" ] && CONTEXT+=(--context "deep_reasoning_sufficiency_min_confidence=$SCL_DEEP_REASONING_SUFFICIENCY_MIN_CONFIDENCE")
  [ -n "${SCL_DEEP_REASONING_PROGRESS_SIMILARITY_THRESHOLD:-}" ] && CONTEXT+=(--context "deep_reasoning_progress_similarity_threshold=$SCL_DEEP_REASONING_PROGRESS_SIMILARITY_THRESHOLD")
  [ -n "${SCL_DEEP_REASONING_STABILITY_STEPS:-}" ] && CONTEXT+=(--context "deep_reasoning_stability_steps=$SCL_DEEP_REASONING_STABILITY_STEPS")
  [ -n "${SCL_DEEP_REASONING_STOP_TELEMETRY:-}" ] && CONTEXT+=(--context "deep_reasoning_stop_telemetry=$SCL_DEEP_REASONING_STOP_TELEMETRY")
  [ -n "${SCL_DEEP_REASONING_DEFAULT_OPTIONS:-}" ] && CONTEXT+=(--context "serve_deep_reasoning_default_options=$SCL_DEEP_REASONING_DEFAULT_OPTIONS")
  [ -n "${SCL_RESOLVE_TIMEOUT_SECONDS:-}" ] && CONTEXT+=(--context "resolve_timeout_s=$SCL_RESOLVE_TIMEOUT_SECONDS")
  [ -n "${SCL_NEPTUNE_INSTANCE_CLASS:-}" ] && CONTEXT+=(--context "neptune_instance_class=$SCL_NEPTUNE_INSTANCE_CLASS")
  [ -n "${SCL_AOSS_MIN_OCU:-}" ] && CONTEXT+=(--context "aoss_min_ocu=$SCL_AOSS_MIN_OCU")
  [ -n "${SCL_AOSS_MAX_OCU:-}" ] && CONTEXT+=(--context "aoss_max_ocu=$SCL_AOSS_MAX_OCU")
  [ -n "${SCL_LAMBDA_RESERVED_CONCURRENCY:-}" ] && CONTEXT+=(--context "lambda_reserved_concurrency=$SCL_LAMBDA_RESERVED_CONCURRENCY")
  [ -n "${SCL_GUARDRAIL_TIER:-}" ] && CONTEXT+=(--context "guardrail_tier=$SCL_GUARDRAIL_TIER")
  [ -n "${SCL_GUARDRAIL_PROFILE:-}" ] && CONTEXT+=(--context "guardrail_profile=$SCL_GUARDRAIL_PROFILE")
  [ -n "${SCL_NL2SQL_GRAPH_EXPAND:-}" ] && CONTEXT+=(--context "serve_nl2sql_graph_expand=$SCL_NL2SQL_GRAPH_EXPAND")
  [ -n "${SCL_NL2SQL_GRAPH_EXPAND_MAX_TABLES:-}" ] && CONTEXT+=(--context "serve_nl2sql_graph_expand_max_tables=$SCL_NL2SQL_GRAPH_EXPAND_MAX_TABLES")
  [ -n "${SCL_SMUS_ADMIN_ARNS:-}" ] && CONTEXT+=(--context "smus_admin_principal_arns=$SCL_SMUS_ADMIN_ARNS")
  # Governed Tier 1 (serve) and the graph metric planner and timeouts (metric API, MCP server); unset keeps defaults.
  [ -n "${SCL_GOVERNED_REFUSAL_POLICY:-}" ] && CONTEXT+=(--context "governed_refusal_policy=$SCL_GOVERNED_REFUSAL_POLICY")
  [ -n "${SCL_TIER1_MAX_MEMBERS:-}" ] && CONTEXT+=(--context "tier1_max_members=$SCL_TIER1_MAX_MEMBERS")
  [ -n "${SCL_TIER1_LLM_MATCH_CONFIDENCE:-}" ] && CONTEXT+=(--context "tier1_llm_match_confidence=$SCL_TIER1_LLM_MATCH_CONFIDENCE")
  [ -n "${SCL_TIER1_MATCHER_GUARDRAIL:-}" ] && CONTEXT+=(--context "tier1_matcher_guardrail=$SCL_TIER1_MATCHER_GUARDRAIL")
  [ -n "${SCL_SERVE_TIER1_ROUTE_SECONDS:-}" ] && CONTEXT+=(--context "serve_tier1_route_seconds=$SCL_SERVE_TIER1_ROUTE_SECONDS")
  [ -n "${SCL_METRIC_GRAPH_MAX_MEMBERS:-}" ] && CONTEXT+=(--context "metric_graph_max_members=$SCL_METRIC_GRAPH_MAX_MEMBERS")
  [ -n "${SCL_METRIC_GRAPH_ANCHOR_SEGMENTS:-}" ] && CONTEXT+=(--context "metric_graph_anchor_segments=$SCL_METRIC_GRAPH_ANCHOR_SEGMENTS")
  [ -n "${SCL_METRIC_GRAPH_JOIN_ORDER:-}" ] && CONTEXT+=(--context "metric_graph_join_order=$SCL_METRIC_GRAPH_JOIN_ORDER")
  [ -n "${SCL_METRIC_GRAPH_FLAT_READS:-}" ] && CONTEXT+=(--context "metric_graph_flat_reads=$SCL_METRIC_GRAPH_FLAT_READS")
  [ -n "${SCL_METRIC_GRAPH_SIMPLE_READS:-}" ] && CONTEXT+=(--context "metric_graph_simple_reads=$SCL_METRIC_GRAPH_SIMPLE_READS")
  [ -n "${SCL_METRIC_API_TIMEOUT_SECONDS:-}" ] && CONTEXT+=(--context "metric_api_timeout_s=$SCL_METRIC_API_TIMEOUT_SECONDS")
  [ -n "${SCL_METRIC_API_MEMORY_MB:-}" ] && CONTEXT+=(--context "metric_api_memory_mb=$SCL_METRIC_API_MEMORY_MB")
  [ -n "${SCL_METRIC_MCP_BUDGET_SECONDS:-}" ] && CONTEXT+=(--context "metric_mcp_budget_s=$SCL_METRIC_MCP_BUDGET_SECONDS")
  [ -n "${SCL_METRIC_GRAPH_SOURCE_TIMEOUT_SECONDS:-}" ] && CONTEXT+=(--context "metric_graph_source_timeout_s=$SCL_METRIC_GRAPH_SOURCE_TIMEOUT_SECONDS")
  [ -n "${SCL_MCP_CM_INVOKE_TIMEOUT_SECONDS:-}" ] && CONTEXT+=(--context "mcp_cm_invoke_timeout_s=$SCL_MCP_CM_INVOKE_TIMEOUT_SECONDS")
  [ -n "${SCL_MCP_METRIC_WRITE_TOOLS:-}" ] && CONTEXT+=(--context "mcp_metric_write_tools=$SCL_MCP_METRIC_WRITE_TOOLS")
  # Retired settings: their features are always on.
  coa_retired_switch SCL_GRAPH_SOURCES "graph sources are always on" || return 1
  coa_retired_switch SCL_EVALUATE_API "the governed-metrics API is always on" || return 1
  coa_retired_switch SCL_METRIC_INTERCHANGE "metric interchange is always on" || return 1
  coa_retired_switch SCL_SERVE_SPARQL_STRATEGY "graph sources are always on" || return 1
  # Optional: enables the OoPS! pitfall scan, which sends the serialised ontology to this endpoint.
  [ -n "${SCL_DEEP_REASONING_ONTOLOGY_TIMEOUT_SECONDS:-}" ] && CONTEXT+=(--context "deep_reasoning_ontology_timeout_s=$SCL_DEEP_REASONING_ONTOLOGY_TIMEOUT_SECONDS")
  [ -n "${SCL_NEPTUNE_TIMEOUT_SECONDS:-}" ] && CONTEXT+=(--context "neptune_timeout_s=$SCL_NEPTUNE_TIMEOUT_SECONDS")
  [ -n "${SCL_API_ENDPOINT_TYPE:-}" ] && CONTEXT+=(--context "api_endpoint_type=$SCL_API_ENDPOINT_TYPE")
  [ -n "${SCL_QUERY_INTEGRATION_TIMEOUT_S:-}" ] && CONTEXT+=(--context "query_integration_timeout_s=$SCL_QUERY_INTEGRATION_TIMEOUT_S")
  [ -n "${SCL_API_GATEWAY_CLOUDWATCH_ROLE:-}" ] && CONTEXT+=(--context "api_gateway_cloudwatch_role=$SCL_API_GATEWAY_CLOUDWATCH_ROLE")
  [ -n "${SCL_PREFER_IPV4:-}" ] && CONTEXT+=(--context "prefer_ipv4=$SCL_PREFER_IPV4")
  [ -n "${SCL_OOPS_ENDPOINT:-}" ] && CONTEXT+=(--context "oops_endpoint=$SCL_OOPS_ENDPOINT")
  return 0
}

# vpc_cidr is not kept between deploys, and a different CIDR replaces the platform VPC and everything in it. So a
# deploy takes the deployed VPC's CIDR when SCL_VPC_CIDR is unset, and refuses one that differs. An imported VPC
# (SCL_VPC_ID) keeps its own CIDR, and a new deployment has no network stack yet. Call before coa_context_from_env:
#   coa_vpc_cidr_guard "$ENV"
coa_vpc_cidr_guard() {  # env name
  [ -z "${SCL_VPC_ID:-}" ] || return 0
  local stack="${SCL_PREFIX:-coa}-$1-network" vpc cidr errors
  errors=$(mktemp)
  if ! vpc=$(aws cloudformation describe-stacks --stack-name "$stack" \
    --query "Stacks[0].Outputs[?OutputKey=='VpcId'].OutputValue" --output text 2>"$errors"); then
    case "$(cat "$errors")" in
      *"does not exist"*) rm -f "$errors"; return 0 ;;
    esac
    echo "ERROR: could not read the VPC of stack $stack: $(cat "$errors")" >&2
    rm -f "$errors"
    exit 1
  fi
  rm -f "$errors"
  [ -n "$vpc" ] && [ "$vpc" != "None" ] || return 0
  cidr=$(aws ec2 describe-vpcs --vpc-ids "$vpc" --query "Vpcs[0].CidrBlock" --output text) || {
    echo "ERROR: could not read the CIDR of VPC $vpc (stack $stack)" >&2
    exit 1
  }
  if [ -z "${SCL_VPC_CIDR:-}" ]; then
    [ "$cidr" = "10.0.0.0/16" ] && return 0
    echo "Using the deployed VPC CIDR $cidr (stack $stack), since SCL_VPC_CIDR is unset"
    SCL_VPC_CIDR=$cidr
  elif [ "$SCL_VPC_CIDR" != "$cidr" ]; then
    echo "ERROR: SCL_VPC_CIDR=$SCL_VPC_CIDR differs from the deployed VPC's $cidr (stack $stack): a different CIDR" \
      "replaces the VPC and everything in it. Unset SCL_VPC_CIDR, or set it to $cidr." >&2
    exit 1
  fi
  return 0
}
