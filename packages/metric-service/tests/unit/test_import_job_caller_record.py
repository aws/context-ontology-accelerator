# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""New jobs persist identity needed for current-grant checks, without tokens or client caller fields."""

from unittest.mock import Mock

import pytest
from coa_metrics.api import import_job_store

pytestmark = pytest.mark.unit


def test_new_job_records_only_trusted_identity_fields(monkeypatch: pytest.MonkeyPatch) -> None:
    table = Mock()
    monkeypatch.setattr(import_job_store, "_get_table", lambda: table)
    context = {
        "sub": "caller",
        "email": "caller@example.com",
        "groups": "legal,hold",
        "groupsJson": '["legal,hold"]',
        "bearerToken": "private-token",
        "globalRoles": "forged-role",
    }
    job = import_job_store.create_job(
        "NS",
        "NS/imports/job.yaml",
        1,
        metric_grant={"allowedMetrics": ["revenue"], "strict": True},
        caller_context=context,
    )
    assert job["grantCaller"] == {
        "sub": "caller",
        "email": "caller@example.com",
        "groups": "legal,hold",
        "groupsJson": '["legal,hold"]',
    }
    assert "private-token" not in str(table.put_item.call_args)


def test_job_writer_requires_an_explicit_caller_context(monkeypatch: pytest.MonkeyPatch) -> None:
    table = Mock()
    monkeypatch.setattr(import_job_store, "_get_table", lambda: table)
    with pytest.raises(TypeError):
        import_job_store.create_job(
            "NS", "NS/imports/job.yaml", 1, metric_grant={"allowedMetrics": None, "strict": True}
        )
    table.put_item.assert_not_called()
