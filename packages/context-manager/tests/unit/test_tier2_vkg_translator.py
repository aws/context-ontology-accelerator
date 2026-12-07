# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Unit tests for Tier 2 VKG translator (orchestration layer)."""

from __future__ import annotations

import hashlib
import time
from unittest.mock import AsyncMock, MagicMock, call

import pytest
from coa_common.constants import RESOURCE_PREFIX, StructuredBackend
from coa_serve.clients.athena import AthenaQueryError
from coa_serve.clients.base import QueryResult as ExecQueryResult
from coa_serve.clients.redshift_data import RedshiftQueryError
from coa_serve.clients.vkg import SparqlProjection, VKGClient, VKGResult, VKGTranslationError, VKGUnavailableError
from coa_serve.schema_visibility import FULL_VISIBILITY, NO_VISIBILITY, schema_visibility_scope
from coa_serve.served_version import ServedVersionReader
from coa_serve.tier2.ontop import vkg_translator as translator_module
from coa_serve.tier2.ontop.nl_to_sparql import TranslationResult
from coa_serve.tier2.ontop.strategy import OntopStrategy
from coa_serve.tier2.ontop.vkg_translator import (
    QUERY_COLUMN_MISSING,
    VKG_NO_MAPPING,
    MissingColumn,
    Tier2Status,
    Tier2Step,
    VKGTranslator,
)
from coa_serve.tier2.sql_firewall import (
    MASKED_SQL_LOG_CHARS,
    FirewallResult,
    NullCedarAuthorizer,
    SQLFirewall,
    masked_sql,
    truncate_for_log,
)
from coa_serve.tier2.strategy import StrategyContext, StrategyResult, StructuredQueryTier
from coa_serve.trace import TraceCollector
from structlog.testing import capture_logs

_TEST_VKG_ENDPOINT = "http://vkg.test-services.local:8080"


def _make_vkg_client(sql="SELECT 1", tables=None, error=None, projection=None, ontology_version="v2.1"):
    client = AsyncMock(spec=VKGClient)
    if error:
        client.translate.side_effect = error
    else:
        client.translate.return_value = VKGResult(
            sql=sql,
            dialect="postgresql",
            ontology_version=ontology_version,
            source_table_refs=tables or ["catalog.schema.orders"],
            projection=projection,
        )
    return client


def _make_translator(
    vkg_client=None, firewall=None, executor=None, sources_registry=None, served_versions=None, clock=None
):
    """Create a VKGTranslator with a mocked VKG client seeded for test namespaces."""
    translator = VKGTranslator(
        vkg_endpoint=_TEST_VKG_ENDPOINT,
        firewall=firewall or _make_firewall(),
        query_executor=executor or _make_executor(),
        sources_registry=sources_registry,
        served_versions=served_versions,
        **({"clock": clock} if clock else {}),
    )
    if vkg_client:
        translator._clients["demo"] = vkg_client
        translator._clients["target-ns-123"] = vkg_client
    return translator


def _make_firewall(denied=False, reason=None):
    fw = MagicMock(spec=SQLFirewall)
    fw.evaluate.return_value = FirewallResult(
        denied=denied,
        authorized_sql="SELECT 1" if not denied else "",
        reason=reason,
    )
    return fw


def _make_executor(rows=None, error=None, engine=""):
    executor = AsyncMock()
    if error:
        executor.execute.side_effect = error
    else:
        effective_rows = rows or [{"id": 1, "amount": 100}]
        # Derive columns from the rows, as the real executors do — hardcoding
        # them lets a test assert a projection over columns that the result
        # set does not actually contain.
        executor.execute.return_value = ExecQueryResult(
            rows=effective_rows,
            columns=list(effective_rows[0].keys()) if effective_rows else [],
            row_count=len(effective_rows),
            truncated=False,
            duration_ms=30,
            engine=engine,
        )
    return executor


@pytest.mark.unit
class TestVKGTranslatorSuccess:
    async def test_full_pipeline_success(self):
        vkg = _make_vkg_client(sql="SELECT id, amount FROM orders")
        fw = _make_firewall()
        executor = _make_executor()

        translator = _make_translator(vkg_client=vkg, firewall=fw, executor=executor)
        result = await translator.resolve("SELECT ?o WHERE { ?o a :Order }", namespace="demo")

        assert result.error is None
        assert result.query_result is not None
        assert result.query_result.rows == [{"id": 1, "amount": 100}]
        assert result.vkg_result is not None
        assert result.vkg_result.sql == "SELECT id, amount FROM orders"
        assert len(result.trace_steps) == 4  # vkg_translate + authorize + firewall + execute

    async def test_execute_trace_step_records_engine(self):
        """The ontop QUERY_EXECUTE trace step carries detail.engine (athena | redshift | jdbc)."""
        vkg = _make_vkg_client(sql="SELECT id, amount FROM orders")
        fw = _make_firewall()
        executor = _make_executor(engine="athena")

        translator = _make_translator(vkg_client=vkg, firewall=fw, executor=executor)
        result = await translator.resolve("SELECT ?o WHERE { ?o a :Order }", namespace="demo")

        exec_steps = [s for s in result.trace_steps if s.step == Tier2Step.QUERY_EXECUTE]
        assert exec_steps, "no QUERY_EXECUTE trace step recorded"
        detail = exec_steps[0].detail or {}
        assert detail.get("engine") == "athena", f"execute step must record detail.engine; got {detail!r}"

    async def test_trace_steps_recorded(self):
        translator = _make_translator(
            vkg_client=_make_vkg_client(),
            firewall=_make_firewall(),
            executor=_make_executor(),
        )
        result = await translator.resolve("SELECT ?s WHERE { ?s ?p ?o }", namespace="demo")

        step_names = [s.step for s in result.trace_steps]
        assert Tier2Step.VKG_COMPILE in step_names
        assert Tier2Step.VKG_AUTHORIZE in step_names
        assert Tier2Step.SQL_FIREWALL in step_names
        assert Tier2Step.QUERY_EXECUTE in step_names

        for step in result.trace_steps:
            assert step.status == Tier2Status.OK
            assert step.duration_ms >= 0

    async def test_translate_output_log_omits_sql_text(self):
        """CWE-532: the compiled SQL carries query-time literals (potential PII);
        vkg_translate_output logs its length, never the text."""
        import structlog.testing

        sql = "SELECT id FROM customers WHERE email = 'alice@example.com'"
        translator = _make_translator(
            vkg_client=_make_vkg_client(sql=sql), firewall=_make_firewall(), executor=_make_executor()
        )
        with structlog.testing.capture_logs() as logs:
            await translator.resolve("SELECT ?c WHERE { ?c a :Customer }", namespace="demo")
        event = next(log for log in logs if log["event"] == "vkg_translate_output")
        assert event["sql_length"] == len(sql)
        assert "sql_preview" not in event
        assert "alice@example.com" not in repr(logs)


@pytest.mark.unit
class TestVKGTranslatorErrors:
    async def test_vkg_translation_error(self):
        vkg = _make_vkg_client(error=VKGTranslationError("VKG returned 500"))
        translator = _make_translator(
            vkg_client=vkg,
            firewall=_make_firewall(),
            executor=_make_executor(),
        )
        result = await translator.resolve("SELECT ?s WHERE { ?s ?p ?o }", namespace="demo")

        assert result.error == "vkg_translation_error"
        assert result.query_result is None
        assert len(result.trace_steps) == 1
        assert result.trace_steps[0].status == Tier2Status.ERROR

    async def test_a_vkg_that_is_not_running_is_not_a_translation_error(self):
        """An unreachable or reloading VKG was reported as a query it could not translate."""
        vkg = _make_vkg_client(error=VKGUnavailableError("VKG request failed after 3 attempts: ConnectError"))
        executor = _make_executor()
        translator = _make_translator(vkg_client=vkg, firewall=_make_firewall(), executor=executor)
        result = await translator.resolve("SELECT ?s WHERE { ?s ?p ?o }", namespace="demo")

        assert result.error == "vkg_unavailable" and result.query_result is None
        assert [(s.step, s.status) for s in result.trace_steps] == [(Tier2Step.VKG_COMPILE, Tier2Status.ERROR)]
        executor.execute.assert_not_awaited()

    async def test_a_caller_that_stops_waiting_sees_the_steps_done_so_far(self):
        """A caller's deadline cannot tell a VKG that never answered from slow SQL otherwise."""
        steps: list = []
        translator = _make_translator(
            vkg_client=_make_vkg_client(), firewall=_make_firewall(), executor=_make_executor()
        )
        result = await translator.resolve("SELECT ?s WHERE { ?s ?p ?o }", namespace="demo", trace_steps=steps)

        assert result.trace_steps is steps and [s.step for s in steps][0] == Tier2Step.VKG_COMPILE

    async def test_firewall_denied(self):
        translator = _make_translator(
            vkg_client=_make_vkg_client(),
            firewall=_make_firewall(denied=True, reason="Table not allowed"),
            executor=_make_executor(),
        )
        result = await translator.resolve("SELECT ?s WHERE { ?s ?p ?o }", namespace="demo")

        assert result.error is not None
        assert "Firewall denied" in result.error
        assert result.query_result is None
        assert result.vkg_result is not None
        assert len(result.trace_steps) == 3  # vkg_translate + authorize + firewall

    async def test_firewall_denied_is_terminal_before_datasource_resolution(self):
        # A firewall deny is terminal before datasource resolution, even when VKG returns routing.
        vkg = AsyncMock(spec=VKGClient)
        vkg.translate.return_value = VKGResult(
            sql="SELECT 1",
            dialect="postgresql",
            ontology_version="v2.1",
            source_table_refs=["restricted.public.orders"],
            datasource_routing={"orders": {"datasourceId": "pg_main"}},
        )
        executor = _make_executor()
        translator = _make_translator(
            vkg_client=vkg,
            firewall=_make_firewall(denied=True, reason="Table not allowed"),
            executor=executor,
        )
        result = await translator.resolve("SELECT ?s WHERE { ?s ?p ?o }", namespace="demo")

        assert result.error is not None and "Firewall denied" in result.error
        assert result.firewall_result is not None and result.firewall_result.denied
        # The whole point: resolution/execution never ran on a deny.
        executor.execute.assert_not_awaited()
        assert len(result.trace_steps) == 3  # vkg_translate + authorize + firewall only

    async def test_execution_error(self):
        translator = _make_translator(
            vkg_client=_make_vkg_client(),
            firewall=_make_firewall(),
            executor=_make_executor(error=RuntimeError("DB connection failed")),
        )
        result = await translator.resolve("SELECT ?s WHERE { ?s ?p ?o }", namespace="demo")

        assert result.error == "query_execution_error"
        assert result.query_result is None
        assert result.vkg_result is not None
        assert result.firewall_result is not None

    async def test_an_executor_timeout_is_reported_as_a_timeout(self):
        from coa_serve.clients.athena import AthenaTimeoutError

        translator = _make_translator(
            vkg_client=_make_vkg_client(),
            firewall=_make_firewall(),
            executor=_make_executor(error=AthenaTimeoutError("Athena query q timed out after 20s")),
        )
        result = await translator.resolve("SELECT ?s WHERE { ?s ?p ?o }", namespace="demo")

        assert result.error == "query_timeout"
        assert result.query_result is None
        assert len(result.trace_steps) == 4  # vkg_translate + authorize + firewall + execute
        assert result.trace_steps[3].status == Tier2Status.ERROR

    async def test_firewall_error_exception(self):
        fw = MagicMock(spec=SQLFirewall)
        fw.evaluate.side_effect = RuntimeError("Firewall crash")

        translator = _make_translator(
            vkg_client=_make_vkg_client(),
            firewall=fw,
            executor=_make_executor(),
        )
        result = await translator.resolve("SELECT ?s WHERE { ?s ?p ?o }", namespace="demo")

        assert result.error == "firewall_error"
        assert result.query_result is None


