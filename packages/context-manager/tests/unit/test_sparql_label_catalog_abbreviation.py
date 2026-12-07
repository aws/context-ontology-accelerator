# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""A label's bracketed abbreviation ("American Broadcasting Company (ABC)") is read in linear time.

The former expression took time cubic in whitespace after an open bracket: ~8 s for one 3,000-character label.
"""

from __future__ import annotations

import re
import time

import pytest
from coa_serve.tier2.sparql.label_catalog import LabelCatalog, _abbreviation

pytestmark = pytest.mark.unit

_FORMER = re.compile(r"\(\s*([^()]+?)\s*\)\s*$")


def _catalog(label: str) -> LabelCatalog:
    return LabelCatalog.from_rows([{"s": "http://example.org/e1", "label": label, "lang": "", "p": "p"}], 10)


@pytest.mark.parametrize(
    "label",
    ["(" + " " * 3000 + "x", "(" + " " * 3000 + ")x", "(" + " " * 1500 + ")" + " " * 1500 + "x", "( " * 1500],
)
def test_a_long_whitespace_run_is_read_quickly(label) -> None:
    started = time.perf_counter()
    _catalog(label)
    assert time.perf_counter() - started < 1


@pytest.mark.parametrize(
    "label",
    [
        "American Broadcasting Company (ABC)",
        "Foo ( ABC )  ",
        "Foo (A B)\n",
        "Foo (ABC) x",
        "Foo (A(B)C)",
        "Foo (A)B)",
        "Foo ((ABC))",
        "Foo ()",
        "(ABC)",
        "Foo (ABC",
        "ABC)",
        "Foo (x) (ABC)",
        "Foo ( ABC )",
    ],
)
def test_the_abbreviation_is_the_one_the_former_expression_read(label) -> None:
    former = _FORMER.search(label)
    assert _abbreviation(label) == (former.group(1) if former else None)


def test_an_abbreviation_is_still_matched() -> None:
    (row,) = _catalog("American Broadcasting Company (ABC)").matches("abc", 5)
    assert row["tier"] == "1"
