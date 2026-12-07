# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Legacy dimension placeholders are recognized in executable SQL only, and never silently lost.

A ``{region}`` placeholder inside a quoted string used to be skipped as inert text, so the template ran with the
literal ``'{region}'``. It is now refused with a message that says to write it unquoted.
"""

from __future__ import annotations

import pytest
import sqlglot
from coa_serve.tier1._legacy_placeholders import live_placeholder_matches
from sqlglot.errors import TokenError

pytestmark = pytest.mark.unit


def _names(sql: str) -> list[str]:
    return [m.group(1) or m.group(2) for m in live_placeholder_matches(sql)]


@pytest.mark.parametrize(
    "sql", ["SELECT sum(a) FROM t WHERE region = '{region}'", "SELECT 1 WHERE x = 'pre {region} post'"]
)
def test_a_brace_placeholder_inside_a_quoted_string_is_refused(sql: str) -> None:
    with pytest.raises(ValueError, match="inside a quoted string"):
        live_placeholder_matches(sql)


def test_quoted_text_that_is_not_a_placeholder_stays_inert() -> None:
    assert _names("SELECT 1 WHERE note = 'meet at 10:30' AND j = '{\"a\": 1}' AND region = :region") == ["region"]


def test_a_template_the_trino_read_cannot_tokenize_is_refused_like_execution() -> None:
    """Tier 1 runs the Trino expression and the executor reads it with ``read="trino"``.

    A Spark-style backslash-escaped quote cannot run there, so the lexer refuses it too instead of guessing a dialect.
    """
    sql = r"SELECT sum(a) FROM t WHERE note = 'it\'s' AND region = {region}"
    with pytest.raises(TokenError):
        sqlglot.transpile(sql, read="trino", write="postgres")
    with pytest.raises(ValueError, match="cannot be tokenized"):
        live_placeholder_matches(sql)