# Ontop's SQL for two attributes of Member, the second read from a column a re-scan removed.
_MEMBER_SQL = 'SELECT V1."member_id" AS "member_id1m4", V1."home_state" AS "home_state1m2" FROM "member" V1'
_ATHENA_COLUMN_NOT_FOUND = (
    "Athena query FAILED: COLUMN_NOT_FOUND: line 1:40: Column 'v1.home_state' cannot be resolved "
    "or requester is not authorized to access requested resources"
)


def _direct_route_error(message: str) -> Exception:
    """What the direct route raises: asyncpg's error under SQLAlchemy's DBAPI adapter's and SQLAlchemy's own."""
    import asyncpg.exceptions
    import sqlalchemy.exc

    driver = asyncpg.exceptions.UndefinedColumnError(message)
    adapted = RuntimeError(f"{type(driver)}: {driver}")
    adapted.__cause__ = driver
    error = sqlalchemy.exc.ProgrammingError(_MEMBER_SQL, {}, adapted)
    error.__cause__ = adapted
    return error


def _member_translator(error: Exception, sql: str = _MEMBER_SQL) -> VKGTranslator:
    """A translator whose executor fails ``sql`` (what the firewall hands on) with ``error``."""
    fw = MagicMock(spec=SQLFirewall)
    fw.evaluate.return_value = FirewallResult(denied=False, authorized_sql=sql)
    return _make_translator(
        vkg_client=_make_vkg_client(sql=sql, tables=["member"]), firewall=fw, executor=_make_executor(error=error)
    )


@pytest.mark.unit
class TestVKGTranslatorColumnMissing:
    """A re-scan removed a column the deployed version still maps: the engine refuses the SQL that reads it.

    That is not a source that is down, so it gets its own error, with the column and, when the SQL's
    aliases tell, its table. The trace reaches the client, so it says why without naming either.
    """

    @pytest.mark.parametrize(
        ("error", "table"),
        [
            (AthenaQueryError(_ATHENA_COLUMN_NOT_FOUND), "member"),
            # Redshift's Data API, and Redshift over the direct route.
            (
                RedshiftQueryError('Redshift statement FAILED: ERROR: column "home_state" does not exist in v1'),
                "member",
            ),
            (_direct_route_error('column "home_state" does not exist in v1'), "member"),
            # PostgreSQL over the direct route, for a qualified name and for a bare one.
            (_direct_route_error("column v1.home_state does not exist"), "member"),
            (_direct_route_error('column "home_state" does not exist'), None),
            (
                AthenaQueryError(
                    "Athena query FAILED: COLUMN_NOT_FOUND: line 1:8: Column 'home_state' cannot be resolved"
                ),
                None,
            ),
            # An alias the SQL handed on does not have (the Athena executor renames one that collides).
            (AthenaQueryError(_ATHENA_COLUMN_NOT_FOUND.replace("'v1.", "'v1_t.")), None),
        ],
        ids=[
            "athena",
            "redshift data api",
            "redshift",
            "postgresql",
            "postgresql bare",
            "athena bare",
            "renamed alias",
        ],
    )
    async def test_a_column_the_source_lacks_is_its_own_error(self, error, table):
        result = await _member_translator(error).resolve("SELECT ?m ?s WHERE { }", namespace="demo")

        assert result.error == QUERY_COLUMN_MISSING and result.query_result is None
        assert result.missing_column == MissingColumn(column="home_state", table=table)
        execute = result.trace_steps[-1]
        assert (execute.step, execute.status) == (Tier2Step.QUERY_EXECUTE, Tier2Status.ERROR)
        assert execute.detail == {"error": type(error).__name__, "reason": "column_missing"}

    async def test_the_table_is_read_from_the_statement_the_executor_got(self):
        sql = 'SELECT m."home_state" AS "s" FROM "cdw"."public"."member" AS m JOIN "claim" AS c ON m."id" = c."member"'
        result = await _member_translator(
            AthenaQueryError(
                "Athena query FAILED: COLUMN_NOT_FOUND: line 1:8: Column 'm.home_state' cannot be resolved"
            ),
            sql=sql,
        ).resolve("SELECT ?s WHERE { }", namespace="demo")

        assert result.missing_column == MissingColumn(column="home_state", table="member")

    async def test_an_alias_two_tables_share_names_no_table(self):
        sql = 'SELECT V1."home_state" FROM "member" V1 UNION ALL SELECT V1."home_state" FROM "prospect" V1'
        result = await _member_translator(AthenaQueryError(_ATHENA_COLUMN_NOT_FOUND), sql=sql).resolve(
            "SELECT ?s WHERE { }", namespace="demo"
        )

        assert result.error == QUERY_COLUMN_MISSING
        assert result.missing_column == MissingColumn(column="home_state", table=None)

    @pytest.mark.parametrize(
        "message",
        [
            "Athena query FAILED: TABLE_NOT_FOUND: line 1:20: Table 'awsdatacatalog.cdw.member' does not exist",
            # The words inside a name another error quotes, and behind another error code.
            "Athena query FAILED: GENERIC_INTERNAL_ERROR: Table 'COLUMN_NOT_FOUND: Column 'x' cannot be resolved'",
            'Redshift statement FAILED: ERROR: relation "member" does not exist',
            'Redshift statement FAILED: ERROR: column "home_state" is of type integer but expression is of type text',
        ],
    )
    async def test_any_other_engine_error_still_could_not_run(self, message):
        error = AthenaQueryError(message) if message.startswith("Athena") else RedshiftQueryError(message)
        result = await _member_translator(error).resolve("SELECT ?s WHERE { }", namespace="demo")

        assert result.error == "query_execution_error" and result.missing_column is None
        assert result.trace_steps[-1].detail == {"error": type(error).__name__}

    async def test_the_words_inside_the_sql_sqlalchemy_quotes_are_not_the_engine_s(self):
        """SQLAlchemy's message carries the statement, and a query's literal can say anything."""
        import sqlalchemy.exc

        literal = "FAILED: COLUMN_NOT_FOUND: line 1:1: Column 'v1.home_state' cannot be resolved"
        error = sqlalchemy.exc.ProgrammingError(f"SELECT '{literal}' FROM \"member\" V1", {}, RuntimeError("boom"))
        result = await _member_translator(error).resolve("SELECT ?s WHERE { }", namespace="demo")

        assert result.error == "query_execution_error" and result.missing_column is None

    async def test_a_timeout_stays_a_timeout(self):
        from coa_serve.clients.athena import AthenaTimeoutError

        result = await _member_translator(AthenaTimeoutError("Athena query q timed out after 20s")).resolve(
            "SELECT ?s WHERE { }", namespace="demo"
        )

        assert result.error == "query_timeout" and result.missing_column is None

    async def test_the_ontop_strategy_neither_retries_it_nor_names_the_column_in_its_trace(self):
        """Not a SPARQL problem, so no second model call; serve's question goes on down the chain as before."""
        strategy = _ontop_strategy(_member_translator(AthenaQueryError(_ATHENA_COLUMN_NOT_FOUND)))
        context = StrategyContext(profile={"userId": "u"}, options={}, trace=TraceCollector())

        assert await strategy.resolve("How many members live in California?", "demo", context) is None

        strategy._nl_to_sparql.translate.assert_awaited_once()
        assert not [s for s in context.trace.steps if s.step == "t2.vkg.retry"]
        assert [s.detail for s in context.trace.steps if s.step == Tier2Step.QUERY_EXECUTE] == [
            {"error": "AthenaQueryError", "reason": "column_missing"}
        ]


