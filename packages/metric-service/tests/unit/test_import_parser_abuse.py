# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""A hostile import file is refused quickly, in a short typed message, by the OSI, Ossie and COA-native parsers.

No case may raise anything but the parser's own refusal, take seconds, or grow its refusal with the file.
"""

from __future__ import annotations

import json
import time
from collections.abc import Callable
from typing import Any

import pytest
from coa_common.governed_model.refusals import ModelError
from coa_metrics import coa_native, ossie
from coa_metrics.osi_parser import ParseResult, parse_osi_yaml

from .hostile_import_files import NATIVE_HEAD, NS, OSI_HEAD, metric_payload, native_doc, ossie_doc, ossie_with, target

pytestmark = pytest.mark.unit

SECONDS = 5.0  # each refusal takes milliseconds; the bound is loose for a loaded CI runner
MESSAGE_CHARACTERS = 300
BIG = 200_000
ENTRIES = 20_000  # YAML entries: pure-Python parsing reads about 100,000 a second


def _parse_osi(text: str, seconds: float = SECONDS) -> ParseResult:
    started = time.perf_counter()
    result = parse_osi_yaml(text)
    assert time.perf_counter() - started < seconds
    return result


def _bounded(messages: list[str]) -> None:
    assert messages, "a refusal names its problem"
    assert len(messages) <= 51, messages[:3]  # an OSI parse names at most 50 errors, then counts the rest
    assert all(len(m) <= MESSAGE_CHARACTERS for m in messages), [m[: MESSAGE_CHARACTERS + 20] for m in messages]


def _check_import_refusal(read: Callable[..., Any], text: str) -> None:
    catalog = target()
    started = time.perf_counter()
    with pytest.raises(ModelError) as raised:
        read(text, catalog, NS, "importer")
    assert time.perf_counter() - started < SECONDS
    _bounded([raised.value.message])
    assert not catalog.record_keys(NS)


def _laughs(levels: int = 9) -> str:
    lines = ["l0: &l0 [lol, lol, lol, lol, lol, lol, lol, lol, lol, lol]"]
    lines += [f"l{i}: &l{i} [{', '.join([f'*l{i - 1}'] * 10)}]" for i in range(1, levels + 1)]
    return "\n".join(lines) + "\n"


def _merge_chain(levels: int = 40) -> str:
    lines = ["a0: &a0 {k: v}"]
    lines += [f"a{i}: &a{i} {{<<: [*a{i - 1}, *a{i - 1}]}}" for i in range(1, levels + 1)]
    return "\n".join(lines) + "\n"


OSI_METRIC = "- name: m\n  description: d\n  expression: {dialects: [{dialect: ANSI_SQL, expression: 'SUM(x)'}]}\n"


@pytest.mark.parametrize(
    "text",
    [
        pytest.param(_laughs(), id="billion-laughs"),
        pytest.param(_merge_chain(), id="merge-key-chain"),
        pytest.param("a: &a [x, *a]\n", id="self-referencing-alias"),
        pytest.param("a: " + "[" * 20_000 + "]" * 20_000 + "\n", id="deep-sequence"),
        pytest.param("a: " + "{b: " * 20_000 + "c" + "}" * 20_000 + "\n", id="deep-mapping"),
        pytest.param("osi_spec_version: " + "9" * 1_000_000 + "\n", id="million-digit-int"),
        pytest.param("? [a, b]\n: 1\n", id="list-as-mapping-key"),
        pytest.param("a: *undefined_alias\n", id="undefined-alias"),
        pytest.param("a: !!python/object/apply:os.system ['id']\n", id="python-tag"),
        pytest.param("a: \x07b\n", id="raw-control-character"),
        pytest.param("osi_spec_version: '" + "9" * BIG + "'\nmetrics: []\n", id="oversized-version"),
        pytest.param("osi_spec_version: [" + ", ".join(["v"] * ENTRIES) + "]\n", id="version-as-list"),
        pytest.param(OSI_HEAD + "  {name: m}\n", id="metrics-as-mapping"),
        pytest.param("osi_spec_version: '1.0'\ndatasets: {a: 1}\nmetrics: [x]\n", id="datasets-as-mapping"),
        pytest.param(OSI_HEAD + "- [name, m]\n", id="metric-as-list"),
        pytest.param(OSI_HEAD + "- 1\n" * ENTRIES, id="many-bad-metrics"),
        pytest.param(
            OSI_HEAD + "- name: m\n  description: d\n  expression: {dialects: '" + "x" * BIG + "'}\n",
            id="dialects-as-text",
        ),
        pytest.param(
            OSI_HEAD
            + "- name: m\n  description: d\n  expression: {dialects: {"
            + ", ".join(f"k{i}: 1" for i in range(5000))
            + "}}\n",
            id="dialects-as-mapping",
        ),
        pytest.param(OSI_HEAD + "- name: m\n  description: d\n  expression: [a, b]\n", id="expression-as-list"),
    ],
)
def test_a_hostile_osi_file_is_refused_quickly_and_briefly(text: str) -> None:
    result = _parse_osi(text)
    assert not result.success
    _bounded([f"{e.path}: {e.message}" for e in result.errors])


@pytest.mark.parametrize(
    "vendor",
    ["5", "null", "[COA]", "{a: COA}", "true"],
    ids=["number", "null", "list", "mapping", "boolean"],
)
def test_an_osi_vendor_name_that_is_not_text_is_another_vendor(vendor: str) -> None:
    text = OSI_HEAD + OSI_METRIC + f"  custom_extensions: [{{vendor_name: {vendor}, data: {{source_table: t}}}}]\n"
    result = _parse_osi(text)
    assert result.success, result.errors
    assert result.document is not None and result.document.metrics[0].custom_extensions is None


@pytest.mark.parametrize(
    "name",
    ['"../../etc/passwd"', '"a\\0b"', '"\\e[31mred"', '"line\\nbreak"', '"\\u202Eevil"', "'" + "n" * BIG + "'"],
    ids=["path-traversal", "nul", "ansi-escape", "newline", "bidi-override", "oversized"],
)
def test_an_odd_osi_metric_name_is_read_as_text_for_the_import_to_check(name: str) -> None:
    text = OSI_HEAD + OSI_METRIC.replace("name: m", f"name: {name}")
    result = _parse_osi(text)
    assert result.success, result.errors
    assert result.document is not None and isinstance(result.document.metrics[0].name, str)


def test_a_repeated_osi_key_is_named_in_one_short_warning() -> None:
    text = OSI_HEAD + OSI_METRIC.replace("  description: d\n", "  description: d\n  description: e\n")
    result = _parse_osi(text)
    assert result.success, result.errors
    _bounded([w.message for w in result.warnings])


def test_a_large_valid_osi_file_parses_in_seconds() -> None:
    metrics = "".join(OSI_METRIC.replace("name: m", f"name: m{i}") for i in range(3000))
    # A valid 3,000-metric file does real work (5.4 s on a GitHub runner); the bound only catches a pathological parse.
    result = _parse_osi(OSI_HEAD + metrics, seconds=30.0)
    assert result.success and result.document is not None and len(result.document.metrics) == 3000


def _foreign(dataset_name: str) -> str:
    """Another tool's file (no COA extension), whose first dataset is ``dataset_name``."""
    doc = ossie_doc()
    for owner in [doc, *doc["datasets"], *doc["metrics"], *(f for d in doc["datasets"] for f in d.get("fields", []))]:
        owner.pop("custom_extensions", None)
    doc["datasets"][0]["name"] = dataset_name
    return json.dumps(doc)


