#!/usr/bin/env bash
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
#
# after_script of every tf-dev integration job (ci/terraform-dev.yml, .integ-test-tf). When the
# job failed, prints the error lines the deployment's Lambda functions logged while it ran, so a
# failure can be traced without access to the account. Read-only, limited to the deployment's own
# /aws/lambda/<prefix>-<env>-* log groups in its region; never fails the job.

set -uo pipefail

[ "${CI_JOB_STATUS:-failed}" = failed ] || exit 0
: "${RESOURCE_PREFIX:?}" "${ENV_NAME:?}" "${AWS_REGION:?}"

PER_GROUP="${TF_DEV_ERROR_LINES:-20}"
GROUP_PREFIX="/aws/lambda/${RESOURCE_PREFIX}-${ENV_NAME}-"
# Since the job started (CI_JOB_STARTED_AT is ISO 8601), else the last two hours.
start_s="$(date -d "${CI_JOB_STARTED_AT:-}" +%s 2>/dev/null || echo $(($(date +%s) - 7200)))"
start_ms=$((start_s * 1000))

echo "== Lambda errors in ${GROUP_PREFIX}* (${AWS_REGION}) since $(date -u -d "@${start_s}" +%FT%TZ)"
groups="$(aws logs describe-log-groups --region "$AWS_REGION" --log-group-name-prefix "$GROUP_PREFIX" \
  --query 'logGroups[].logGroupName' --output text 2>&1)" || { echo "could not list log groups: ${groups}"; exit 0; }

found=0
for group in $groups; do
  lines="$(aws logs filter-log-events --region "$AWS_REGION" --log-group-name "$group" --start-time "$start_ms" \
    --filter-pattern '?ERROR ?Traceback ?Exception ?"Task timed out" ?"Runtime.ImportModuleError"' \
    --max-items "$PER_GROUP" --query 'events[].message' --output text 2>/dev/null)" || continue
  [ -n "$lines" ] && [ "$lines" != None ] || continue
  found=1
  echo "-- ${group}"
  printf '%s\n' "$lines" | tr '\t' '\n' | cut -c1-600
done
[ "$found" = 1 ] || echo "no error lines logged"
exit 0
