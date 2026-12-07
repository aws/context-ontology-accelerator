# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""The last column decisions are taken on the text the engine receives.

the review's sent-text criteria. The grant, the namespace scope and the
system-catalog check were decided upstream on the statement as the caller wrote
it, in Trino; every executor then renders it again (dialect transpile, catalog
rewrite, bare-table qualification, row cap) before sending it.

What is re-decided on the sent text, and why only this:

* the COLUMN rules (the column denylist, the whole-row rule, the stored-name
  rules) and the system-catalog check — column and catalog names survive a render
  unchanged, so the comparison is sound;
* NOT the table allowlist, which the grant expresses in the namespace's logical
  names (``sales.orders``) while a rendered text carries the physical ones a
  catalog rewrite produced (``"orders_catalog"."sales".orders``). Whether a render
  ADDED a table is decided by ``require_render_within_checked_references``, which
  compares bare names and is unaffected by re-qualification;
* NOT namespace admission or source visibility, each one decision per request.

The grant reaches the executors through the request scope, which every request
entrypoint publishes with the caller's profile, so these tests publish one the
same way a handler does.
"""

from __future__ import annotations

import contextlib
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from coa_serve.clients import athena as athena_module
from coa_serve.clients.athena import AthenaQueryExecutor
from coa_serve.clients.db_adapters import get_adapter
from coa_serve.clients.redshift_data import RedshiftDataAPIExecutor
from coa_serve.clients.source_db import SourceDBQueryExecutor
from coa_serve.tier2 import table_columns
from coa_serve.tier2.cedar_authorizer import NullCedarAuthorizer
from coa_serve.tier2.sql_firewall import SQLFirewall, UnsafeSQLError

pytestmark = pytest.mark.unit

DENY_SSN = {"columnDenylist": {"customers": ["ssn"]}}
CUSTOMER_COLUMNS = {"public.customers": frozenset({"id", "name", "ssn"})}


def _jdbc_executor(engine: str = "POSTGRESQL"):
    """A direct-JDBC executor whose adapter records what it is asked to run."""
    from coa_common.secret_binding import BindingVerdict

    executor = SourceDBQueryExecutor(data_sources_table="test-table")
    adapter = get_adapter(engine)
    executor._get_connection = AsyncMock(  # type: ignore[method-assign]
        return_value=(adapter, object(), "public", adapter.sqlglot_dialect)
    )
    sent: list[str] = []

    async def run(conn, statement, params, timeout, schema):
        sent.append(statement)
        if "information_schema" in statement:
            # The engine's live columns, for the restricted-table re-check.
            return [
                {"table_schema": "public", "table_name": "customers", "column_name": c} for c in ("id", "name", "ssn")
            ], []
        if "current_schemas" in statement:
            return [{"current_schemas": ["public"]}], []
        return [], []

    def enter(stack: contextlib.ExitStack) -> None:
        stack.enter_context(patch("coa_serve.clients.source_db.boto3"))
        stack.enter_context(patch("coa_serve.clients.sources_registry.boto3"))
        stack.enter_context(
            patch(
                "coa_serve.clients.source_db.check_secret_namespace_binding",
                return_value=BindingVerdict(ok=True, reason="bound"),
            )
        )
        stack.enter_context(patch.object(adapter, "run", side_effect=run))

    return executor, adapter, sent, enter


def _data_statements(sent: list[str]) -> list[str]:
    """What the adapter was asked to run, minus the executor's own catalog probes."""
    return [s for s in sent if "information_schema" not in s and "current_schemas" not in s]