_NESTED = '{"a": ' * 1200 + "1" + "}" * 1200  # read by the JSON decoder, deeper than Python recursion goes


@pytest.mark.parametrize(
    "text",
    [
        pytest.param(_laughs().replace("l0:", "version: '0.2.0'\nl0:"), id="yaml-billion-laughs"),
        pytest.param("version: &v '0.2.0'\nname: *v\n", id="yaml-anchor"),
        pytest.param("version: !!python/object/apply:os.system ['id']\n", id="yaml-python-tag"),
        pytest.param("version: '0.2.0'\nversion: '0.2.0'\n", id="yaml-duplicate-key"),
        pytest.param('{"version": "0.2.0", "version": "0.2.0"}', id="json-duplicate-key"),
        pytest.param('{"a": ' + "[" * 100_000 + "]" * 100_000 + "}", id="json-deep"),
        pytest.param("a: " + "[" * 20_000 + "]" * 20_000 + "\n", id="yaml-deep"),
        pytest.param('{"version": ' + "9" * 5000 + "}", id="json-5000-digit-int"),
        pytest.param('{"version": 1e999999}', id="json-huge-exponent"),
        pytest.param("version: " + "9" * 1_000_000 + "\n", id="yaml-million-digit-int"),
        pytest.param("? [a]\n: 1\n", id="yaml-list-as-mapping-key"),
        pytest.param("[1, 2, 3]", id="list-document"),
        pytest.param(json.dumps({"version": ["v"] * BIG}), id="version-as-list"),
        pytest.param(json.dumps({"version": {"v": "x" * BIG}}), id="version-as-mapping"),
        pytest.param(json.dumps({"version": "9" * BIG}), id="oversized-version"),
        pytest.param(ossie_with(("datasets",), "x" * BIG), id="datasets-as-text"),
        pytest.param(ossie_with(("datasets", 0, "fields"), {"f": "x" * BIG}), id="fields-as-mapping"),
        pytest.param(ossie_with(("datasets", 0, "name"), ["n" * BIG]), id="name-as-list"),
        pytest.param(ossie_with(("datasets", 0, "n" * 10_000), 1), id="oversized-unknown-member"),
        pytest.param(ossie_with(("datasets", 0, "name"), "../../etc/passwd"), id="name-path-traversal"),
        pytest.param(ossie_with(("datasets", 0, "name"), "a\u0000\u001b[31mb"), id="name-control-characters"),
        pytest.param(metric_payload("{" * 10), id="payload-not-json"),
        pytest.param(metric_payload("[" * 100_000 + "]" * 100_000), id="payload-deep"),
        pytest.param(metric_payload('{"metric": ' + "9" * 5000 + "}"), id="payload-5000-digit-int"),
        pytest.param(metric_payload('{"metric": "x"}'), id="payload-metric-as-text"),
        pytest.param(metric_payload('{"metric": [["metricId", "01M7PE5R16FSSF1ZF62NVC3S3P"]]}'), id="payload-pairs"),
        pytest.param(metric_payload(json.dumps({"metric": {"metricId": ["i" * BIG]}})), id="payload-id-as-list"),
        pytest.param(metric_payload(json.dumps({f"k{i}": 1 for i in range(20_000)})), id="payload-unknown-members"),
        pytest.param('{"' + "k" * BIG + '": 1, "' + "k" * BIG + '": 2}', id="json-duplicate-long-key"),
        pytest.param(
            ossie_with(("custom_extensions", 0, "data"), json.dumps({"formatVersion": "v" * BIG})), id="model-version"
        ),
        pytest.param(_foreign("n" * 5000), id="foreign-dataset-long-name"),
        pytest.param(
            ossie_with(("custom_extensions", 0, "data"), '{"formatVersion": 1, "segments": [' + _NESTED + "]}"),
            id="payload-nested-past-the-recursion-limit",
        ),
    ],
)
def test_a_hostile_ossie_file_is_refused_quickly_and_briefly(text: str) -> None:
    _check_import_refusal(ossie.import_ossie, text)


