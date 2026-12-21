# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Detect SQL or SPARQL that filters on a value the primary guardrail anonymized.

The primary guardrail (``infra/lib/stacks/foundation/guardrail-stack.ts``,
``PII_ENTITIES_CONFIG``) anonymizes PII in both the model's input and its output.
EMAIL, PHONE, SSN and card numbers are masked on the way in, so they reach the
SQL/SPARQL writer already as ``{EMAIL}`` etc.; NAME is masked on the output only,
so a name the writer emits comes back anonymized to ``{NAME}``. Either way a query
comparing against one of these placeholders answers a different question than the
one asked, and an aggregate over no rows still returns a confident number.
"""

from __future__ import annotations

import re

import sqlglot
import structlog
from sqlglot.errors import TokenError
from sqlglot.tokens import TokenType

GUARDRAIL_PII_PLACEHOLDERS: tuple[str, ...] = (
    "{NAME}",
    "{EMAIL}",
    "{PHONE}",
    "{US_SOCIAL_SECURITY_NUMBER}",
    "{CREDIT_DEBIT_CARD_NUMBER}",
)

# The dialect the SQL firewall reads Tier-2 SQL as (``SQLFirewall.evaluate``), not
# the engine dialect it is transpiled to later: SQL is gated as it is authorized.
_READ_DIALECT = "trino"
_STRING_TOKENS = frozenset({TokenType.STRING, TokenType.NATIONAL_STRING, TokenType.UNICODE_STRING})
_SQL_STRING_LITERAL = re.compile(r"'((?:[^']|'')*)'")

# SPARQL string literals in all four quote forms (``"..."``, ``'...'`` and their
# triple-quoted variants), matched whole so a placeholder is detected only inside a
# literal — never in a graph-pattern brace (``{ ?s ?p ?o }``) or a variable name.
# A lang tag (``@en``) or datatype (``^^xsd:string``) suffix sits outside the match.
_SPARQL_STRING_LITERAL = re.compile(
    r'"""(?:[^\\]|\\.|"(?!""))*"""'
    r"|'''(?:[^\\]|\\.|'(?!''))*'''"
    r'|"(?:[^"\\\n]|\\.)*"'
    r"|'(?:[^'\\\n]|\\.)*'"
)

logger = structlog.get_logger(__name__)


def _string_literals(sql: str) -> list[str]:
    """String literals as the firewall's tokenizer reads them (comments and quoted identifiers excluded)."""
    try:
        return [token.text for token in sqlglot.tokenize(sql, read=_READ_DIALECT) if token.token_type in _STRING_TOKENS]
    except TokenError:
        # The firewall rejects SQL it can't tokenize, so this only decides which reason the trace records.
        logger.info("guardrail_placeholder_tokenize_fallback")
        return _SQL_STRING_LITERAL.findall(sql)


def _any_placeholder(literals: list[str]) -> bool:
    """True if any string literal contains a guardrail PII placeholder."""
    return any(placeholder in literal for literal in literals for placeholder in GUARDRAIL_PII_PLACEHOLDERS)


def masked_literal_in_sql(sql: str) -> bool:
    """True if a string literal in ``sql`` contains a guardrail placeholder."""
    return _any_placeholder(_string_literals(sql))


def masked_literal_in_sparql(sparql: str) -> bool:
    """True if a string literal in ``sparql`` contains a guardrail placeholder.

    The SPARQL analogue of :func:`masked_literal_in_sql`: a masked value the writer
    emits (e.g. ``"{EMAIL}"`` from an input-masked question, or an output-masked
    ``"{NAME}"``) makes the query answer a different question than the one asked.
    """
    return _any_placeholder(_SPARQL_STRING_LITERAL.findall(sparql))