def _served(*versions: str, error: Exception | None = None):
    """A stand-in for the reader of the ontology versions Neptune serves."""
    reader = AsyncMock()
    if error:
        reader.versions.side_effect = error
    else:
        reader.versions.return_value = frozenset(versions)
    return reader


_TEMPLATE = "https://ontology-workbench.local/{namespace}"


class _Neptune:
    """Serves one published version until a deploy swaps it, counting the reads that reach it."""

    def __init__(self, version: str) -> None:
        self.version = version
        self.reads = 0

    async def query(self, sparql: str, **_kwargs):
        self.reads += 1
        return [{"v": self.version}]


@pytest.mark.unit
class TestVKGTranslatorVersionSkew:
    """After a deploy the VKG task reloads on its own, and a failed reload keeps the old
    task serving. Meanwhile the T-Box prompt names the new version's IRIs while Ontop
    compiles against the old mapping, so its SQL answers a different ontology. The
    translate response names the version Ontop loaded; when it parses and differs from
    the one Neptune serves, the translator stops before the firewall."""

    async def test_a_vkg_on_another_version_is_a_skew_and_nothing_runs(self):
        fw, executor = _make_firewall(), _make_executor()
        reader = _served("v2")
        translator = _make_translator(
            vkg_client=_make_vkg_client(ontology_version="v1"), firewall=fw, executor=executor, served_versions=reader
        )

        result = await translator.resolve("SELECT ?o WHERE { ?o a :PurchaseOrder }", namespace="demo")

        assert result.error == "vkg_version_skew"
        assert result.query_result is None
        fw.evaluate.assert_not_called()
        executor.execute.assert_not_called()
        # The kept read is confirmed by a fresh one before the translation is refused.
        assert reader.versions.await_args_list == [call("demo"), call("demo", fresh=True)]
        (step,) = result.trace_steps
        assert (step.step, step.status) == (Tier2Step.VKG_COMPILE, Tier2Status.ERROR)
        assert step.detail == {
            "error": "vkg_version_skew",
            "reason": "The VKG still serves v1; the ontology is v2.",
            "vkgVersion": "v1",
            "ontologyVersion": "v2",
        }

    async def test_the_same_version_runs_as_before(self):
        translator = _make_translator(vkg_client=_make_vkg_client(ontology_version="v2"), served_versions=_served("v2"))

        result = await translator.resolve("SELECT ?o WHERE { ?o a :PurchaseOrder }", namespace="demo")

        assert result.error is None and result.query_result is not None
        assert [s.status for s in result.trace_steps] == [Tier2Status.OK] * 4

    @pytest.mark.parametrize("vkg_version", ["unknown", "none", "latest", "v2.1", "2026-10-15T00:00:00Z", ""])
    async def test_a_vkg_version_that_does_not_parse_is_not_compared(self, vkg_version):
        translator = _make_translator(
            vkg_client=_make_vkg_client(ontology_version=vkg_version), served_versions=_served("v2")
        )

        result = await translator.resolve("SELECT ?o WHERE { ?o a :Order }", namespace="demo")

        assert result.error is None and result.query_result is not None

    @pytest.mark.parametrize("served", [(), ("v1", "v2")])
    async def test_a_namespace_without_exactly_one_published_version_is_not_compared(self, served):
        translator = _make_translator(
            vkg_client=_make_vkg_client(ontology_version="v1"), served_versions=_served(*served)
        )

        result = await translator.resolve("SELECT ?o WHERE { ?o a :Order }", namespace="demo")

        assert result.error is None and result.query_result is not None

    async def test_an_unreadable_neptune_version_is_not_compared(self):
        translator = _make_translator(
            vkg_client=_make_vkg_client(ontology_version="v1"), served_versions=_served(error=TimeoutError())
        )

        result = await translator.resolve("SELECT ?o WHERE { ?o a :Order }", namespace="demo")

        assert result.error is None and result.query_result is not None

    async def test_a_failed_confirming_read_is_not_compared(self):
        reader = AsyncMock()
        reader.versions.side_effect = [frozenset({"v2"}), TimeoutError()]
        translator = _make_translator(vkg_client=_make_vkg_client(ontology_version="v1"), served_versions=reader)

        result = await translator.resolve("SELECT ?o WHERE { ?o a :Order }", namespace="demo")

        assert result.error is None and result.query_result is not None

    async def test_a_read_kept_from_before_a_deploy_the_vkg_already_loaded_is_not_a_skew(self):
        """The reader keeps a read for a minute, and the VKG can finish reloading inside it."""
        neptune = _Neptune("v1")
        reader = ServedVersionReader(neptune, graph_uri_template=_TEMPLATE)
        translator = _make_translator(vkg_client=_make_vkg_client(ontology_version="v1"), served_versions=reader)
        assert (await translator.resolve("SELECT ?o WHERE { ?o a :Order }", namespace="demo")).error is None

        # The deploy swaps Neptune to v2, and the VKG has loaded v2 before the kept read expires.
        neptune.version = "v2"
        translator._clients["demo"] = _make_vkg_client(ontology_version="v2")
        result = await translator.resolve("SELECT ?o WHERE { ?o a :PurchaseOrder }", namespace="demo")

        assert result.error is None and result.query_result is not None
        assert neptune.reads == 2

    async def test_a_skew_names_the_version_the_fresh_read_finds(self):
        neptune = _Neptune("v1")
        reader = ServedVersionReader(neptune, graph_uri_template=_TEMPLATE)
        await reader.versions("demo")  # kept from before the deploy
        neptune.version = "v3"
        translator = _make_translator(vkg_client=_make_vkg_client(ontology_version="v2"), served_versions=reader)

        result = await translator.resolve("SELECT ?o WHERE { ?o a :PurchaseOrder }", namespace="demo")

        assert result.error == "vkg_version_skew"
        assert result.trace_steps[0].detail["reason"] == "The VKG still serves v2; the ontology is v3."

    async def test_a_matching_version_is_read_once_for_many_queries(self):
        neptune = _Neptune("v2")
        translator = _make_translator(
            vkg_client=_make_vkg_client(ontology_version="v2"),
            served_versions=ServedVersionReader(neptune, graph_uri_template=_TEMPLATE),
        )

        for _ in range(3):
            assert (await translator.resolve("SELECT ?o WHERE { ?o a :Order }", namespace="demo")).error is None

        assert neptune.reads == 1

    async def test_a_confirmed_skew_is_kept_for_its_namespace_for_half_a_minute(self):
        """So the Ontop strategy can skip what a translation costs while the skew lasts (known_skew)."""
        now = [0.0]
        reader = _served("v2")
        translator = _make_translator(
            vkg_client=_make_vkg_client(ontology_version="v1"), served_versions=reader, clock=lambda: now[0]
        )

        result = await translator.resolve("SELECT ?o WHERE { ?o a :PurchaseOrder }", namespace="demo")

        assert translator.known_skew("demo") == result.trace_steps[0].detail
        assert translator.known_skew("demo")["reason"] == "The VKG still serves v1; the ontology is v2."
        assert translator.known_skew("target-ns-123") is None
        now[0] = 29.0
        assert translator.known_skew("demo") is not None
        now[0] = 30.0
        assert translator.known_skew("demo") is None
        assert reader.versions.await_count == 2  # the kept skew is read without asking Neptune

    async def test_a_matching_version_keeps_no_skew(self):
        translator = _make_translator(vkg_client=_make_vkg_client(ontology_version="v2"), served_versions=_served("v2"))

        assert (await translator.resolve("SELECT ?o WHERE { ?o a :Order }", namespace="demo")).error is None
        assert translator.known_skew("demo") is None

    async def test_resolve_still_translates_while_a_skew_is_kept(self):
        """The query console translates each query, so it sees the deployed version as soon as the VKG loads it."""
        neptune = _Neptune("v2")
        reader = ServedVersionReader(neptune, graph_uri_template=_TEMPLATE)
        translator = _make_translator(vkg_client=_make_vkg_client(ontology_version="v1"), served_versions=reader)
        first = await translator.resolve("SELECT ?o WHERE { ?o a :Order }", namespace="demo")
        assert first.error == "vkg_version_skew"

        # The reload lands: the VKG now serves v2.
        translator._clients["demo"] = _make_vkg_client(ontology_version="v2")
        result = await translator.resolve("SELECT ?o WHERE { ?o a :Order }", namespace="demo")

        assert result.error is None and result.query_result is not None
        assert translator.known_skew("demo") is not None  # forgotten on time alone

    async def test_against_the_deployed_graph(self):
        from .deployed_graph import NS, TEMPLATE, designer_v2_dataset, neptune_over

        reader = ServedVersionReader(neptune_over(designer_v2_dataset()), graph_uri_template=TEMPLATE)
        vkg = _make_vkg_client(ontology_version="v1")
        translator = _make_translator(served_versions=reader)
        translator._clients[NS] = vkg

        result = await translator.resolve("SELECT ?o WHERE { ?o a :PurchaseOrder }", namespace=NS)

        assert result.error == "vkg_version_skew"
        assert result.trace_steps[0].detail["reason"] == "The VKG still serves v1; the ontology is v2."


# What Ontop 5.5.0 answers when no table mapping matches the query: its empty plan, which the VKG
# passes on as it is, or for an aggregate its one-row placeholder. An ASK over a mapped class also
# selects uselessVariable, from the class's table, and a real query can hold a filler table of that
# name next to its own tables.
_EMPTY_PLAN = VKGResult(sql="ans1(c, t)\nEMPTY [c, t]", dialect="trino", ontology_version="v2")
_PLACEHOLDER = VKGResult(
    sql="SELECT 1 AS uselessVariable FROM (SELECT 1) AS tdummy", dialect="trino", ontology_version="v2"
)
_ASK_OVER_A_MAPPED_CLASS = VKGResult(
    sql='SELECT 1 AS uselessVariable FROM "orders" AS V1 LIMIT 1',
    dialect="trino",
    ontology_version="v2",
    source_table_refs=["orders"],
)
_WITH_A_FILLER_TABLE = VKGResult(
    sql=(
        "SELECT v1.region, COUNT(*) AS orders FROM orders v1 "
        "CROSS JOIN (SELECT 1 AS uselessVariable) tdummy GROUP BY v1.region"
    ),
    dialect="trino",
    ontology_version="v2",
    source_table_refs=["orders"],
)


