# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Lake Formation data lake settings with one admin added (scripts/ci/tf-dev-fixtures-prepare.sh).

Reads the region's current DataLakeSettings JSON on stdin and prints them with the principal
added to DataLakeAdmins, keeping every other admin and setting. Prints nothing when the principal
is already an admin, so the caller can skip the put.

    lf_admins.py <principal-arn> < settings.json
"""

from __future__ import annotations

import json
import sys


def add_admin(current: str, principal_arn: str) -> dict | None:
    current = current.strip()
    settings = json.loads(current) if current else {}
    admins = settings.get("DataLakeAdmins") or []
    if any(a.get("DataLakePrincipalIdentifier") == principal_arn for a in admins):
        return None
    settings["DataLakeAdmins"] = [*admins, {"DataLakePrincipalIdentifier": principal_arn}]
    return settings


if __name__ == "__main__":
    merged = add_admin(sys.stdin.read(), sys.argv[1])
    if merged is not None:
        print(json.dumps(merged))
