# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""A Source's language and dialect come only from the registered data-source item."""

from __future__ import annotations

import json

import pytest
from coa_common.governed_model import refusals
from coa_common.governed_model.languages import SOURCE_MAPPING_VERSION
from coa_common.governed_model.sources import Source, source_from_record

pytestmark = pytest.mark.unit


def _item(sub_type: str, query_engine: str | None, **configuration: str) -> dict:
    """A data-source item shaped like the one main's register route writes (database_routes.py)."""
    item = {
        "PK": "NS#N1",
        "SK": "SRC#src-1",
        "sourceId": "src-1",
        "namespaceId": "N1",
        "name": "warehouse",
        "sourceType": "DATABASE",
        "sourceSubType": sub_type,
        "status": "REGISTERED",
        "configuration": json.dumps(configuration),
        "athenaCatalog": "AwsDataCatalog",
        "region": "us-west-2",
        "queryable": True,
    }
    if query_engine is not None:
        item["queryEngine"] = query_engine
    return item


@pytest.mark.parametrize(
    ("item", "dialect"),
    [
        (_item("JDBC_DATABASE", "JDBC", engine="postgresql", host="h"), "POSTGRESQL"),
        (_item("JDBC_DATABASE", "JDBC", host="h"), "POSTGRESQL"),
        (_item("JDBC_DATABASE", "JDBC", engine="MySQL"), "MYSQL"),
        (_item("JDBC_DATABASE", "JDBC", engine="REDSHIFT"), "REDSHIFT"),
        (_item("JDBC_DATABASE", "ATHENA", engine="SNOWFLAKE"), "TRINO"),
        (_item("JDBC_DATABASE", "ATHENA", engine="ORACLE"), "TRINO"),
        (_item("JDBC_DATABASE", None, engine="snowflake"), "TRINO"),
        (_item("GLUE_DATABASE", "ATHENA", database="sales"), "TRINO"),
        (_item("GLUE_DATABASE", "REDSHIFT", executionEngine="REDSHIFT"), "REDSHIFT"),
        (_item("CUSTOM_CONNECTOR", "ATHENA"), "TRINO"),
        (_item("DATABRICKS_SQL_WAREHOUSE", "ATHENA"), "TRINO"),
    ],
)
def test_main_registered_item_maps_the_way_main_executes_it(item: dict, dialect: str) -> None:
    assert source_from_record(item) == Source("src-1", "sql", dialect)
    assert SOURCE_MAPPING_VERSION == 2


def test_main_registered_sparql_item_maps_to_sparql() -> None:
    assert source_from_record(_item("RDF_SPARQL", None)) == Source("src-1", "sparql", "1.1")


@pytest.mark.parametrize(
    ("item", "code"),
    [
        (_item("JDBC_DATABASE", "JDBC", engine="SQLSERVER"), refusals.UNSUPPORTED_KIND),
        (_item("JDBC_DATABASE", "SPARK", engine="POSTGRESQL"), refusals.UNSUPPORTED_KIND),
        (_item("NEO4J", "ATHENA"), refusals.UNSUPPORTED_KIND),
        ({k: v for k, v in _item("GLUE_DATABASE", "ATHENA").items() if k != "sourceId"}, refusals.UNSUPPORTED_KIND),
        (_item("GLUE_DATABASE", "ATHENA") | {"configuration": "{not json"}, refusals.CORRUPT_RECORD),
    ],
)
def test_main_registered_item_refusals(item: dict, code: str) -> None:
    with pytest.raises(refusals.ModelError) as caught:
        source_from_record(item)
    assert caught.value.code == code


@pytest.mark.parametrize("hint", [{"dialect": "POSTGRESQL"}, {"language": "sparql"}])
def test_a_registered_item_carrying_a_dialect_or_language_hint_is_refused(hint: dict) -> None:
    with pytest.raises(refusals.ModelError) as caught:
        source_from_record(_item("GLUE_DATABASE", "ATHENA") | hint)
    assert caught.value.code == refusals.UNDECLARED_FIELD


@pytest.mark.parametrize(
    "item",
    [
        _item("JDBC_DATABASE", None, engine="postgresql"),
        _item("JDBC_DATABASE", None),
        _item("GLUE_DATABASE", None, executionEngine="REDSHIFT"),
    ],
)
def test_an_item_without_query_engine_runs_on_athena(item: dict) -> None:
    # serve routes direct only on queryEngine JDBC or REDSHIFT (composite_executor._fetch_jdbc_source); else Athena
    assert source_from_record(item) == Source("src-1", "sql", "TRINO")