@pytest.mark.unit
class TestVKGTranslatorWithoutTable:
    @staticmethod
    def _vkg(answer: VKGResult) -> AsyncMock:
        client = AsyncMock(spec=VKGClient)
        client.translate.return_value = answer
        return client

    @pytest.mark.parametrize("answer", [_EMPTY_PLAN, _PLACEHOLDER], ids=["empty plan", "placeholder"])
    async def test_the_console_s_query_stops_before_the_firewall(self, answer):
        fw, executor = _make_firewall(), _make_executor()
        translator = _make_translator(vkg_client=self._vkg(answer), firewall=fw, executor=executor)

        result = await translator.resolve("SELECT ?c WHERE { }", namespace="demo", refuse_without_table=True)

        assert result.error == VKG_NO_MAPPING and result.query_result is None
        assert [s.step for s in result.trace_steps] == [Tier2Step.VKG_COMPILE]
        fw.evaluate.assert_not_called()
        executor.execute.assert_not_called()

    async def test_an_ask_over_a_mapped_class_reads_its_table_and_runs(self):
        executor = _make_executor()
        translator = _make_translator(vkg_client=self._vkg(_ASK_OVER_A_MAPPED_CLASS), executor=executor)

        result = await translator.resolve("ASK { ?o a :Orders }", namespace="demo", refuse_without_table=True)

        assert result.error is None
        executor.execute.assert_called_once()

    async def test_a_real_query_with_a_filler_table_reads_its_tables_and_runs(self):
        executor = _make_executor()
        translator = _make_translator(vkg_client=self._vkg(_WITH_A_FILLER_TABLE), executor=executor)

        result = await translator.resolve("SELECT ?r WHERE { }", namespace="demo", refuse_without_table=True)

        assert result.error is None
        executor.execute.assert_called_once()

    async def test_without_the_flag_both_answers_go_on_to_the_firewall(self):
        # The default: the empty plan is not SQL, so the firewall fails on it; the placeholder runs.
        firewall = SQLFirewall(NullCedarAuthorizer())
        translator = _make_translator(vkg_client=self._vkg(_EMPTY_PLAN), firewall=firewall)
        assert (await translator.resolve("SELECT ?c WHERE { }", namespace="demo")).error == "firewall_error"

        executor = _make_executor(rows=[{"uselessvariable": 1}])
        translator = _make_translator(vkg_client=self._vkg(_PLACEHOLDER), executor=executor)
        result = await translator.resolve("SELECT ?c WHERE { }", namespace="demo")
        assert result.error is None and result.query_result.rows == [{"uselessvariable": 1}]


def _ontop_strategy(translator: VKGTranslator) -> OntopStrategy:
    nl_to_sparql = AsyncMock()
    nl_to_sparql.translate.return_value = TranslationResult(
        sparql="SELECT (COUNT(?c) AS ?n) WHERE { ?c a <http://e/o#GoldCustomer> }", confidence=0.8, valid=True
    )
    return OntopStrategy(nl_to_sparql=nl_to_sparql, vkg_translator=translator)


@pytest.mark.unit
class TestOntopStrategyWithoutTable:
    """The Ontop strategy decides a translation that reads no table before the SQL firewall.

    The firewall refuses a statement that reads no table to a caller without ``viewSource``; run
    there, Ontop's placeholder would end a schema-blind caller's whole request with 403 instead of
    passing the question on.
    """

    @staticmethod
    def _translator(answer: VKGResult) -> tuple[VKGTranslator, AsyncMock]:
        client = AsyncMock(spec=VKGClient)
        client.translate.return_value = answer
        executor = _make_executor(rows=[{"uselessvariable": 1}])
        return _make_translator(
            vkg_client=client, firewall=SQLFirewall(NullCedarAuthorizer()), executor=executor
        ), executor

    @pytest.mark.parametrize("visibility", [NO_VISIBILITY, FULL_VISIBILITY], ids=["schema-blind", "full"])
    async def test_the_placeholder_comes_back_marked_no_table_without_running(self, visibility):
        translator, executor = self._translator(_PLACEHOLDER)
        context = StrategyContext(profile={"userId": "u"}, options={}, trace=TraceCollector())

        with schema_visibility_scope("demo", visibility):
            result = await _ontop_strategy(translator).resolve("How many gold customers?", "demo", context)

        assert result is not None and result.no_table
        assert result.rows == [{"uselessVariable": "1"}] and result.sql == _PLACEHOLDER.sql
        executor.execute.assert_not_called()
        assert [(s.step, s.status) for s in context.trace.steps if s.step == "t2.vkg.execute"] == [
            ("t2.vkg.execute", "skipped")
        ]

    async def test_the_empty_plan_answers_nothing(self):
        translator, executor = self._translator(_EMPTY_PLAN)
        context = StrategyContext(profile={"userId": "u"}, options={}, trace=TraceCollector())

        with schema_visibility_scope("demo", NO_VISIBILITY):
            assert await _ontop_strategy(translator).resolve("q", "demo", context) is None
        executor.execute.assert_not_called()

    @pytest.mark.parametrize(
        ("answer", "answers"), [(_PLACEHOLDER, True), (_EMPTY_PLAN, False)], ids=["placeholder", "empty plan"]
    )
    async def test_a_retry_that_reads_no_table(self, answer, answers):
        client = AsyncMock(spec=VKGClient)
        client.translate.side_effect = [VKGTranslationError("Cannot translate the SPARQL fragment"), answer]
        translator = _make_translator(vkg_client=client, firewall=SQLFirewall(NullCedarAuthorizer()))
        strategy = _ontop_strategy(translator)
        strategy._nl_to_sparql.translate.side_effect = [
            TranslationResult(sparql="SELECT ?c WHERE { ?c a <http://e/o#GoldCustomer> }", confidence=0.8, valid=True)
        ] * 2
        context = StrategyContext(profile={"userId": "u"}, options={}, trace=TraceCollector())

        with schema_visibility_scope("demo", NO_VISIBILITY):
            result = await strategy.resolve("q", "demo", context)

        retry = [s.status for s in context.trace.steps if s.step == "t2.vkg.retry"]
        if answers:
            assert result is not None and result.no_table and retry == ["success"]
        else:
            assert result is None and retry == ["failed"]

    async def test_the_chain_moves_past_it_for_a_schema_blind_caller(self):
        translator, _ = self._translator(_PLACEHOLDER)
        nl = MagicMock()
        nl.name = "nl_to_sql"
        nl.supported_backends = frozenset({StructuredBackend.SQL})
        nl.resolve = AsyncMock(
            return_value=StrategyResult(
                sql="SELECT 2",
                rows=[{"n": 2}],
                columns=["n"],
                confidence=0.8,
                strategy_name="nl_to_sql",
                trace_steps=[],
                row_count=1,
                truncated=False,
            )
        )
        context = StrategyContext(profile={"userId": "u"}, options={}, trace=TraceCollector())

        with schema_visibility_scope("demo", NO_VISIBILITY):
            tier = StructuredQueryTier(strategies=[_ontop_strategy(translator), nl])
            result = await tier.resolve("How many gold customers?", "demo", context, option="ontop_first")

        assert result is not None and result.strategy_name == "nl_to_sql"
        assert [s.detail for s in context.trace.steps if s.step == "t2.vkg.failed"] == [
            {"strategy": "ontop", "reason": "degenerate_no_mapping", "confidence": 0.8}
        ]