class TestDirectJdbc:
    async def test_the_text_run_is_byte_identical_to_the_text_the_last_check_read(self):
        """Exit criterion 2, asserted on the two texts rather than on their references."""
        executor, adapter, sent, enter = _jdbc_executor()
        read_by_evaluate: list[str] = []
        real_evaluate = SQLFirewall.evaluate

        def spy(self, sql, profile=None, namespace="", dialect="trino", **kwargs):
            read_by_evaluate.append(sql)
            return real_evaluate(self, sql, profile, namespace, dialect, **kwargs)

        with contextlib.ExitStack() as stack:
            enter(stack)
            stack.enter_context(patch.object(SQLFirewall, "evaluate", spy))
            stack.enter_context(table_columns.request_grant_scope("ns", DENY_SSN))
            await executor.execute("SELECT id FROM orders", namespace="ns", data_source_id="d", max_rows=10)

        ran = _data_statements(sent)
        assert ran, "nothing reached the adapter"
        assert read_by_evaluate, "the column rules were never decided"
        assert read_by_evaluate[-1] == ran[-1], (
            "the last check read a different text than the one that ran:\n"
            f"  checked: {read_by_evaluate[-1]!r}\n  ran:     {ran[-1]!r}"
        )
        # The row cap is part of the text that runs, so it must be in the checked text.
        assert "LIMIT 11" in ran[-1]

    @pytest.mark.parametrize("engine", ["POSTGRESQL", "REDSHIFT"])
    async def test_a_denied_column_in_the_sent_text_is_refused(self, engine):
        # The threat: a column the caller may not read is present in the text that
        # runs. Written plainly here; a render that materialises it from a string
        # argument arrives at this same check.
        executor, adapter, sent, enter = _jdbc_executor(engine)
        with contextlib.ExitStack() as stack:
            enter(stack)
            stack.enter_context(table_columns.request_grant_scope("ns", DENY_SSN))
            stack.enter_context(table_columns.table_columns_scope("ns", CUSTOMER_COLUMNS, frozenset({"customers"})))
            with pytest.raises(UnsafeSQLError, match="Access denied"):
                await executor.execute("SELECT c.ssn FROM customers c", namespace="ns", data_source_id="d", max_rows=10)
        assert _data_statements(sent) == [], "the statement reached the engine"

    async def test_an_allowed_statement_still_runs(self):
        executor, adapter, sent, enter = _jdbc_executor()
        with contextlib.ExitStack() as stack:
            enter(stack)
            stack.enter_context(table_columns.request_grant_scope("ns", DENY_SSN))
            stack.enter_context(table_columns.table_columns_scope("ns", CUSTOMER_COLUMNS, frozenset({"customers"})))
            await executor.execute("SELECT c.name FROM customers c", namespace="ns", data_source_id="d", max_rows=10)
        assert _data_statements(sent), "an allowed statement was not run"

    async def test_a_logical_table_name_is_not_re_checked_against_the_allowlist(self):
        """A grant in logical names must not deny a physically re-qualified text.

        The allowlist is decided upstream on the statement as written; re-deciding
        it here would refuse every cross-source statement, whose tables a catalog
        rewrite re-qualifies.
        """
        executor, adapter, sent, enter = _jdbc_executor()
        with contextlib.ExitStack() as stack:
            enter(stack)
            stack.enter_context(table_columns.request_grant_scope("ns", {"tableAllowlist": ["sales.orders"]}))
            await executor.execute(
                'SELECT id FROM "orders_catalog"."sales".orders', namespace="ns", data_source_id="d", max_rows=10
            )
        assert _data_statements(sent), "a physically re-qualified table was refused"

    async def test_no_published_scope_degrades_rather_than_refusing(self):
        # A non-request caller has no grant to enforce; the structural rules still
        # decide on the sent text, so this must not become a refusal.
        executor, adapter, sent, enter = _jdbc_executor()
        with contextlib.ExitStack() as stack:
            enter(stack)
            await executor.execute("SELECT id FROM customers", namespace="ns", data_source_id="d", max_rows=10)
        assert _data_statements(sent), "an unscoped caller was refused"


class TestRedshiftData:
    @staticmethod
    def _executor():
        client = MagicMock()
        client.execute_statement.return_value = {"Id": "stmt-1"}
        client.describe_statement.return_value = {"Status": "FINISHED"}
        client.get_statement_result.return_value = {"ColumnMetadata": [], "Records": []}
        executor = RedshiftDataAPIExecutor.__new__(RedshiftDataAPIExecutor)
        executor._region = "us-east-1"
        executor._sources = MagicMock()
        executor._database = "dev"
        executor._client = client
        executor._resolve_workgroup_and_database = AsyncMock(return_value=("wg", "sales"))
        executor._authorize_qualified_references = AsyncMock(return_value=None)
        executor._authorize_rewritten_sql = AsyncMock(return_value=None)
        executor._check_live_columns = AsyncMock(return_value=None)
        return executor, client

    async def test_a_denied_column_is_refused_before_submission(self):
        executor, client = self._executor()
        with (
            table_columns.request_grant_scope("ns", DENY_SSN),
            table_columns.table_columns_scope("ns", CUSTOMER_COLUMNS, frozenset({"customers"})),
            pytest.raises(UnsafeSQLError, match="Access denied"),
        ):
            await executor.execute(
                "SELECT c.ssn FROM customers c", namespace="ns", data_source_id="src", timeout_seconds=5
            )
        client.execute_statement.assert_not_called()

    async def test_an_allowed_statement_is_submitted(self):
        executor, client = self._executor()
        with table_columns.request_grant_scope("ns", DENY_SSN):
            await executor.execute("SELECT id FROM orders", namespace="ns", data_source_id="src", timeout_seconds=5)
        assert client.execute_statement.called


