# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Offline contract tests for governed metric continuation admission."""

from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from coa_serve.clients.athena import AthenaQueryExecutor
from coa_serve.clients.base import QueryResult
from coa_serve.clients.composite_executor import CompositeQueryExecutor
from coa_serve.clients.sources_registry import SourcesRegistry, SQLNamespaceScope
from coa_serve.exceptions import AccessDeniedError, AmbiguousReferenceError
from coa_serve.tier1.metric_types import DeclinedMetricContext
from coa_serve.tier2 import table_columns
from coa_serve.tier2.cedar_authorizer import CedarDecision
from coa_serve.tier2.nl_to_sql.strategy import NLtoSQLStrategy
from coa_serve.tier2.sql_firewall import FirewallResult, SQLFirewall

from .test_nl_to_sql_strategy import _make_context, _make_nl_to_sql_result

pytestmark = pytest.mark.unit


def _metric_query_result(scenario, statement):
    if scenario.endswith("enum"):
        if "DISTINCT" in statement:
            return QueryResult(
                rows=[{"status": "reported"}], columns=["status"], row_count=1, truncated=False, duration_ms=1
            )
        if "derived" in statement:
            return QueryResult(rows=[], columns=["total"], row_count=0, truncated=False, duration_ms=1)
    if scenario.endswith("retry") and "corrected" not in statement:
        raise RuntimeError("mock execution failure")
    return QueryResult(rows=[{"total": 5}], columns=["total"], row_count=1, truncated=False, duration_ms=1)


def _assert_final_admission(statement, events):
    before_submission = events[: events.index(("submit", statement))]
    assert ("validate", statement) in before_submission
    projected = statement.replace('"awsdatacatalog"."sales".', "").replace("\n", " ")
    assert ("authorize", projected) in before_submission


def _assert_metric_query_admission(submitted, events):
    for statement in submitted:
        assert "LIMIT 100" in statement
        _assert_final_admission(statement, events)


@pytest.mark.parametrize(
    "scenario",
    ["initial", "vote", "retry", "vote-retry", "newly-forwarded-retry", "enum", "vote-enum", "deny", "suppressed"],
)
async def test_only_forwarded_metric_shots_require_final_authorization(scenario, monkeypatch):
    monkeypatch.delenv("SERVE_NL2SQL_VOTE_K", raising=False)
    initial = "SELECT SUM(amount) AS total FROM orders"
    alternate = "SELECT SUM(amount) AS total FROM orders AS o"
    correction = "SELECT SUM(amount) AS total FROM orders AS corrected"
    probe_enum = scenario.endswith("enum")
    if probe_enum:
        initial += " WHERE status = 'derived'"
        alternate += " WHERE status = 'derived'"
    context = _make_context()
    context.options["flatSqlVoteK"] = 2 if scenario.startswith("vote") else 1
    if scenario == "newly-forwarded-retry":
        context.options["dataSourceId"] = "another-source"
    context.declined_metric = DeclinedMetricContext(
        metric_id="demo:total",
        metric_name="total",
        sql_template=initial,
        unhandled_qualifier="this quarter",
        data_source_id="another-source" if scenario == "suppressed" else "ds-1",
    )
    generator = AsyncMock()
    generator.generate.return_value = _make_nl_to_sql_result(sql=initial, table_sources={"orders": "ds-1"})
    generator.generate_from_context.return_value = (alternate, 0.8)
    generator.correct.return_value = (correction, 0.8)
    registry = MagicMock(spec=SourcesRegistry)
    registry.admission_source.return_value = {
        "sourceId": "ds-1",
        "namespace": "demo",
        "queryEngine": "ATHENA",
        "queryable": True,
        "athenaDatabase": "sales",
        "discoveredSchemas": ["sales"],
    }
    registry.find_sole_database_source.return_value = None
    events: list[tuple[str, str]] = []
    firewall = MagicMock()

    def decide(statement, *_args, **_kwargs):
        events.append(("authorize", statement))
        if scenario == "deny" and "LIMIT" in statement:
            return FirewallResult(denied=True, authorized_sql="", reason="mock final denial")
        return FirewallResult(denied=False, authorized_sql=statement)

    async def submit(statement, **_kwargs):
        events.append(("submit", statement))
        return _metric_query_result(scenario, statement)

    firewall.evaluate.side_effect = decide
    firewall.validate.side_effect = lambda statement, **_kwargs: events.append(("validate", statement))
    downstream = AsyncMock()
    downstream.execute.side_effect = submit
    composite = CompositeQueryExecutor(downstream, sources_registry=registry)
    strategy = NLtoSQLStrategy(generator, firewall, composite, max_shots=2, sources_registry=registry)

    if scenario == "deny":
        with pytest.raises(AccessDeniedError) as error:
            await strategy.resolve("What is the total?", "demo", context)
        assert error.value.reason == "mock final denial"
        assert all(action != "submit" for action, _ in events)
        return

    result = await strategy.resolve("What is the total?", "demo", context)
    submitted = [statement for action, statement in events if action == "submit"]
    assert result is not None
    if probe_enum:
        (probe,) = [statement for statement in submitted if "DISTINCT" in statement]
        _assert_final_admission(probe, events)
        (probe_call,) = [call for call in downstream.execute.await_args_list if call.args[0] == probe]
        assert probe_call.kwargs["max_rows"] == 26
        assert probe_call.kwargs["timeout_seconds"] == 3
        submitted.remove(probe)
    assert len(submitted) == {
        "vote": 2,
        "retry": 2,
        "vote-retry": 3,
        "newly-forwarded-retry": 2,
        "enum": 2,
        "vote-enum": 3,
    }.get(scenario, 1)
    if scenario == "suppressed":
        assert generator.generate.call_args.kwargs["governed_metric"] == ""
        assert [action for action, _ in events] == ["authorize", "submit"]
        return
    if scenario == "newly-forwarded-retry":
        assert generator.generate.call_args.kwargs["governed_metric"] == ""
        assert generator.correct.call_args.kwargs["governed_metric"]
        assert events[:2] == [("authorize", initial), ("submit", initial)]
        submitted = submitted[1:]
    else:
        assert generator.generate.call_args.kwargs["governed_metric"]
    _assert_metric_query_admission(submitted, events)
    assert result.sql in submitted


