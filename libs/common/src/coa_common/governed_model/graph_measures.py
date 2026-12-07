# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""The one governed -> graph measure aggregate table.

A governed metric's ``measure.agg`` names one of SQL's six aggregates; the graph measure runtime names the same
operations, except that a governed COUNT over a fact dataset is the runtime's fact count (COUNT_FACTS), as the
tier1 SQL route counts the fact rows. The runtime's own admission keeps the datatype, fan-out and key rules.
"""

from __future__ import annotations

GRAPH_AGGREGATES: dict[str, str] = {
    "COUNT": "COUNT_FACTS",
    "COUNT_DISTINCT": "COUNT_DISTINCT",
    "SUM": "SUM",
    "AVG": "AVG",
    "MIN": "MIN",
    "MAX": "MAX",
}
