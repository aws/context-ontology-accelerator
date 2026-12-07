# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Shared reading of a generated SPARQL query's rdflib algebra, for the Ontop and the native graph paths.

One attempt is read by several checks (query rules, validator, stored terms, stored labels); ``parse`` caches the
algebra so the text is parsed once, not once per check. The cached query is shared: readers must never mutate it.
The SPARQL firewall parses on its own, since it must gate the exact text it sends.
"""

from __future__ import annotations

import re
from functools import lru_cache
from typing import Any

from pyparsing import ParseResults
from rdflib.plugins.sparql import prepareQuery
from rdflib.plugins.sparql.parserutils import CompValue
from rdflib.plugins.sparql.sparql import Query

# An IRI safe to splice into a SPARQL query as <iri>. \Z, not $, so a trailing newline is rejected.
SAFE_URI_RE = re.compile(r"^https?://[^\s<>{}\"|\\^`'();]+\Z")


@lru_cache(maxsize=64)
def parse(sparql: str) -> Query:
    """The parsed and translated query (cached; read-only). Raises on a syntax error, which is never cached."""
    return prepareQuery(sparql)


def exists_body(node: CompValue) -> Any:
    """The translated algebra of an EXISTS body: rdflib keeps it as an instance attribute; the item is parse tree."""
    return vars(node).get("graph")


def attr_views(node: CompValue) -> list[Any]:
    """Values rdflib keeps as instance attributes rather than dict items (translateExists sets ``graph``)."""
    return [v for k, v in vars(node).items() if k != "name" and isinstance(v, (CompValue, list, tuple, ParseResults))]
