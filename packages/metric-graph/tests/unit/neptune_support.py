# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""What a fake Neptune endpoint needs: Neptune reads its query hints and never matches them as data."""

from __future__ import annotations

import re

HINTS = "http://aws.amazon.com/neptune/vocab/v01/QueryHints#"
TIMEOUT_HINT = re.compile(rf" <{re.escape(HINTS)}Query> <{re.escape(HINTS)}queryTimeout> (\d+) \. ")
ORDER_HINT = re.compile(rf' <{re.escape(HINTS)}Query> <{re.escape(HINTS)}joinOrder> "Ordered" \. ')


def untimed(query: str) -> str:
    """The query as the firewall issued it, with the executor's timeout and optional order hint removed."""
    assert len(TIMEOUT_HINT.findall(query)) == 1, query
    assert len(ORDER_HINT.findall(query)) <= 1, query
    return ORDER_HINT.sub("", TIMEOUT_HINT.sub("", query, count=1), count=1)


def timeout_ms(query: str) -> int:
    """The server-side timeout the query carries."""
    found = TIMEOUT_HINT.search(query)
    assert found is not None, query
    return int(found.group(1))
