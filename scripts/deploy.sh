#!/usr/bin/env bash
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

# Full CDK deployment — preflight, build, synth, deploy.
# CDK handles stack ordering via addDependency() in bin/app.ts.
set -euo pipefail

ENV="${1:-dev}"
REPO_ROOT="$(cd "$(dirname "$0")/.." && pwd)"

# Optional context overrides via environment variables:
#   SCL_PREFIX=myproj  make deploy-dev
#   SCL_VPC_ID=vpc-abc SCL_AOSS_VPC_ENDPOINT_ID=vpce-0123456789abcdef0 make deploy-dev
#     (an imported VPC needs its OpenSearch Serverless aoss-data endpoint)
# CIDR for a NEW VPC (default 10.0.0.0/16; ignored-and-refused with SCL_VPC_ID;
# never change it on an existing deployment — that replaces the VPC):
#   SCL_VPC_CIDR=10.40.0.0/16 make deploy-dev
# Buckets outside {prefix}-{env}-* whose S3-backed Glue tables the metric API reads (comma-separated names):
#   SCL_METRIC_API_DATA_BUCKETS=my-glue-data-bucket make deploy-dev
# Glue databases outside {prefix}_{env}_* whose tables the metric API reads (comma-separated names):
#   SCL_METRIC_API_GLUE_DATABASES=sales_db make deploy-dev
# Neptune clusters outside this deployment that graph sources live on (comma-separated cluster resource ids):
#   SCL_GRAPH_SOURCE_NEPTUNE_CLUSTERS=cluster-ABCDEFGHIJKLMNOPQRSTUVWXYZ make deploy-dev
# When report mode ends (YYYY-MM-DD or YYYY-MM-DDTHH:MM:SSZ; required when metricGrantMode is "report"):
#   SCL_METRIC_GRANT_REPORT_UNTIL=2026-11-30 make deploy-dev
# Custom domains (all-or-nothing — set all five or none):
#   SCL_UI_DOMAIN, SCL_UI_CERT_ARN (us-east-1),
#   SCL_API_DOMAIN, SCL_API_CERT_ARN (API region), SCL_HOSTED_ZONE_ID
# Database scan enrichment timeout (minutes; raise for very large sources):
#   SCL_DB_SCAN_ENRICHMENT_TIMEOUT_MINUTES=180 make deploy-dev
# Tier-1 curated metric SQL timeout (seconds; default 35):
#   SCL_TIER1_METRIC_TIMEOUT_SECONDS=75 make deploy-dev
# Tier-1 LLM matcher (on by default: spaCy first, the model only for what spaCy declines; false turns it off):
#   SCL_TIER1_LLM_MATCHER=false make deploy-dev
# Lambda reserved concurrency (default 5; set 0 to disable reserving on
# accounts whose Lambda concurrent-executions quota is the reduced default 10):
#   SCL_LAMBDA_RESERVED_CONCURRENCY=0 make deploy-dev
# Bedrock Guardrails safeguard tier (default classic). The Standard tier needs
# a system-defined guardrail profile and routes screened text cross-Region.
# On an existing deployment set the profile alone first (grants the callers'
# IAM), then add the tier (see deploying.md "Guardrail safeguard tier"):
#   SCL_GUARDRAIL_PROFILE=apac.guardrail.v1:0 make deploy-dev
#   SCL_GUARDRAIL_TIER=standard SCL_GUARDRAIL_PROFILE=apac.guardrail.v1:0 make deploy-dev
# Tier-2 flat NL→SQL ontology FK expansion (on by default; false turns it off)
# and how many walked tables it may append (default 8):
#   SCL_NL2SQL_GRAPH_EXPAND=false make deploy-dev
#   SCL_NL2SQL_GRAPH_EXPAND_MAX_TABLES=12 make deploy-dev
# Deep-reasoning stop signals (all off by default; see deploying.md
# "Deep-reasoning stop signals"). Confidence and similarity are 0-1 floats,
# stability steps an int 1-20 (default 2), telemetry true/false (default false):
#   SCL_DEEP_REASONING_SUFFICIENCY_MIN_CONFIDENCE=0.7 make deploy-dev
#   SCL_DEEP_REASONING_PROGRESS_SIMILARITY_THRESHOLD=0.95 SCL_DEEP_REASONING_STABILITY_STEPS=2 make deploy-dev
#   SCL_DEEP_REASONING_STOP_TELEMETRY=true make deploy-dev
# Deep Reasoning default options (the recommended set by default; off puts every
# option a request leaves unset back to off). Not persisted: set it on every deploy.
#   SCL_DEEP_REASONING_DEFAULT_OPTIONS=off make deploy-dev
# OpenSearch Serverless capacity floor and ceiling in OCU (default 2 / 96; a
# floor of 0 scales to zero when idle). Not persisted: set it on every deploy.
#   SCL_AOSS_MIN_OCU=0 make deploy-dev
#   SCL_AOSS_MAX_OCU=32 make deploy-dev
# Prefer IPv4 in the Python service images (on by default; false keeps
# glibc's IPv6-first order):
#   SCL_PREFER_IPV4=false make deploy-dev
# Register the MCP metric tools that write or delete (create/update/delete_metric,
# import_metric_model, delete_segment; off by default, read tools only). Not
# persisted: set it on every deploy, or the next deploy turns them off again:
#   SCL_MCP_METRIC_WRITE_TOOLS=true make deploy-dev

