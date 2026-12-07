# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""A NUMBER parameter's bound that is not a number is imported as written and named in the import report.

An OSI file's fragment can carry ``minimum: lots``. The import keeps it (it is not refused yet: lenient, then report)
but no compiler reads it as a bound, so the metric would silently have no bound. Both import paths now say so: the
synchronous ImportOsi in ``warnings``, and the import worker in the job's warnings when it writes the metric, each
naming the metric, the parameter, the bound and the value.
"""

from __future__ import annotations

from typing import Any
from unittest.mock import MagicMock

import pytest
from coa_metrics import metric_grant
from coa_metrics.api.import_job_store import MetricDisposition
from coa_metrics.api.import_worker import _apply_offset_plan, _build_offset_plan
from coa_metrics.osi_parser import parse_osi_yaml
from coa_metrics.source_status import PERMISSIVE_ENV

from . import golden_compat

pytestmark = pytest.mark.unit

_UNRESTRICTED = metric_grant.MetricGrant(surface="ImportOsi", namespace="", allowed=None, strict=True)


def _number_parameter(**bounds: Any) -> str:
    """An OSI 1.0 file with a SQL metric and the fragment metric paid_with, whose parameter n has ``bounds``."""
    fields = "".join(f", {key}: {value}" for key, value in bounds.items())
    return f"""\
osi_spec_version: "1.0"
metrics:
  - name: order_count
    description: Orders placed
    expression:
      dialects:
        - {{dialect: TRINO, expression: "SELECT COUNT(order_id) FROM orders"}}
    custom_extensions:
      - vendor_name: COA
        data: {{data_source_id: ds-1, source_table: orders}}
  - name: paid_with
    description: Customers who paid at least an amount
    expression: {{dialects: []}}
    custom_extensions:
      - vendor_name: COA
        data:
          data_source_id: ds-1
          source_table: customers
          fragment:
            member_key: c.customer_unique_id
            joins:
              - table: orders
                alias: o
                "on": [{{left: o.customer_id, right: c.customer_id}}]
                relationship: one_to_many
            filters:
              - {{column: o.amount, op: gte, param: n}}
            parameters:
              - {{name: n, type: number{fields}}}
"""


IGNORED = {
    "minimum-not-a-number": ({"minimum": "lots", "maximum": 100}, "minimum", "'lots'"),
    "maximum-not-a-number": ({"minimum": 0, "maximum": "many"}, "maximum", "'many'"),
    "both-not-numbers": ({"minimum": "few", "maximum": "many"}, "minimum", "'few'"),
}


def _named(warnings: list[str], bound: str, value: str) -> list[str]:
    return [w for w in warnings if "'paid_with'" in w and "'n'" in w and bound in w and value in w]


@pytest.mark.parametrize("case", sorted(IGNORED))
def test_the_import_keeps_the_metric_and_names_the_bound_it_ignores(case: str) -> None:
    bounds, bound, value = IGNORED[case]
    with golden_compat.local_store():
        status, answer = golden_compat.send(
            "POST", golden_compat.ROUTES["osi"], {"content": _number_parameter(**bounds)}
        )
        governed = golden_compat._stored()["governed"]["documents"]
        stored = [d["document"]["name"] for d in governed if d["kind"] == "metric"]
    assert status == 200, answer
    assert "paid_with" in stored  # lenient: imported as written (a fragment metric is a governed envelope)
    assert len(_named(answer.get("warnings", []), bound, value)) == 1, answer.get("warnings")


def test_a_numeric_bound_is_not_reported() -> None:
    with golden_compat.local_store():
        status, answer = golden_compat.send(
            "POST", golden_compat.ROUTES["osi"], {"content": _number_parameter(minimum='"5"', maximum=100)}
        )
    assert status == 200, answer
    assert not [w for w in answer.get("warnings", []) if "'n'" in w]


@pytest.mark.parametrize("case", sorted(IGNORED))
def test_the_import_worker_reports_the_same_warning_when_it_writes_the_metric(
    case: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The plan payload is the format the previous release reads back (a CREATE entry carries no warning), so the
    worker names the bound when it applies the plan, into the job's warnings."""
    monkeypatch.setenv(PERMISSIVE_ENV, "true")
    bounds, bound, value = IGNORED[case]
    document = parse_osi_yaml(_number_parameter(**bounds)).document
    neptune = MagicMock()
    neptune.get_metric.return_value = None
    neptune.resolve_class_uris.side_effect = lambda _ns, concepts: concepts
    plan = _build_offset_plan("ns-1", 0, list(document.metrics), document, neptune, _UNRESTRICTED)
    (entry,) = [e for e in plan.entries if e.name == "paid_with"]
    assert (entry.disposition, entry.warning) == (MetricDisposition.CREATE, None)
    created, _, errors, warnings = _apply_offset_plan("ns-1", plan, neptune, job_id="job-1")
    assert (created, errors) == (2, [])
    assert len(_named(warnings, bound, value)) == 1, warnings