async def test_cross_source_metric_grants_use_logical_names_and_athena_receives_validated_bytes(scan_columns):
    # The denylisted table's scanned columns, so the firewall can check ``r.order_id``.
    scan_columns({"support.returns": {"order_id", "comment"}})
    initial = "SELECT SUM(o.amount) AS total FROM sales.orders o JOIN support.returns r ON r.order_id = o.id"
    context = _make_context()
    context.options.pop("dataSourceId")
    context.options["flatSqlVoteK"] = 1
    context.profile["tableAllowlist"] = ["sales.orders", "support.returns"]
    context.profile["columnDenylist"] = {"support.returns": ["comment"]}
    context.declined_metric = DeclinedMetricContext("demo:total", "total", initial, "this quarter")
    generator = AsyncMock()
    generator.generate.return_value = _make_nl_to_sql_result(
        sql=initial, data_source_id="", table_sources={"sales.orders": "ds-1", "support.returns": "ds-2"}
    )
    registry = MagicMock(spec=SourcesRegistry)
    registry.find_sole_database_source.return_value = None
    records = {
        "ds-1": _source_record("ds-1", "orders_catalog", "sales"),
        "ds-2": _source_record("ds-2", "returns_catalog", "support"),
    }
    registry.admission_source.side_effect = lambda _namespace, source_id: records[source_id]
    registry.sql_namespace_scope.return_value = SQLNamespaceScope(
        native_databases=frozenset(),
        federated_catalog_schemas=frozenset({("orders_catalog", "sales"), ("returns_catalog", "support")}),
    )

    cedar = MagicMock()
    cedar.can_view_source.return_value = True
    cedar.authorize.return_value = CedarDecision(allowed=True)
    firewall = MagicMock(wraps=SQLFirewall(cedar_authorizer=cedar))
    with patch("coa_serve.clients.athena.boto3.client") as client_factory:
        athena = AthenaQueryExecutor(region="us-east-1", workgroup="test", sources_registry=registry)
    client = client_factory.return_value
    client.start_query_execution.return_value = {"QueryExecutionId": "query-id"}
    client.get_query_execution.return_value = {"QueryExecution": {"Status": {"State": "SUCCEEDED"}}}
    athena._get_results = AsyncMock(return_value=([{"total": 5}], ["total"], False, ["int"]))
    composite = CompositeQueryExecutor(athena, firewall=firewall, sources_registry=registry)
    strategy = NLtoSQLStrategy(generator, firewall, composite, sources_registry=registry)

    # The scope the serve handlers publish for every request: the firewall reads the
    # scanned columns from it, and on a running loop it will not load them itself.
    async with table_columns.request_columns_scope("demo", context.profile):
        result = await strategy.resolve("What is the total?", "demo", context)

    assert result is not None
    submitted = client.start_query_execution.call_args.kwargs["QueryString"]
    assert submitted == firewall.validate.call_args.args[0] == result.sql
    assert '"orders_catalog"."sales".orders' in submitted
    assert '"returns_catalog"."support".returns' in submitted
    assert firewall.evaluate.call_count == 2
    assert [call.kwargs["tables"] for call in cedar.authorize.call_args_list] == [
        ["sales.orders", "support.returns"],
        ["sales.orders", "support.returns"],
    ]
    registry.get_source.assert_not_awaited()
    registry.admission_source_inventory.assert_not_awaited()


