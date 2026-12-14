# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Full SPARQL is logged at DEBUG only (LOG_LEVEL=DEBUG); INFO keeps the preview."""

from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

pytestmark = pytest.mark.unit

LONG_SPARQL = 'SELECT ?s WHERE { ?s ?p "' + "x" * 900 + '" }'


def test_neptune_logs_the_exact_statement_at_debug():
    from coa_serve.clients import neptune as nmod

    client = nmod.NeptuneGraphClient(endpoint="db.example.com", region="us-east-1")
    resp = MagicMock(is_success=True)
    resp.json.return_value = {"results": {"bindings": []}}
    http = MagicMock()
    http.post = AsyncMock(return_value=resp)

    with (
        patch.object(client, "_get_http", AsyncMock(return_value=http)),
        patch.object(client, "_sign_request", AsyncMock(return_value={})),
        patch.object(nmod, "logger") as log,
    ):
        asyncio.run(client._sparql_post(LONG_SPARQL))

    calls = [c for c in log.debug.call_args_list if c.args and c.args[0] == "neptune_sparql_query"]
    assert len(calls) == 1
    assert calls[0].kwargs["sparql"] == LONG_SPARQL  # untruncated
    assert calls[0].kwargs["sparql_length"] == len(LONG_SPARQL)
    # Never at INFO or above.
    for level in (log.info, log.warning, log.error):
        assert all(c.kwargs.get("sparql") != LONG_SPARQL for c in level.call_args_list)
