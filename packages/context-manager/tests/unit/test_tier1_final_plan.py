# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Serve Tier-1 authorizes the exact route-prepared SQL that it submits."""

from __future__ import annotations

import json
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from coa_serve.clients.athena import AthenaQueryExecutor
from coa_serve.clients.base import QueryResult
from coa_serve.clients.composite_executor import CompositeQueryExecutor, SourceRouteError
from coa_serve.clients.sources_registry import (
    SourceComposition,
    SourcesRegistry,
    SQLNamespaceScope,
    StructuredBackend,
)
from coa_serve.exceptions import AccessDeniedError, DataSourceUnavailableError
from coa_serve.models import InvokeRequest
from coa_serve.tier1.metric_types import MetricMatch
from coa_serve.tier2.cedar_authorizer import CedarDecision
from coa_serve.tier2.sql_firewall import FirewallResult, SQLFirewall

from .test_orchestrator import _make_orchestrator
from .test_orchestrator_fragment import _fragment_orch

pytestmark = pytest.mark.unit


class _AllowSourceAuthorizer:
    def authorize(self, **_kwargs) -> CedarDecision:
        return CedarDecision(allowed=True)

    def can_view_source(self, **_kwargs) -> bool:
        return True

    def can_view_ontology(self, **_kwargs) -> bool:
        return True


def _source(
    *,
    source_id: str = "ds-orders",
    query_engine: str = "ATHENA",
    engine: str = "POSTGRESQL",
    catalog: str = "orders_catalog",
    schemas: tuple[str, ...] = ("public",),
) -> dict[str, object]:
    return {
        "sourceId": source_id,
        "sourceType": "DATABASE",
        "sourceSubType": "JDBC_DATABASE" if query_engine == "JDBC" else "FEDERATED_DATABASE",
        "queryEngine": query_engine,
        "queryable": True,
        "status": "ACTIVE",
        "namespace": "demo",
        "athenaDataCatalogName": catalog,
        "athenaDatabase": schemas[0],
        "discoveredSchemas": list(schemas),
        "configuration": json.dumps(
            {
                "engine": engine,
                "host": "orders-db.internal",
                "port": 5432,
                "databaseName": schemas[0],
                "credentialSecretArn": ("arn:aws:secretsmanager:us-east-1:111122223333:secret:test/orders-v1"),
            }
        ),
    }


def _with_configuration(source: dict[str, object], **updates: object) -> dict[str, object]:
    config = json.loads(str(source["configuration"]))
    config.update(updates)
    return {**source, "configuration": json.dumps(config)}


def _registry(source: dict[str, object]) -> AsyncMock:
    registry = AsyncMock()
    registry.get_source_composition.return_value = SourceComposition(
        has_structured_source=True,
        has_unstructured_source=False,
        structured_backends=frozenset({StructuredBackend.SQL}),
    )
    registry.admission_source.return_value = source
    registry.get_source.return_value = source
    registry.find_sole_database_source.return_value = source
    registry.parse_configuration = SourcesRegistry.parse_configuration
    schemas = frozenset(str(schema).lower() for schema in source["discoveredSchemas"])
    registry.sql_namespace_scope.return_value = SQLNamespaceScope(
        native_databases=schemas,
        federated_catalog_schemas=frozenset(
            (str(source["athenaDataCatalogName"]).lower(), schema) for schema in schemas
        ),
    )
    return registry


def _executor_result(*, column: str = "total") -> QueryResult:
    return QueryResult(
        rows=[{column: 1}],
        columns=[column],
        row_count=1,
        truncated=False,
        duration_ms=1,
    )


def _recording_firewall() -> MagicMock:
    firewall = MagicMock(spec=SQLFirewall)
    firewall.evaluate.side_effect = lambda statement, *_args, **_kwargs: FirewallResult(
        denied=False,
        authorized_sql=statement,
        reason=None,
    )
    return firewall


def _composite(
    source: dict[str, object],
    *,
    with_jdbc: bool,
) -> tuple[CompositeQueryExecutor, AsyncMock, AsyncMock, AsyncMock]:
    registry = _registry(source)
    athena = AsyncMock()
    athena.execute.return_value = _executor_result()
    jdbc = AsyncMock()
    jdbc.execute.return_value = _executor_result()
    composite = CompositeQueryExecutor(
        athena_executor=athena,
        source_db_executor=jdbc if with_jdbc else None,
        firewall=SQLFirewall(cedar_authorizer=_AllowSourceAuthorizer()),
        sources_registry=registry,
    )
    return composite, athena, jdbc, registry