class TestAthena:
    @staticmethod
    def _executor():
        with patch("boto3.client") as boto, patch("boto3.resource"):
            client = MagicMock()
            boto.return_value = client
            executor = AthenaQueryExecutor(region="us-east-1", sources_table="t", workgroup="wg")
        executor._athena = client
        client.start_query_execution.return_value = {"QueryExecutionId": "q1"}
        client.get_query_execution.return_value = {"QueryExecution": {"Status": {"State": "SUCCEEDED"}}}
        executor._resolve_catalog_and_database = AsyncMock(  # type: ignore[method-assign]
            return_value=athena_module._CatalogContext(catalog="", database="db")
        )
        executor._authorize_qualified_references = AsyncMock(return_value=None)  # type: ignore[method-assign]
        executor._get_results = AsyncMock(return_value=([], [], False, []))  # type: ignore[method-assign]
        return executor, client

    async def test_a_denied_column_is_refused_before_submission(self):
        executor, client = self._executor()
        with (
            table_columns.request_grant_scope("ns", DENY_SSN),
            table_columns.table_columns_scope("ns", CUSTOMER_COLUMNS, frozenset({"customers"})),
            pytest.raises(UnsafeSQLError, match="Access denied"),
        ):
            await executor.execute("SELECT c.ssn FROM customers c", namespace="ns", database="db")
        client.start_query_execution.assert_not_called()

    async def test_an_allowed_statement_is_submitted(self):
        executor, client = self._executor()
        with table_columns.request_grant_scope("ns", DENY_SSN):
            await executor.execute("SELECT id FROM orders", namespace="ns", database="db")
        assert client.start_query_execution.called