@pytest.mark.unit
class TestVKGTranslatorDataSourceInference:
    async def test_single_catalog_inferred(self):
        vkg = _make_vkg_client(tables=["mydb.public.orders", "mydb.public.customers"])
        executor = _make_executor()

        translator = _make_translator(vkg_client=vkg, firewall=_make_firewall(), executor=executor)
        await translator.resolve("SELECT ?s WHERE { ?s ?p ?o }", namespace="demo")

        executor.execute.assert_called_once()
        call_kwargs = executor.execute.call_args.kwargs
        assert call_kwargs["data_source_id"] == "mydb"

    async def test_multiple_catalogs_returns_empty(self):
        vkg = _make_vkg_client(tables=["db1.schema.t1", "db2.schema.t2"])
        executor = _make_executor()

        translator = _make_translator(vkg_client=vkg, firewall=_make_firewall(), executor=executor)
        await translator.resolve("SELECT ?s WHERE { ?s ?p ?o }", namespace="demo")

        call_kwargs = executor.execute.call_args.kwargs
        assert call_kwargs["data_source_id"] == ""

    async def test_explicit_data_source_overrides_inference(self):
        vkg = _make_vkg_client(tables=["mydb.public.orders"])
        executor = _make_executor()

        translator = _make_translator(vkg_client=vkg, firewall=_make_firewall(), executor=executor)
        await translator.resolve(
            "SELECT ?s WHERE { ?s ?p ?o }",
            namespace="demo",
            data_source_id="override-ds",
        )

        call_kwargs = executor.execute.call_args.kwargs
        assert call_kwargs["data_source_id"] == "override-ds"

    async def test_datasource_routing_used_over_prefix_heuristic(self):
        """datasourceRouting provides deterministic resolution over prefix parsing."""
        vkg_client = AsyncMock(spec=VKGClient)
        vkg_client.translate.return_value = VKGResult(
            sql="SELECT 1",
            dialect="trino",
            ontology_version="v1",
            source_table_refs=["income"],
            datasource_routing={"income": {"datasourceId": "ds-abc-123", "sourceSchema": "public"}},
        )
        executor = _make_executor()

        translator = _make_translator(vkg_client=vkg_client, firewall=_make_firewall(), executor=executor)
        await translator.resolve("SELECT ?s WHERE { ?s ?p ?o }", namespace="demo")

        call_kwargs = executor.execute.call_args.kwargs
        assert call_kwargs["data_source_id"] == "ds-abc-123"

    async def test_default_data_source_id_triggers_inference(self):
        """Passing "default" as data_source_id should not short-circuit inference."""
        vkg_client = AsyncMock(spec=VKGClient)
        vkg_client.translate.return_value = VKGResult(
            sql="SELECT 1",
            dialect="trino",
            ontology_version="v1",
            source_table_refs=["loan"],
            datasource_routing={"loan": {"datasourceId": "ds-from-routing", "sourceSchema": "public"}},
        )
        executor = _make_executor()

        translator = _make_translator(vkg_client=vkg_client, firewall=_make_firewall(), executor=executor)
        await translator.resolve(
            "SELECT ?s WHERE { ?s ?p ?o }",
            namespace="demo",
            data_source_id="default",
        )

        call_kwargs = executor.execute.call_args.kwargs
        assert call_kwargs["data_source_id"] == "ds-from-routing"

    async def test_empty_data_source_id_triggers_inference(self):
        """Empty string data_source_id should trigger inference."""
        vkg_client = AsyncMock(spec=VKGClient)
        vkg_client.translate.return_value = VKGResult(
            sql="SELECT 1",
            dialect="trino",
            ontology_version="v1",
            source_table_refs=["account"],
            datasource_routing={"account": {"datasourceId": "ds-inferred", "sourceSchema": "public"}},
        )
        executor = _make_executor()

        translator = _make_translator(vkg_client=vkg_client, firewall=_make_firewall(), executor=executor)
        await translator.resolve(
            "SELECT ?s WHERE { ?s ?p ?o }",
            namespace="demo",
            data_source_id="",
        )

        call_kwargs = executor.execute.call_args.kwargs
        assert call_kwargs["data_source_id"] == "ds-inferred"

    async def test_datasource_routing_multiple_sources_returns_empty(self):
        """Multiple distinct datasourceIds in routing → empty (cross-source)."""
        vkg_client = AsyncMock(spec=VKGClient)
        vkg_client.translate.return_value = VKGResult(
            sql="SELECT 1",
            dialect="trino",
            ontology_version="v1",
            source_table_refs=["T1", "T2"],
            datasource_routing={
                "T1": {"datasourceId": "ds-1", "sourceSchema": "public"},
                "T2": {"datasourceId": "ds-2", "sourceSchema": "analytics"},
            },
        )
        executor = _make_executor()

        translator = _make_translator(vkg_client=vkg_client, firewall=_make_firewall(), executor=executor)
        await translator.resolve("SELECT ?s WHERE { ?s ?p ?o }", namespace="demo")

        call_kwargs = executor.execute.call_args.kwargs
        assert call_kwargs["data_source_id"] == ""


@pytest.mark.unit
class TestVKGTranslatorCrossSourceQualification:
    """Cross-source SQL must be catalog-qualified before execution.

    Bare table names execute against Athena's single pinned (Catalog, Database)
    pair, so every table outside that pair fails TABLE_NOT_FOUND. The translator
    rewrites such SQL to catalog.schema.table AFTER authorization.
    """

    _SQL = "SELECT a.id FROM claims a JOIN policies b ON a.id = b.claim_id"

    def _firewall(self):
        fw = MagicMock(spec=SQLFirewall)
        fw.evaluate.return_value = FirewallResult(denied=False, authorized_sql=self._SQL, reason=None)
        return fw

    def _vkg(self, routing):
        client = AsyncMock(spec=VKGClient)
        client.translate.return_value = VKGResult(
            sql=self._SQL,
            dialect="trino",
            ontology_version="v1",
            source_table_refs=list(routing),
            datasource_routing=routing,
        )
        return client

    def _registry(self, sources):
        reg = AsyncMock()
        reg.get_source.side_effect = lambda namespace, data_source_id: sources.get(data_source_id, {})
        return reg

    async def test_firewall_sees_the_unqualified_sql(self):
        """The rewrite MUST run downstream of authorization.

        Database-qualified allowlist/denylist entries and Cedar see the references
        the SQL makes. Qualifying first would silently change what they match
        on, which is an authorization change disguised as a formatting change.
        Asserting the
        firewall's actual argument makes the ordering executable rather than a
        comment.
        """
        routing = {
            "claims": {"datasourceId": "ds-pg", "sourceSchema": "public"},
            "policies": {"datasourceId": "ds-glue", "sourceSchema": "insurance"},
        }
        fw = self._firewall()
        executor = _make_executor()
        translator = _make_translator(
            vkg_client=self._vkg(routing),
            firewall=fw,
            executor=executor,
            sources_registry=self._registry(
                {
                    "ds-pg": {"athenaDataCatalogName": "pg_cat"},
                    "ds-glue": {"glueDatabaseName": "insurance"},
                }
            ),
        )
        await translator.resolve("SELECT ?s WHERE { ?s ?p ?o }", namespace="demo")

        assert fw.evaluate.call_args.args[0] == self._SQL
        # ...and the executor got the rewritten form, so the two really did differ.
        assert executor.execute.call_args.args[0] != self._SQL

    async def test_cross_source_sql_is_qualified_before_execute(self):
        routing = {
            "claims": {"datasourceId": "ds-pg", "sourceSchema": "public"},
            "policies": {"datasourceId": "ds-glue", "sourceSchema": "insurance"},
        }
        executor = _make_executor()
        translator = _make_translator(
            vkg_client=self._vkg(routing),
            firewall=self._firewall(),
            executor=executor,
            sources_registry=self._registry(
                {
                    "ds-pg": {"athenaDataCatalogName": "pg_cat"},
                    "ds-glue": {"glueDatabaseName": "insurance"},
                }
            ),
        )
        await translator.resolve("SELECT ?s WHERE { ?s ?p ?o }", namespace="demo")

        executed = executor.execute.call_args.args[0].replace('"', "")
        assert "pg_cat.public.claims" in executed
        assert "awsdatacatalog.insurance.policies" in executed
        # Cross-source → no single source pinned; the qualified names route it.
        assert executor.execute.call_args.kwargs["data_source_id"] == ""

    async def test_reported_executed_sql_is_the_statement_the_executor_ran(self):
        """``queryUsed`` must show the statement that RAN, not Ontop's translate output.

        These diverge exactly when cross-source qualification applies.
        """
        routing = {
            "claims": {"datasourceId": "ds-pg", "sourceSchema": "public"},
            "policies": {"datasourceId": "ds-glue", "sourceSchema": "insurance"},
        }
        executor = _make_executor()
        translator = _make_translator(
            vkg_client=self._vkg(routing),
            firewall=self._firewall(),
            executor=executor,
            sources_registry=self._registry(
                {
                    "ds-pg": {"athenaDataCatalogName": "pg_cat"},
                    "ds-glue": {"glueDatabaseName": "insurance"},
                }
            ),
        )
        result = await translator.resolve("SELECT ?s WHERE { ?s ?p ?o }", namespace="demo")

        assert result.executed_sql == executor.execute.call_args.args[0]
        assert result.executed_sql != self._SQL, "executed_sql still holds the un-qualified translate output"

    async def test_reported_executed_sql_is_the_engine_s_statement_when_the_executor_names_it(self):
        """The executor adds its row cap (and may transpile); 'SQL that ran' did not show it."""
        ran = "SELECT a.id FROM claims a JOIN policies b ON a.id = b.claim_id\nLIMIT 1001"
        executor = _make_executor()
        executor.execute.return_value = ExecQueryResult(
            rows=[{"id": 1}], columns=["id"], row_count=1, truncated=False, sql=ran
        )
        projection = SparqlProjection(select_vars=["s"], var_to_column={"s": "id"})
        translator = _make_translator(
            vkg_client=_make_vkg_client(sql=self._SQL, projection=projection),
            firewall=self._firewall(),
            executor=executor,
        )
        result = await translator.resolve("SELECT ?s WHERE { ?s ?p ?o }", namespace="demo", max_rows=1001)

        assert result.query_result is not None and result.query_result.rows == [{"s": 1}]  # projected
        assert result.executed_sql == ran

    async def test_single_source_sql_reaches_executor_verbatim(self):
        """No regression on the path that already works."""
        routing = {
            "claims": {"datasourceId": "ds-pg", "sourceSchema": "public"},
            "policies": {"datasourceId": "ds-pg", "sourceSchema": "public"},
        }
        executor = _make_executor()
        translator = _make_translator(
            vkg_client=self._vkg(routing),
            firewall=self._firewall(),
            executor=executor,
            sources_registry=self._registry({"ds-pg": {"athenaDataCatalogName": "pg_cat"}}),
        )
        await translator.resolve("SELECT ?s WHERE { ?s ?p ?o }", namespace="demo")

        assert executor.execute.call_args.args[0] == self._SQL
        assert executor.execute.call_args.kwargs["data_source_id"] == "ds-pg"

    async def test_single_source_synthetic_schema_is_restored_before_execute(self):
        """A SINGLE-source query over a shared table name still needs a rewrite.

        When two datasources both expose ``public.customers``, the inducer mints a
        synthetic schema token for the mapping and the H2 validation schema so the
        two logical tables stay distinct. That token names nothing in the real
        database. A one-table query never spans sources, so it never reaches the
        cross-source qualifier — restoration therefore runs unconditionally, or the
        mapping change breaks every single-source query over the shared table.
        """
        routing = {"public__2f77729f.customers": {"datasourceId": "ds-pg", "sourceSchema": "public"}}
        translated = 'SELECT id FROM "public__2f77729f"."customers"'
        fw = MagicMock(spec=SQLFirewall)
        fw.evaluate.return_value = FirewallResult(denied=False, authorized_sql=translated, reason=None)
        executor = _make_executor()
        translator = _make_translator(
            vkg_client=self._vkg(routing),
            firewall=fw,
            executor=executor,
            sources_registry=self._registry({"ds-pg": {"athenaDataCatalogName": "pg_cat"}}),
        )
        await translator.resolve("SELECT ?s WHERE { ?s ?p ?o }", namespace="demo")

        executed = executor.execute.call_args.args[0]
        assert '"public"."customers"' in executed
        assert "public__2f77729f" not in executed
        # Single-source: still pinned to its own source, no catalog added.
        assert executor.execute.call_args.kwargs["data_source_id"] == "ds-pg"

    async def test_colliding_table_name_fails_loudly_without_executing(self):
        """A BARE reference to a name two sources own cannot be attributed — never guess.

        The SQL must actually name the ambiguous table: ambiguity is judged per
        reference, not per routing map, so a query that happens to avoid the shared
        name is still qualified normally.
        """
        routing = {
            "public.customers": {"datasourceId": "ds-pg", "sourceSchema": "public"},
            "crm.customers": {"datasourceId": "ds-glue", "sourceSchema": "crm"},
        }
        fw = MagicMock(spec=SQLFirewall)
        fw.evaluate.return_value = FirewallResult(denied=False, authorized_sql="SELECT 1 FROM customers", reason=None)
        executor = _make_executor()
        translator = _make_translator(
            vkg_client=self._vkg(routing),
            firewall=fw,
            executor=executor,
            sources_registry=self._registry(
                {
                    "ds-pg": {"athenaDataCatalogName": "pg_cat"},
                    "ds-glue": {"glueDatabaseName": "crm"},
                }
            ),
        )
        result = await translator.resolve("SELECT ?s WHERE { ?s ?p ?o }", namespace="demo")

        assert result.error == "query_qualification_error"
        executor.execute.assert_not_called()

    async def test_colliding_table_name_resolves_when_the_sql_carries_the_schema(self):
        """Same two-source collision, but each reference says which schema it means.

        This is the shape a re-induced namespace produces (the mapping emits
        ``"schema"."table"`` for a shared name), and it must execute rather than
        raise — otherwise the fix would make every such query fail.
        """
        routing = {
            "public.customers": {"datasourceId": "ds-pg", "sourceSchema": "public"},
            "crm.customers": {"datasourceId": "ds-glue", "sourceSchema": "crm"},
        }
        sql = "SELECT a.id FROM public.customers a JOIN crm.customers b ON a.id = b.id"
        fw = MagicMock(spec=SQLFirewall)
        fw.evaluate.return_value = FirewallResult(denied=False, authorized_sql=sql, reason=None)
        executor = _make_executor()
        translator = _make_translator(
            vkg_client=self._vkg(routing),
            firewall=fw,
            executor=executor,
            sources_registry=self._registry(
                {
                    "ds-pg": {"athenaDataCatalogName": "pg_cat"},
                    "ds-glue": {"glueDatabaseName": "crm"},
                }
            ),
        )
        result = await translator.resolve("SELECT ?s WHERE { ?s ?p ?o }", namespace="demo")

        assert result.error is None
        executed = executor.execute.call_args.args[0].replace('"', "")
        assert "pg_cat.public.customers" in executed
        assert "awsdatacatalog.crm.customers" in executed

    async def test_no_registry_fails_closed_without_executing(self):
        """Detected cross-source SQL without registry metadata must not execute bare."""
        routing = {
            "claims": {"datasourceId": "ds-pg", "sourceSchema": "public"},
            "policies": {"datasourceId": "ds-glue", "sourceSchema": "insurance"},
        }
        executor = _make_executor()
        translator = _make_translator(vkg_client=self._vkg(routing), firewall=self._firewall(), executor=executor)
        result = await translator.resolve("SELECT ?s WHERE { ?s ?p ?o }", namespace="demo")

        assert result.error == "query_qualification_error"
        executor.execute.assert_not_awaited()


