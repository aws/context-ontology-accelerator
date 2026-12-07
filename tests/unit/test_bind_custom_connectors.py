# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Unit tests for scripts/bind_custom_connectors.py.

The migration sets ``queryable: false`` on existing CUSTOM_CONNECTOR rows whose
connector is not bound to the row's namespace. Its logic is exercised here with a
fake sources table (a DynamoDB-client double) and a fake Lambda tag reader, so no
AWS is touched. The binding rule itself is covered in the sources package's
test_connector_binding.py; here we pin the row selection, the idempotent write,
and the dry-run default.
"""

from __future__ import annotations

import importlib.util
import json
import os
import sys
from pathlib import Path
from types import ModuleType

import pytest
from botocore.exceptions import ClientError

pytestmark = pytest.mark.unit

_REPO_ROOT = Path(__file__).resolve().parents[2]
_SCRIPT = _REPO_ROOT / "scripts" / "bind_custom_connectors.py"


def _load() -> ModuleType:
    spec = importlib.util.spec_from_file_location("bind_custom_connectors", _SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules["bind_custom_connectors"] = module
    spec.loader.exec_module(module)
    return module


_mod = _load()

from coa_common.constants import namespace_tag_key  # noqa: E402

_TAG = namespace_tag_key()
_PREFIX = _TAG.split(":")[0]
# A table whose first segment is this deployment's prefix, so the script derives the
# right tag key from it (the footgun the derivation closes).
_TABLE = f"{_PREFIX}-dev-sources"
_NS = "550e8400-e29b-41d4-a716-446655440000"
_OTHER_NS = "660e8400-e29b-41d4-a716-446655440001"
_ARN = "arn:aws:lambda:us-east-1:111122223333:function:acme"


@pytest.fixture(autouse=True)
def _restore_tag_prefix():
    """main() sets RESOURCE_TAG_PREFIX in os.environ; restore it so tests do not leak."""
    saved = os.environ.get("RESOURCE_TAG_PREFIX")
    yield
    if saved is None:
        os.environ.pop("RESOURCE_TAG_PREFIX", None)
    else:
        os.environ["RESOURCE_TAG_PREFIX"] = saved


def _raw(ns, source_id, *, arn=_ARN, queryable=True, sub_type="CUSTOM_CONNECTOR", name="c"):
    return {
        "PK": {"S": f"NS#{ns}"},
        "SK": {"S": f"SRC#{source_id}"},
        "namespaceId": {"S": ns},
        "sourceId": {"S": source_id},
        "name": {"S": name},
        "sourceSubType": {"S": sub_type},
        "configuration": {"S": json.dumps({"connectorFunctionArn": arn, "databaseName": "db"})},
        "queryable": {"BOOL": queryable},
    }


class FakeDDB:
    """A DynamoDB-client double covering only what the script calls."""

    def __init__(self, items, *, fail_update=False):
        self._items = items
        self.updates: list[dict] = []
        self._fail_update = fail_update

    def get_paginator(self, name):
        assert name == "scan"
        items = self._items

        class _P:
            def paginate(self, **_kwargs):
                # Two pages, to prove pagination is consumed.
                return iter([{"Items": items[:1]}, {"Items": items[1:]}])

        return _P()

    def update_item(self, **kwargs):
        if self._fail_update:
            raise ClientError({"Error": {"Code": "ThrottlingException"}}, "UpdateItem")
        self.updates.append(kwargs)


def _tags(monkeypatch, mapping):
    """Fake the Lambda tag reader. ``mapping`` is arn -> tags dict, or an Exception to raise."""

    def _list(function_arn, region):
        value = mapping.get(function_arn)
        if isinstance(value, Exception):
            raise value
        return value or {}

    # The binding helper looks the reader up on its own module global, so patch there.
    import coa_sources.database.connector_binding as cb

    monkeypatch.setattr(cb, "list_function_tags", _list)


def test_unbound_queryable_row_is_marked_to_disable_and_written(monkeypatch):
    _tags(monkeypatch, {_ARN: {_TAG: _OTHER_NS}})  # bound to a different namespace
    ddb = FakeDDB([_raw(_NS, "s1")])
    rows = list(_mod._iter_custom_connector_sources(ddb, "t"))
    _mod._classify(rows)
    assert [r.status for r in rows] == ["to-disable"]

    disabled, failed = _mod._apply(ddb, "t", rows)
    assert (disabled, failed) == (1, 0)
    assert len(ddb.updates) == 1
    upd = ddb.updates[0]
    assert upd["Key"] == {"PK": {"S": f"NS#{_NS}"}, "SK": {"S": "SRC#s1"}}
    # queryable:false AND status:SCAN_FAILED, so tagging + re-scan can restore it.
    assert upd["ExpressionAttributeValues"] == {":false": {"BOOL": False}, ":failed": {"S": "SCAN_FAILED"}}
    assert upd["ExpressionAttributeNames"] == {"#q": "queryable", "#s": "status"}
    assert rows[0].status == "disabled"


def test_bound_row_is_left_untouched(monkeypatch):
    _tags(monkeypatch, {_ARN: {_TAG: _NS}})
    ddb = FakeDDB([_raw(_NS, "s1")])
    rows = list(_mod._iter_custom_connector_sources(ddb, "t"))
    _mod._classify(rows)
    assert rows[0].status == "bound"
    _mod._apply(ddb, "t", rows)
    assert ddb.updates == []


def test_already_not_queryable_row_is_idempotent(monkeypatch):
    """An unbound row that is already not queryable needs no write — a second run
    over a migrated deployment changes nothing."""
    _tags(monkeypatch, {_ARN: {_TAG: _OTHER_NS}})
    ddb = FakeDDB([_raw(_NS, "s1", queryable=False)])
    rows = list(_mod._iter_custom_connector_sources(ddb, "t"))
    _mod._classify(rows)
    assert rows[0].status == "already-not-queryable"
    _mod._apply(ddb, "t", rows)
    assert ddb.updates == []


def test_unreadable_tag_is_unverifiable_and_not_disabled_by_default(monkeypatch):
    """A tag that cannot be read is NOT counted as unbound: an operator's own missing
    lambda:ListTags grant must not switch off correctly bound cross-account sources."""
    _tags(monkeypatch, {_ARN: ClientError({"Error": {"Code": "AccessDeniedException", "Message": "no"}}, "ListTags")})
    ddb = FakeDDB([_raw(_NS, "s1")])
    rows = list(_mod._iter_custom_connector_sources(ddb, "t"))
    _mod._classify(rows)
    assert rows[0].status == "unverifiable" and rows[0].reason == "unreadable"
    # The underlying error is surfaced in the report line, not dropped.
    assert "AccessDenied" in rows[0].detail or "no" in rows[0].detail

    # Default --apply leaves it alone.
    _mod._apply(ddb, "t", rows)
    assert ddb.updates == []

    # --disable-unverifiable opts in.
    _mod._apply(ddb, "t", rows, disable_statuses=("to-disable", "unverifiable"))
    assert len(ddb.updates) == 1


def test_malformed_arn_is_unverifiable_not_disabled(monkeypatch):
    _tags(monkeypatch, {})
    ddb = FakeDDB([_raw(_NS, "s1", arn="not-an-arn")])
    rows = list(_mod._iter_custom_connector_sources(ddb, "t"))
    _mod._classify(rows)
    assert rows[0].status == "unverifiable" and rows[0].reason == "malformed-arn"
    _mod._apply(ddb, "t", rows)
    assert ddb.updates == []


def test_conditional_check_failure_is_not_counted_as_a_failure(monkeypatch):
    """A row deleted between the scan and the write is 'gone', not a failure, so the
    script still exits 0 for it."""
    _tags(monkeypatch, {_ARN: {_TAG: _OTHER_NS}})
    ddb = FakeDDB([_raw(_NS, "s1")])

    def _raise(**kwargs):
        raise ClientError({"Error": {"Code": "ConditionalCheckFailedException"}}, "UpdateItem")

    ddb.update_item = _raise  # type: ignore[assignment]
    rows = list(_mod._iter_custom_connector_sources(ddb, "t"))
    _mod._classify(rows)
    disabled, failed = _mod._apply(ddb, "t", rows)
    assert (disabled, failed) == (0, 0)
    assert rows[0].status == "gone"


def test_non_custom_connector_rows_are_ignored(monkeypatch):
    _tags(monkeypatch, {_ARN: {_TAG: _NS}})
    ddb = FakeDDB([_raw(_NS, "g1", sub_type="GLUE_DATABASE"), _raw(_NS, "j1", sub_type="JDBC_DATABASE")])
    rows = list(_mod._iter_custom_connector_sources(ddb, "t"))
    assert rows == []


def test_a_second_namespace_bound_only_to_the_first_is_disabled(monkeypatch):
    """The connector is tagged for the FIRST namespace only; a row in a second
    namespace pointing at it is unbound and gets disabled, while the first stays."""
    _tags(monkeypatch, {_ARN: {_TAG: _NS}})
    ddb = FakeDDB([_raw(_NS, "s1"), _raw(_OTHER_NS, "s2")])
    rows = list(_mod._iter_custom_connector_sources(ddb, "t"))
    _mod._classify(rows)
    by_ns = {r.namespace_id: r.status for r in rows}
    assert by_ns == {_NS: "bound", _OTHER_NS: "to-disable"}


def test_apply_write_failure_is_counted(monkeypatch):
    _tags(monkeypatch, {_ARN: {_TAG: _OTHER_NS}})
    ddb = FakeDDB([_raw(_NS, "s1")], fail_update=True)
    rows = list(_mod._iter_custom_connector_sources(ddb, "t"))
    _mod._classify(rows)
    disabled, failed = _mod._apply(ddb, "t", rows)
    assert (disabled, failed) == (0, 1)


def test_main_dry_run_makes_no_writes(monkeypatch):
    _tags(monkeypatch, {_ARN: {_TAG: _OTHER_NS}})
    ddb = FakeDDB([_raw(_NS, "s1")])
    monkeypatch.setattr(_mod.boto3, "client", lambda *a, **k: ddb)
    rc = _mod.main(["--table", _TABLE, "--region", "us-east-1"])
    assert rc == 0
    assert ddb.updates == []  # dry-run by default


def test_main_apply_writes_and_returns_zero(monkeypatch):
    _tags(monkeypatch, {_ARN: {_TAG: _OTHER_NS}})
    ddb = FakeDDB([_raw(_NS, "s1")])
    monkeypatch.setattr(_mod.boto3, "client", lambda *a, **k: ddb)
    rc = _mod.main(["--table", _TABLE, "--region", "us-east-1", "--apply"])
    assert rc == 0
    assert len(ddb.updates) == 1


def test_main_returns_one_when_a_write_fails(monkeypatch):
    _tags(monkeypatch, {_ARN: {_TAG: _OTHER_NS}})
    ddb = FakeDDB([_raw(_NS, "s1")], fail_update=True)
    monkeypatch.setattr(_mod.boto3, "client", lambda *a, **k: ddb)
    rc = _mod.main(["--table", _TABLE, "--region", "us-east-1", "--apply"])
    assert rc == 1


def test_tag_prefix_is_derived_from_the_table_name(monkeypatch):
    """A deployment with a non-default prefix: the key read must come from the table
    name, not the brand default, or every connector would be reported unbound."""
    from coa_common.constants import namespace_tag_key

    scl_key = namespace_tag_key("scl")
    # The connector IS bound under the scl key; a coa-default run would miss it.
    _tags(monkeypatch, {_ARN: {scl_key: _NS}})
    ddb = FakeDDB([_raw(_NS, "s1")])
    monkeypatch.setattr(_mod.boto3, "client", lambda *a, **k: ddb)
    rc = _mod.main(["--table", "scl-prod-sources", "--region", "us-east-1", "--apply"])
    assert rc == 0
    assert os.environ["RESOURCE_TAG_PREFIX"] == "scl"
    # Read under scl:namespace -> bound -> nothing disabled.
    assert ddb.updates == []
