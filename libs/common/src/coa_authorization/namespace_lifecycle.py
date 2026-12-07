# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Cedar actions that require namespace lifecycle status in both REST and MCP authorization."""

from __future__ import annotations

# Reads and lifecycle recovery (setNamespaceStatus/deleteNamespace) remain available on archived namespaces.
MUTATING_ACTIONS: frozenset[str] = frozenset(
    {"manageSource", "manageMetric", "manageOntology", "manageNamespace", "grantPermissions", "manageRoles"}
)