# Governed Tier 1 settings (unset keeps serve's defaults): the refusal policy (fallthrough or answer), the members bound a
# larger read is refused above, the LLM matcher's confidence, and its Bedrock guardrail (off by default):
#   SCL_GOVERNED_REFUSAL_POLICY=answer SCL_TIER1_MAX_MEMBERS=5000 SCL_TIER1_LLM_MATCH_CONFIDENCE=0.95 make deploy-dev
#   SCL_TIER1_MATCHER_GUARDRAIL=on make deploy-dev
# Graph metric planner and timeouts (metric API; unset keeps the defaults):
#   SCL_METRIC_GRAPH_MAX_MEMBERS=5000 SCL_METRIC_GRAPH_JOIN_ORDER=false make deploy-dev
#   SCL_METRIC_API_TIMEOUT_SECONDS=150 SCL_METRIC_API_MEMORY_MB=3008 SCL_METRIC_MCP_BUDGET_SECONDS=140 make deploy-dev
#   SCL_METRIC_GRAPH_SOURCE_TIMEOUT_SECONDS=145 SCL_SERVE_TIER1_ROUTE_SECONDS=130 SCL_MCP_CM_INVOKE_TIMEOUT_SECONDS=210 make deploy-dev
# SMUS admin principal(s) — required, comma-separated IAM role/user ARN(s)
# that human admins federate into (e.g. your IAM Identity Center
# permission-set role): SCL_SMUS_ADMIN_ARNS=arn:aws:iam::123456789012:role/... make deploy-dev
CONTEXT=(--context "env=$ENV")
# shellcheck source=lib/deploy-context.sh source-path=SCRIPTDIR
source "${REPO_ROOT}/scripts/lib/deploy-context.sh"
coa_vpc_cidr_guard "$ENV"
coa_context_from_env

# Parallel image builds (SCL_ASSET_BUILD_CONCURRENCY, default 1). CDK starts no
# image build at all for 0 or a non-number, so reject those before any work.
ASSET_BUILD_CONCURRENCY="${SCL_ASSET_BUILD_CONCURRENCY:-1}"
[[ "$ASSET_BUILD_CONCURRENCY" =~ ^[1-9][0-9]*$ ]] || {
  echo "ERROR: SCL_ASSET_BUILD_CONCURRENCY must be a positive integer (got '$ASSET_BUILD_CONCURRENCY')" >&2
  exit 1
}

# ── Preflight: SMUS admin principal ──────────────────────────────────────
# NamespaceStack falls back to arn:aws:iam::<account>:role/Admin when
# SCL_SMUS_ADMIN_ARNS is unset. Validate the fallback before CDK runs while
# preserving the difference between missing credentials, access denial, service
# failure, and a confirmed NoSuchEntity result.
"$REPO_ROOT/scripts/check-smus-admin-principal.sh"

# ── VPC peering context from the test-databases stack (if deployed) ──
# shellcheck source=lib/jdbc-peering.sh source-path=SCRIPTDIR
source "${REPO_ROOT}/scripts/lib/jdbc-peering.sh"
if coa_jdbc_peering; then
  CONTEXT+=(--context "jdbc_peer_vpc_id=$SCL_JDBC_PEER_VPC_ID" --context "jdbc_peer_cidrs=$SCL_JDBC_PEER_CIDRS")
fi

# ponytail: CDK_DOCKER selection — only pick Finch if its daemon is actually
# reachable, matching preflight's check. Otherwise CDK falls back to docker.
# (A bare `command -v finch` would pin a down daemon and fail preflight even
# when Docker is up.)
if [ -z "${CDK_DOCKER:-}" ]; then
  if command -v finch >/dev/null 2>&1 && finch info >/dev/null 2>&1; then
    export CDK_DOCKER=finch
  fi
fi

echo "=== Deploying to $ENV ==="
echo "CDK context: ${CONTEXT[*]}"

cd "$REPO_ROOT"

# ── Preflight ────────────────────────────────────────────────────────────
echo ""
./scripts/preflight-deploy.sh "$ENV"

# ── Dependencies ─────────────────────────────────────────────────────────
# Install exactly what pnpm-lock.yaml pins. After `git pull`, node_modules still
# holds the previous release's packages; pnpm 10 would build against them, and
# pnpm 11+ runs a plain `pnpm install` before the first `pnpm nx`, which on the
# public repo rewrites pnpm-lock.yaml (it lists workspace packages the mirror
# leaves out) and makes the next `git pull` fail on local changes.
echo ""
echo "Installing locked Node dependencies..."
pnpm install --frozen-lockfile

# ── Build ────────────────────────────────────────────────────────────────
echo ""
echo "Building all packages..."
pnpm nx run-many -t build

# ── CDK synth + deploy ───────────────────────────────────────────────────
echo ""
echo "Synthesizing CDK stacks..."
pnpm --filter coa-infra exec cdk synth "${CONTEXT[@]}" >/dev/null
# cdk runs the container engine through cdk-docker-retry.sh. Set after preflight, which identifies the
# engine by CDK_DOCKER's name; a CDK_DOCKER that already names the wrapper keeps its engine.
if [[ "${CDK_DOCKER:-}" != */cdk-docker-retry.sh ]]; then
  export SCL_CDK_DOCKER_REAL="${CDK_DOCKER:-docker}"
fi
export CDK_DOCKER="$REPO_ROOT/scripts/cdk-docker-retry.sh"

echo ""
echo "Deploying all stacks..."
# Stacks deploy in parallel where the dependency graph allows. Override with
# SCL_CDK_CONCURRENCY (1 deploys one stack at a time).
# SCL_ASSET_BUILD_CONCURRENCY builds that many images at once. Default 1: each
# parallel build needs its own memory, and on small hosts builds fail or swap.
pnpm --filter coa-infra exec cdk deploy --all "${CONTEXT[@]}" --require-approval=never \
  --concurrency "${SCL_CDK_CONCURRENCY:-3}" \
  --asset-build-concurrency "$ASSET_BUILD_CONCURRENCY"

echo ""
echo "=== Deployment to $ENV complete ==="
