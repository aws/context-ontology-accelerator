# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""The tools a deployment serves in ``tools/list``.

The integ test checks the deployed runtime against these sets, and a unit test checks the server's own
registrations against them, so a tool added or removed without updating them fails before merge.
"""

from __future__ import annotations

import os

# Served by every deployment.
READ_TOOLS = frozenset(
    {
        "list_namespaces",
        "list_metrics",
        "describe_schema",
        "query",
        "translate_sparql",
        "rag_retrieval",
        "graph_traversal",
        "get_metric",
        "validate_metric",
        "compile_metrics",
        "get_metric_catalog",
        "evaluate_metrics",
        "validate_metric_model",
        "list_segments",
        "get_segment",
    }
)

# Served only by a deployment with the opt-in `mcp_metric_write_tools=true` (MCP_METRIC_WRITE_TOOLS_ENABLED).
METRIC_WRITE_TOOLS = frozenset(
    {
        "create_metric",
        "update_metric",
        "import_metric_model",
        "delete_segment",
        "delete_metric",
    }
)

# The CI dev deployments (deploy-dev and deploy-tf-dev) opt in, so the integ suite can drive the write tools.
# INTEG_MCP_METRIC_WRITE_TOOLS=false checks a deployment that did not.
WRITE_TOOLS_SERVED = os.environ.get("INTEG_MCP_METRIC_WRITE_TOOLS", "true").strip().lower() != "false"
SERVED_TOOLS = READ_TOOLS | METRIC_WRITE_TOOLS if WRITE_TOOLS_SERVED else READ_TOOLS