def _legacy_orchestrator(
    composite: CompositeQueryExecutor,
    registry: AsyncMock,
    firewall: MagicMock,
    *,
    sql: str = "SELECT SUM(amount) AS total FROM orders",
    data_source_id: str = "ds-orders",
):
    orchestrator = _make_orchestrator(metric_found=True, sources_registry=registry)
    orchestrator._query_executor = composite
    orchestrator._firewall = firewall
    orchestrator._metric_resolver.match.return_value = MetricMatch(
        found=True,
        metric_id="demo:revenue",
        metric_name="revenue",
        sql_template=sql,
        columns=["total"],
        data_source_id=data_source_id,
    )
    return orchestrator


def _assert_final_authorization_matches_submission(
    firewall: MagicMock,
    executor: AsyncMock,
    *,
    dialect: str,
) -> str:
    assert firewall.evaluate.call_count == 2
    first, final = firewall.evaluate.call_args_list
    assert first.kwargs.get("dialect", "trino") == "trino"
    assert final.kwargs["dialect"] == dialect
    submitted = executor.execute.await_args.args[0]
    assert final.args[0] == submitted
    return submitted


async def test_legacy_athena_prepares_before_final_authorization_and_submits_exact_bytes() -> None:
    source = _source(query_engine="ATHENA")
    composite, athena, _jdbc, registry = _composite(source, with_jdbc=False)
    firewall = _recording_firewall()
    orchestrator = _legacy_orchestrator(composite, registry, firewall)

    response = await orchestrator.resolve(InvokeRequest(query="revenue", namespace="demo"))

    assert response.result.tier == 1
    submitted = _assert_final_authorization_matches_submission(firewall, athena, dialect="trino")
    assert submitted == AthenaQueryExecutor.prepare_sql("SELECT SUM(amount) AS total FROM orders", 1000)


async def test_legacy_explicit_jdbc_transpiles_before_final_authorization() -> None:
    source = _source(query_engine="JDBC")
    composite, _athena, jdbc, registry = _composite(source, with_jdbc=True)
    firewall = _recording_firewall()
    orchestrator = _legacy_orchestrator(composite, registry, firewall)

    response = await orchestrator.resolve(InvokeRequest(query="revenue", namespace="demo"))

    assert response.result.tier == 1
    submitted = _assert_final_authorization_matches_submission(firewall, jdbc, dialect="postgres")
    assert '"public".orders' in submitted


async def test_legacy_sole_jdbc_transpiles_before_final_authorization() -> None:
    source = _source(source_id="sole-db", query_engine="JDBC")
    composite, _athena, jdbc, registry = _composite(source, with_jdbc=True)
    firewall = _recording_firewall()
    orchestrator = _legacy_orchestrator(composite, registry, firewall, data_source_id="")

    response = await orchestrator.resolve(InvokeRequest(query="revenue", namespace="demo"))

    assert response.result.tier == 1
    submitted = _assert_final_authorization_matches_submission(firewall, jdbc, dialect="postgres")
    assert '"public".orders' in submitted
    assert jdbc.execute.await_args.kwargs["data_source_id"] == "sole-db"


async def test_legacy_redshift_prepares_before_final_authorization_and_submits_exact_bytes() -> None:
    source = _source(query_engine="REDSHIFT")
    source["redshiftWorkgroup"] = "serve-workgroup"
    registry = _registry(source)
    athena = AsyncMock()
    redshift = AsyncMock()
    redshift.execute.return_value = _executor_result()
    composite = CompositeQueryExecutor(
        athena_executor=athena,
        firewall=SQLFirewall(cedar_authorizer=_AllowSourceAuthorizer()),
        sources_registry=registry,
        redshift_executor=redshift,
    )
    firewall = _recording_firewall()
    orchestrator = _legacy_orchestrator(composite, registry, firewall)

    response = await orchestrator.resolve(InvokeRequest(query="revenue", namespace="demo"))

    assert response.result.tier == 1
    submitted = _assert_final_authorization_matches_submission(firewall, redshift, dialect="redshift")
    assert "awsdatacatalog" in submitted.lower()
    athena.execute.assert_not_awaited()


