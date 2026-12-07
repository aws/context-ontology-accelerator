#!/usr/bin/env python3
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Warns when a change to the CDK app in infra/ has no matching change in terraform/.

The Terraform is maintained by hand next to the CDK, one root per stack (terraform/README.md), so
a change to a stack is made in both. This check reads the changed files between a base and HEAD:
a changed stack file is reported when its own Terraform root did not change, and other CDK code
(constructs, utils, bin/app.ts) when no Terraform root changed at all. CDK code is the .ts files
under infra/lib and infra/bin, except tests, index.ts barrels and Lambda handler code
(infra/lib/lambdas), which the Terraform bundles from the same source. The check cannot tell whether
a change matters to the Terraform (a refactor may not); it only makes sure someone looked.

  tf-sync-check.py [BASE]     BASE defaults to origin/main; the diff is BASE...HEAD

Exit 0 when nothing is missing or the check is skipped, 3 when something is missing or the diff
cannot be read (the CI job allows exit 3, so it shows as a warning). Skip with TF_SYNC_SKIP=1, or
in a merge request with the label in SKIP_LABEL, when the CDK change needs no Terraform change.
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
STACKS_DIR = "infra/lib/stacks/"
SKIP_LABEL = "terraform-not-needed"
MISSING_EXIT = 3
# Stack files whose Terraform root is not the file name minus "-stack.ts".
ROOT_OVERRIDES = {
    "idp-authentication-stack.ts": "auth",
    "namespace-deletion-pipeline.ts": "namespace",
}


def terraform_roots() -> set[str]:
    return {p.parent.name for p in (ROOT / "terraform").glob("*/providers.tf")}


def root_for_stack_file(path: str) -> str:
    name = Path(path).name
    return ROOT_OVERRIDES.get(name, name.removesuffix("-stack.ts"))


def is_cdk_source(path: str) -> bool:
    """A .ts file of the CDK app under infra/lib or infra/bin: not a test, a barrel or Lambda handler code."""
    if not path.startswith(("infra/lib/", "infra/bin/")) or path.startswith("infra/lib/lambdas/"):
        return False
    return path.endswith(".ts") and not path.endswith((".test.ts", ".d.ts", "/index.ts"))


def missing(changed: list[str]) -> list[str]:
    """One line per CDK file whose Terraform counterpart did not change."""
    roots = terraform_roots()
    roots_changed = {p.split("/")[1] for p in changed if p.startswith("terraform/") and p.count("/") >= 2} & roots
    lines = []
    for path in sorted(p for p in changed if is_cdk_source(p)):
        if path.startswith(STACKS_DIR):
            root = root_for_stack_file(path)
            if root not in roots_changed:
                lines.append(f"{path} -> terraform/{root}/")
        elif not roots_changed:
            lines.append(f"{path} -> shared CDK code: no terraform/ root changed; check the roots that use it")
    return lines


def changed_files(base: str) -> list[str]:
    out = subprocess.run(
        ["git", "diff", "--name-only", f"{base}...HEAD"], cwd=ROOT, check=True, capture_output=True, text=True
    ).stdout
    return [line for line in out.splitlines() if line]


def main(argv: list[str]) -> int:
    base = argv[1] if len(argv) > 1 else "origin/main"
    labels = os.environ.get("CI_MERGE_REQUEST_LABELS", "").split(",")
    if os.environ.get("TF_SYNC_SKIP") == "1" or SKIP_LABEL in labels:
        print(f"Terraform sync check skipped (TF_SYNC_SKIP=1 or the {SKIP_LABEL} label).")
        return 0
    try:
        changed = changed_files(base)
    except subprocess.CalledProcessError as exc:
        # A shallow fetch can leave no merge base; warn rather than fail the job.
        print(f"WARNING: could not diff {base}...HEAD, Terraform sync not checked: {exc.stderr.strip()}")
        return MISSING_EXIT
    gaps = missing(changed)
    if not gaps:
        print("Terraform sync check: every changed CDK file has its Terraform root changed too.")
        return 0
    print("WARNING: CDK code changed without the matching Terraform change.")
    print("The Terraform in terraform/ mirrors the CDK in infra/ by hand (terraform/README.md):")
    for line in gaps:
        print(f"  {line}")
    print(
        "Make the same change in the Terraform root, or, when it needs none, say why in the merge request"
        f" and add the {SKIP_LABEL} label (locally: TF_SYNC_SKIP=1)."
    )
    return MISSING_EXIT


if __name__ == "__main__":
    sys.exit(main(sys.argv))
