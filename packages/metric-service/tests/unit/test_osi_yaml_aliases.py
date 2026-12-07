# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Compatibility and resource bounds for YAML aliases in OSI imports."""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml
from coa_metrics import osi_parser

pytestmark = pytest.mark.unit


def _read(text: str) -> object:
    return osi_parser.load_yaml(text)[0]


def test_an_alias_is_the_object_its_anchor_names() -> None:
    loaded = _read("a: &shared {k: 1.5, items: [1, 2]}\nb: *shared\n")
    assert isinstance(loaded, dict)
    assert loaded["a"] is loaded["b"] and loaded["a"] == {"k": 1.5, "items": [1, 2]}


def test_nested_aliases_are_read_without_copying_each_use() -> None:
    """Nested aliases within the expansion budget retain shared object identity."""
    lines = ["l0: &l0 [x, x, x, x, x, x, x, x, x]"]
    lines += [f"l{i}: &l{i} [" + ", ".join([f"*l{i - 1}"] * 9) + "]" for i in range(1, 5)]
    loaded = _read("\n".join(lines))
    assert isinstance(loaded, dict)
    for i in range(1, 5):
        assert all(item is loaded[f"l{i - 1}"] for item in loaded[f"l{i}"]), i


def test_a_fragment_body_s_numbers_stay_exact() -> None:
    loaded = _read("fragment: {parameters: [{name: n, maximum: 0.1}]}\nother: 0.1\n")
    assert isinstance(loaded, dict)
    assert str(loaded["fragment"]["parameters"][0]["maximum"]) == "0.1" and isinstance(loaded["other"], float)


def _nested_aliases(depth: int) -> str:
    """A metric whose description is ``depth`` levels of nine aliases each: about 9**depth values written out."""
    anchors = ["l0: &l0 [x, x, x, x, x, x, x, x, x]"]
    anchors += [f"l{i}: &l{i} [" + ", ".join([f"*l{i - 1}"] * 9) + "]" for i in range(1, depth + 1)]
    lines = ['osi_spec_version: "1.0"', "anchors:", *(f"  {a}" for a in anchors), "metrics:", "  - name: bomb"]
    lines += [f"    description: *l{depth}", "    expression:", "      dialects:", "        - dialect: ANSI_SQL"]
    lines += ['          expression: "SELECT COUNT(*) FROM public.orders"']
    return "\n".join(lines) + "\n"


def test_a_file_whose_aliases_expand_past_the_bound_is_refused_as_invalid_yaml() -> None:
    result = osi_parser.parse_osi_yaml(_nested_aliases(8))  # 9**8, about 43 million values
    assert result.document is None and result.errors, result
    assert result.errors[0].message.startswith("Invalid YAML: "), result.errors


def test_alias_expansion_stops_after_250_000_added_values() -> None:
    shared = [0] * 100
    with pytest.raises(yaml.YAMLError, match="250000 values"):
        osi_parser._refuse_alias_blowup([shared] * 2502)


def test_a_file_whose_alias_names_itself_is_refused_as_invalid_yaml() -> None:
    text = _nested_aliases(1).replace("description: *l1", "description: &self [x, *self]")
    result = osi_parser.parse_osi_yaml(text)
    assert result.document is None and result.errors, result
    assert result.errors[0].message.startswith("Invalid YAML: "), result.errors


_PACKAGE = Path(__file__).resolve().parents[2]
_OSI_FILES = sorted(
    [*(_PACKAGE / "examples").glob("*.yaml"), *(Path(__file__).parent / "fixtures").rglob("osi-*.yaml")]
)


@pytest.mark.parametrize("path", _OSI_FILES, ids=[p.name for p in _OSI_FILES])
def test_every_osi_file_in_the_repo_still_parses(path: Path) -> None:
    result = osi_parser.parse_osi_yaml(path.read_text())
    assert not [e for e in result.errors if e.message.startswith("Invalid YAML")], result.errors


def test_a_long_aliased_string_can_t_expand_past_the_bound() -> None:
    """Few values but long ones: a 5,000-character string used 9**5 times would write out about 295 million."""
    lines = [
        'osi_spec_version: "1.0"',
        "anchors:",
        f'  s: &s "{"y" * 5000}"',
        "  l0: &l0 [" + ", ".join(["*s"] * 9) + "]",
    ]
    lines += [f"  l{i}: &l{i} [" + ", ".join([f"*l{i - 1}"] * 9) + "]" for i in range(1, 5)]
    lines += ["metrics:", "  - name: long", "    description: *l4", "    expression:", "      dialects:"]
    lines += ["        - dialect: ANSI_SQL", '          expression: "SELECT COUNT(*) FROM public.orders"']
    result = osi_parser.parse_osi_yaml("\n".join(lines) + "\n")
    assert result.document is None and result.errors, result.errors
    assert result.errors[0].message.startswith("Invalid YAML: "), result.errors


