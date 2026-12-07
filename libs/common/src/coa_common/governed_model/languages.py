# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""One registry of query languages.

A language is its dialects or versions, the dataset form it reads (``table`` or
``graphClass``), its default capability declaration, and its body codec. Sources, datasets,
bodies and discovery all consult this registry, so a new language is one ``LanguageSpec``
registered here, and existing documents and responses are unchanged by it.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any

from coa_common.governed_model import bodies
from coa_common.governed_model.refusals import DUPLICATE_NAME, ModelError


@dataclass(frozen=True)
class Capabilities:
    """What a source can answer."""

    reads: tuple[str, ...]
    aggregates: tuple[str, ...]
    group_by: bool
    time_grains: tuple[str, ...]
    max_rows: int
    languages: tuple[tuple[str, str], ...] = ()


@dataclass(frozen=True)
class LanguageSpec:
    """Everything the model needs to know about one query language."""

    name: str
    dialects: frozenset[str]
    dataset_form: str
    capabilities: Capabilities
    body_type: type
    decode: Callable[[Any], Any]
    encode: Callable[[Any], dict[str, Any]]


def _builtin(name: str) -> tuple[Callable[[Any], Any], Callable[[Any], dict[str, Any]]]:
    decode, encode = bodies.BODY_CODECS[name]
    return decode, lambda body: encode(body)[name]


LANGUAGES: dict[str, LanguageSpec] = {
    "sql": LanguageSpec(
        "sql",
        frozenset({"POSTGRESQL", "TRINO", "REDSHIFT", "SNOWFLAKE", "DATABRICKS", "MYSQL"}),
        "table",
        Capabilities(
            ("MEMBERS", "COUNT", "MEASURE"), ("COUNT", "COUNT_DISTINCT", "SUM", "AVG", "MIN", "MAX"), False, (), 10000
        ),
        bodies.SqlBody,
        *_builtin("sql"),
    ),
    "sparql": LanguageSpec(
        "sparql",
        frozenset({"1.1"}),
        "graphClass",
        Capabilities(
            ("MEMBERS", "COUNT", "MEASURE"), ("COUNT", "COUNT_DISTINCT", "SUM", "AVG", "MIN", "MAX"), False, (), 10000
        ),
        bodies.SparqlBody,
        *_builtin("sparql"),
    ),
}


def language(name: str) -> LanguageSpec | None:
    """The registered language called ``name``."""
    return LANGUAGES.get(name)


@contextmanager
def registered(spec: LanguageSpec) -> Iterator[LanguageSpec]:
    """Register ``spec`` for the duration of the context (a plug-in or test-only language); names never clash."""
    if spec.name in LANGUAGES or spec.body_type in bodies.BODY_TYPES:
        raise ModelError(DUPLICATE_NAME, f"language {spec.name!r} or its body type is already registered")
    LANGUAGES[spec.name] = spec
    bodies.BODY_CODECS[spec.name] = (spec.decode, lambda body: {spec.name: spec.encode(body)})
    bodies.BODY_TYPES[spec.body_type] = spec.name
    try:
        yield spec
    finally:
        LANGUAGES.pop(spec.name, None)
        bodies.BODY_CODECS.pop(spec.name, None)
        bodies.BODY_TYPES.pop(spec.body_type, None)


SOURCE_MAPPING_VERSION = 2
"""Version of the registered-item -> (language, dialect) mapping below. Bump on any change.

v2 (A4, a-M1) follows the engine main executes on, its ``queryEngine``, instead of the
engine a JDBC source connects to: what Athena federates (Snowflake, Oracle, Databricks) runs as Trino.
"""

SOURCE_MAPPING: dict[tuple[str, str | None, str | None], tuple[str, str]] = {
    ("GLUE_DATABASE", "ATHENA", None): ("sql", "TRINO"),
    ("GLUE_DATABASE", "REDSHIFT", None): ("sql", "REDSHIFT"),
    ("CUSTOM_CONNECTOR", "ATHENA", None): ("sql", "TRINO"),
    ("DATABRICKS_SQL_WAREHOUSE", "ATHENA", None): ("sql", "TRINO"),
    ("LOCAL_UPLOAD", "ATHENA", None): ("sql", "TRINO"),
    ("JDBC_DATABASE", "ATHENA", None): ("sql", "TRINO"),
    ("JDBC_DATABASE", "JDBC", "POSTGRESQL"): ("sql", "POSTGRESQL"),
    ("JDBC_DATABASE", "JDBC", "MYSQL"): ("sql", "MYSQL"),
    ("JDBC_DATABASE", "JDBC", "REDSHIFT"): ("sql", "REDSHIFT"),
    ("RDF_SPARQL", None, None): ("sparql", "1.1"),
}
"""(sourceSubType, queryEngine, JDBC engine for direct JDBC only) -> query language and dialect.

SQLSERVER over direct JDBC is deliberately absent: no T-SQL dialect is implemented.
"""
