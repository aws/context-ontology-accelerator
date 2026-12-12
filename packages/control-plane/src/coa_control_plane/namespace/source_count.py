# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Read a namespace item's ``sourceCount`` for an API response."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any


def namespace_source_count(namespace_item: Mapping[str, Any]) -> int:
    """Return the namespace's source counter as an ``int``.

    DynamoDB returns numbers as ``Decimal``, and the shared response serializer
    writes a ``Decimal`` as a string, so without this cast the API would send
    ``"3"`` where its model declares an Integer. A missing or null counter
    reads as 0, so one malformed row cannot fail a whole list response.
    """
    return int(namespace_item.get("sourceCount") or 0)
