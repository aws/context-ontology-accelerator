# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""An import refusal names the problem and where it is, never the parser's exception text or the rest of the file.

A refusal may quote the start of the value it refuses (at most 60 characters), so each planted value hides its
secret, an ARN, past that point. The body the API answers with (``interchange._refusal``) is checked as well.
"""

from __future__ import annotations

import json
from typing import Any

import pytest
from coa_common.governed_model.refusals import ModelError
from coa_metrics import coa_native, ossie
from coa_metrics.api import interchange
from coa_metrics.osi_parser import parse_osi_yaml

from .hostile_import_files import NATIVE_HEAD, NS, OSI_HEAD, metric_payload, native_doc, ossie_with, target

pytestmark = pytest.mark.unit

SECRET = "TAILSECRET-arn:aws:iam::123456789012:role/Hidden"
LONG = "v" * 100 + SECRET
INTERNALS = (
    SECRET,
    "TAILSECRET",
    "arn:aws",
    "123456789012",
    "Traceback",
    'File "',
    ".py",
    "Error:",
    "Error(",
    "KeyError",
    "TypeError",
    "AttributeError",
    "ValueError",
    "RecursionError",
    "object has no attribute",
    "not subscriptable",
    "indices must be",
    "set_int_max_str_digits",
    "maximum recursion depth",
    "<unicode string>",
    "integer string conversion",
)


def _leaks(message: str) -> list[str]:
    return [marker for marker in INTERNALS if marker in message]


def _osi_messages(text: str) -> list[str]:
    result = parse_osi_yaml(text)
    assert not result.success
    return [e.message for e in result.errors]


@pytest.mark.parametrize(
    "text",
    [
        pytest.param(f"osi_spec_version: '{LONG}'\nmetrics: []\n", id="long-version"),
        pytest.param(f"osi_spec_version: ['{LONG}']\nmetrics: []\n", id="version-as-list"),
        pytest.param("a: *alias_TAILSECRET\n", id="undefined-alias-name"),
        pytest.param("a: !tag_TAILSECRET x\n", id="unknown-tag-name"),
        pytest.param("a: !tag'TAILSECRET x\n", id="tag-name-with-quote"),
        pytest.param("a: !!python/name:TAILSECRET x\n", id="python-tag-name"),
        pytest.param("a: \x07 TAILSECRET\n", id="control-character"),
        pytest.param("a: 'TAILSECRET\n", id="unterminated-quote"),
        pytest.param("a: " + "[" * 20_000 + "]" * 20_000 + "\n", id="deep"),
        pytest.param("osi_spec_version: " + "9" * 10_000 + "\n", id="long-int"),
        pytest.param("? [TAILSECRET]\n: 1\n", id="list-key"),
        pytest.param(OSI_HEAD + "- {name: m, description: d, expression: {dialects: '" + LONG + "'}}\n", id="dialects"),
        pytest.param(OSI_HEAD + "- {name: m, description: d, custom_extensions: [{vendor_name: 5}]}\n", id="vendor"),
    ],
)
def test_an_osi_refusal_carries_no_parser_text_and_no_file_content(text: str) -> None:
    messages = _osi_messages(text)
    assert not [m for m in messages if _leaks(m)], messages


def _refused(read: Any, text: str) -> ModelError:
    with pytest.raises(ModelError) as raised:
        read(text, target(), NS, "importer")
    return raised.value


def _shown(err: ModelError) -> str:
    """The refusal as the caller reads it: the API body and the error's own text."""
    status, body = interchange._refusal(err)
    assert status == 400
    return f"{json.dumps(body, ensure_ascii=False)} {err.message}"


@pytest.mark.parametrize(
    "text",
    [
        pytest.param(json.dumps({"version": LONG}), id="long-version"),
        pytest.param(json.dumps({"version": [LONG] * 50}), id="version-as-list"),
        pytest.param('{"version": "0.2.0", "name": TAILSECRET}', id="json-syntax"),
        pytest.param('{"version": ' + "9" * 5000 + "}", id="json-long-int"),
        pytest.param('{"a": ' + "[" * 100_000 + "]" * 100_000 + "}", id="json-deep"),
        pytest.param("version: !!python/object:TAILSECRET {}\n", id="yaml-tag"),
        pytest.param("a: 'TAILSECRET\n", id="yaml-unterminated-quote"),
        pytest.param(ossie_with(("datasets",), LONG), id="schema-type"),
        pytest.param(ossie_with(("datasets", 0, "fields"), {"f": LONG}), id="schema-type-of-object"),
        pytest.param(ossie_with(("datasets", 0, "k" * 100 + SECRET), 1), id="schema-unknown-member"),
        pytest.param(ossie_with(("datasets", 0, "name"), LONG), id="schema-pattern"),
        pytest.param(metric_payload("{TAILSECRET"), id="payload-syntax"),
        pytest.param(metric_payload('{"metric": ' + "9" * 5000 + "}"), id="payload-long-int"),
        pytest.param(metric_payload("[" * 100_000 + "]" * 100_000), id="payload-deep"),
        pytest.param(metric_payload(json.dumps({"metric": LONG})), id="payload-metric-as-text"),
        pytest.param(metric_payload(json.dumps({"metric": {"metricId": [LONG]}})), id="payload-id-as-list"),
        pytest.param(
            metric_payload(json.dumps({**{f"k{i}": 1 for i in range(10)}, "z" + SECRET: 1})), id="payload-members"
        ),
        pytest.param(metric_payload(json.dumps({"metric": {"sqlStatement": [LONG]}})), id="payload-statement-as-list"),
    ],
)
def test_an_ossie_refusal_carries_no_parser_text_and_no_file_content(text: str) -> None:
    shown = _shown(_refused(ossie.import_ossie, text))
    assert not _leaks(shown), shown


@pytest.mark.parametrize(
    "text",
    [
        pytest.param(json.dumps({**NATIVE_HEAD, "format": LONG}), id="long-format"),
        pytest.param(json.dumps({**NATIVE_HEAD, "schema": [LONG]}), id="schema-as-list"),
        pytest.param(native_doc(**{f"k{i}": 1 for i in range(10)}, **{"z" + SECRET: 1}), id="many-unknown-members"),
        pytest.param(native_doc(**{"k" * 100 + SECRET: 1}), id="long-unknown-member"),
        pytest.param(native_doc(documents=[{"kind": "TAILSECRET", "key": "k", "document": {}}]), id="unknown-kind"),
        pytest.param(native_doc(documents=[[LONG]]), id="item-as-list"),
        pytest.param(native_doc(documents=[{"kind": "dataset", "document": {}}]), id="item-without-key"),
        pytest.param(native_doc(documents=[{"kind": "dataset", "key": "k", "document": LONG}]), id="document-as-text"),
        pytest.param(native_doc(documents=[{"kind": "dataset", "key": LONG, "document": {}}]), id="long-key"),
        pytest.param('{"format": TAILSECRET}', id="json-syntax"),
    ],
)
def test_a_coa_native_refusal_carries_no_parser_text_and_no_file_content(text: str) -> None:
    shown = _shown(_refused(coa_native.import_coa_native, text))
    assert not _leaks(shown), shown
