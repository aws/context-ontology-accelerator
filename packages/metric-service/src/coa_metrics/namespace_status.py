# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Current namespace lifecycle state for metric writes and teardown."""

import os

from coa_common import resolve_region
from coa_common.aws_config import sync_boto_config
from coa_common.constants import NamespaceStatus
from coa_common.dao import DynamoDBDAO


def namespace_status(namespace_id: str) -> str | None:
    """Read the latest status, treating existing records without one as ACTIVE and missing records as absent."""
    table = os.environ.get("NAMESPACES_TABLE", "")
    if not table:
        raise RuntimeError("NAMESPACES_TABLE is not configured")
    dao = DynamoDBDAO(table, region=resolve_region(), config=sync_boto_config())
    item = dao.get({"PK": f"NS#{namespace_id}", "SK": "METADATA"}, consistent_read=True)
    return item.get("status", NamespaceStatus.ACTIVE) if item else None