@pytest.mark.parametrize(
    "text",
    [
        pytest.param("[1]", id="list-document"),
        pytest.param('"text"', id="text-document"),
        pytest.param(_laughs(), id="yaml-billion-laughs"),
        pytest.param('{"format": "a", "format": "b"}', id="json-duplicate-key"),
        pytest.param('{"a": ' + "[" * 100_000 + "]" * 100_000 + "}", id="json-deep"),
        pytest.param(json.dumps({**NATIVE_HEAD, "format": "f" * BIG}), id="oversized-format"),
        pytest.param(json.dumps({**NATIVE_HEAD, "format": ["f"] * BIG}), id="format-as-list"),
        pytest.param(json.dumps({**NATIVE_HEAD, "formatVersion": 10**4000}), id="huge-format-version"),
        pytest.param(native_doc(**{f"k{i}": 1 for i in range(20_000)}), id="many-unknown-members"),
        pytest.param(native_doc(**{"k" * BIG: 1}), id="oversized-unknown-member"),
        pytest.param(native_doc(documents={"a": 1}), id="documents-as-mapping"),
        pytest.param(native_doc(documents=[[1]]), id="item-as-list"),
        pytest.param(native_doc(documents=["x" * BIG]), id="item-as-text"),
        pytest.param(native_doc(documents=[{"key": "k", "document": {}}]), id="item-without-kind"),
        pytest.param(native_doc(documents=[{"kind": "k" * BIG, "key": "k", "document": {}}]), id="unknown-kind"),
        pytest.param(native_doc(documents=[{"kind": ["dataset"], "key": "k", "document": {}}]), id="kind-as-list"),
        pytest.param(native_doc(documents=[{"kind": "dataset", "key": "k", "document": [1]}]), id="document-as-list"),
        pytest.param(
            native_doc(documents=[{"kind": "dataset", "key": "k", "document": {"name": "../../x"}}]),
            id="name-path-traversal",
        ),
        pytest.param(native_doc(documents=[{"kind": "dataset", "key": ["k"], "document": {}}]), id="key-as-list"),
        pytest.param(native_doc(loss="x"), id="loss-as-text"),
        pytest.param(native_doc(carried="x" * BIG), id="carried-as-text"),
        pytest.param(native_doc(carried=[{"path": ["p"], "items": []}]), id="carried-path-as-list"),
        pytest.param(
            native_doc(documents=[{"kind": "entity", "key": "k" * 5000, "document": {}}] * 2), id="repeated-long-key"
        ),
    ],
)
def test_a_hostile_coa_native_file_is_refused_quickly_and_briefly(text: str) -> None:
    _check_import_refusal(coa_native.import_coa_native, text)


