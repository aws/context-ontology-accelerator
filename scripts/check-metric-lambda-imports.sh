#!/usr/bin/env bash
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
#
# Import the metric API Lambda's handlers in an environment holding only what the Lambda bundle installs.
#
# The bundle installs packages/metric-service/requirements.lock.txt (plus boto3 from the Lambda runtime). The unit
# tests run in a workspace environment that carries every package, so a module-level import of something outside
# the lock passes them and then stops the function at INIT (Runtime.ImportModuleError) once deployed. Run this
# before a deploy that touches packages/context-manager or packages/metric-service.
#
# Usage: scripts/check-metric-lambda-imports.sh [generated-python-dir ...]
#   The generated Smithy server models (smithy-generated/*python*/) are put on the path when given.

set -euo pipefail
REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
VENV="$(mktemp -d)/venv"
trap 'rm -rf "$(dirname "$VENV")"' EXIT

uv venv -q --python 3.12 "$VENV"
# --no-deps: the lock already lists the whole tree. Hash checking is the bundler's job; here only the names matter.
uv pip install -q --python "$VENV/bin/python" --no-deps -r "$REPO_ROOT/packages/metric-service/requirements.lock.txt"
uv pip install -q --python "$VENV/bin/python" boto3

PYTHONPATH="$REPO_ROOT/packages/metric-service/src:$REPO_ROOT/packages/context-manager/src:$REPO_ROOT/packages/metric-graph/src:$REPO_ROOT/libs/common/src"
for dir in "$@"; do PYTHONPATH="$PYTHONPATH:$dir"; done
export PYTHONPATH

status=0
for module in coa_metrics.api.metric_api_handler coa_metrics.api.import_worker coa_metrics.api.import_dlq_handler; do
  if out="$("$VENV/bin/python" -c "import $module" 2>&1)"; then
    echo "ok      $module"
  else
    echo "FAILED  $module"
    echo "$out" | tail -4 | sed 's/^/        /'
    status=1
  fi
done
exit "$status"