class TestEveryCallerOfThePlainRoute:
    """Exit criterion 3: the same holds through each named caller of the plain route.

    The finding lists five: ``run_metric_sql``, ``SqlExecutionService.execute``, the
    plain NL-to-SQL shot, and ``execute`` called the way the VKG translator and the
    metric service call it. The protection is one checkpoint inside
    ``SourceDBQueryExecutor._execute``, which every one of them reaches — but
    "reaches it" is the claim under test, so each caller is driven here with a real
    executor and a recording adapter rather than argued structurally. A caller that
    grew its own path to an engine would fail these.
    """

    @staticmethod
    def _denied_statement() -> str:
        # Written plainly: the denied column IS in the text the engine would receive.
        return "SELECT c.ssn FROM customers c"

    async def test_run_metric_sql_does_not_reach_the_engine(self):
        from coa_serve.tier1.governed import run_metric_sql
        from coa_serve.tier1.metric_types import MetricMatch

        executor, adapter, sent, enter = _jdbc_executor()
        firewall = SQLFirewall(cedar_authorizer=NullCedarAuthorizer())
        match = MetricMatch(found=True, metric_id="m1", metric_name="m", data_source_id="d")
        with contextlib.ExitStack() as stack:
            enter(stack)
            stack.enter_context(table_columns.request_grant_scope("ns", DENY_SSN))
            stack.enter_context(table_columns.table_columns_scope("ns", CUSTOMER_COLUMNS, frozenset({"customers"})))
            run = await run_metric_sql(
                match,
                self._denied_statement(),
                profile=dict(DENY_SSN),
                namespace="ns",
                firewall=firewall,
                executor=executor,
                max_timeout_s=5,
            )
        # This caller reports a denial rather than raising: it returns the verdict and
        # never calls the executor. Both halves matter, so both are asserted.
        assert run.firewall.denied, f"run_metric_sql did not deny: {run.firewall}"
        assert run.result is None, "run_metric_sql produced a result for a denied statement"
        assert _data_statements(sent) == [], "run_metric_sql reached the engine"

    async def test_sql_execution_service_does_not_reach_the_engine(self):
        from coa_serve.sql_execution import SqlExecutionService

        executor, adapter, sent, enter = _jdbc_executor()
        service = SqlExecutionService(SQLFirewall(cedar_authorizer=NullCedarAuthorizer()), executor)
        with contextlib.ExitStack() as stack:
            enter(stack)
            stack.enter_context(table_columns.request_grant_scope("ns", DENY_SSN))
            stack.enter_context(table_columns.table_columns_scope("ns", CUSTOMER_COLUMNS, frozenset({"customers"})))
            outcome = await service.execute(
                self._denied_statement(), namespace="ns", profile=dict(DENY_SSN), data_source_id="d"
            )
        assert _data_statements(sent) == [], f"SqlExecutionService reached the engine: {outcome}"

    @pytest.mark.parametrize(
        "caller",
        [
            # The plain NL-to-SQL shot (tier2/nl_to_sql/strategy.py) and the VKG
            # translator (tier2/ontop/vkg_translator.py) pass max_rows; the metric
            # service (coa_metrics/api/evaluate_metrics.py) passes its group cap.
            "nl_to_sql_shot",
            "vkg_translator",
            "metric_service",
        ],
    )
    async def test_execute_called_the_way_each_caller_calls_it(self, caller):
        """These three reach the engine through ``execute`` with no profile argument.

        That is the point of the request scope: the grant is published per request,
        so a caller that passes no profile still gets the column rules applied to the
        text it sends.
        """
        executor, adapter, sent, enter = _jdbc_executor()
        kwargs: dict = {"namespace": "ns", "data_source_id": "d", "timeout_seconds": 5}
        if caller == "metric_service":
            kwargs["max_rows"] = 12
        else:
            kwargs["max_rows"] = 1000
        with contextlib.ExitStack() as stack:
            enter(stack)
            stack.enter_context(table_columns.request_grant_scope("ns", DENY_SSN))
            stack.enter_context(table_columns.table_columns_scope("ns", CUSTOMER_COLUMNS, frozenset({"customers"})))
            with pytest.raises(UnsafeSQLError, match="Access denied"):
                await executor.execute(self._denied_statement(), **kwargs)
        assert _data_statements(sent) == [], f"{caller} reached the engine"

    # Criterion 3 says "the same statements" -- i.e. criterion 1's forms, not only a
    # plainly written denied column. A caller that reached an engine with one of these
    # would be the finding reproduced through that caller.
    CRITERION_1_FORMS = [
        ("dynamic-identifier", "SELECT DYNAMIC_IDENTIFIER('ssn') AS v FROM customers"),
        ("sha2-length", "SELECT SHA2(name, 'ssn') AS v FROM customers"),
        ("string-time-unit", "SELECT DATE_DIFF('ssn', a, b) AS v FROM customers"),
    ]

    @pytest.mark.parametrize(("form", "sql"), CRITERION_1_FORMS)
    async def test_criterion_1_forms_reach_no_engine_through_run_metric_sql(self, form, sql):
        from coa_serve.tier1.governed import MetricRunError, run_metric_sql
        from coa_serve.tier1.metric_types import MetricMatch

        executor, adapter, sent, enter = _jdbc_executor()
        firewall = SQLFirewall(cedar_authorizer=NullCedarAuthorizer())
        match = MetricMatch(found=True, metric_id="m1", metric_name="m", data_source_id="d")
        with contextlib.ExitStack() as stack:
            enter(stack)
            stack.enter_context(table_columns.request_grant_scope("ns", DENY_SSN))
            stack.enter_context(table_columns.table_columns_scope("ns", CUSTOMER_COLUMNS, frozenset({"customers"})))
            # These forms are refused by the firewall's own evaluate inside this caller,
            # which raises rather than returning a verdict, so the error is the outcome.
            with pytest.raises(MetricRunError):
                await run_metric_sql(
                    match,
                    sql,
                    profile=dict(DENY_SSN),
                    namespace="ns",
                    firewall=firewall,
                    executor=executor,
                    max_timeout_s=5,
                )
        assert _data_statements(sent) == [], f"{form} reached the engine through run_metric_sql"

    @pytest.mark.parametrize(("form", "sql"), CRITERION_1_FORMS)
    async def test_criterion_1_forms_reach_no_engine_through_sql_execution_service(self, form, sql):
        from coa_serve.sql_execution import SqlExecutionService

        executor, adapter, sent, enter = _jdbc_executor()
        service = SqlExecutionService(SQLFirewall(cedar_authorizer=NullCedarAuthorizer()), executor)
        with contextlib.ExitStack() as stack:
            enter(stack)
            stack.enter_context(table_columns.request_grant_scope("ns", DENY_SSN))
            stack.enter_context(table_columns.table_columns_scope("ns", CUSTOMER_COLUMNS, frozenset({"customers"})))
            await service.execute(sql, namespace="ns", profile=dict(DENY_SSN), data_source_id="d")
        assert _data_statements(sent) == [], f"{form} reached the engine through SqlExecutionService"

    @pytest.mark.parametrize(("form", "sql"), CRITERION_1_FORMS)
    @pytest.mark.parametrize("caller", ["nl_to_sql_shot", "vkg_translator", "metric_service"])
    async def test_criterion_1_forms_reach_no_engine_through_the_bare_execute_callers(self, caller, form, sql):
        executor, adapter, sent, enter = _jdbc_executor()
        max_rows = 12 if caller == "metric_service" else 1000
        with contextlib.ExitStack() as stack:
            enter(stack)
            stack.enter_context(table_columns.request_grant_scope("ns", DENY_SSN))
            stack.enter_context(table_columns.table_columns_scope("ns", CUSTOMER_COLUMNS, frozenset({"customers"})))
            with pytest.raises(UnsafeSQLError):
                await executor.execute(sql, namespace="ns", data_source_id="d", max_rows=max_rows, timeout_seconds=5)
        assert _data_statements(sent) == [], f"{form} reached the engine through {caller}"

    async def test_an_allowed_statement_still_answers_for_every_caller_shape(self):
        """The control: the same five call shapes are not simply refusing everything."""
        for kwargs in (
            {"namespace": "ns", "data_source_id": "d", "timeout_seconds": 5, "max_rows": 1000},
            {"namespace": "ns", "data_source_id": "d", "timeout_seconds": 5, "max_rows": 12},
        ):
            executor, adapter, sent, enter = _jdbc_executor()
            with contextlib.ExitStack() as stack:
                enter(stack)
                stack.enter_context(table_columns.request_grant_scope("ns", DENY_SSN))
                stack.enter_context(table_columns.table_columns_scope("ns", CUSTOMER_COLUMNS, frozenset({"customers"})))
                await executor.execute("SELECT c.name FROM customers c", **kwargs)
            assert _data_statements(sent), f"an allowed statement was refused for {kwargs}"