@pytest.mark.unit
class TestVKGTranslatorDynamicRouting:
    """Tests for per-namespace VKG client resolution via endpoint URL rewriting."""

    async def test_resolves_namespace_to_per_namespace_endpoint(self):
        translator = VKGTranslator(
            vkg_endpoint=f"http://vkg.{RESOURCE_PREFIX}-dev-services.local:8080",
            firewall=_make_firewall(),
            query_executor=_make_executor(),
        )
        client = translator._resolve_client("ns-abc")
        assert client._base_url == f"http://vkg-ns-abc.{RESOURCE_PREFIX}-dev-services.local:8080"

    async def test_different_namespaces_resolve_different_endpoints(self):
        translator = VKGTranslator(
            vkg_endpoint=f"http://vkg.{RESOURCE_PREFIX}-dev-services.local:8080",
            firewall=_make_firewall(),
            query_executor=_make_executor(),
        )
        client_a = translator._resolve_client("ns-a")
        client_b = translator._resolve_client("ns-b")
        assert client_a is not client_b
        assert "vkg-ns-a" in client_a._base_url
        assert "vkg-ns-b" in client_b._base_url

    async def test_caches_client_per_namespace(self):
        translator = VKGTranslator(
            vkg_endpoint=f"http://vkg.{RESOURCE_PREFIX}-dev-services.local:8080",
            firewall=_make_firewall(),
            query_executor=_make_executor(),
        )
        client_1 = translator._resolve_client("ns-a")
        client_2 = translator._resolve_client("ns-a")
        assert client_1 is client_2

    async def test_invalid_endpoint_raises(self):
        translator = VKGTranslator(
            vkg_endpoint="http://localhost:8080",
            firewall=_make_firewall(),
            query_executor=_make_executor(),
        )
        with pytest.raises(ValueError, match="does not contain"):
            translator._resolve_client("ns-abc")

    async def test_resolve_routes_to_namespace_endpoint(self):
        """Full resolve() call uses the per-namespace VKG client."""
        mock_client = _make_vkg_client(sql="SELECT ns_specific")
        translator = _make_translator(vkg_client=mock_client)
        result = await translator.resolve(
            "SELECT ?s WHERE { ?s ?p ?o }",
            namespace="target-ns-123",
        )
        mock_client.translate.assert_called_once()
        assert result.vkg_result.sql == "SELECT ns_specific"


