# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""A refusal a caller reads names the problem, never the raw exception text of a stored record it could not read."""

from __future__ import annotations

import json
from unittest.mock import patch

import pytest
from coa_common.governed_model.catalog import Catalog
from coa_common.governed_model.refusals import CORRUPT_RECORD, ModelError
from coa_metrics import ossie, readable_catalog
from coa_metrics.api import interchange

from .governed_fixtures import NS as NS_MIXED
from .governed_fixtures import _mixed_catalog as _mixed

pytestmark = pytest.mark.unit

NS = "N1"


@pytest.mark.parametrize(
    "raw",
    [
        json.dumps({"formatVersion": 1, "kind": "dataset", "revision": 1, "document": {"name": "staff", "fields": 5}}),
        '{"formatVersion": 1, "kind": "dataset", "revision": 1, "document": {"name": "staff"',
    ],
    ids=["undecodable-document", "unparsable-envelope"],
)
def test_a_corrupt_stored_record_is_refused_without_its_exception_text(raw: str) -> None:
    catalog = Catalog()
    catalog.load_raw(NS, "dataset", "staff", raw)
    with pytest.raises(ModelError) as raised:
        catalog.get_dataset(NS, "staff")
    assert raised.value.code == CORRUPT_RECORD and ":" in raised.value.message  # the store's message carries detail
    shown = readable_catalog.redacted(raised.value, readable_catalog.Outside())
    assert shown == {
        "code": CORRUPT_RECORD,
        "message": "A stored object this change reads is unreadable; ask an operator to repair it, then retry.",
    }


DECODER_TEXT = "stored dataset 'sales_orders' does not decode: 'NoneType' object has no attribute 'get'"


def test_an_ossie_export_loss_for_an_undecodable_record_carries_no_decoder_text(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def undecodable(catalog: Catalog, namespace: str, key: str) -> None:
        raise ModelError(CORRUPT_RECORD, DECODER_TEXT)

    monkeypatch.setitem(ossie._CHECKED_READS, "dataset", undecodable)
    _, report = ossie.export_ossie(_mixed(), NS_MIXED, name="n")
    unreadable = [loss for loss in report["losses"] if loss["reason"] == "unreadable_record"]
    assert unreadable and all("does not decode" not in loss["message"] for loss in unreadable), report["losses"]


def test_an_export_refused_for_an_undecodable_record_carries_no_decoder_text() -> None:
    status, body = interchange._refusal(ModelError(CORRUPT_RECORD, DECODER_TEXT))
    assert (status, body) == (400, {"code": CORRUPT_RECORD, "message": readable_catalog.CORRUPT_RECORD_MESSAGE})


@pytest.mark.parametrize("error", [ValueError, TypeError, KeyError, AttributeError, RecursionError])
def test_an_unreadable_import_document_is_refused_without_the_exception_text(error: type[Exception]) -> None:
    def resolver(namespace: str, text: str) -> str:
        raise error(DECODER_TEXT)

    with patch.object(interchange, "logger") as logger, pytest.raises(interchange._Refused) as raised:
        interchange._resolved(resolver, NS, "document")
    assert raised.value.answer == (400, {"code": "invalid_shape", "message": "the document is unreadable"})
    logger.warning.assert_called_once_with("interchange_document_unreadable", namespace=NS, error=error.__name__)