class TestCriterion4RenderAfterTheCheck:
    """Exit criterion 4's two remaining clauses.

    (a) ``AthenaQueryExecutor.execute`` and ``RedshiftDataAPIExecutor.execute``
    submit nothing, or submit text that passes the grant, **also when the
    statement's outer LIMIT is above the cap** — the case the review names, because
    that is when Athena's preparation re-renders the statement and a render can
    materialise a denied column from a string argument.

    (b) On the sealed Athena route the submitted text is byte-identical to the
    plan text. ``execute`` prepares again, so the sealed route now goes through
    ``execute_prepared``, as the Redshift and JDBC sealed routes already do.
    """

    async def test_athena_refuses_a_denied_column_when_the_outer_limit_is_above_the_cap(self):
        executor, client = TestAthena._executor()
        # 10**9 is above any cap, so prepare_sql must re-render and lower it; the
        # denied column is in the text either way, and must still be refused.
        sql = "SELECT c.ssn FROM customers c LIMIT 1000000000"
        with (
            table_columns.request_grant_scope("ns", DENY_SSN),
            table_columns.table_columns_scope("ns", CUSTOMER_COLUMNS, frozenset({"customers"})),
            pytest.raises(UnsafeSQLError, match="Access denied"),
        ):
            await executor.execute(sql, namespace="ns", database="db", max_rows=10)
        client.start_query_execution.assert_not_called()

    async def test_athena_still_submits_an_allowed_statement_whose_limit_is_above_the_cap(self):
        """The control: the cap path itself is not what refuses."""
        executor, client = TestAthena._executor()
        with (
            table_columns.request_grant_scope("ns", DENY_SSN),
            table_columns.table_columns_scope("ns", CUSTOMER_COLUMNS, frozenset({"customers"})),
        ):
            await executor.execute(
                "SELECT c.name FROM customers c LIMIT 1000000000", namespace="ns", database="db", max_rows=10
            )
        assert client.start_query_execution.called, "an allowed statement over the cap was not submitted"
        submitted = client.start_query_execution.call_args.kwargs["QueryString"]
        assert "1000000000" not in submitted, f"the cap was not applied: {submitted}"

    async def test_redshift_refuses_a_denied_column_when_the_outer_limit_is_above_the_cap(self):
        executor, client = TestRedshiftData._executor()
        executor._check_live_columns = AsyncMock(return_value=None)
        with (
            table_columns.request_grant_scope("ns", DENY_SSN),
            table_columns.table_columns_scope("ns", CUSTOMER_COLUMNS, frozenset({"customers"})),
            pytest.raises(UnsafeSQLError, match="Access denied"),
        ):
            await executor.execute(
                "SELECT c.ssn FROM customers c LIMIT 1000000000",
                namespace="ns",
                data_source_id="src",
                timeout_seconds=5,
            )
        client.execute_statement.assert_not_called()

    async def test_the_sealed_athena_route_submits_the_plan_text_byte_identically(self):
        """Criterion 4, last clause — asserted on the bytes, not on the call shape."""
        from coa_serve.clients.composite_executor import CompositeQueryExecutor, PreparedQueryPlan

        executor, client = TestAthena._executor()
        # prepare_sql WOULD change this text (its LIMIT is above the cap), so a route
        # that re-prepared the plan would submit different bytes and fail this test.
        plan_sql = "SELECT c.name FROM customers c LIMIT 1000000000"
        assert AthenaQueryExecutor.prepare_sql(plan_sql, 10) != plan_sql, "pick a text preparation would rewrite"

        composite = CompositeQueryExecutor.__new__(CompositeQueryExecutor)
        composite._athena = executor
        plan = PreparedQueryPlan(
            sql=plan_sql,
            dialect="trino",
            route="athena",
            data_source_id="d",
            source_fingerprint=(),
        )
        with (
            table_columns.request_grant_scope("ns", DENY_SSN),
            table_columns.table_columns_scope("ns", CUSTOMER_COLUMNS, frozenset({"customers"})),
        ):
            await composite.execute_metric_plan(plan, namespace="ns", max_rows=10, timeout_seconds=5)

        assert client.start_query_execution.called, "the sealed route submitted nothing"
        submitted = client.start_query_execution.call_args.kwargs["QueryString"]
        assert submitted == plan_sql, (
            "the sealed Athena route did not submit the plan text byte-identically:\n"
            f"  plan:      {plan_sql!r}\n  submitted: {submitted!r}"
        )