async def test_fragment_source_and_join_tables_are_in_the_final_authorized_jdbc_sql() -> None:
    source = _source(source_id="ds-music", query_engine="JDBC")
    composite, _athena, jdbc, registry = _composite(source, with_jdbc=True)
    firewall = _recording_firewall()
    orchestrator = _fragment_orch()
    orchestrator._query_executor = composite
    orchestrator._sources_registry = registry
    orchestrator._firewall = firewall

    response = await orchestrator.resolve(
        InvokeRequest(query="how many members in the us listen to jazz", namespace="demo")
    )

    assert response.result.tier == 1
    submitted = _assert_final_authorization_matches_submission(firewall, jdbc, dialect="postgres")
    assert SQLFirewall.definition_tables(submitted, "postgres") == frozenset({"members", "plays"})


async def test_preparation_that_changes_a_governed_table_identity_submits_nothing() -> None:
    source = _source(query_engine="JDBC")
    composite, _athena, jdbc, registry = _composite(source, with_jdbc=True)
    firewall = _recording_firewall()
    orchestrator = _legacy_orchestrator(composite, registry, firewall)

    with (
        patch(
            "coa_serve.clients.composite_executor.sqlglot.transpile",
            return_value=["SELECT SUM(amount) AS total FROM payroll"],
        ),
        pytest.raises(DataSourceUnavailableError),
    ):
        await orchestrator.resolve(InvokeRequest(query="revenue", namespace="demo"))

    jdbc.execute.assert_not_awaited()


async def test_final_authorization_rewrite_is_refused_without_submission() -> None:
    source = _source(query_engine="ATHENA")
    composite, athena, _jdbc, registry = _composite(source, with_jdbc=False)
    firewall = _recording_firewall()
    firewall.evaluate.side_effect = [
        FirewallResult(
            denied=False,
            authorized_sql="SELECT SUM(amount) AS total FROM orders",
            reason=None,
        ),
        FirewallResult(
            denied=False,
            authorized_sql="SELECT SUM(amount) AS total FROM payroll LIMIT 1000",
            reason=None,
        ),
    ]
    orchestrator = _legacy_orchestrator(composite, registry, firewall)

    with pytest.raises(DataSourceUnavailableError, match="final authorization changed sealed SQL"):
        await orchestrator.resolve(InvokeRequest(query="revenue", namespace="demo"))

    athena.execute.assert_not_awaited()


async def test_jdbc_source_lifecycle_change_after_final_authorization_submits_nothing() -> None:
    source = _source(query_engine="JDBC")
    composite, _athena, jdbc, registry = _composite(source, with_jdbc=True)
    registry.admission_source.side_effect = [
        source,
        {**source, "status": "DELETING"},
    ]
    firewall = _recording_firewall()
    orchestrator = _legacy_orchestrator(composite, registry, firewall)

    with pytest.raises(DataSourceUnavailableError) as exc_info:
        await orchestrator.resolve(InvokeRequest(query="revenue", namespace="demo"))

    assert isinstance(exc_info.value.__cause__, SourceRouteError)
    assert firewall.evaluate.call_count == 2
    jdbc.execute.assert_not_awaited()


@pytest.mark.parametrize(
    ("field", "changed_value"),
    [
        ("host", "orders-db-replacement.internal"),
        ("port", 6432),
        ("databaseName", "orders_replacement"),
        (
            "credentialSecretArn",
            "arn:aws:secretsmanager:us-east-1:111122223333:secret:test/orders-v2",
        ),
    ],
    ids=["host", "port", "database", "credential-secret"],
)
async def test_jdbc_execution_identity_drift_after_final_authorization_submits_nothing(
    field: str,
    changed_value: object,
) -> None:
    source = _source(query_engine="JDBC")
    composite, _athena, jdbc, registry = _composite(source, with_jdbc=True)
    registry.admission_source.side_effect = [
        source,
        _with_configuration(source, **{field: changed_value}),
    ]
    firewall = _recording_firewall()
    orchestrator = _legacy_orchestrator(composite, registry, firewall)

    with pytest.raises(DataSourceUnavailableError) as exc_info:
        await orchestrator.resolve(InvokeRequest(query="revenue", namespace="demo"))

    assert isinstance(exc_info.value.__cause__, SourceRouteError)
    assert firewall.evaluate.call_count == 2
    jdbc.execute.assert_not_awaited()


