# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Test helpers shared by the packages' unit tests.

Imported only from tests; ``moto`` is a development dependency and is never
available (or needed) in a deployed Lambda.
"""

from __future__ import annotations

import json
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

import boto3
from moto import mock_aws

from coa_common.idempotency import reset_store_cache

DEFAULT_IDEMPOTENCY_TABLE = "test-idempotency"


@contextmanager
def mock_idempotency_table(table_name: str = DEFAULT_IDEMPOTENCY_TABLE, region: str = "us-east-1") -> Iterator[Any]:
    """Yield a moto-backed idempotency table (boto3 ``Table`` resource).

    The caller sets ``IDEMPOTENCY_TABLE`` (to ``table_name``) and fake AWS
    credentials, e.g. with ``monkeypatch.setenv``. The cached stores are reset
    on entry and exit so no store bound to a previous mock leaks between tests.
    """
    reset_store_cache()
    try:
        with mock_aws():
            table = boto3.resource("dynamodb", region_name=region).create_table(
                TableName=table_name,
                KeySchema=[{"AttributeName": "PK", "KeyType": "HASH"}],
                AttributeDefinitions=[{"AttributeName": "PK", "AttributeType": "S"}],
                BillingMode="PAY_PER_REQUEST",
            )
            yield table
    finally:
        reset_store_cache()


def dumps_records(value: Any, *, ensure_ascii: bool = True, width: int = 120) -> str:
    """JSON text with each record on one line: what the fixture regenerators write.

    A value that fits ``width`` stays on one line; a longer container puts one member per line, and an array of
    containers prints each member whole on its own line.
    """

    def one_line(x: Any) -> str:
        return json.dumps(x, ensure_ascii=ensure_ascii, separators=(", ", ": "))

    def emit(x: Any, depth: int, prefix: int = 0) -> str:
        flat = one_line(x)
        if not isinstance(x, dict | list) or not x or 2 * depth + prefix + len(flat) <= width:
            return flat
        pad = "  " * (depth + 1)
        if isinstance(x, list):
            records = all(isinstance(y, dict | list) for y in x)
            members = [pad + (one_line(y) if records else emit(y, depth + 1)) for y in x]
            return "[\n" + ",\n".join(members) + "\n" + "  " * depth + "]"
        members = []
        for key, item in x.items():
            name = json.dumps(key, ensure_ascii=ensure_ascii)
            members.append(f"{pad}{name}: " + emit(item, depth + 1, len(name) + 2))
        return "{\n" + ",\n".join(members) + "\n" + "  " * depth + "}"

    return emit(value, 0) + "\n"
