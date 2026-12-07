# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""A failed grant read is refused and counted on the grant-read-failure metric, as serve and metric-service count it.

The failure is ``MetricGrantReadFailed`` in ``COA/MetricService``, the metric the metric API's grant-read alarm
watches, so an MCP caller refused for an unreadable or throttled grant is counted, not only logged.
"""

from __future__ import annotations

import json
from unittest.mock import patch

import pytest
from botocore.exceptions import ClientError
from coa_mcp.auth.claims import CallerIdentity
from coa_mcp.auth.grant_resolver import GrantResolutionError, resolve_grant
from coa_serve.exceptions import GrantUnreadableError

pytestmark = pytest.mark.unit

_CALLER = CallerIdentity(
    user_id="alice", agent_id="test-agent", namespaces=["sales"], roles=["viewer"], raw_claims={}, email=""
)


def _emitted(capsys) -> list[dict]:
    emitted = [json.loads(line) for line in capsys.readouterr().out.splitlines() if line.startswith('{"_aws"')]
    return [m["_aws"]["CloudWatchMetrics"][0] for m in emitted]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "failure",
    [
        GrantUnreadableError("Unable to read the caller's grant on this namespace"),
        ClientError({"Error": {"Code": "ProvisionedThroughputExceededException", "Message": "Rate exceeded"}}, "Query"),
    ],
    ids=["unreadable grant", "throttled read"],
)
async def test_a_failed_grant_read_is_refused_and_counted(failure, capsys) -> None:
    with (
        patch("coa_serve.role_resolver.resolve_profile", side_effect=failure),
        pytest.raises(GrantResolutionError, match="Failed to resolve grant") as refused,
    ):
        await resolve_grant(_CALLER, "sales", cedar_action="query")
    assert refused.value.status_code == 503
    assert "503" in str(refused.value) and "retry" in str(refused.value)
    assert "Rate exceeded" not in str(refused.value) and "alice" not in str(refused.value)
    [entry] = _emitted(capsys)
    # The alarm reads the metric with no dimensions; a line that declares only dimensioned sets never reaches it.
    assert (entry["Namespace"], entry["Metrics"]) == (
        "COA/MetricService",
        [{"Name": "MetricGrantReadFailed", "Unit": "Count"}],
    )
    assert [] in entry["Dimensions"]


@pytest.mark.asyncio
async def test_a_namespace_outside_the_token_is_refused_without_counting_a_read_failure(capsys) -> None:
    with pytest.raises(GrantResolutionError, match="does not have access to namespace 'hr'"):
        await resolve_grant(_CALLER, "hr", cedar_action="query")
    assert _emitted(capsys) == []


@pytest.mark.asyncio
async def test_a_resolver_that_cannot_be_imported_is_not_counted_as_a_read_failure(capsys) -> None:
    with (
        patch.dict("sys.modules", {"coa_serve.role_resolver": None}),
        pytest.raises(GrantResolutionError, match="Failed to resolve grant") as refused,
    ):
        await resolve_grant(_CALLER, "sales", cedar_action="query")
    assert refused.value.status_code == 503
    assert _emitted(capsys) == []