@pytest.mark.unit
class TestSparqlProjection:
    """Tests for _project_to_sparql — mapping SQL columns to SPARQL variables."""

    async def test_project_to_sparql_renames_columns(self):
        """Projection renames SQL aliases to SPARQL variable names."""
        projection = SparqlProjection(
            select_vars=["employeeName"],
            var_to_column={"employeeName": "full_name1m54"},
            distinct=False,
        )
        raw_result = ExecQueryResult(
            rows=[
                {"full_name1m54": "Mel Brooks", "id1m52": "nm0000316", "title1m52": "Spaceballs"},
                {"full_name1m54": "Bill Pullman", "id1m52": "nm0000597", "title1m52": "Spaceballs"},
            ],
            columns=["full_name1m54", "id1m52", "title1m52"],
            row_count=2,
            truncated=False,
        )
        translator = _make_translator()
        projected = translator._project_to_sparql(raw_result, projection)
        assert projected.columns == ["employeeName"]
        assert projected.rows == [{"employeeName": "Mel Brooks"}, {"employeeName": "Bill Pullman"}]
        assert projected.row_count == 2

    async def test_project_to_sparql_preserves_duplicates_when_not_distinct(self):
        """Plain SELECT keeps duplicate rows (bag semantics)."""
        projection = SparqlProjection(
            select_vars=["name"],
            var_to_column={"name": "name_col"},
            distinct=False,
        )
        raw_result = ExecQueryResult(
            rows=[{"name_col": "Mel Brooks"}, {"name_col": "Mel Brooks"}, {"name_col": "Bill Pullman"}],
            columns=["name_col"],
            row_count=3,
            truncated=False,
        )
        translator = _make_translator()
        projected = translator._project_to_sparql(raw_result, projection)
        assert len(projected.rows) == 3
        assert projected.rows[0] == {"name": "Mel Brooks"}
        assert projected.rows[1] == {"name": "Mel Brooks"}

    async def test_project_to_sparql_deduplicates_when_distinct(self):
        """SELECT DISTINCT collapses duplicate rows."""
        projection = SparqlProjection(
            select_vars=["name"],
            var_to_column={"name": "name_col"},
            distinct=True,
        )
        raw_result = ExecQueryResult(
            rows=[{"name_col": "Mel Brooks"}, {"name_col": "Mel Brooks"}, {"name_col": "Bill Pullman"}],
            columns=["name_col"],
            row_count=3,
            truncated=False,
        )
        translator = _make_translator()
        projected = translator._project_to_sparql(raw_result, projection)
        assert len(projected.rows) == 2
        assert {"name": "Mel Brooks"} in projected.rows
        assert {"name": "Bill Pullman"} in projected.rows

    async def test_project_to_sparql_multi_var(self):
        """Multiple SELECT variables are projected in order."""
        projection = SparqlProjection(
            select_vars=["name", "age"],
            var_to_column={"name": "n_alias", "age": "a_alias"},
            distinct=False,
        )
        raw_result = ExecQueryResult(
            rows=[{"n_alias": "Alice", "a_alias": 30, "extra_col": "ignored"}],
            columns=["n_alias", "a_alias", "extra_col"],
            row_count=1,
            truncated=False,
        )
        translator = _make_translator()
        projected = translator._project_to_sparql(raw_result, projection)
        assert projected.columns == ["name", "age"]
        assert projected.rows == [{"name": "Alice", "age": 30}]

    async def test_resolve_applies_projection_when_present(self):
        """End-to-end: resolve() projects results if VKG returns projection metadata."""
        projection = SparqlProjection(
            select_vars=["employeeName"],
            var_to_column={"employeeName": "full_name1m54"},
            distinct=False,
        )
        vkg = _make_vkg_client(sql="SELECT ...", projection=projection)
        # Executor returns raw SQL columns
        executor = _make_executor(
            rows=[
                {"full_name1m54": "Mel Brooks", "id1m52": "nm0000316"},
            ]
        )
        translator = _make_translator(vkg_client=vkg, executor=executor)
        result = await translator.resolve("SELECT ?employeeName WHERE {...}", namespace="demo")
        assert result.error is None
        assert result.query_result.columns == ["employeeName"]
        assert result.query_result.rows == [{"employeeName": "Mel Brooks"}]

    async def test_resolve_skips_projection_when_absent(self):
        """Fallback: if VKG returns no projection, raw SQL columns are kept."""
        vkg = _make_vkg_client(sql="SELECT id FROM orders", projection=None)
        executor = _make_executor(rows=[{"id": 123, "amount": 999}])
        translator = _make_translator(vkg_client=vkg, executor=executor)
        result = await translator.resolve("SELECT ?o WHERE {...}", namespace="demo")
        assert result.error is None
        # No projection → raw SQL columns
        assert result.query_result.columns == ["id", "amount"]
        assert result.query_result.rows == [{"id": 123, "amount": 999}]

    async def test_project_to_sparql_returns_raw_when_alias_missing(self):
        """An alias absent from the result degrades to the raw result.

        Reading a missing key would yield an all-None column under a
        correct-looking header, which is worse than showing SQL aliases.
        """
        projection = SparqlProjection(
            select_vars=["employeeName"],
            var_to_column={"employeeName": "not_in_result"},
            distinct=False,
        )
        raw_result = ExecQueryResult(
            rows=[{"full_name1m3": "Mel Brooks"}],
            columns=["full_name1m3"],
            row_count=1,
            truncated=False,
        )
        translator = _make_translator()
        projected = translator._project_to_sparql(raw_result, projection)
        assert projected is raw_result

    async def test_project_to_sparql_fills_constant_bound_variables(self):
        """A variable Ontop bound to an IRI or NULL takes that value in every row."""
        concept = "http://www.w3.org/2004/02/skos/core#Concept"
        projection = SparqlProjection(
            select_vars=["instance", "class", "missing"],
            var_to_column={"instance": "v6"},
            var_to_constant={"class": concept, "missing": None},
        )
        raw_result = ExecQueryResult(
            rows=[{"v6": "http://example.org/topic/a"}, {"v6": "http://example.org/topic/b"}],
            columns=["v6"],
            row_count=2,
            truncated=False,
        )
        translator = _make_translator()
        projected = translator._project_to_sparql(raw_result, projection)
        assert projected.columns == ["instance", "class", "missing"]
        assert projected.rows == [
            {"instance": "http://example.org/topic/a", "class": concept, "missing": None},
            {"instance": "http://example.org/topic/b", "class": concept, "missing": None},
        ]

    async def test_project_to_sparql_dedupes_a_constant_under_distinct(self):
        """DISTINCT over a constant-bound variable collapses to one row per column value."""
        projection = SparqlProjection(
            select_vars=["class"],
            var_to_column={},
            var_to_constant={"class": "http://example.org/C"},
            distinct=True,
        )
        raw_result = ExecQueryResult(
            rows=[{"v6": "a"}, {"v6": "b"}],
            columns=["v6"],
            row_count=2,
            truncated=False,
        )
        translator = _make_translator()
        projected = translator._project_to_sparql(raw_result, projection)
        assert projected.columns == ["class"]
        assert projected.rows == [{"class": "http://example.org/C"}]

    async def test_project_to_sparql_matches_alias_case_insensitively(self):
        """Drivers that upper/lower-case column labels still project correctly."""
        projection = SparqlProjection(
            select_vars=["employeeName"],
            var_to_column={"employeeName": "FULL_NAME1m3"},
            distinct=False,
        )
        raw_result = ExecQueryResult(
            rows=[{"full_name1m3": "Mel Brooks"}],
            columns=["full_name1m3"],
            row_count=1,
            truncated=False,
        )
        translator = _make_translator()
        projected = translator._project_to_sparql(raw_result, projection)
        assert projected.columns == ["employeeName"]
        assert projected.rows == [{"employeeName": "Mel Brooks"}]

    async def test_project_to_sparql_reversed_case_mismatch_also_matches(self):
        """The fallback works in both directions: lower alias, upper columns."""
        projection = SparqlProjection(
            select_vars=["employeeName"],
            var_to_column={"employeeName": "full_name1m3"},
            distinct=False,
        )
        raw_result = ExecQueryResult(
            rows=[{"FULL_NAME1M3": "Mel Brooks"}],
            columns=["FULL_NAME1M3"],
            row_count=1,
            truncated=False,
        )
        translator = _make_translator()
        projected = translator._project_to_sparql(raw_result, projection)
        assert projected.columns == ["employeeName"]
        assert projected.rows == [{"employeeName": "Mel Brooks"}]

    async def test_project_to_sparql_prefers_exact_alias_over_case_folded(self):
        """Exact match wins when columns differ only by case.

        ``by_lower`` keeps one entry per lower-cased label, so a case-folded
        lookup alone could resolve "NAME" to "name" and read the wrong value —
        a correct-looking header over wrong data, which is the failure class
        this projection exists to prevent. Pins the branch ordering.
        """
        projection = SparqlProjection(
            select_vars=["v"],
            var_to_column={"v": "NAME"},
            distinct=False,
        )
        raw_result = ExecQueryResult(
            rows=[{"NAME": "right-one", "name": "wrong-one"}],
            columns=["NAME", "name"],
            row_count=1,
            truncated=False,
        )
        translator = _make_translator()
        projected = translator._project_to_sparql(raw_result, projection)
        assert projected.rows == [{"v": "right-one"}]


# ── A firewall rejection says why ─────────────────────────────────────────────


_SECRET = "Jane O'Brien"


