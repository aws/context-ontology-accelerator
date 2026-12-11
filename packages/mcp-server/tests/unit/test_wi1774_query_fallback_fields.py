# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""The query tool passes serve's Tier-2 drop fields (#1774) through unchanged."""

from __future__ import annotations

import json

import pytest
from coa_mcp.contracts import normalize_query, successful_result

_DROP = {
    "fallback": True,
    "fallbackReason": "tier2_low_confidence",
    "droppedResult": {
        "tier": 2,
        "strategy": "nl_to_sql",
        "confidence": 0.15,
        "threshold": 0.3,
        "rowCount": 42,
        "truncated": False,
    },
}


@pytest.mark.unit
def test_query_result_carries_the_drop_fields_and_trace_message():
    message = (
        "Tier 2 (NL→SQL) found 42 rows, but its confidence (0.15) is below the 0.3 threshold, so they were not used."
    )
    serve_payload = {
        "result": {
            "tier": 3,
            "synthesizedAnswer": "From the documents.",
            "trace": [{"step": "t2.dropped", "status": "skipped", "message": message}],
            **_DROP,
        },
        "requestId": "r-1",
    }
    result = successful_result(normalize_query(serve_payload))
    structured = result.structuredContent["result"]["result"]
    text = json.loads(result.content[0].text)["result"]
    for name, value in _DROP.items():
        assert structured[name] == value
        assert text[name] == value
    assert structured["trace"][0]["message"] == message
