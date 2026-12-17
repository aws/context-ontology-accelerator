# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""The governed -> graph measure aggregate names, read from the aggregate table (``aggregates.tsv``).

A governed metric's ``measure.agg`` names one of SQL's six aggregates; the graph measure runtime names the same
operations, except that a governed COUNT over a fact dataset is the runtime's fact count (COUNT_FACTS), as the
tier1 SQL route counts the fact rows. The runtime's own admission keeps the datatype, fan-out and key rules.
"""

from __future__ import annotations

from coa_common.governed_model.aggregates import TABLE

GRAPH_AGGREGATES: dict[str, str] = {
    name: row.graph for name, row in TABLE.items() if row.served and row.graph is not None
}