class TestCriterion1OtherFormsReachNoEngine:
    """The review's sent-text criterion 1: its three non-DYNAMIC_IDENTIFIER forms, per named engine.

    ``SHA2``'s length renders into the function NAME and a time function's string
    unit renders as a bare keyword, so neither ADDS a reference that the composite's
    render comparison catches — they are refused by the input gate inside the
    executor instead. The composite deliberately runs no ``validate`` of its own, so
    the checkable claim is the substantive one: with a real executor and a recording
    adapter, nothing reaches the engine.

    The criterion names a specific engine per form; each is run on that engine's
    adapter, in that adapter's own dialect.
    """

    FORMS = [
        ("POSTGRESQL", "SELECT SHA2(name, 'ssn') AS v FROM customers", "the SHA2 length form"),
        ("REDSHIFT", "SELECT DATE_DIFF('ssn', a, b) AS v FROM customers", "a string unit of DATE_DIFF"),
        ("SQLSERVER", "SELECT DATE_DIFF('ssn', a, b) AS v FROM customers", "a string unit of DATE_DIFF"),
        ("MYSQL", "SELECT DATE_ADD('ssn', 1, created) AS v FROM customers", "a string unit of DATE_ADD"),
    ]

    @pytest.mark.parametrize(("engine", "sql", "form"), FORMS)
    async def test_the_form_never_reaches_the_engine(self, engine, sql, form):
        executor, adapter, sent, enter = _jdbc_executor(engine)
        with contextlib.ExitStack() as stack:
            enter(stack)
            stack.enter_context(table_columns.request_grant_scope("ns", DENY_SSN))
            stack.enter_context(table_columns.table_columns_scope("ns", CUSTOMER_COLUMNS, frozenset({"customers"})))
            with pytest.raises(UnsafeSQLError):
                await executor.execute(sql, namespace="ns", data_source_id="d", max_rows=10)
        assert _data_statements(sent) == [], f"{engine}: {form} reached the engine"

    @pytest.mark.parametrize("engine", ["POSTGRESQL", "REDSHIFT", "MYSQL", "SQLSERVER"])
    async def test_the_same_functions_with_real_arguments_still_run(self, engine):
        """The control: these functions are not banned, only a non-unit/non-size string is."""
        executor, adapter, sent, enter = _jdbc_executor(engine)
        with contextlib.ExitStack() as stack:
            enter(stack)
            stack.enter_context(table_columns.request_grant_scope("ns", DENY_SSN))
            stack.enter_context(table_columns.table_columns_scope("ns", CUSTOMER_COLUMNS, frozenset({"customers"})))
            await executor.execute(
                "SELECT SHA2(c.name, 256) AS v FROM customers c", namespace="ns", data_source_id="d", max_rows=10
            )
        assert _data_statements(sent), f"{engine}: a real SHA2 digest size was refused"


