# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""The cohort shapes where they still run now that every read needs the member class.

Every measure-route read now needs memberClass and reads the declared class. So the members/count compiler's
shapes, the OR union and the exclusion anti-join run only on the members/count profile's cohort route
(measure_cohort.compile_cohort, used by a members read without a measure catalog). Their guard tests compile there.
"""

from __future__ import annotations

import re
from pathlib import Path

from measure_support import CUSTOMER, RDF_TYPE

from coa_metric_graph.admission import load_catalog, load_sources
from coa_metric_graph.compiler import selected_source
from coa_metric_graph.measure_cohort import bound_conditions, compile_cohort
from coa_metric_graph.measure_members import members_request
from coa_metric_graph.models import AdmissionError, Compiled
from coa_metric_graph.runtime import count_result, deadline_rows, member_result, real_query_operation

ANCHOR = re.compile(r"\?member <" + re.escape(RDF_TYPE) + "> <" + re.escape(CUSTOMER) + r"> \.(?: |\n *)")


def compiled_cohort(paths: tuple[Path, Path, Path], request: dict[str, object]) -> Compiled:
    """Compile a count or members request's segments on the cohort route (the shape checks first, as there)."""
    catalog = load_catalog(paths[0])
    source = selected_source(catalog, load_sources(paths[1]))
    shaped = {key: request[key] for key in ("segments", "segmentLogic") if key in request}
    entries, logic, excluded, _ = members_request({**shaped, "read": "members", "maxMembers": 10}, source)
    read = "members" if request.get("read") == "members" else "count"
    return compile_cohort(bound_conditions(catalog, entries), source, read, logic, excluded)


def cohort(paths: tuple[Path, Path, Path], request: dict[str, object]) -> dict[str, object]:
    """Run a request on the cohort route: the typed refusal, or the complete members or count."""
    try:
        compiled = compiled_cohort(paths, request)
        rows = deadline_rows(compiled, real_query_operation)
        result = member_result(compiled, rows) if compiled.read == "members" else count_result(compiled, rows)
        return result.model_dump(mode="json", exclude_none=True)
    except AdmissionError as error:
        return error.payload.model_dump(mode="json")


def without_class_anchor(query: str) -> str:
    """A measure-route text with the fixture's class anchor removed (the only change  makes to it)."""
    return ANCHOR.sub("", query)