def test_source_listing_reads_a_hostile_ossie_file_without_raising() -> None:
    doc = ossie_doc()
    doc["custom_extensions"] = [
        {"vendor_name": "COA", "data": '{"sources": 5}'},
        {"vendor_name": "COA", "data": "[" * 100_000 + "]" * 100_000},
        {"vendor_name": "COA", "data": "{"},
    ]
    doc["metrics"][0]["custom_extensions"].append(
        {"vendor_name": "COA", "data": '{"fragmentMetric": "' + "[" * 100_000 + '"}'}
    )
    doc["datasets"][0]["custom_extensions"].append({"vendor_name": "COA", "data": '{"x": ' + _NESTED + "}"})
    assert ossie.model_sources(doc) == []
    assert ossie.referenced_source_ids(doc) == {"S1"}
    rewritten = ossie.rewrite_source_ids(doc, {"S1": "S9"})
    assert ossie.referenced_source_ids(rewritten) == {"S9"}


@pytest.mark.parametrize("documents", ["x", [1, "x", {"kind": "dataset", "document": [1]}]], ids=["text", "items"])
def test_source_rewriting_leaves_a_hostile_coa_native_documents_list_for_the_import_to_refuse(documents: Any) -> None:
    doc = {**NATIVE_HEAD, "documents": documents}
    assert coa_native.rewrite_source_ids(doc, {"S1": "S9"})["documents"] == documents
