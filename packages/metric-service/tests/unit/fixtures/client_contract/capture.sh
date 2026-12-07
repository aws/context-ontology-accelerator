#!/usr/bin/env bash
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
# Rebuild the served clients' request bodies from their own code at two revisions.
# Usage: capture.sh <demo-ui rev> <nl-frontend rev> <out dir>. Lives beside the fixtures it rebuilds. Reads the clients' repos read-only (git archive);
# writes <out>/demo_ui.json and <out>/nl_frontend.json as {client, head, bodies}.
# DEMO_UI_REPO and NL_FRONTEND_REPO name the client checkouts. ESBUILD names esbuild 0.25.12 (default: esbuild on
# PATH), CONTRACT_PYTHON a Python with the front end's dependencies (sqlglot).
set -euo pipefail
ESBUILD=${ESBUILD:-$(command -v esbuild || true)}
for v in DEMO_UI_REPO NL_FRONTEND_REPO ESBUILD CONTRACT_PYTHON; do
  [ -n "${!v:-}" ] || { echo "capture.sh: set $v" >&2; exit 2; }
done
C=${CONTRACT_DIR:-$(cd "$(dirname "$0")" && pwd)}
DEMO=$DEMO_UI_REPO NL=$NL_FRONTEND_REPO
PY=$CONTRACT_PYTHON
demo_rev=$(git -C "$DEMO" rev-parse --short "$1") nl_rev=$(git -C "$NL" rev-parse --short "$2") out=$3
mkdir -p "$out"; tmp=$(mktemp -d /tmp/client-contract.XXXX); trap 'rm -rf "$tmp"' EXIT
mkdir -p "$tmp/demo/src" "$tmp/nl"
git -C "$DEMO" archive "$demo_rev" packages/web-app/src libs/ts-shared/src | tar -x -C "$tmp/demo/src"
cp "$C/capture_demo_ui.ts" "$tmp/demo/capture.ts"
S=./src/packages/web-app/src
(cd "$tmp/demo" && NODE_PATH=$DEMO/packages/web-app/node_modules "$ESBUILD" capture.ts --bundle --platform=node --format=cjs \
  --loader:.css=empty --loader:.svg=empty --loader:.png=empty --log-level=error \
  --alias:@components=$S/components --alias:@api-hooks=$S/api-hooks --alias:@utils=$S/utils --alias:@pages=$S/pages \
  --alias:@hooks=$S/hooks --alias:@auth=$S/auth --alias:@app-types=$S/app-types --alias:@coa/shared=./src/libs/ts-shared/src/index.ts \
  --outfile=cap.cjs)
NODE_PATH=$DEMO/packages/web-app/node_modules node "$tmp/demo/cap.cjs" "$C/panel_catalog.json" > "$tmp/demo/bodies.json"
python3 -c 'import json,sys; json.dump({"client":"demo-ui","head":sys.argv[2],"bodies":json.load(open(sys.argv[1]))},open(sys.argv[3],"w"),indent=1)' \
  "$tmp/demo/bodies.json" "$demo_rev" "$out/demo_ui.json"
git -C "$NL" archive "$nl_rev" packages/context-manager/src libs/common/src | tar -x -C "$tmp/nl"
(cd /tmp && PYTHONPATH="$tmp/nl/packages/context-manager/src:$tmp/nl/libs/common/src" "$PY" -I - "$tmp/nl" "$C/nl_prompts.json" "$nl_rev" "$out/nl_frontend.json" <<'PY'
import json, sys
root, prompts, head, out = sys.argv[1:5]
sys.path[:0] = [f"{root}/packages/context-manager/src", f"{root}/libs/common/src"]
from coa_serve.tier1.nl_frontend.resolve import resolve
bodies = {}
for pid, prompt in json.load(open(prompts)).items():
    body = getattr(resolve(prompt, "affinity-cohort"), "body", None)
    if body is not None:
        bodies[pid] = {"prompt": prompt, "body": body}
json.dump({"client": "nl-frontend", "head": head, "bodies": bodies}, open(out, "w"), indent=1)
PY
)
echo "captured demo-ui $demo_rev, nl-frontend $nl_rev -> $out"