@pytest.mark.parametrize(
    ("source_updates", "configuration_updates"),
    [
        ({"redshiftWorkgroup": "replacement-workgroup"}, {}),
        ({"athenaDatabase": "orders_replacement"}, {}),
        (
            {
                "athenaDatabase": None,
                "glueDatabaseName": "orders_replacement",
            },
            {},
        ),
        (
            {
                "athenaDatabase": None,
                "glueDatabaseName": None,
            },
            {"databaseName": "orders_replacement"},
        ),
    ],
    ids=["workgroup", "athena-database", "glue-database", "configured-database"],
)
async def test_redshift_execution_identity_drift_after_final_authorization_submits_nothing(
    source_updates: dict[str, object],
    configuration_updates: dict[str, object],
) -> None:
    source = _source(query_engine="REDSHIFT")
    source["redshiftWorkgroup"] = "serve-workgroup"
    drifted = {**source, **source_updates}
    if configuration_updates:
        drifted = _with_configuration(drifted, **configuration_updates)
    registry = _registry(source)
    registry.admission_source.side_effect = [source, source, drifted]
    athena = AsyncMock()
    redshift = AsyncMock()
    redshift.execute.return_value = _executor_result()
    composite = CompositeQueryExecutor(
        athena_executor=athena,
        firewall=SQLFirewall(cedar_authorizer=_AllowSourceAuthorizer()),
        sources_registry=registry,
        redshift_executor=redshift,
    )
    firewall = _recording_firewall()
    orchestrator = _legacy_orchestrator(composite, registry, firewall)

    with pytest.raises(DataSourceUnavailableError) as exc_info:
        await orchestrator.resolve(InvokeRequest(query="revenue", namespace="demo"))

    assert isinstance(exc_info.value.__cause__, SourceRouteError)
    assert firewall.evaluate.call_count == 2
    assert registry.admission_source.await_count == 3
    redshift.execute.assert_not_awaited()
    athena.execute.assert_not_awaited()


async def test_table_free_sql_is_prepared_finally_authorized_and_submitted_exactly() -> None:
    source = _source(query_engine="ATHENA")
    composite, athena, _jdbc, registry = _composite(source, with_jdbc=True)
    real_firewall = SQLFirewall(cedar_authorizer=_AllowSourceAuthorizer())
    firewall = MagicMock(wraps=real_firewall, spec=SQLFirewall)
    orchestrator = _legacy_orchestrator(
        composite,
        registry,
        firewall,
        sql="SELECT 1 AS total",
        data_source_id="",
    )

    response = await orchestrator.resolve(
        InvokeRequest(
            query="revenue",
            namespace="demo",
            profile={"tableAllowlist": ["orders"]},
        )
    )

    assert response.result.tier == 1
    submitted = _assert_final_authorization_matches_submission(firewall, athena, dialect="trino")
    assert submitted == "SELECT 1 AS total\nLIMIT 1000"


async def test_legacy_caller_table_grant_denial_still_submits_nothing() -> None:
    source = _source(query_engine="ATHENA")
    composite, athena, _jdbc, registry = _composite(source, with_jdbc=False)
    orchestrator = _legacy_orchestrator(
        composite,
        registry,
        MagicMock(wraps=SQLFirewall(cedar_authorizer=_AllowSourceAuthorizer()), spec=SQLFirewall),
        sql="SELECT salary AS total FROM payroll",
    )

    with pytest.raises(AccessDeniedError):
        await orchestrator.resolve(
            InvokeRequest(query="revenue", namespace="demo", profile={"tableAllowlist": ["orders"]})
        )

    athena.execute.assert_not_awaited()


async def test_fragment_caller_table_grant_denial_still_submits_nothing() -> None:
    source = _source(source_id="ds-music", query_engine="JDBC")
    composite, _athena, jdbc, registry = _composite(source, with_jdbc=True)
    orchestrator = _fragment_orch()
    orchestrator._query_executor = composite
    orchestrator._sources_registry = registry
    orchestrator._firewall = SQLFirewall(cedar_authorizer=_AllowSourceAuthorizer())

    with pytest.raises(AccessDeniedError):
        await orchestrator.resolve(
            InvokeRequest(
                query="how many members in the us listen to jazz",
                namespace="demo",
                profile={"tableAllowlist": ["members"]},
            )
        )

    jdbc.execute.assert_not_awaited()
