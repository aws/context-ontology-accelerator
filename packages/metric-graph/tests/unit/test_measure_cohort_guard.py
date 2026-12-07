# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""The OR cohort shape has a structural guard independent of its renderer.

The registered shape is built from the catalog and request with the frozen members/count compiler: the outer chain
of a one-condition read (COUNT(DISTINCT ?member) or DISTINCT, ORDER BY, LIMIT, one trusted GRAPH) over one UNION
branch per condition, each the condition's own pattern up to variable renaming. A renderer defect is refused at the
guard: COUNT without DISTINCT (the tamper: admitted, answering more than the union), an extra branch,
swapped branches, or a members read without DISTINCT. Fixture: soccer = C1; interested_in(jazz, 0.75) = C1, C2.
"""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path

import pytest
from cohort_support import cohort
from measure_support import AFFINITY, ID, JAZZ, interest, write_fixture

from coa_metric_graph import measure_cohort
from coa_metric_graph.measure_runtime import execute_measure

SOCCER = interest(ID + "soccer")
JAZZ_075 = {"segment": "interested_in", "params": {"topic": JAZZ, "threshold": 0.75}}
COUNT = {"segments": [SOCCER, JAZZ_075], "segmentLogic": "OR", "metrics": ["member_count"]}
MEMBERS = {"segments": [SOCCER, JAZZ_075], "segmentLogic": "OR", "read": "members", "maxMembers": 10}


def swapped(query: str) -> str:
    head, rest = query.split("    {\n", 1)
    first, second = rest.split("    }\n    UNION\n    {\n", 1)
    second, tail = second.split("    }\n  }\n}", 1)
    return f"{head}    {{\n{second}    }}\n    UNION\n    {{\n{first}    }}\n  }}\n}}{tail}"


EXTRA = f"    UNION\n    {{\n      ?member <{AFFINITY}> ?extra .\n    }}\n  }}\n}}"
TAMPERS: dict[str, tuple[dict[str, object], Callable[[str], str]]] = {
    "count_without_distinct": (COUNT, lambda q: q.replace("COUNT(DISTINCT ?member)", "COUNT(?member)")),
    "extra_branch": (COUNT, lambda q: q.replace("  }\n}", EXTRA, 1)),
    "swapped_branches": (COUNT, swapped),
    "members_without_distinct": (MEMBERS, lambda q: q.replace("SELECT DISTINCT ?member", "SELECT ?member")),
}  # fmt: skip


@pytest.mark.parametrize("name", sorted(TAMPERS))
def test_a_renderer_defect_is_refused_at_the_guard(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, name: str) -> None:
    request, tamper = TAMPERS[name]
    render = measure_cohort.render_either
    monkeypatch.setattr(measure_cohort, "render_either", lambda *args: tamper(render(*args)))
    result = cohort(write_fixture(tmp_path), request)  # the OR union runs on the cohort route
    assert (result["status"], result.get("stage"), result.get("code")) == ("refused", "guard", "unsupported_query")


def test_control_the_registered_or_shapes_answer(tmp_path: Path) -> None:
    paths = write_fixture(tmp_path)
    assert execute_measure(*paths, COUNT)["value"] == 2
    assert [m["value"] for m in execute_measure(*paths, MEMBERS)["members"]] == [ID + "C1", ID + "C2"]  # type: ignore[union-attr]
