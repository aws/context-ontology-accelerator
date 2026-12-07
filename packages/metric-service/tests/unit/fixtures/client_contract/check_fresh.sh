#!/usr/bin/env bash
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
# Gate check: rebuild the client bodies from the clients' current branch heads and fail
# when they differ from the frozen fixtures. Usage: check_fresh.sh [<fixtures dir>] (default: this folder)
# DEMO_UI_REPO and NL_FRONTEND_REPO name the client checkouts, DEMO_UI_BRANCH and NL_FRONTEND_BRANCH their branches.
set -euo pipefail
for v in DEMO_UI_REPO NL_FRONTEND_REPO DEMO_UI_BRANCH NL_FRONTEND_BRANCH; do
  [ -n "${!v:-}" ] || { echo "check_fresh.sh: set $v" >&2; exit 2; }
done
DEMO=$DEMO_UI_REPO NL=$NL_FRONTEND_REPO
fx=$(cd "${1:-$(dirname "$0")}" && pwd); tmp=$(mktemp -d /tmp/client-contract-fresh.XXXX); trap 'rm -rf "$tmp"' EXIT
demo=$(git -C "$DEMO" rev-parse --short "$DEMO_UI_BRANCH")
nl=$(git -C "$NL" rev-parse --short "$NL_FRONTEND_BRANCH")
CONTRACT_DIR=$fx bash "$(dirname "$0")/capture.sh" "$demo" "$nl" "$tmp" >/dev/null
python3 "$(dirname "$0")/compare_bodies.py" "$fx" "$tmp"
