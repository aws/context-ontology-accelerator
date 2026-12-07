# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""An OSI 1.0 metric with both a fragment and an expression imports as its fragment, with the expression named.

The fragment wins, as on CreateMetric: the expression beside it is dropped and named in the import's warnings,
never refused as both. ImportOsi names it in ``warnings``. The import worker's plan entry holds the fragment alone,
the format the previous release reads back, and the worker names the dropped expression when it applies the plan,
into the job's warnings.
"""

from __future__ import annotations

from unittest.mock import MagicMock

import pytest
from coa_metrics import metric_grant
from coa_metrics.api.import_job_store import MetricDisposition
from coa_metrics.api.import_osi import ignored_expression_names
from coa_metrics.api.import_worker import _apply_offset_plan, _build_offset_plan
from coa_metrics.osi_parser import parse_osi_yaml
from coa_metrics.source_status import PERMISSIVE_ENV

from . import golden_compat

pytestmark = pytest.mark.unit

_UNRESTRICTED = metric_grant.MetricGrant(surface="ImportOsi", namespace="", allowed=None, strict=True)
OSI = """\
osi_spec_version: "1.0"
metrics:
  - name: paid_with
    description: Customers who paid with a payment type
    expression:
      dialects:
        - {dialect: TRINO, expression: "SELECT COUNT(DISTINCT c.customer_unique_id) FROM customers c"}
    custom_extensions:
      - vendor_name: COA
        data:
          data_source_id: ds-1
          source_table: customers
          fragment:
            member_key: c.customer_unique_id
            filters:
              - {column: c.payment_type, op: eq, param: payment_type}
            parameters:
              - {name: payment_type, type: entity, entity_class: payment_type}
"""


def _ignored(warnings: list[str]) -> list[str]:
    return [w for w in warnings if "'paid_with'" in w and "expression" in w and "fragment" in w]


def test_import_osi_keeps_the_fragment_and_names_the_expression() -> None:
    with golden_compat.local_store():
        status, answer = golden_compat.send("POST", golden_compat.ROUTES["osi"], {"content": OSI})
        documents = golden_compat._stored()["governed"]["documents"]
        stored = {d["document"]["name"]: d["document"] for d in documents if d["kind"] == "metric"}
    assert status == 200, answer
    assert list(stored["paid_with"]["measure"]) == ["fragment"]  # a fragment envelope; no SQL statement kept
    assert len(_ignored(answer.get("warnings", []))) == 1, answer.get("warnings")


def test_the_worker_writes_the_fragment_and_names_the_expression_when_it_applies(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(PERMISSIVE_ENV, "true")
    document = parse_osi_yaml(OSI).document
    neptune = MagicMock()
    neptune.get_metric.return_value = None
    neptune.resolve_class_uris.side_effect = lambda _ns, concepts: concepts
    plan = _build_offset_plan("ns-1", 0, list(document.metrics), document, neptune, _UNRESTRICTED)
    (entry,) = plan.entries
    assert entry.disposition == MetricDisposition.CREATE and entry.warning is None
    assert entry.definition.expression_dialects == [] and entry.definition.fragment is not None
    created, _, errors, warnings = _apply_offset_plan(
        "ns-1", plan, neptune, ignored_expression_names(document.metrics), job_id="job-1"
    )
    assert (created, errors) == (1, [])
    assert len(_ignored(warnings)) == 1, warnings


FRAGMENT_ONLY = OSI.replace(
    """    expression:
      dialects:
        - {dialect: TRINO, expression: "SELECT COUNT(DISTINCT c.customer_unique_id) FROM customers c"}
""",
    """    expression: {dialects: []}
""",
)


def test_a_fragment_alone_is_named_by_nothing() -> None:
    assert ignored_expression_names(parse_osi_yaml(FRAGMENT_ONLY).document.metrics) == frozenset()
