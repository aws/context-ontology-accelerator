# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Restored legacy plans and production job paths enforce current grants before each target."""

from __future__ import annotations

import json
from unittest.mock import Mock

import pytest
from coa_common import metric_grant_read
from coa_metrics import metric_grant
from coa_metrics.api import import_worker
from coa_metrics.api.import_job_store import MetricDisposition, OffsetPlan, OffsetPlanEntry
from coa_metrics.api.import_plan_payload import OffsetPlanPayload, PlannedMetric
from coa_metrics.osi_parser import OsiDocument, OsiMetric

from .test_import_replay_v2 import _definition, _payload

pytestmark = [pytest.mark.unit, pytest.mark.real_metric_grants, pytest.mark.usefixtures("job_role_policies")]
OWNER = {"sub": "owner"}
NS = "ns-1"


def _items(names: list[str]) -> list[dict]:
    return [{"resourceId": NS, "role": "data-steward", "principalKey": "User::owner", "allowedMetrics": names}]


def _grant_reads(monkeypatch: pytest.MonkeyPatch, *answers: object) -> Mock:
    reads = Mock(side_effect=answers)
    monkeypatch.setattr(metric_grant_read, "caller_grants", reads)
    return reads


def _converge(monkeypatch: pytest.MonkeyPatch) -> Mock:
    converge = Mock(return_value=True)
    monkeypatch.setattr(import_worker, "_converge", converge)
    monkeypatch.setattr(import_worker, "_writer", Mock())
    return converge


def _created_plan() -> OffsetPlanPayload:
    return OffsetPlanPayload(
        offset=0,
        entries=tuple(
            PlannedMetric(source_index=i, name=name, disposition=MetricDisposition.CREATE, definition=_definition(name))
            for i, name in enumerate(("revenue", "cost"))
        ),
    )


@pytest.mark.parametrize("denied_disposition", [MetricDisposition.CREATE, MetricDisposition.ERROR])
def test_legacy_rebuild_refuses_ungranted_names_before_definition_or_disposition_shortcut(
    denied_disposition: MetricDisposition,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    plan = OffsetPlan(
        offset=50,
        entries=(
            OffsetPlanEntry("revenue", MetricDisposition.ERROR, error="revenue: invalid definition"),
            OffsetPlanEntry(
                "cost",
                denied_disposition,
                error="cost: private old diagnostic" if denied_disposition == MetricDisposition.ERROR else None,
            ),
        ),
    )
    neptune = Mock()
    decode = Mock(side_effect=AssertionError("denied entry reached definition lookup"))
    monkeypatch.setattr(import_worker, "_osi_metric_to_definition", decode)
    rebuilt = import_worker._rebuild_legacy_plan(
        NS,
        plan,
        [OsiMetric("revenue", "", []), OsiMetric("cost", "", [])],
        OsiDocument(),
        neptune,
        metric_grant.MetricGrant("ImportOsi", NS, frozenset({"revenue"}), True),
    )
    assert rebuilt.entries[0].error == "revenue: invalid definition"
    assert rebuilt.entries[1].disposition == MetricDisposition.ERROR
    assert rebuilt.entries[1].error == "cost: Access denied"
    decode.assert_not_called()
    assert neptune.mock_calls == []


def test_apply_job_path_stops_later_entries_after_the_current_grant_is_revoked(monkeypatch: pytest.MonkeyPatch) -> None:
    reads = _grant_reads(monkeypatch, _items(["created", "updated", "invalid"]), _items([]), _items([]))
    converge = _converge(monkeypatch)
    result = import_worker._apply_offset_plan(NS, _payload(), Mock(), job_id="job", job={"grantCaller": OWNER})
    assert result == (1, 0, ["updated: Access denied", "invalid: Access denied"], [])
    assert converge.call_count == 1
    assert converge.call_args.args[1].name == "created"
    assert reads.call_count == 3


def test_apply_job_path_read_failure_after_one_write_remains_a_retryable_refusal(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _grant_reads(monkeypatch, _items(["created", "updated", "invalid"]), metric_grant_read.GrantReadError("private"))
    converge = _converge(monkeypatch)
    with pytest.raises(metric_grant.GrantRefusedError) as refused:
        import_worker._apply_offset_plan(NS, _payload(), Mock(), job_id="job", job={"grantCaller": OWNER})
    assert refused.value.response["statusCode"] == 503
    assert "private" not in refused.value.response["body"]
    assert converge.call_count == 1


def test_cleanup_job_path_does_not_release_a_token_after_its_name_is_revoked(monkeypatch: pytest.MonkeyPatch) -> None:
    _grant_reads(monkeypatch, _items(["revenue", "cost"]), _items([]))
    plan, neptune = _created_plan(), Mock()
    import_worker._release_created(NS, plan, "job", neptune, accounted=True, job={"grantCaller": OWNER})
    neptune.release_token.assert_called_once()
    assert neptune.release_token.call_args.args[:2] == (NS, "revenue")


def test_unreadable_cleanup_grant_leaves_the_token_and_continues_best_effort(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _grant_reads(monkeypatch, metric_grant_read.GrantReadError("private backend failure"), _items(["cost"]))
    plan, neptune = _created_plan(), Mock()
    import_worker._release_created(NS, plan, "job", neptune, accounted=True, job={"grantCaller": OWNER})
    logs = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    neptune.release_token.assert_called_once()
    assert neptune.release_token.call_args.args[:2] == (NS, "cost")
    warning = next(line for line in logs if line["event"] == "import_token_authorization_failed")
    assert warning["error"] == "grant_read_failed"
    assert "private" not in str(logs) and "revenue" not in str(logs)
