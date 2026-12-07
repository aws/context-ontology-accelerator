# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Line breaks in SPARQL authoring text.

A stored segment body is a tree, never text, so none of this changes a stored record.

A ``#`` comment ends at CR, LF or CRLF (SPARQL 1.1 §19.4), so a FILTER or triple after a lone CR is kept.
A refusal's line and column count CR, LF and CRLF each as one line break.
"""

from __future__ import annotations

import pytest
from coa_common.governed_model import refusals
from coa_common.governed_model.refusals import ModelError
from coa_common.governed_model.segments import decode_segment, encode_segment
from coa_common.governed_model.sparql_text import parse_sparql

pytestmark = pytest.mark.unit

S = "https://example.test/affinity/schema/"
LINES = (
    f"?member <{S}appAffinity> ?a . # the member's records",
    f"?a <{S}score> ?s . # its score",
    "FILTER (?s > ?minScore)",
)


def _tree(text: str) -> dict:
    return parse_sparql(text, member_variable="member", parameters={"minScore"})


def _refusal(text: str) -> ModelError:
    with pytest.raises(ModelError) as raised:
        _tree(text)
    assert raised.value.code == refusals.UNSUPPORTED_SYNTAX
    return raised.value


@pytest.mark.parametrize("newline", ["\r", "\r\n"], ids=["CR", "CRLF"])
def test_a_comment_ends_at_cr_or_crlf_as_at_lf(newline: str) -> None:
    tree = _tree(newline.join(LINES))
    assert tree == _tree("\n".join(LINES))
    assert tree["filters"] == [{"var": "s", "op": "GT", "value": {"param": "minScore"}}]
    assert len(tree["pattern"]) == 2


@pytest.mark.parametrize("newline", ["\n", "\r", "\r\n"], ids=["LF", "CR", "CRLF"])
def test_a_refusal_names_the_line_and_column_whatever_the_line_break(newline: str) -> None:
    text = newline.join([f"?member <{S}appAffinity> ?a .", f"?a <{S}score> ?s .", "OPTIONAL { ?a ?p ?o }"])
    assert "(line 3, column 1)" in str(_refusal(text))


def test_an_lf_body_and_its_crlf_twin_decode_to_the_same_segment() -> None:
    """The console sends LF or CRLF; both encoded forms decode to one stored segment."""

    def segment(newline: str) -> dict:
        body = {"sparql": {"languageVersion": "1.1", "memberVariable": "member", "text": newline.join(LINES)}}
        doc = {
            "name": "fans",
            "scope": {"entityId": "household"},
            "parameters": [{"name": "minScore", "type": "number"}],
        }
        return encode_segment(decode_segment({**doc, "body": body}, "S1"))

    assert segment("\n") == segment("\r\n")