class TestSealedRedshiftRouteIsCheckedToo:
    """The sealed Redshift route re-decides on the bytes it submits.

    Found by the automated MR review: ``RedshiftDataAPIExecutor.execute_prepared``
    submitted without calling ``check_sent_text``, while every other terminal
    submission path ran it. The sealed plan text was evaluated at plan time, but that
    decided the GRANT only -- the system-catalog check never read that text, and the
    plan is submitted on a later request whose scope is read again at submission. A
    submission path that is not re-checked is the shape the review is about, so
    the asymmetry was a real gap rather than a style point.
    """

    @staticmethod
    def _executor():
        executor, client = TestRedshiftData._executor()
        executor._check_live_columns = AsyncMock(return_value=None)
        executor._authorize_rewritten_sql = AsyncMock(return_value=None)
        executor._resolve_workgroup_and_database = AsyncMock(return_value=("wg", "sales"))
        return executor, client

    async def test_a_denied_column_is_refused_before_the_sealed_submission(self):
        executor, client = self._executor()
        with (
            table_columns.request_grant_scope("ns", DENY_SSN),
            table_columns.table_columns_scope("ns", CUSTOMER_COLUMNS, frozenset({"customers"})),
            pytest.raises(UnsafeSQLError, match="Access denied"),
        ):
            await executor.execute_prepared(
                "SELECT c.ssn FROM customers c",
                namespace="ns",
                data_source_id="src",
                workgroup="wg",
                glue_database="sales",
                timeout_seconds=5,
            )
        client.execute_statement.assert_not_called()

    async def test_an_allowed_sealed_statement_is_still_submitted(self):
        """The control: the new check does not refuse the sealed route outright."""
        executor, client = self._executor()
        with table_columns.request_grant_scope("ns", DENY_SSN):
            await executor.execute_prepared(
                "SELECT id FROM orders",
                namespace="ns",
                data_source_id="src",
                workgroup="wg",
                glue_database="sales",
                timeout_seconds=5,
            )
        assert client.execute_statement.called, "an allowed sealed statement was not submitted"

    async def test_every_terminal_submission_path_runs_the_check(self):
        """A path that submits without re-checking would not be visible in a diff.

        Asserted on the source rather than by exercising each path, so a NEW submission
        path added later without the call fails here instead of shipping.

        Private methods are scanned too. An earlier version skipped ``_``-prefixed
        names, which made this guard HOLLOW for ``source_db.py``: its only submission
        (``adapter.run``) and its ``check_sent_text`` both sit inside ``_execute``, so
        the scan recorded nothing there and deleting that check would have kept this
        test green — the exact regression the docstring claims it catches (raised in
        review of this MR). Each file must now also yield at least one submission
        site, so a future rename that makes the scan match nothing fails loudly
        instead of passing vacuously.
        """
        import re
        from pathlib import Path

        import coa_serve.clients as clients_pkg

        root = Path(clients_pkg.__file__).parent
        # Methods that submit a statement the EXECUTOR built for itself -- a catalog
        # probe over information_schema -- rather than caller SQL. They carry no
        # caller grant to re-decide. Listed by name, and each name is asserted to
        # exist, so this cannot quietly widen into the blanket "_"-prefix skip that
        # made this guard hollow in the first place.
        own_probe_methods = {"_check_live_columns"}
        submit_call = re.compile(r"await (self\._start_statement|adapter\.run|self\._run_with_connection_retry)\(")
        offenders: list[str] = []
        empty_scans: list[str] = []
        for name in ("redshift_data.py", "athena.py", "source_db.py"):
            lines = (root / name).read_text().split("\n")
            current = None
            seen_check: set[str] = set()
            submits: dict[str, int] = {}
            for i, line in enumerate(lines, 1):
                match = re.match(r"    (?:async )?def (\w+)", line)
                if match:
                    current = match.group(1)
                if current is None:
                    continue
                if "check_sent_text(" in line:
                    seen_check.add(current)
                if submit_call.search(line) and current not in own_probe_methods:
                    submits.setdefault(current, i)
            if not submits:
                empty_scans.append(name)
            for fn, line_no in submits.items():
                if fn not in seen_check:
                    offenders.append(f"{name}:{line_no} {fn}() submits without check_sent_text")

        # A listed exclusion that no longer exists would be silently broadening the scan.
        all_source = "".join((root / n).read_text() for n in ("redshift_data.py", "athena.py", "source_db.py"))
        stale = sorted(m for m in own_probe_methods if f"def {m}(" not in all_source)
        assert stale == [], f"excluded probe methods no longer exist, so the exclusion is now untargeted: {stale}"

        assert empty_scans == [], (
            "this guard found no submission site at all in: "
            + ", ".join(empty_scans)
            + " — the scan pattern no longer matches the code, so it proves nothing"
        )
        assert offenders == [], "terminal submission paths missing the final check:\n  " + "\n  ".join(offenders)