@pytest.mark.unit
class TestVKGTranslatorFirewallRejectionLog:
    """A rejected Ontop statement logs its rule and its masked SQL, so the rule can be found."""

    @pytest.mark.parametrize(
        ("sql", "rule"),
        [
            (
                f"SELECT * FROM (SELECT name FROM claims WHERE name = '{_SECRET.replace(chr(39), chr(39) * 2)}'",
                "Failed to parse SQL statement",
            ),
            ("DELETE FROM claims WHERE amount > 1000", "Statement type not allowed"),
            ("WITH x AS (DELETE FROM claims RETURNING *) SELECT * FROM x", "Data-modifying operation 'Delete'"),
            ("SELECT pg_sleep(5) FROM claims WHERE id = 42", "Function not allowed: pg_sleep"),
            ("SELECT 1; SELECT 2", "Expected a single SQL statement"),
        ],
    )
    async def test_each_safety_rule_is_logged_and_traced_with_its_rule(self, sql, rule):
        translator = _make_translator(
            vkg_client=_make_vkg_client(sql=sql), firewall=SQLFirewall(cedar_authorizer=_null_cedar())
        )
        with capture_logs() as logs:
            result = await translator.resolve("SELECT ?s WHERE { ?s ?p ?o }", namespace="demo")
        assert result.error == "firewall_error" and result.query_result is None
        event = next(e for e in logs if e["event"] == "tier2_vkg_firewall_rejected")
        assert event["kind"] == "unsafe" and event["rule"].startswith(rule)
        assert event["namespace"] == "demo" and event["sql_len"] == len(sql)
        assert "claims" in event["sql_masked"] or rule.startswith(("Only SELECT", "Expected a single"))
        for value in ("Brien", "1000", "42", "5)"):
            assert value not in event["sql_masked"]
        step = next(s for s in result.trace_steps if s.step == Tier2Step.SQL_FIREWALL)
        assert step.detail == {"error": "UnsafeSQLError"}  # the trace a caller sees: no rule, no SQL

    async def test_the_logged_sql_is_the_hashed_sql_cut_to_the_limit(self):
        sql = "SELECT " + ", ".join(f"col_{i}" for i in range(800)) + " FROM claims WHERE id = 42; SELECT 2"
        translator = _make_translator(
            vkg_client=_make_vkg_client(sql=sql), firewall=SQLFirewall(cedar_authorizer=_null_cedar())
        )
        with capture_logs() as logs:
            await translator.resolve("SELECT ?s WHERE { ?s ?p ?o }", namespace="demo")
        event = next(e for e in logs if e["event"] == "tier2_vkg_firewall_rejected")
        full = masked_sql(sql)
        assert len(event["sql_masked"]) == MASKED_SQL_LOG_CHARS and event["sql_masked"].endswith("…")
        assert full.startswith(event["sql_masked"][:-1])
        assert event["shape_sha256"] == hashlib.sha256(full.encode()).hexdigest()[:16]

    async def test_a_policy_denial_is_logged_with_its_reason_and_masked_sql(self):
        translator = _make_translator(
            vkg_client=_make_vkg_client(sql="SELECT ssn FROM people WHERE name = 'Ana'"),
            firewall=_make_firewall(denied=True, reason="Table 'people' not allowed"),
        )
        with capture_logs() as logs:
            result = await translator.resolve("SELECT ?s WHERE { ?s ?p ?o }", namespace="demo")
        assert result.error == "Firewall denied: Table 'people' not allowed"
        event = next(e for e in logs if e["event"] == "tier2_vkg_firewall_rejected")
        assert event["kind"] == "denied" and event["rule"] == "Table 'people' not allowed"
        assert event["sql_masked"] == "SELECT ssn FROM people WHERE name = ?"
        step = next(s for s in result.trace_steps if s.step == Tier2Step.SQL_FIREWALL)
        assert step.detail == {"denied": True}  # the reason stays server-side

    async def test_a_firewall_crash_logs_only_its_type(self):
        fw = MagicMock(spec=SQLFirewall)
        fw.evaluate.side_effect = RuntimeError("SELECT secret FROM x")
        translator = _make_translator(vkg_client=_make_vkg_client(sql="SELECT secret FROM x"), firewall=fw)
        with capture_logs() as logs:
            result = await translator.resolve("SELECT ?s WHERE { ?s ?p ?o }", namespace="demo")
        assert result.error == "firewall_error"
        assert not [e for e in logs if e["event"] == "tier2_vkg_firewall_rejected"]
        failed = next(e for e in logs if e["event"] == "tier2_vkg_firewall_failed")
        assert failed["error_type"] == "RuntimeError" and "secret" not in str(failed)
        step = next(s for s in result.trace_steps if s.step == Tier2Step.SQL_FIREWALL)
        assert step.detail == {"error": "RuntimeError"}

    async def test_long_statements_differing_past_the_log_limit_hash_apart(self):
        hashes = []
        for tail in ("a", "b"):
            sql = "SELECT pg_sleep(1), " + ", ".join(f"c{i}" for i in range(600)) + f", {tail}_col FROM t"
            translator = _make_translator(
                vkg_client=_make_vkg_client(sql=sql), firewall=SQLFirewall(cedar_authorizer=_null_cedar())
            )
            with capture_logs() as logs:
                await translator.resolve("SELECT ?s WHERE { ?s ?p ?o }", namespace="demo")
            event = next(e for e in logs if e["event"] == "tier2_vkg_firewall_rejected")
            assert len(event["sql_masked"]) == MASKED_SQL_LOG_CHARS  # the logged text is cut
            hashes.append(event["shape_sha256"])
        assert hashes[0] != hashes[1]

    @pytest.mark.parametrize("denied", [True, False])
    async def test_a_logging_failure_does_not_change_the_firewalls_result(self, denied, monkeypatch):
        def broken(*args, **kwargs):
            raise RuntimeError("mask failed")

        monkeypatch.setattr(translator_module, "masked_sql", broken)
        firewall = (
            _make_firewall(denied=True, reason="Table 'people' not allowed")
            if denied
            else SQLFirewall(cedar_authorizer=_null_cedar())
        )
        translator = _make_translator(vkg_client=_make_vkg_client(sql="SELECT pg_sleep(1)"), firewall=firewall)
        with capture_logs() as logs:
            result = await translator.resolve("SELECT ?s WHERE { ?s ?p ?o }", namespace="demo")
        assert result.error == ("Firewall denied: Table 'people' not allowed" if denied else "firewall_error")
        assert any(e["event"] == "tier2_vkg_firewall_log_failed" for e in logs)
        assert not any(e["event"] == "tier2_vkg_firewall_failed" for e in logs)

    async def test_statements_differing_only_in_values_share_one_shape_hash(self):
        hashes = []
        for name in ("Ana", "Bo"):
            translator = _make_translator(
                vkg_client=_make_vkg_client(sql=f"SELECT pg_sleep(1) FROM t WHERE n = '{name}'"),
                firewall=SQLFirewall(cedar_authorizer=_null_cedar()),
            )
            with capture_logs() as logs:
                await translator.resolve("SELECT ?s WHERE { ?s ?p ?o }", namespace="demo")
            hashes.append(next(e for e in logs if e["event"] == "tier2_vkg_firewall_rejected")["shape_sha256"])
        assert hashes[0] == hashes[1]


def _null_cedar() -> NullCedarAuthorizer:
    return NullCedarAuthorizer()


@pytest.mark.unit
@pytest.mark.parametrize(
    ("sql", "masked"),
    [
        ("SELECT a FROM t WHERE n = 'O''Brien' AND x > 3.5e2", "SELECT a FROM t WHERE n = ? AND x > ?"),
        (
            'SELECT t2.col_1, "2024_sales" FROM t2 -- note: Ana\nWHERE id = 7',
            'SELECT t2.col_1, "2024_sales" FROM t2 ? WHERE id = ?',
        ),
        ("SELECT /* Ana Silva */ a FROM t", "SELECT ? a FROM t"),
        ("SELECT a FROM t WHERE n = 'unterminated Ana", "SELECT a FROM t WHERE n = ?"),
        ("SELECT a FROM t /* never closed Ana", "SELECT a FROM t ?"),
        # In an E'' string a backslash is an escape in Postgres and text in Trino, so
        # where it ends depends on the engine: everything from it is masked.
        ("SELECT a FROM t WHERE n = E'Jane\\'O Brien secret' AND m = 'x'", "SELECT a FROM t WHERE n = ?"),
        ("SELECT x FROM t WHERE a = e'v\\' AND b = 'SECRET'", "SELECT x FROM t WHERE a = ?"),
        ("SELECT x FROM t WHERE a = E'v\\\\' AND b = 'SECRET'", "SELECT x FROM t WHERE a = ?"),
        ("SELECT x FROM t WHERE a = E'plain' AND b = 'SECRET'", "SELECT x FROM t WHERE a = ? AND b = ?"),
        ("SELECT x FROM t WHERE a = E'it''s\\' AND b = 'SECRET'", "SELECT x FROM t WHERE a = ?"),
        # A plain string ends at its quote even after a backslash (Trino, standard SQL).
        ("SELECT 'C:\\', 'topsecret', 'z'", "SELECT ?, ?, ?"),
        (
            "SELECT a FROM t WHERE x = 'abc\\' AND y = 'secret3' AND z = 'q'",
            "SELECT a FROM t WHERE x = ? AND y = ? AND z = ?",
        ),
        (
            "SELECT a FROM t WHERE p LIKE '%a%' ESCAPE '\\' AND n = 'secret'",
            "SELECT a FROM t WHERE p LIKE ? ESCAPE ? AND n = ?",
        ),
        ("SELECT a FROM t WHERE n = $$Jane SSN 123$$ OR m = $q$Ana$q$", "SELECT a FROM t WHERE n = ? OR m = ?"),
        ("SELECT a FROM t WHERE n = $a$x $b$ more secret$a$", "SELECT a FROM t WHERE n = ?"),  # closes on its own tag
        ("SELECT a FROM t WHERE h = 0x4a616e65 OR b = X'ff'", "SELECT a FROM t WHERE h = ? OR b = X?"),
        ('SELECT "my col", "Ana""s" FROM t', 'SELECT "my col", "Ana""s" FROM t'),  # identifiers stay
        ("SELECT \"it's\" FROM t WHERE n = 'SECRET'", 'SELECT "it\'s" FROM t WHERE n = ?'),
        # An identifier left open would otherwise keep every value after it.
        ("SELECT x FROM t WHERE y = \"oops AND z = 'SECRET' AND n = 42", "SELECT x FROM t WHERE y = ?"),
        ('SELECT x FROM t WHERE y = "a"" AND z = 1 AND w = ""', "SELECT x FROM t WHERE y = ?"),
        ('SELECT "" FROM t', 'SELECT "" FROM t'),
        # Quotes that do not pair up: everything from the first one is masked.
        ('SELECT "a" FROM t WHERE x = "b AND y = "c" AND z = \'SECRET\'', "SELECT ?"),
        ("SELECT a FROM t WHERE s = 'say \"hi' AND \"x", "SELECT a FROM t WHERE s = ? AND ?"),
    ],
)
def test_masked_sql_keeps_structure_and_no_value(sql, masked):
    assert masked_sql(sql) == masked


@pytest.mark.unit
def test_no_value_survives_any_mix_of_quoting():
    pieces = [
        "'C:\\'",
        "'it''s'",
        "E'a\\'b'",
        "$$x$$",
        "$t$y$t$",
        "/* c */",
        "-- d\n",
        "0x1f",
        "3.5e2",
        "'\\'",
        '"it\'s"',  # a quote inside an identifier does not open a string
        '"a""b"',
    ]
    for i, piece in enumerate(pieces):
        for other in pieces:
            sql = f"SELECT a FROM t WHERE x = {piece} AND y = 'SECRET{i}' AND z = {other}"
            assert f"SECRET{i}" not in masked_sql(sql), sql
        # An identifier left open runs to the end; nothing after it is kept.
        sql = f"SELECT a FROM t WHERE x = {piece} AND y = \"open AND z = 'SECRET{i}' AND n = 4242"
        assert f"SECRET{i}" not in masked_sql(sql) and "4242" not in masked_sql(sql), sql


@pytest.mark.unit
def test_masked_sql_is_quick_on_long_hostile_input():
    started = time.perf_counter()
    for text in ("'" + "\\'" * 20000, "$a$" + "x" * 40000, "/*" + "*" * 40000, "1" * 40000 + "x"):
        masked_sql(text)
    assert time.perf_counter() - started < 1.0


@pytest.mark.unit
def test_masked_sql_is_cut_to_its_log_limit():
    full = masked_sql("SELECT " + ", ".join(f"c{i}" for i in range(2000)) + " FROM t")
    out = truncate_for_log(full)
    assert len(full) > MASKED_SQL_LOG_CHARS and len(out) == MASKED_SQL_LOG_CHARS and out.endswith("…")
    assert truncate_for_log("short") == "short"
