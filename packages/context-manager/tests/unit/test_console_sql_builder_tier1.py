# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""The console's SQL Aggregation builder saves what Tier 1 runs: a filter value reads back as the author wrote it.

tests/unit/fixtures/sql-builder-tier1.json holds the builder's saved expression entries for one text filter in each
dialect (the console pins its builder to the same file, sql-aggregation.test.ts). Tier 1 runs the TRINO entry, else the
first, as Trino SQL (select_tier1_sql_expression), on Athena or, for a direct JDBC engine, transpiled from Trino to the
engine's dialect (composite_executor, with the adapter registry's dialect). A value with a backslash or a quote, or a
name the dialect quotes in its own way, must read back unchanged on both paths.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

import pytest
import sqlglot
from coa_common.sql_safety import select_tier1_sql_expression
from coa_serve.clients.db_adapters import get_adapter, is_direct_query_engine
from sqlglot import exp
from sqlglot.dialects.dialect import Dialect

pytestmark = pytest.mark.unit

REPO = Path(__file__).resolve().parents[4]
CASES: list[dict[str, Any]] = json.loads(
    (REPO / "tests" / "unit" / "fixtures" / "sql-builder-tier1.json").read_text(encoding="utf-8")
)["cases"]
DIRECT = [c for c in CASES if is_direct_query_engine(c["dialect"])]
# How the metric service reads each saved entry's dialect (evaluate_metrics._SQLGLOT_DIALECTS).
SQLGLOT = {
    "POSTGRESQL": "postgres",
    "TRINO": "trino",
    "REDSHIFT": "redshift",
    "MYSQL": "mysql",
    "SNOWFLAKE": "snowflake",
    "DATABRICKS": "databricks",
}


def _ids(cases: list[dict[str, Any]]) -> list[str]:
    return [c["name"] for c in cases]


def _filter(sql: str, dialect: str) -> tuple[str, list[str]]:
    """The filtered column's name and the string values the SQL holds, as ``dialect`` reads them."""
    where = sqlglot.parse_one(sql, read=dialect).find(exp.Where)
    assert where is not None
    (column,) = [c.name for c in where.find_all(exp.Column)]
    return column, [lit.this for lit in where.find_all(exp.Literal) if lit.is_string]


def _names(sql: str, dialect: str) -> tuple[str, list[str]]:
    """The table's name and the aggregated column's (none for COUNT(*)), as ``dialect`` reads them."""
    tree = sqlglot.parse_one(sql, read=dialect)
    (table,) = [t.name for t in tree.find_all(exp.Table)]
    select = tree.find(exp.Select)
    assert select is not None
    return table, [c.name for c in select.expressions[0].find_all(exp.Column)]


def _written(case: dict[str, Any]) -> tuple[str, list[str]]:
    (f,) = case["input"]["filters"]
    return f["column"], [case["value"]]


@pytest.mark.parametrize("case", CASES, ids=_ids(CASES))
def test_tier1_reads_the_saved_filter_as_the_author_wrote_it(case: dict[str, Any]) -> None:
    assert _filter(select_tier1_sql_expression(case["dialects"]), "trino") == _written(case)


@pytest.mark.parametrize("case", CASES, ids=_ids(CASES))
def test_each_saved_entry_names_the_table_and_column_as_written(case: dict[str, Any]) -> None:
    written = (case["input"]["table"], [case["input"]["column"]] if case["input"]["column"] else [])
    for entry in case["dialects"]:
        assert _names(entry["expression"], SQLGLOT[entry["dialect"]]) == written
    assert _names(select_tier1_sql_expression(case["dialects"]), "trino") == written


def _bare_reserved(sql: str, dialect: str) -> list[str]:
    """The names ``sql`` writes unquoted that ``dialect`` reserves, for a dialect sqlglot lists reserved words for."""
    reserved = {w.lower() for w in getattr(Dialect.get_or_raise(dialect).generator_class, "RESERVED_KEYWORDS", ())}
    tree = sqlglot.parse_one(sql, read=dialect)
    return [i.name for i in tree.find_all(exp.Identifier) if not i.quoted and i.name.lower() in reserved]


@pytest.mark.parametrize("case", CASES, ids=_ids(CASES))
def test_no_entry_writes_a_name_its_dialect_reserves_bare(case: dict[str, Any]) -> None:
    """FROM order o passes the save check but fails on Athena; Tier 1's entry, read as Trino SQL, must quote it."""
    for entry in case["dialects"]:
        assert _bare_reserved(entry["expression"], SQLGLOT[entry["dialect"]]) == []
    assert _bare_reserved(select_tier1_sql_expression(case["dialects"]), "trino") == []


@pytest.mark.parametrize("case", DIRECT, ids=_ids(DIRECT))
def test_a_direct_engine_reads_it_unchanged_after_tier1_transpiles_it(case: dict[str, Any]) -> None:
    target = get_adapter(case["dialect"]).sqlglot_dialect
    selected = select_tier1_sql_expression(case["dialects"])
    (sql,) = sqlglot.transpile(selected, read="trino", write=target, identify=False)
    assert _filter(sql, target) == _written(case)


RESERVED_TS = REPO / "packages" / "web-app" / "src" / "pages" / "sql-reserved-words.ts"


def _console_reserved() -> dict[str, set[str]]:
    """The words the console's builder quotes, per dialect (sql-reserved-words.ts)."""
    text = RESERVED_TS.read_text(encoding="utf-8")
    return {
        m.group(1): set(m.group(2).split()) for m in re.finditer(r"^  (\w+): words\(`\n(.*?)\n`\)", text, re.S | re.M)
    }


def _keywords() -> list[str]:
    """Every keyword some sqlglot tokenizer or generator knows, as a plain lower-case identifier."""
    words: set[str] = set()
    for name in ["", "presto", "athena", "spark", "hive", "bigquery", "tsql", "oracle", "duckdb", *SQLGLOT.values()]:
        dialect = Dialect.get_or_raise(name)
        words |= {k.lower() for k in dialect.tokenizer_class.KEYWORDS if isinstance(k, str)}
        words |= {w.lower() for w in getattr(dialect.generator_class, "RESERVED_KEYWORDS", ())}
    return sorted(w for w in words if re.fullmatch(r"[a-z_][a-z0-9_]*", w))


def _reads_bare(word: str, dialect: str) -> bool:
    """Whether the builder's SQL with ``word`` bare as table and columns reads back with that table and columns."""
    sql = f"SELECT SUM(o.{word}) AS value FROM {word} o WHERE o.{word} = 'x'"
    try:
        tree = sqlglot.parse_one(sql, read=dialect)
    except sqlglot.errors.SqlglotError:
        return False
    columns = [c.name for c in tree.find_all(exp.Column)]
    return [t.name for t in tree.find_all(exp.Table)] == [word] and columns.count(word) == 2


@pytest.mark.parametrize("dialect", sorted(SQLGLOT))
def test_the_builder_quotes_every_name_the_save_check_refuses_bare(dialect: str) -> None:
    """The save check and Tier 1 read each entry with sqlglot: a name it refuses bare (Trino's grant, fetch, glob, xor,
    rlike, tablesample; PostgreSQL's alter, between, drop) must be one the console quotes in that dialect."""
    quoted = _console_reserved()[dialect]
    refused = [w for w in _keywords() if not _reads_bare(w, SQLGLOT[dialect])]
    assert [w for w in refused if w not in quoted] == []
