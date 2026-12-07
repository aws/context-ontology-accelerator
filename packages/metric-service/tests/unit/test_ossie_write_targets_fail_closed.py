# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""An Ossie file whose write targets can't be listed is refused before the grant check, never passed as "no targets"."""

from __future__ import annotations

import json

import pytest
from coa_common.governed_model.refusals import ModelError
from coa_metrics import metric_grant, ossie
from coa_metrics.api import model_admission
from coa_metrics.api.model_admission import _document_targets, authorize_write_targets

pytestmark = pytest.mark.unit

FILE = json.dumps({"version": ossie.VERSION, "name": "N", "datasets": [], "metrics": [{"name": "m1"}]})


@pytest.mark.parametrize("failure", [TypeError("bad item"), KeyError("data"), AttributeError("get")])
def test_a_file_whose_targets_cannot_be_listed_is_refused(monkeypatch: pytest.MonkeyPatch, failure: Exception) -> None:
    def broken(doc: object) -> list[dict[str, object]]:
        raise failure

    monkeypatch.setattr(ossie, "_metrics_keyed", broken)
    with pytest.raises(ModelError) as raised:
        ossie.keyed_documents(FILE)
    assert raised.value.code == ossie.INVALID_SHAPE


def test_a_file_that_does_not_parse_is_refused_with_its_parse_refusal() -> None:
    with pytest.raises(ModelError) as raised:
        ossie.keyed_documents("{not json")
    assert raised.value.code == ossie.INVALID_SHAPE


def test_a_readable_file_lists_its_targets() -> None:
    assert [d["document"]["name"] for d in ossie.keyed_documents(FILE) if d["kind"] == "metric"] == ["m1"]


def test_a_nested_coa_metric_name_is_the_authorized_write_target() -> None:
    nested_name = "restricted_name"
    content = {
        "version": ossie.VERSION,
        "name": "N",
        "datasets": [],
        "metrics": [
            {
                "name": "permitted_native_name",
                "custom_extensions": [
                    {
                        "vendor_name": "COA",
                        "data": json.dumps(
                            {
                                "metric": {
                                    "name": nested_name,
                                    "dataset": "orders",
                                }
                            }
                        ),
                    }
                ],
            }
        ],
    }
    grant = metric_grant.MetricGrant(
        surface="import",
        namespace="N",
        allowed=frozenset({"permitted_native_name"}),
        strict=True,
    )

    with pytest.raises(metric_grant.GrantRefusedError):
        authorize_write_targets(grant, _document_targets(ossie.keyed_documents(json.dumps(content))))


def test_a_nested_metric_id_alias_does_not_authorize_a_different_stored_name() -> None:
    metric_id = "01J00000000000000000000MET"
    content = {
        "version": ossie.VERSION,
        "name": "N",
        "datasets": [],
        "metrics": [
            {
                "name": "resolved_alias",
                "custom_extensions": [
                    {
                        "vendor_name": "COA",
                        "data": json.dumps(
                            {
                                "metric": {
                                    "metricId": metric_id,
                                    "name": "undeclared_stored_name",
                                    "dataset": "orders",
                                }
                            }
                        ),
                    }
                ],
            }
        ],
    }
    grant = metric_grant.MetricGrant(
        surface="import",
        namespace="N",
        allowed=frozenset({metric_id, "resolved_alias"}),
        strict=True,
        name_aliases=frozenset({"resolved_alias"}),
        target_names={f"metric:{metric_id}": "resolved_alias"},
    )

    with pytest.raises(metric_grant.GrantRefusedError):
        authorize_write_targets(grant, _document_targets(ossie.keyed_documents(json.dumps(content))))


def test_a_metric_id_alias_does_not_authorize_a_segment_with_that_name() -> None:
    segment_id = "01J00000000000000000000SEG"
    content = {
        "version": ossie.VERSION,
        "name": "N",
        "datasets": [],
        "metrics": [],
        "custom_extensions": [
            {
                "vendor_name": "COA",
                "data": json.dumps(
                    {
                        "formatVersion": 1,
                        "segments": [
                            {
                                "segmentId": segment_id,
                                "name": "resolved_metric_alias",
                                "scope": {"dataset": "orders"},
                                "body": {"sql": {"predicate": "status = 'active'"}},
                            }
                        ],
                    }
                ),
            }
        ],
    }
    grant = metric_grant.MetricGrant(
        surface="import",
        namespace="N",
        allowed=frozenset({"metric-id", "resolved_metric_alias"}),
        strict=True,
        name_aliases=frozenset({"resolved_metric_alias"}),
        target_names={"metric:metric-id": "resolved_metric_alias"},
    )

    with pytest.raises(metric_grant.GrantRefusedError):
        authorize_write_targets(grant, _document_targets(ossie.keyed_documents(json.dumps(content))))


def test_field_segment_authorizes_the_outer_name_that_is_stored() -> None:
    segment_id = "01J00000000000000000000FLD"
    content = {
        "version": ossie.VERSION,
        "name": "N",
        "datasets": [
            {
                "name": "orders",
                "fields": [
                    {
                        "name": "is_active",
                        "expression": {"dialects": [{"dialect": "ANSI_SQL", "expression": "status = 'active'"}]},
                        "custom_extensions": [
                            {
                                "vendor_name": "COA",
                                "data": json.dumps({"segment": {"segmentId": segment_id}}),
                            }
                        ],
                    }
                ],
            }
        ],
        "metrics": [],
    }
    targets = _document_targets(ossie.keyed_documents(json.dumps(content)))
    assert [(target.kind, target.name, target.object_id) for target in targets] == [
        ("segment", "is_active", segment_id)
    ]


def test_a_refused_nested_target_never_constructs_an_import_attempt(monkeypatch: pytest.MonkeyPatch) -> None:
    content = {
        "version": ossie.VERSION,
        "name": "N",
        "datasets": [],
        "metrics": [
            {
                "name": "permitted_outer_name",
                "custom_extensions": [
                    {
                        "vendor_name": "COA",
                        "data": json.dumps({"metric": {"name": "restricted_stored_name", "dataset": "orders"}}),
                    }
                ],
            }
        ],
    }
    grant = metric_grant.MetricGrant(
        surface="import",
        namespace="N",
        allowed=frozenset({"permitted_outer_name"}),
        strict=True,
    )
    constructed = False

    class _UnexpectedAttempt:
        def __init__(self, *args, **kwargs) -> None:
            nonlocal constructed
            constructed = True
            raise AssertionError("an import attempt must not be constructed after grant refusal")

    monkeypatch.setattr(model_admission, "ImportAttempt", _UnexpectedAttempt)
    with pytest.raises(metric_grant.GrantRefusedError):
        model_admission._interchange(
            "N",
            grant,
            "principal",
            json.dumps(content),
            {},
            model_admission.MetricDocumentFormat.OSSIE,
            False,
        )
    assert constructed is False
