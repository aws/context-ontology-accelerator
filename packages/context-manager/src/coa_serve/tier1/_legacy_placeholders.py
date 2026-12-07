# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Recognize legacy placeholders in executable SQL while preserving template bytes."""

from __future__ import annotations

import re
from collections.abc import Callable

from sqlglot import Tokenizer, TokenType
from sqlglot.errors import TokenError

PLACEHOLDER_RE = re.compile(r"(?<!:):([a-zA-Z_][a-zA-Z0-9_]*)|\{([a-zA-Z_][a-zA-Z0-9_]*)\}")
_INERT_TYPES = {TokenType.IDENTIFIER, TokenType.STRING} | {kind for kind in TokenType if kind.name.endswith("_STRING")}
_QUOTED_BRACE_RE = re.compile(r"\{[a-zA-Z_][a-zA-Z0-9_]*\}")


def live_placeholder_matches(sql_template: str) -> list[re.Match[str]]:
    """Find ASCII colon/brace slots in executable SQL, using the default SQL lexical grammar.

    Comments, quoted strings and identifiers are masked out. A ``{name}`` slot inside a quoted string is refused.
    """
    try:
        tokens = Tokenizer().tokenize(sql_template)
    except TokenError as error:
        raise ValueError("Metric template cannot be tokenized as SQL") from error
    executable = [" "] * len(sql_template)
    for token in tokens:
        if token.token_type not in _INERT_TYPES:
            executable[token.start : token.end + 1] = sql_template[token.start : token.end + 1]
        elif token.token_type is not TokenType.IDENTIFIER and _QUOTED_BRACE_RE.search(token.text):
            raise ValueError(f"A dimension placeholder is inside a quoted string ({token.text!r}); write it unquoted")
    return list(PLACEHOLDER_RE.finditer("".join(executable)))


def replace_placeholder_matches(
    sql_template: str, matches: list[re.Match[str]], replace: Callable[[re.Match[str]], str]
) -> str:
    """Replace only recognized live spans, copying all other template bytes."""
    parts: list[str] = []
    cursor = 0
    for match in matches:
        parts.extend((sql_template[cursor : match.start()], replace(match)))
        cursor = match.end()
    parts.append(sql_template[cursor:])
    return "".join(parts)