@pytest.mark.parametrize("failure", ["rewrite", "source_leaving"])
async def test_final_metric_refusals_submit_nothing(failure):
    sql = "SELECT SUM(amount) AS total FROM orders"
    context = _make_context()
    context.options["flatSqlVoteK"] = 1
    context.declined_metric = DeclinedMetricContext("demo:total", "total", sql, "this quarter")
    generator = AsyncMock()
    generator.generate.return_value = _make_nl_to_sql_result(sql=sql, table_sources={"orders": "ds-1"})
    registry = MagicMock(spec=SourcesRegistry)
    registry.find_sole_database_source.return_value = None
    registry.admission_source.return_value = _source_record("ds-1", "orders_catalog", "sales")
    firewall = MagicMock()

    def decide(statement, *_args, **_kwargs):
        if "LIMIT" in statement:
            if failure == "rewrite":
                return FirewallResult(denied=False, authorized_sql=statement.replace("100", "99"))
            registry.admission_source.return_value = {**registry.admission_source.return_value, "queryable": False}
        return FirewallResult(denied=False, authorized_sql=statement)

    firewall.evaluate.side_effect = decide
    athena = AsyncMock()
    composite = CompositeQueryExecutor(athena, firewall=firewall, sources_registry=registry)
    strategy = NLtoSQLStrategy(generator, firewall, composite, sources_registry=registry)

    with pytest.raises(AmbiguousReferenceError):
        await strategy.resolve("What is the total?", "demo", context)

    athena.execute.assert_not_awaited()
    generator.correct.assert_not_awaited()


@pytest.mark.parametrize(("engine", "dialect"), [("JDBC", "postgres"), ("REDSHIFT", "redshift")])
async def test_direct_metric_engines_submit_the_validated_statement(engine, dialect):
    sql = "SELECT SUM(amount) AS total FROM sales.orders"
    context = _make_context()
    context.options["flatSqlVoteK"] = 1
    context.profile["tableAllowlist"] = ["sales.orders"]
    context.declined_metric = DeclinedMetricContext("demo:total", "total", sql, "this quarter")
    generator = AsyncMock()
    generator.generate.return_value = _make_nl_to_sql_result(sql=sql, table_sources={"sales.orders": "ds-1"})
    registry = MagicMock(spec=SourcesRegistry)
    registry.find_sole_database_source.return_value = None
    registry.parse_configuration.return_value = {"engine": "POSTGRESQL"}
    registry.admission_source.return_value = {
        **_source_record("ds-1", "awsdatacatalog", "sales"),
        "queryEngine": engine,
        "athenaDatabase": "sales",
        "redshiftWorkgroup": "fixture",
    }
    registry.sql_namespace_scope.return_value = SQLNamespaceScope(
        native_databases=frozenset({"sales"}), federated_catalog_schemas=frozenset()
    )
    cedar = MagicMock()
    cedar.can_view_source.return_value = True
    cedar.authorize.return_value = CedarDecision(allowed=True)
    firewall = MagicMock(wraps=SQLFirewall(cedar_authorizer=cedar))
    target, athena = AsyncMock(), AsyncMock()
    target.execute.return_value = QueryResult(
        rows=[{"total": 5}], columns=["total"], row_count=1, truncated=False, duration_ms=1
    )
    composite = CompositeQueryExecutor(
        athena,
        firewall=firewall,
        sources_registry=registry,
        source_db_executor=target if engine == "JDBC" else None,
        redshift_executor=target if engine == "REDSHIFT" else None,
    )
    strategy = NLtoSQLStrategy(generator, firewall, composite, sources_registry=registry)

    result = await strategy.resolve("What is the total?", "demo", context)

    assert result is not None
    submitted = target.execute.await_args.args[0]
    assert submitted == result.sql
    firewall.validate.assert_called_once_with(submitted, dialect=dialect)
    assert firewall.evaluate.call_count == 2
    assert firewall.evaluate.call_args.kwargs["dialect"] == dialect
    assert cedar.authorize.call_args.kwargs["tables"] == ["sales.orders"]
    athena.execute.assert_not_awaited()


def _source_record(source_id, catalog, schema):
    return {
        "sourceId": source_id,
        "namespace": "demo",
        "queryEngine": "ATHENA",
        "queryable": True,
        "athenaDataCatalogName": catalog,
        "discoveredSchemas": [schema],
    }