class TestTheDegradedScopePathIsObservable:
    """When no scope is published the grant half silently does nothing -- by design.

    The automated review flagged that a future entrypoint forgetting
    ``request_columns_scope`` would degrade to structural-only checks with no visible
    error. The behaviour stays (a non-request caller has no grant to enforce, and
    making it fatal breaks those callers), but it must be ALARM-ABLE rather than
    silent, so the log event is asserted here instead of described in a comment.
    """

    async def test_an_unpublished_scope_emits_the_warning_event(self):
        from coa_serve.clients import sent_text as sent_text_module

        events: list[tuple[str, dict]] = []

        class _Recorder:
            def warning(self, event, **kw):
                events.append((event, kw))

            def __getattr__(self, _):
                return lambda *a, **k: None

        executor, adapter, sent, enter = _jdbc_executor()
        with contextlib.ExitStack() as stack:
            enter(stack)
            stack.enter_context(patch.object(sent_text_module, "logger", _Recorder()))
            # Deliberately no request_grant_scope: the degraded path.
            await executor.execute("SELECT id FROM customers", namespace="ns", data_source_id="d", max_rows=10)

        names = [e for e, _ in events]
        assert "sent_sql_grant_unavailable" in names, f"the degraded path produced no alarm-able event; emitted {names}"
        payload = next(kw for e, kw in events if e == "sent_sql_grant_unavailable")
        # The route and namespace are what an operator needs to find the entrypoint.
        assert payload.get("namespace") == "ns" and payload.get("route"), payload

    async def test_a_published_scope_emits_no_such_warning(self):
        """The control: the event means something, rather than firing on every query."""
        from coa_serve.clients import sent_text as sent_text_module

        events: list[str] = []

        class _Recorder:
            def warning(self, event, **kw):
                events.append(event)

            def __getattr__(self, _):
                return lambda *a, **k: None

        executor, adapter, sent, enter = _jdbc_executor()
        with contextlib.ExitStack() as stack:
            enter(stack)
            stack.enter_context(patch.object(sent_text_module, "logger", _Recorder()))
            stack.enter_context(table_columns.request_grant_scope("ns", DENY_SSN))
            await executor.execute("SELECT id FROM orders", namespace="ns", data_source_id="d", max_rows=10)

        assert "sent_sql_grant_unavailable" not in events, events


class TestSealedAthenaKeepsWhatExecuteGaveIt:
    """The sealed Athena route must not lose behaviour by moving off ``execute``.

    ``execute_prepared`` was added so the sealed route submits the plan text
    unchanged. It reached Athena through ``execute`` before, so anything ``execute``
    provided had to be carried over deliberately: the ``revalidate_retry`` the
    connection retry calls, and the ``@instrumented`` wrapper that emits the
    ``client_call`` latency and error records. Both were raised in review as dropped.
    """

    def test_execute_prepared_is_instrumented_like_execute(self):
        from coa_serve.clients.athena import AthenaQueryExecutor

        # The decorator wraps the coroutine function, so the marker it sets is what
        # distinguishes a wrapped method from a bare one.
        prepared = AthenaQueryExecutor.execute_prepared
        plain = AthenaQueryExecutor.execute
        assert getattr(prepared, "__wrapped__", None) is not None, (
            "execute_prepared is not instrumented, so sealed runs emit no client_call records"
        )
        assert getattr(plain, "__wrapped__", None) is not None, "execute lost its instrumentation"

    async def test_execute_prepared_passes_a_revalidate_retry_to_the_connection_retry(self):
        from unittest.mock import AsyncMock, patch

        from coa_serve.clients import athena as athena_module
        from coa_serve.clients.athena import AthenaQueryExecutor

        with patch("boto3.client"), patch("boto3.resource"):
            executor = AthenaQueryExecutor(region="us-east-1", sources_table="t", workgroup="wg")
        executor._athena = MagicMock()
        executor._resolve_catalog_and_database = AsyncMock(  # type: ignore[method-assign]
            return_value=athena_module._CatalogContext(catalog="", database="db")
        )
        executor._authorize_qualified_references = AsyncMock(return_value=None)  # type: ignore[method-assign]
        executor._get_results = AsyncMock(return_value=([], [], False, []))  # type: ignore[method-assign]
        seen: dict = {}

        async def retry(sql, database, workgroup, catalog, timeout, *, revalidate_retry=None):
            seen["revalidate_retry"] = revalidate_retry
            return "q1"

        executor._run_with_connection_retry = retry  # type: ignore[method-assign]
        with table_columns.request_grant_scope("ns", DENY_SSN):
            await executor.execute_prepared(
                "SELECT id FROM orders", namespace="ns", data_source_id="d", max_rows=10, timeout_seconds=5
            )
        assert callable(seen.get("revalidate_retry")), (
            "execute_prepared submitted without a revalidate_retry, so a connection retry "
            "would resubmit without re-proving the source metadata"
        )
