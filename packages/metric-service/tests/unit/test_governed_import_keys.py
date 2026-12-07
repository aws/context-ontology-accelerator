# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""A governed object's key is letters, digits and underscores, on every import, as the delete routes require.

The store keeps each object's revisions under ``<key>:rev:<n>``. A key that is not a plain identifier, such as
``<another object's key>:rev:1``, would write onto that object's revision history, and a key the store can't
write (a space, a control character) would pass validation and then fail the import as a 503. Each is refused
400 ``schema_validation`` before anything is written, by ImportMetrics dry run and every import alike.
"""

from __future__ import annotations

import json
import re
from typing import Any
from unittest.mock import patch

import pytest
from coa_common.governed_model import catalog as catalog_module
from coa_metrics.governed_store import NeptuneEnvelopeStore

from .test_governed_model_import_route import AFFINITY, IMPORT_ROUTE, SOURCE, _import, _send
from .test_governed_store import neptune  # noqa: F401  (the local SPARQL engine fixture)

pytestmark = [pytest.mark.unit, pytest.mark.usefixtures("neptune")]

VALIDATE_ROUTE = "/namespaces/{namespaceId}/import-metrics?documentFormat=governed-documents&dryRun=true"
IMPORT_NATIVE = "/namespaces/{namespaceId}/import-metrics?documentFormat=coa-native"


def _a_segment(key: str) -> dict[str, Any]:
    """A new segment, valid but for its key: a copy of the demo's first segment under another name."""
    (first, *_) = [d for d in AFFINITY["documents"] if d["kind"] == "segment"]
    document = {**json.loads(json.dumps(first["document"])), "name": "copiedAffinity"}
    return {"kind": "segment", "key": key, "document": document}


def _victim() -> str:
    (first, *_) = [d for d in AFFINITY["documents"] if d["kind"] == "segment"]
    return str(first["key"])


def _stored() -> str:
    return repr(NeptuneEnvelopeStore(["N1"]).snapshot())


@pytest.mark.parametrize("suffix", [":rev:1", ":rev:2"])
def test_a_key_naming_another_object_s_revision_is_refused_and_writes_nothing(suffix: str) -> None:
    assert _import()[0] == 200
    before = _stored()
    status, body = _import(documents=[_a_segment(_victim() + suffix)])
    assert (status, body.get("code")) == (400, "schema_validation"), body
    assert _stored() == before


@pytest.mark.parametrize(
    "key",
    ["a b", "x\x01y", "x:rev:1", "a/b", "k" * 129, "k\u00e9y"],
    ids=["space", "control", "rev", "slash", "129-characters", "non-ascii"],
)
def test_a_key_the_store_can_t_hold_is_refused_by_validation_and_import_alike(key: str) -> None:
    assert _import()[0] == 200
    before = _stored()
    body = {"dataSourceId": SOURCE["sourceId"], "documents": [_a_segment(key)], "loss": []}
    validated = _send("POST", VALIDATE_ROUTE, "N1", body)
    imported = _send("POST", IMPORT_ROUTE, "N1", body)
    assert (validated[0], validated[1].get("valid"), validated[1].get("code")) == (200, False, "schema_validation"), (
        validated
    )
    assert (imported[0], imported[1].get("code")) == (400, "schema_validation"), imported
    assert "letters, digits and underscores" in imported[1]["message"], imported
    assert _stored() == before


def test_a_coa_native_document_keyed_as_another_object_s_revision_is_refused() -> None:
    assert _import()[0] == 200
    before = _stored()
    content = {
        "format": "coa-native-governed-model",
        "schema": "urn:coa:schema:governed-model:1",
        "formatVersion": 1,
        "name": "N1",
        "documents": [_a_segment(_victim() + ":rev:1")],
        "loss": [],
    }
    status, body = _send("POST", IMPORT_NATIVE, "N1", {"content": json.dumps(content)})
    assert (status, body.get("code")) == (400, "schema_validation"), body
    assert _stored() == before


def test_an_empty_key_still_imports_under_a_new_key() -> None:
    """Clients first: an empty key has always meant "mint one", and still does."""
    assert _import()[0] == 200
    status, body = _import(documents=[_a_segment("")])
    assert status == 200 and body["imported"] == 1, body


def test_a_key_of_128_characters_imports() -> None:
    """The limit is the delete routes' and Smithy's: 1-128 characters, so every imported object can be deleted."""
    assert _import()[0] == 200
    status, body = _import(documents=[_a_segment("k" * 128)])
    assert status == 200 and body["imported"] == 1, body


def _native(carried: list[dict[str, Any]]) -> dict[str, Any]:
    return {
        "format": "coa-native-governed-model",
        "schema": "urn:coa:schema:governed-model:1",
        "formatVersion": 1,
        "name": "N1",
        "documents": [],
        "loss": [],
        "carried": carried,
    }


@pytest.mark.parametrize(
    "path",
    ["metric:a b", "metric:x\x01y", "", "metric:victim:rev:2", "metric:x\ud800y"],
    ids=["space", "control", "empty", "revision-subject", "lone-surrogate"],
)
def test_a_carried_path_the_store_can_t_hold_is_refused_400_and_writes_nothing(path: str) -> None:
    """Checked when the import checks the file, as keys are, not when the store fails to write it (a 503)."""
    assert _import()[0] == 200
    before = _stored()
    items = [{"vendor_name": "ACME", "data": "{}"}]
    status, body = _send(
        "POST", IMPORT_NATIVE, "N1", {"content": json.dumps(_native([{"path": path, "items": items}]))}
    )
    assert (status, body.get("code")) == (400, "schema_validation"), body
    assert _stored() == before


def test_a_carried_path_with_a_hyphen_or_a_dot_still_imports() -> None:
    """Clients first: only what the store can't hold is refused."""
    assert _import()[0] == 200
    items = [{"vendor_name": "ACME", "data": "{}"}]
    carried = [{"path": "field:orders-2024.net_amount", "items": items}]
    status, body = _send("POST", IMPORT_NATIVE, "N1", {"content": json.dumps(_native(carried))})
    assert status == 200, body


def _stored_by_an_earlier_build(key: str) -> None:
    """A segment under ``key``, imported as an earlier build allowed (any length of letters, digits, underscores)."""
    with patch.object(catalog_module, "_KEY", re.compile(r"[A-Za-z0-9_]+")):
        assert _import(documents=[_a_segment(key)])[0] == 200


def test_a_long_key_an_earlier_build_stored_re_imports_unchanged_by_replace() -> None:
    """Clients first: the console's replace save, and a re-import of the namespace's own document, keep working."""
    long_key = "k" * 129
    assert _import()[0] == 200
    _stored_by_an_earlier_build(long_key)
    status, body = _import(documents=[_a_segment(long_key)], replace=True)
    assert status == 200 and body["imported"] == 1, body


def test_a_new_long_key_is_still_refused_beside_a_stored_one() -> None:
    assert _import()[0] == 200
    _stored_by_an_earlier_build("k" * 129)
    new = _a_segment("j" * 129)
    new["document"]["name"] = "anotherCopiedAffinity"
    status, body = _import(documents=[new])
    assert (status, body.get("code")) == (400, "schema_validation"), body
