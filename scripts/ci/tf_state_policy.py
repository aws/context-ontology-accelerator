# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""The state bucket's policy with the TLS-only statement merged in (scripts/ci/tf-state-bootstrap.sh).

Reads the current policy JSON on stdin (empty for none), prints the merged policy. Only a
statement with the same Sid is replaced; every other statement is kept.

    tf_state_policy.py <bucket> <partition> <sid> < current-policy.json
"""

from __future__ import annotations

import json
import sys


def merge(current: str, bucket: str, partition: str, sid: str) -> dict:
    current = current.strip()
    doc = json.loads(current) if current else {"Version": "2012-10-17", "Statement": []}
    statements = doc.get("Statement", [])
    if isinstance(statements, dict):
        statements = [statements]
    arn = f"arn:{partition}:s3:::{bucket}"
    doc["Statement"] = [s for s in statements if s.get("Sid") != sid] + [
        {
            "Sid": sid,
            "Effect": "Deny",
            "Principal": "*",
            "Action": "s3:*",
            "Resource": [arn, f"{arn}/*"],
            "Condition": {"Bool": {"aws:SecureTransport": "false"}},
        }
    ]
    return doc


if __name__ == "__main__":
    print(json.dumps(merge(sys.stdin.read(), *sys.argv[1:4])))