def test_a_file_over_the_size_cap_is_refused_before_it_is_read() -> None:
    result = osi_parser.parse_osi_yaml("#" * (osi_parser.MAX_FILE_CHARACTERS + 1))
    assert result.document is None and result.errors, result.errors
    assert "larger than" in result.errors[0].message, result.errors


def test_a_generated_file_sharing_one_block_across_many_metrics_still_parses() -> None:
    """Clients first: yaml.dump anchors a block a generator reuses (&id001). 9,000 metrics sharing one ~110-character
    block, a 1.5 MB file the previous release read, must still parse: aliases this size are no bomb."""
    shared = {
        "vendor_name": "COA",
        "data": {
            "data_source_id": "ds-warehouse-prod",
            "source_table": "analytics.orders",
            "unit": "count",
            "return_type": "integer",
        },
    }
    metrics = [
        {
            "name": f"metric_{i}",
            "description": f"Metric {i}",
            "expression": {"dialects": [{"dialect": "ANSI_SQL", "expression": f"SELECT COUNT(*) AS m{i} FROM orders"}]},
            "custom_extensions": [shared],
        }
        for i in range(9000)
    ]
    text = yaml.dump({"osi_spec_version": "1.0", "metrics": metrics}, sort_keys=False)
    assert "&id001" in text and "*id001" in text
    result = osi_parser.parse_osi_yaml(text)
    assert result.success, result.errors[:1]
    assert result.document is not None and len(result.document.metrics) == 9000


REPEATED_KEY = """\
osi_spec_version: "1.0"
metrics:
  - name: simple_count
    description: "first"
    description: "second"
    expression:
      dialects:
        - dialect: ANSI_SQL
          expression: "SELECT COUNT(*) FROM orders"
"""
EXPLICIT_TAG = """\
osi_spec_version: "1.0"
metrics:
  - name: simple_count
    description: !!str 5
    expression:
      dialects:
        - dialect: ANSI_SQL
          expression: "SELECT COUNT(*) FROM orders"
"""


def test_a_repeated_key_imports_its_later_value_and_is_named() -> None:
    """Clients first: a repeated key is read as before (the later value), and the import names it."""
    result = osi_parser.parse_osi_yaml(REPEATED_KEY)
    assert result.success, result.errors
    assert result.document is not None and result.document.metrics[0].description == "second"
    assert [w.message for w in result.warnings] == [
        "line 5: the key 'description' appears twice in one mapping; the later value was imported"
    ]


def test_an_explicit_tag_is_read_as_written_and_named() -> None:
    """Clients first: an explicit tag is read as before, and the import names it."""
    result = osi_parser.parse_osi_yaml(EXPLICIT_TAG)
    assert result.success, result.errors
    assert result.document is not None and result.document.metrics[0].description == "5"
    assert [w.message for w in result.warnings] == [
        "line 4: the explicit YAML tag 'tag:yaml.org,2002:str' was read as written"
    ]


def _osi_with_mapping(entries: str) -> str:
    """An OSI file whose one metric's COA extension holds the YAML mapping ``entries`` (one entry a line)."""
    lines = ['osi_spec_version: "1.0"', "metrics:", "  - name: simple_count", "    description: d", "    expression:"]
    lines += ["      dialects:", "        - dialect: ANSI_SQL", '          expression: "SELECT COUNT(*) FROM orders"']
    lines += ["    custom_extensions:", "      - vendor_name: ACME", "        data:"]
    return "\n".join(lines + [f"          {e}" for e in entries.split("\n")]) + "\n"


@pytest.mark.parametrize(
    "entries",
    ["true: a\nTrue: b", "1: a\n1.0: b", "1: a\n0x1: b", "~: a\nnull: b"],
    ids=["true-True", "1-1.0", "1-0x1", "tilde-null"],
)
def test_keys_yaml_builds_as_one_key_are_named_as_repeated(entries: str) -> None:
    """Different spellings of one key: YAML keeps the later value, so the import names it, as for a repeated name."""
    result = osi_parser.parse_osi_yaml(_osi_with_mapping(entries))
    assert result.success, result.errors
    assert [w.message.split(": ", 1)[1].startswith("the key ") for w in result.warnings] == [True], result.warnings


@pytest.mark.parametrize(
    "entries",
    ['1: a\n"1": b', "base: &b {x: 1}\n<<: *b\n<<: {y: 2}"],
    ids=["int-and-text", "merge-keys"],
)
def test_keys_yaml_keeps_apart_are_not_named_as_repeated(entries: str) -> None:
    """1 and "1" are two keys, and a merge key (<<) merges: no value is lost, so nothing is named."""
    result = osi_parser.parse_osi_yaml(_osi_with_mapping(entries))
    assert result.success, result.errors
    assert result.warnings == [], result.warnings
