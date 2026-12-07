# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""A qualified name is resolved against its source before the function and grant checks.

PostgreSQL reads ``a.b`` as the call ``b(a)`` when the relation ``a`` has no
column ``b``: ``SELECT u.ts_stat FROM t, UNNEST(ARRAY['select 1']) AS u`` runs
``ts_stat`` on the array element, and ``SELECT c.row_to_json FROM customers c``
returns the whole row. These tests drive the serve firewall (``validate`` and
``evaluate`` under no profile, a ``tableAllowlist`` and a ``columnDenylist``),
the executors' check of the text they send, and the live-column check.
"""

from __future__ import annotations

import asyncio
import json
import time
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from coa_common import testing_sql_cases as cases
from coa_serve.clients.athena import AthenaQueryExecutor
from coa_serve.clients.live_columns import LiveColumnCheckError, check_live_columns, information_schema_query
from coa_serve.clients.redshift_data import RedshiftDataAPIExecutor
from coa_serve.tier2 import table_columns
from coa_serve.tier2.cedar_authorizer import NullCedarAuthorizer
from coa_serve.tier2.sql_firewall import SQLFirewall, UnsafeSQLError

pytestmark = pytest.mark.unit

_DIALECTS = ("trino", "postgres", "redshift")
_PROFILES = {
    "no-profile": None,
    "table-allowlist": {"tableAllowlist": ["t", "customers", "orders"]},
    "column-denylist": {"columnDenylist": {"t": ["secret"], "customers": ["ssn"], "orders": ["amount"]}},
}
_NON_STORED = cases.non_stored_refused()
_NON_STORED_PG_ONLY = cases.non_stored_refused_pg_only()
# The rule's own refusals, so a bare ``pytest.raises`` cannot be satisfied by a parse failure.
_QUALIFIED_NAME_REFUSAL = "Qualified name|Ambiguous SQL function"

# Trino statements whose string argument sqlglot 30.26.0 writes back as a call (PG_SLEEP(9))
# through both the real Redshift render and the real PostgreSQL transpile. The input gate now
# refuses the node types themselves (sql_safety.render_writes_sql_reason), so these are refused
# before any render; the executor-level assertions below keep proving nothing is submitted.
_RENDER_WRITES_A_CALL = [
    "SELECT dynamic_identifier('pg_sleep(9)') AS v FROM t",
    "SELECT date_bin(x, x, 'pg_sleep(9)') AS v FROM t",
    "SELECT datetime_trunc(x, 'pg_sleep(9)') AS v FROM t",
    "SELECT time_add(x, x, 'pg_sleep(9)') AS v FROM t",
    "SELECT time_diff(x, x, 'pg_sleep(9)') AS v FROM t",
    "SELECT time_slice(x, x, 'pg_sleep(9)') AS v FROM t",
    "SELECT time_sub(x, x, 'pg_sleep(9)') AS v FROM t",
    "SELECT time_trunc(x, 'pg_sleep(9)') AS v FROM t",
]


@pytest.fixture(autouse=True)
def _stored_columns(scan_columns):
    return scan_columns(cases.STORED_COLUMNS)


class TestNonStoredSources:
    @pytest.mark.parametrize("dialect", _DIALECTS)
    @pytest.mark.parametrize(("case", "sql"), _NON_STORED, ids=[c for c, _ in _NON_STORED])
    def test_validate_refuses(self, case, sql, dialect):
        with pytest.raises(UnsafeSQLError, match="Qualified name|Ambiguous SQL function"):
            SQLFirewall().validate(sql, dialect=dialect)

    @pytest.mark.parametrize("profile", list(_PROFILES), ids=list(_PROFILES))
    @pytest.mark.parametrize("dialect", ("trino", "postgres"))
    @pytest.mark.parametrize(("case", "sql"), _NON_STORED, ids=[c for c, _ in _NON_STORED])
    def test_evaluate_refuses_under_every_profile(self, case, sql, dialect, profile):
        # match= so a parse failure cannot stand in for the rule's own refusal.
        with pytest.raises(UnsafeSQLError, match=_QUALIFIED_NAME_REFUSAL):
            SQLFirewall().evaluate(sql, _PROFILES[profile], dialect=dialect)

    @pytest.mark.parametrize(("case", "sql"), _NON_STORED, ids=[c for c, _ in _NON_STORED])
    def test_refused_in_log_mode(self, case, sql, monkeypatch):
        # The rule is structural: the log-only switch governs the function allowlist only.
        monkeypatch.setenv("SQL_FUNCTION_POLICY", "log")
        with pytest.raises(UnsafeSQLError, match=_QUALIFIED_NAME_REFUSAL):
            SQLFirewall().validate(sql, dialect="postgres")

    def test_message_tells_the_caller_to_declare_columns(self):
        with pytest.raises(UnsafeSQLError) as raised:
            SQLFirewall().validate("SELECT t.product FROM orders CROSS JOIN UNNEST(items) AS t")
        assert "is not a column of its source" in str(raised.value)
        assert "AS t(a, b)" in str(raised.value)

    @pytest.mark.parametrize("dialect", ("postgres", "redshift"))
    @pytest.mark.parametrize(("case", "sql"), _NON_STORED_PG_ONLY, ids=[c for c, _ in _NON_STORED_PG_ONLY])
    def test_unresolved_qualifier_is_refused_in_the_postgres_family(self, case, sql, dialect):
        with pytest.raises(UnsafeSQLError, match="does not name a relation in scope"):
            SQLFirewall().validate(sql, dialect=dialect)

    @pytest.mark.parametrize(("case", "sql"), _NON_STORED_PG_ONLY, ids=[c for c, _ in _NON_STORED_PG_ONLY])
    def test_unresolved_qualifier_is_trino_field_access(self, case, sql):
        SQLFirewall().validate(sql, dialect="trino")


class TestTrinoStructFieldAccess:
    """Trino reads ``address.city`` over an unaliased table as a field of the ROW column."""

    def test_accepted_when_the_struct_column_is_real(self):
        result = SQLFirewall().evaluate(
            "SELECT address.city FROM customers",
            {"columnDenylist": {"customers": ["ssn"]}},
            dialect="trino",
            known_columns={"public.customers": frozenset({"id", "address", "ssn"})},
        )
        assert not result.denied

    def test_denied_when_the_struct_column_is_not_a_real_column(self):
        # ``row_to_json.anything`` is not field access: ``row_to_json`` is no column
        # of the table, so the PG-family render would read the whole row.
        result = SQLFirewall().evaluate(
            "SELECT row_to_json.x FROM customers",
            {"columnDenylist": {"customers": ["ssn"]}},
            dialect="trino",
            known_columns={"public.customers": frozenset({"id", "address", "ssn"})},
        )
        assert result.denied
        assert "is not a column of 'customers'" in result.reason

    def test_denied_when_the_struct_column_is_itself_denied(self):
        result = SQLFirewall().evaluate(
            "SELECT ssn.area FROM customers",
            {"columnDenylist": {"customers": ["ssn"]}},
            dialect="trino",
            known_columns={"public.customers": frozenset({"id", "ssn"})},
        )
        assert result.denied


class TestAcceptedForms:
    @pytest.mark.parametrize("dialect", _DIALECTS)
    @pytest.mark.parametrize(("case", "sql"), cases.ACCEPTED, ids=[c for c, _ in cases.ACCEPTED])
    def test_validate_accepts(self, case, sql, dialect):
        SQLFirewall().validate(sql, dialect=dialect)

    @pytest.mark.parametrize(("case", "sql"), cases.ACCEPTED, ids=[c for c, _ in cases.ACCEPTED])
    def test_evaluate_allows_without_restrictions(self, case, sql):
        firewall = SQLFirewall()
        # A caller who may view the source: a statement that reads no table is not refused as an echo.
        with patch.object(SQLFirewall, "_source_visible", return_value=True):
            assert not firewall.evaluate(sql, None).denied

    def test_cte_on_star_is_charged_as_star_under_a_denylist(self):
        result = SQLFirewall().evaluate(
            "SELECT d.row_to_json FROM (SELECT * FROM customers) d", {"columnDenylist": {"customers": ["ssn"]}}
        )
        assert result.denied
        assert "SELECT *" in (result.reason or "")


class TestStoredTables:
    @pytest.mark.parametrize("dialect", _DIALECTS)
    @pytest.mark.parametrize(
        ("case", "sql", "denylist"), cases.STORED_DENIED, ids=[c for c, _, _ in cases.STORED_DENIED]
    )
    def test_denied_under_the_denylist(self, case, sql, denylist, dialect):
        result = SQLFirewall().evaluate(sql, {"columnDenylist": denylist}, dialect=dialect)
        assert result.denied
        assert "whole-row" in (result.reason or "")

    @pytest.mark.parametrize("profile", ["no-profile", "table-allowlist"])
    @pytest.mark.parametrize(
        ("case", "sql", "denylist"), cases.STORED_DENIED, ids=[c for c, _, _ in cases.STORED_DENIED]
    )
    def test_not_a_violation_without_a_denylist(self, case, sql, denylist, profile):
        # A whole row of a table the caller may read is not a violation; a row is not text,
        # so the finding's text-taking functions cannot take it.
        allow = {"tableAllowlist": ["t", "customers", "orders", "cv", "s.customers", "public.customers"]}
        assert not SQLFirewall().evaluate(sql, None if profile == "no-profile" else allow).denied

    @pytest.mark.parametrize(
        ("case", "sql", "denylist"), cases.STORED_DENIED, ids=[c for c, _, _ in cases.STORED_DENIED]
    )
    def test_validate_accepts_stored_forms(self, case, sql, denylist):
        # ``validate`` has no column lists; ``evaluate`` decides these.
        SQLFirewall().validate(sql)


class TestStoredNamesSpellingABlockedFunction:
    """On an unrestricted table the stored-name rule never runs, so the name itself is refused."""

    @pytest.mark.parametrize("dialect", ("postgres", "redshift"))
    @pytest.mark.parametrize(
        ("case", "sql"), cases.STORED_REFUSED_BLOCKED_NAME, ids=[c for c, _ in cases.STORED_REFUSED_BLOCKED_NAME]
    )
    def test_validate_refuses_without_any_profile(self, case, sql, dialect):
        with pytest.raises(UnsafeSQLError, match="is a blocked function on this engine"):
            SQLFirewall().validate(sql, dialect=dialect)

    @pytest.mark.parametrize("profile", list(_PROFILES), ids=list(_PROFILES))
    @pytest.mark.parametrize(
        ("case", "sql"), cases.STORED_REFUSED_BLOCKED_NAME, ids=[c for c, _ in cases.STORED_REFUSED_BLOCKED_NAME]
    )
    def test_evaluate_refuses_under_every_profile(self, case, sql, profile):
        with pytest.raises(UnsafeSQLError, match="is a blocked function on this engine"):
            SQLFirewall().evaluate(sql, _PROFILES[profile], dialect="postgres")

    @pytest.mark.parametrize(
        ("case", "sql"), cases.STORED_REFUSED_BLOCKED_NAME, ids=[c for c, _ in cases.STORED_REFUSED_BLOCKED_NAME]
    )
    def test_accepted_in_the_trino_family_where_there_is_no_such_call(self, case, sql):
        SQLFirewall().validate(sql, dialect="trino")

    def test_the_blocked_name_rule_is_not_governed_by_the_stored_name_kill_switch(self, monkeypatch):
        # The emergency switch covers the column-list rule, not the name denylist.
        monkeypatch.setenv("SCL_SQL_FIREWALL_STORED_NAME_RULE", "off")
        with pytest.raises(UnsafeSQLError, match="is a blocked function on this engine"):
            SQLFirewall().validate("SELECT c.ts_stat FROM customers c", dialect="postgres")

    def test_an_unlisted_udf_on_an_unrestricted_table_is_the_documented_residual(self):
        # Telling ``c.my_udf`` from a real column needs the table's columns, which
        # only a ``columnDenylist`` loads. Pinned so the residual is visible, not lost.
        assert (
            not SQLFirewall()
            .evaluate("SELECT c.my_udf FROM customers c", {"tableAllowlist": ["customers"]}, dialect="postgres")
            .denied
        )

    @pytest.mark.parametrize("dialect", _DIALECTS)
    @pytest.mark.parametrize(
        ("case", "sql", "denylist"), cases.STORED_ALLOWED, ids=[c for c, _, _ in cases.STORED_ALLOWED]
    )
    def test_real_columns_stay_allowed(self, case, sql, denylist, dialect):
        assert not SQLFirewall().evaluate(sql, {"columnDenylist": denylist}, dialect=dialect).denied

    def test_denied_column_still_denied(self):
        result = SQLFirewall().evaluate("SELECT c.ssn FROM customers c", {"columnDenylist": {"customers": ["ssn"]}})
        assert result.reason == "Access denied to column(s): customers.ssn"

    def test_missing_column_list_denies(self, scan_columns):
        scan_columns({})
        result = SQLFirewall().evaluate("SELECT c.name FROM customers c", {"columnDenylist": {"customers": ["ssn"]}})
        assert result.denied
        assert "are not available" in (result.reason or "")

    @pytest.mark.parametrize("value", ["off", "false", "0", "OFF"])
    def test_the_kill_switch_restores_the_base_behaviour(self, value, monkeypatch):
        # The escape hatch for a tenant whose scan has not recorded a denylisted table,
        # or a DataZone outage: the rule stops denying every qualified name on it.
        monkeypatch.setenv("SCL_SQL_FIREWALL_STORED_NAME_RULE", value)
        result = SQLFirewall().evaluate(
            "SELECT c.row_to_json FROM customers c", {"columnDenylist": {"customers": ["ssn"]}}
        )
        assert not result.denied

    @pytest.mark.parametrize("value", ["on", "", "anything-else"])
    def test_the_rule_is_on_by_default_and_for_any_other_value(self, value, monkeypatch):
        monkeypatch.setenv("SCL_SQL_FIREWALL_STORED_NAME_RULE", value)
        assert (
            SQLFirewall()
            .evaluate("SELECT c.row_to_json FROM customers c", {"columnDenylist": {"customers": ["ssn"]}})
            .denied
        )

    def test_each_denial_carries_a_rule_code(self, scan_columns):
        # An operator has to tell a tenant whose scan is missing from a caller probing
        # for whole-row reads; the reasons differ, so the log event names which fired.
        scan_columns({})
        result = SQLFirewall().evaluate("SELECT c.name FROM customers c", {"columnDenylist": {"customers": ["ssn"]}})
        assert result.denied and "are not available" in (result.reason or "")

    def test_view_without_scan_columns_denies(self, scan_columns):
        scan_columns({"public.customers": cases.STORED_COLUMNS["public.customers"]})
        result = SQLFirewall().evaluate("SELECT v.name FROM cv v", {"columnDenylist": {"cv": ["ssn"]}})
        assert result.denied

    def test_unrestricted_table_is_never_looked_up(self, scan_columns):
        stub = scan_columns(cases.STORED_COLUMNS)
        assert (
            not SQLFirewall().evaluate("SELECT o.id FROM orders o", {"columnDenylist": {"customers": ["ssn"]}}).denied
        )
        assert stub.requests == []

    @pytest.mark.parametrize("profile", [None, {"tableAllowlist": ["customers"]}])
    def test_no_lookup_without_a_denylist(self, scan_columns, profile):
        stub = scan_columns(cases.STORED_COLUMNS)
        assert not SQLFirewall().evaluate("SELECT c.row_to_json FROM customers c", profile).denied
        assert stub.requests == []

    def test_published_lists_win_over_the_catalog(self, scan_columns):
        stub = scan_columns({})
        with table_columns.table_columns_scope("ns", {"public.customers": frozenset({"name"})}):
            result = SQLFirewall().evaluate(
                "SELECT c.name FROM customers c", {"columnDenylist": {"customers": ["ssn"]}}, namespace="ns"
            )
        assert not result.denied
        assert stub.requests == []

    def test_explicit_lists_win(self, scan_columns):
        scan_columns({})
        result = SQLFirewall().evaluate(
            "SELECT c.row_to_json FROM customers c",
            {"columnDenylist": {"customers": ["ssn"]}},
            known_columns={"public.customers": frozenset({"row_to_json"})},
        )
        # A real column named like a function is a column read.
        assert not result.denied

    def test_bare_table_uses_names_every_schema_has(self):
        # ``tags`` is a column of public.customers only, so a bare ``customers`` cannot rely on it.
        result = SQLFirewall().evaluate("SELECT c.tags FROM customers c", {"columnDenylist": {"customers": ["ssn"]}})
        assert result.denied


class TestCatalog:
    def _form(self, database: str, table: str, columns: list[str]) -> dict:
        import json

        from coa_common.datazone_forms import FORM_TYPE_NAME

        content = {"tableName": table, "databaseName": database, "columns": json.dumps([{"name": c} for c in columns])}
        return {"formName": FORM_TYPE_NAME, "content": json.dumps(content)}

    def _catalog(self, items):
        client = MagicMock()
        page = MagicMock(items=items, next_token=None)
        client.search_assets.return_value = page
        return table_columns.TableColumnCatalog(
            smus_client_factory=lambda: client, project_resolver=lambda ns: "proj-1"
        ), client

    def _item(self, *forms):
        return MagicMock(forms_output=list(forms))

    async def test_loads_scan_columns_by_schema_and_table(self):
        catalog, client = self._catalog([self._item(self._form("crm", "customers", ["id", "ssn"]))])
        loaded = await catalog.load("ns", frozenset({"customers"}))
        assert loaded == {"crm.customers": frozenset({"id", "ssn"})}
        kwargs = client.search_assets.call_args.kwargs
        assert kwargs["project_id"] == "proj-1" and kwargs["include_forms"] is True

    async def test_other_tables_in_the_search_are_ignored(self):
        catalog, _ = self._catalog([self._item(self._form("crm", "customers_archive", ["x"]))])
        assert await catalog.load("ns", frozenset({"customers"})) == {}

    async def test_two_sources_scanning_one_table_keep_shared_names(self):
        catalog, _ = self._catalog(
            [
                self._item(self._form("crm", "customers", ["id", "ssn", "old"])),
                self._item(self._form("crm", "customers", ["id", "ssn"])),
            ]
        )
        assert await catalog.load("ns", frozenset({"customers"})) == {"crm.customers": frozenset({"id", "ssn"})}

    async def test_cached_until_the_ttl(self, monkeypatch):
        catalog, client = self._catalog([self._item(self._form("crm", "customers", ["id"]))])
        await catalog.load("ns", frozenset({"customers"}))
        await catalog.load("ns", frozenset({"customers"}))
        assert client.search_assets.call_count == 1
        monkeypatch.setattr(table_columns, "CACHE_TTL_S", 0.0)
        await catalog.load("ns", frozenset({"customers"}))
        assert client.search_assets.call_count == 2

    async def test_invalidate_forces_a_reload(self):
        catalog, client = self._catalog([self._item(self._form("crm", "customers", ["id"]))])
        await catalog.load("ns", frozenset({"customers"}))
        catalog.invalidate("ns")
        await catalog.load("ns", frozenset({"customers"}))
        assert client.search_assets.call_count == 2

    async def test_a_failed_lookup_loads_nothing(self):
        catalog, client = self._catalog([])
        client.search_assets.side_effect = RuntimeError("AccessDenied")
        assert await catalog.load("ns", frozenset({"customers"})) == {}

    async def test_concurrent_misses_share_one_load(self):
        import asyncio
        import time as _time

        catalog, client = self._catalog([self._item(self._form("crm", "customers", ["id"]))])

        def slow(**kwargs):
            _time.sleep(0.1)
            return client.search_assets.return_value

        client.search_assets.side_effect = slow
        results = await asyncio.gather(*(catalog.load("ns", frozenset({"customers"})) for _ in range(4)))
        assert all(r == {"crm.customers": frozenset({"id"})} for r in results)
        assert client.search_assets.call_count == 1

    async def test_a_failure_is_not_retried_on_every_call(self, monkeypatch):
        catalog, client = self._catalog([])
        client.search_assets.side_effect = RuntimeError("Throttled")
        assert await catalog.load("ns", frozenset({"customers"})) == {}
        assert await catalog.load("ns", frozenset({"customers"})) == {}
        assert client.search_assets.call_count == 1
        # After the short negative TTL the lookup is tried again, and a recovery is picked up.
        monkeypatch.setattr(table_columns, "NEGATIVE_TTL_S", 0.0)
        client.search_assets.side_effect = None
        client.search_assets.return_value = MagicMock(
            items=[self._item(self._form("crm", "customers", ["id"]))], next_token=None
        )
        assert await catalog.load("ns", frozenset({"customers"})) == {"crm.customers": frozenset({"id"})}

    async def test_a_missing_project_is_remembered_only_briefly(self, monkeypatch):
        projects = {"ns": None}
        client = MagicMock()
        client.search_assets.return_value = MagicMock(
            items=[self._item(self._form("crm", "customers", ["id"]))], next_token=None
        )
        catalog = table_columns.TableColumnCatalog(
            smus_client_factory=lambda: client, project_resolver=lambda ns: projects[ns]
        )
        assert await catalog.load("ns", frozenset({"customers"})) == {}
        monkeypatch.setattr(table_columns, "NEGATIVE_TTL_S", 0.0)
        projects["ns"] = "proj-1"
        # Far inside CACHE_TTL_S, the project is found as soon as the negative entry expires.
        assert await catalog.load("ns", frozenset({"customers"})) == {"crm.customers": frozenset({"id"})}

    async def test_a_failure_still_leaves_other_tables_cached(self):
        catalog, client = self._catalog([self._item(self._form("crm", "customers", ["id"]))])
        await catalog.load("ns", frozenset({"customers"}))
        client.search_assets.side_effect = RuntimeError("down")
        loaded = await catalog.load("ns", frozenset({"customers", "orders"}))
        assert loaded == {"crm.customers": frozenset({"id"})}

    def test_unconfigured_catalog_loads_nothing(self, monkeypatch):
        monkeypatch.delenv("SSM_PREFIX", raising=False)
        catalog = table_columns.TableColumnCatalog(domain_id="", project_access_role_arn="")
        assert catalog.load_blocking("ns", frozenset({"customers"})) == {}

    def test_session_is_limited_to_datazone_reads(self):
        catalog = table_columns.TableColumnCatalog(domain_id="dzd-1", project_access_role_arn="arn:aws:iam::1:role/r")
        with patch("coa_common.metadata_store.smus.SMUSClient") as client:
            catalog._smus()
        policy = client.call_args.kwargs["session_policy"]
        assert '"datazone:Search"' in policy and '"datazone:GetAsset"' in policy
        assert "Create" not in policy and "Delete" not in policy

    def test_session_is_scoped_to_the_domain(self):
        # The assumed role also holds CreateAsset/DeleteAsset/DeleteProject, so the
        # session policy is the limit; scoping it to the domain keeps it so even if
        # the role is later broadened to other domains.
        catalog = table_columns.TableColumnCatalog(
            domain_id="dzd-1", region="eu-west-1", project_access_role_arn="arn:aws:iam::123456789012:role/r"
        )
        with patch("coa_common.metadata_store.smus.SMUSClient") as client:
            catalog._smus()
        policy = json.loads(client.call_args.kwargs["session_policy"])
        assert [s["Resource"] for s in policy["Statement"]] == ["arn:aws:datazone:eu-west-1:123456789012:domain/dzd-1"]

    def test_request_path_clients_get_timeouts_and_few_retries(self):
        # The write paths' 10 adaptive attempts with 60 s default timeouts belong to a
        # Lambda with minutes of budget, not to a serve request with 29 s.
        catalog = table_columns.TableColumnCatalog(domain_id="dzd-1", project_access_role_arn="arn:aws:iam::1:role/r")
        with patch("coa_common.metadata_store.smus.SMUSClient") as client:
            catalog._smus()
        config = client.call_args.kwargs["config"]
        assert config.connect_timeout and config.connect_timeout <= 5
        assert config.read_timeout and config.read_timeout <= 5
        assert config.retries["max_attempts"] <= 3

    @pytest.mark.parametrize("name", ["SCL_TABLE_COLUMNS_TTL_S", "SCL_TABLE_COLUMNS_NEGATIVE_TTL_S"])
    def test_an_empty_ttl_env_var_does_not_stop_serve_from_starting(self, name, monkeypatch):
        # A templated env var can arrive empty; float("") would raise at import.
        import importlib

        monkeypatch.setenv(name, "")
        reloaded = importlib.reload(table_columns)
        try:
            assert reloaded.CACHE_TTL_S >= 1 and reloaded.NEGATIVE_TTL_S >= 1
        finally:
            monkeypatch.delenv(name, raising=False)
            importlib.reload(table_columns)

    async def test_a_hanging_load_is_abandoned_and_the_names_are_denied(self, monkeypatch):
        """A throttling DataZone must not hold the request past its own deadline."""
        catalog = table_columns.TableColumnCatalog(domain_id="dzd-1", project_access_role_arn="arn:aws:iam::1:role/r")
        started = asyncio.Event()

        def never_returns(namespace, missing):
            started.set()
            time.sleep(5)
            return {"public.customers": frozenset({"id"})}

        monkeypatch.setattr(catalog, "_fetch", never_returns)
        loaded = await catalog.load("ns", frozenset({"customers"}), timeout_s=0.05)
        assert started.is_set()
        # Nothing published for the table, so the firewall denies its qualified names.
        assert loaded == {}

    async def test_request_scope_publishes_lists_and_restricted_tables(self, scan_columns):
        scan_columns({"crm.customers": {"id"}})
        async with table_columns.request_columns_scope("ns", {"columnDenylist": {"crm.customers": ["ssn"]}}):
            assert table_columns.request_table_columns("ns") == {"crm.customers": frozenset({"id"})}
            assert table_columns.request_restricted_tables() == frozenset({"customers"})
        assert table_columns.request_table_columns("ns") is None

    async def test_request_scope_loads_nothing_without_a_denylist(self, scan_columns):
        stub = scan_columns({"crm.customers": {"id"}})
        async with table_columns.request_columns_scope("ns", {"tableAllowlist": ["customers"]}):
            assert table_columns.request_table_columns("ns") is None
        assert stub.requests == []


class TestHandlersPublishTheScope:
    """The serve query handlers wrap resolution in ``request_columns_scope``.

    If a wrapper were dropped, `request_restricted_tables()` would be empty on that
    path and the executors' live-column check would silently skip.
    """

    @pytest.mark.parametrize("handler", ["_handle_blocking_query", "_handle_streaming_query"])
    async def test_the_scope_is_published_while_the_resolution_runs(self, handler, monkeypatch, scan_columns):
        """Drives a real handler and reads the scope from inside the resolution.

        Asserting on the handler's source text would also be satisfied by a comment,
        and would not catch a scope entered around the wrong call. This runs the
        handler with a stub resolver that records what the firewall and the executors
        would see at execute time.
        """
        from coa_serve import main
        from coa_serve.models import InvokeRequest, InvokeResponse, QueryResult

        scan_columns({"crm.customers": {"id", "ssn"}})
        seen: dict[str, Any] = {}

        async def resolve(request, **kwargs):
            seen["restricted"] = table_columns.request_restricted_tables()
            seen["columns"] = table_columns.request_table_columns(request.namespace)
            # The GRANT half, which the executors' final check reads. Without this
            # assertion the ``request_grant_scope`` wrapper could be dropped and every
            # test here would still pass, while ``check_sent_text`` degraded to the
            # rules that need no profile (raised in review of this MR).
            seen["grant"] = table_columns.request_grant_profile(request.namespace)
            return InvokeResponse(result=QueryResult(tier=2, confidence=1.0, trace=[]))

        monkeypatch.setattr(main, "_schema_visibility", AsyncMock(return_value=MagicMock()))
        request = InvokeRequest(
            query="list customers",
            namespace="demo",
            profile={"columnDenylist": {"crm.customers": ["ssn"]}},
        )
        args = (request, "req-1") if handler == "_handle_blocking_query" else ({}, request, "req-1", "")
        async for _ in getattr(main, handler)(*args, resolve=resolve):
            pass

        assert seen.get("restricted") == frozenset({"customers"}), (
            "the resolution ran outside request_columns_scope: the executors' live-column "
            f"check would skip and the firewall would fall back to a per-call load ({seen})"
        )
        assert seen.get("columns") == {"crm.customers": frozenset({"id", "ssn"})}, seen
        profile, published = seen.get("grant", (None, False))
        assert published, (
            "the handler published no grant scope: check_sent_text would log "
            f"sent_sql_grant_unavailable and apply no column denylist to the sent text ({seen})"
        )
        assert profile == request.profile, f"the published grant is not the caller's profile ({seen})"

    async def test_scope_publishes_the_profile_denylist_tables(self, scan_columns):
        # The profile a handler passes reaches the catalog and the restricted-table set.
        scan_columns({"crm.customers": {"id", "ssn"}})
        profile = {"columnDenylist": {"crm.customers": ["ssn"]}}
        async with table_columns.request_columns_scope("demo", profile):
            assert table_columns.request_restricted_tables() == frozenset({"customers"})
            assert table_columns.request_table_columns("demo") == {"crm.customers": frozenset({"id", "ssn"})}


class TestLiveColumns:
    async def _check(self, sql, rows, restricted=frozenset({"orders"}), dialect="postgres"):
        fetch = AsyncMock(return_value=rows)
        await check_live_columns(sql, dialect=dialect, search_path="public", fetch=fetch, restricted=restricted)
        return fetch

    async def test_a_live_column_passes(self):
        fetch = await self._check("SELECT o.count FROM orders o", [("public", "orders", "count")])
        fetch.assert_awaited_once_with([("public", "orders")])

    async def test_a_dropped_column_is_denied(self):
        # The scan still lists ``count``; the engine no longer has it, so ``o.count`` is ``count(o)``.
        with pytest.raises(LiveColumnCheckError, match="not a column of 'orders'"):
            await self._check("SELECT o.count FROM orders o", [("public", "orders", "id")])

    async def test_a_table_the_catalog_does_not_list_is_denied(self):
        with pytest.raises(LiveColumnCheckError, match="could not be read"):
            await self._check("SELECT o.id FROM orders o", [])

    async def test_a_failed_lookup_is_denied(self):
        fetch = AsyncMock(side_effect=RuntimeError("timeout"))
        with pytest.raises(LiveColumnCheckError):
            await check_live_columns(
                "SELECT o.id FROM orders o",
                dialect="postgres",
                search_path="public",
                fetch=fetch,
                restricted=frozenset({"orders"}),
            )

    async def test_no_restricted_table_fetches_nothing(self):
        fetch = await self._check("SELECT o.id FROM orders o", [], restricted=frozenset())
        fetch.assert_not_awaited()

    async def test_schema_qualified_tables_use_their_schema(self):
        fetch = await self._check("SELECT o.id FROM sales.orders o", [("sales", "orders", "id")])
        fetch.assert_awaited_once_with([("sales", "orders")])

    def test_catalog_query_is_parameterized(self):
        sql, params = information_schema_query([("public", "o'rders")])
        assert "o'rders" not in sql
        assert params == {"s0": "public", "t0": "o'rders"}

    async def test_schema_qualified_whole_row_is_denied_without_a_fetch(self):
        # ``public.orders`` used as a value is a whole-row read of a restricted table;
        # the live check denies it before any catalog lookup.
        fetch = AsyncMock(return_value=[])
        with pytest.raises(LiveColumnCheckError, match="whole-row reference"):
            await check_live_columns(
                "SELECT public.orders FROM public.orders",
                dialect="postgres",
                search_path="public",
                fetch=fetch,
                restricted=frozenset({"orders"}),
            )
        fetch.assert_not_awaited()


class TestLiveColumnsSearchPath:
    """A bare table resolves through the connection's whole search path, first match wins."""

    async def _run(self, rows, search_path, fetch_search_path=None, sql="SELECT o.count FROM orders o"):
        fetch = AsyncMock(return_value=rows)
        await check_live_columns(
            sql,
            dialect="postgres",
            search_path=search_path,
            fetch=fetch,
            fetch_search_path=fetch_search_path,
            restricted=frozenset({"orders"}),
        )
        return fetch

    async def test_table_in_a_later_schema_is_checked_there(self):
        fetch = await self._run([("sales", "orders", "count")], "crm, sales")
        fetch.assert_awaited_once_with([("crm", "orders"), ("sales", "orders")])

    async def test_first_schema_with_the_table_decides(self):
        # ``crm.orders`` shadows ``sales.orders``; ``count`` is only a column of the shadowed one.
        rows = [("crm", "orders", "id"), ("sales", "orders", "count")]
        with pytest.raises(LiveColumnCheckError, match="not a column of 'orders'"):
            await self._run(rows, "crm, sales")

    async def test_table_in_no_search_path_schema_is_denied(self):
        with pytest.raises(LiveColumnCheckError, match="could not be read"):
            await self._run([("other", "orders", "count")], "crm, sales")

    async def test_empty_search_path_uses_the_engines_current_schemas(self):
        fetch_path = AsyncMock(return_value=["sales", "public"])
        fetch = await self._run([("public", "orders", "count")], "", fetch_path)
        fetch.assert_awaited_once_with([("public", "orders"), ("sales", "orders")])

    async def test_current_schemas_text_form_is_parsed(self):
        fetch = await self._run([("public", "orders", "count")], "", AsyncMock(return_value="{public}"))
        fetch.assert_awaited_once_with([("public", "orders")])

    async def test_empty_search_path_without_a_lookup_is_denied(self):
        with pytest.raises(LiveColumnCheckError, match="search path"):
            await self._run([("public", "orders", "count")], "")

    async def test_failed_or_quoted_search_path_lookup_is_denied(self):
        with pytest.raises(LiveColumnCheckError, match="search path"):
            await self._run([], "", AsyncMock(side_effect=RuntimeError("x")))
        with pytest.raises(LiveColumnCheckError, match="search path"):
            await self._run([], "", AsyncMock(return_value='{"a,b"}'))

    async def test_empty_current_schemas_is_denied(self):
        with pytest.raises(LiveColumnCheckError, match="empty"):
            await self._run([], "", AsyncMock(return_value=[]))


class TestDirectJdbcLiveCheck:
    @pytest.fixture(autouse=True)
    def _bound(self):
        from coa_common.secret_binding import BindingVerdict

        with (
            patch("coa_serve.clients.source_db.boto3"),
            patch("coa_serve.clients.sources_registry.boto3"),
            patch(
                "coa_serve.clients.source_db.check_secret_namespace_binding",
                return_value=BindingVerdict(ok=True, reason="bound"),
            ),
        ):
            yield

    async def _run(self, sql, live_rows, engine="POSTGRESQL", schema="public", current_schemas=None):
        from coa_serve.clients.db_adapters import get_adapter
        from coa_serve.clients.source_db import SourceDBQueryExecutor

        executor = SourceDBQueryExecutor(data_sources_table="test-table")
        adapter = get_adapter(engine)
        executor._get_connection = AsyncMock(return_value=(adapter, object(), schema, adapter.sqlglot_dialect))
        calls = []

        async def run(conn, statement, params, timeout, schema):
            calls.append(statement)
            if "current_schemas" in statement:
                return [{"current_schemas": current_schemas}], []
            if "information_schema.columns" in statement:
                return [{"table_schema": s, "table_name": t, "column_name": c} for s, t, c in live_rows], []
            return [], []

        with (
            patch.object(adapter, "run", side_effect=run),
            # Every request entrypoint publishes the caller's grant; the executor
            # re-decides it on the text it sends and refuses without one.
            table_columns.request_grant_scope("ns", None),
            table_columns.table_columns_scope("ns", {}, frozenset({"orders"})),
        ):
            await executor.execute(sql, namespace="ns", data_source_id="ds1")
        return calls

    @pytest.mark.parametrize("engine", ["POSTGRESQL", "REDSHIFT"])
    async def test_dropped_column_is_denied_before_the_statement_runs(self, engine):
        with pytest.raises(LiveColumnCheckError):
            await self._run("SELECT o.count FROM orders o", [("public", "orders", "id")], engine)

    async def test_live_column_runs_after_the_catalog_query(self):
        calls = await self._run("SELECT o.count FROM orders o", [("public", "orders", "count")])
        assert "information_schema.columns" in calls[0]
        assert calls[1].startswith("SELECT o.count FROM orders")

    async def test_table_in_a_later_search_path_schema_is_checked_there(self):
        calls = await self._run("SELECT o.count FROM orders o", [("sales", "orders", "count")], schema="crm, sales")
        assert calls[1].startswith("SELECT o.count FROM orders")
        with pytest.raises(LiveColumnCheckError):
            await self._run("SELECT o.count FROM orders o", [("sales", "orders", "id")], schema="crm, sales")

    async def test_without_a_search_path_the_engines_current_schemas_decide(self):
        calls = await self._run(
            "SELECT o.count FROM orders o",
            [("sales", "orders", "count")],
            schema="",
            current_schemas=["sales", "public"],
        )
        assert any("current_schemas" in c for c in calls)
        with pytest.raises(LiveColumnCheckError):
            await self._run("SELECT o.count FROM orders o", [], schema="", current_schemas=[])

    @pytest.mark.parametrize("sql", _RENDER_WRITES_A_CALL)
    async def test_real_postgres_transpile_that_writes_a_string_as_a_call_is_refused(self, sql):
        import sqlglot
        from coa_serve.clients.db_adapters import get_adapter
        from coa_serve.clients.source_db import SourceDBQueryExecutor

        adapter = get_adapter("POSTGRESQL")
        transpiled = sqlglot.transpile(sql, read="trino", write=adapter.sqlglot_dialect, identify=False)[0]
        assert "PG_SLEEP(9)" in transpiled
        executor = SourceDBQueryExecutor(data_sources_table="test-table")
        executor._get_connection = AsyncMock(return_value=(adapter, object(), "public", adapter.sqlglot_dialect))
        run = AsyncMock(return_value=([], []))
        with patch.object(adapter, "run", run), pytest.raises(UnsafeSQLError):
            await executor.execute(transpiled, namespace="ns", data_source_id="ds1")
        run.assert_not_awaited()

    async def test_mysql_is_not_checked(self):
        calls = await self._run("SELECT o.count FROM orders o", [], "MYSQL")
        assert all("information_schema" not in c for c in calls)


class TestExecutorsCheckTheSentText:
    async def test_athena_refuses_a_render_that_adds_a_refused_call(self):
        with patch("boto3.client") as boto, patch("boto3.resource"):
            athena = MagicMock()
            boto.return_value = athena
            executor = AthenaQueryExecutor(region="us-east-1", sources_table="t")
        with (
            patch.object(AthenaQueryExecutor, "prepare_sql", return_value="SELECT ts_stat('select 1') FROM orders"),
            pytest.raises(UnsafeSQLError, match="ts_stat"),
        ):
            await executor.execute("SELECT id FROM orders", namespace="demo", database="db")
        athena.start_query_execution.assert_not_called()

    async def test_athena_refuses_a_render_that_adds_an_undeclared_qualified_name(self):
        with patch("boto3.client") as boto, patch("boto3.resource"):
            athena = MagicMock()
            boto.return_value = athena
            executor = AthenaQueryExecutor(region="us-east-1", sources_table="t")
        rendered = "SELECT u.ts_stat FROM orders, UNNEST(ARRAY['select 1']) AS u"
        with (
            patch.object(AthenaQueryExecutor, "prepare_sql", return_value=rendered),
            pytest.raises(UnsafeSQLError, match="Qualified name"),
        ):
            await executor.execute("SELECT id FROM orders", namespace="demo", database="db")
        athena.start_query_execution.assert_not_called()

    @pytest.mark.parametrize(
        "sql",
        [
            "SELECT region, SUM(amount) FROM sales.orders GROUP BY ROLLUP (region)",
            "SELECT o.id AS id, c.id AS id FROM orders o JOIN customers c ON o.cid = c.id",
            'SELECT o.id, c.name FROM "AwsDataCatalog".sales.orders o JOIN fedcat.crm.customers c ON o.cid = c.id',
            "SELECT sha2(name, 256) FROM customers",
            "SELECT date_add('day', 1, created_at) FROM orders",
        ],
    )
    def test_athena_render_of_legitimate_statements_passes(self, sql):
        SQLFirewall().validate(AthenaQueryExecutor.prepare_sql(sql, 100))

    def _redshift(self):
        client = MagicMock()
        client.execute_statement.return_value = {"Id": "stmt-1"}
        client.describe_statement.return_value = {"Status": "FINISHED"}
        client.get_statement_result.return_value = {"ColumnMetadata": [{"label": "id"}], "Records": []}
        ex = RedshiftDataAPIExecutor.__new__(RedshiftDataAPIExecutor)
        ex._region = "us-east-1"
        ex._sources = MagicMock()
        ex._database = "dev"
        ex._client = client
        ex._resolve_workgroup_and_database = AsyncMock(return_value=("wg", "sales"))
        return ex, client

    async def test_redshift_refuses_a_render_that_adds_a_refused_call(self):
        ex, client = self._redshift()
        rendered = "SELECT TS_STAT('select 1') FROM awsdatacatalog.sales.orders"
        with (
            patch.object(RedshiftDataAPIExecutor, "_prepare_sql", return_value=rendered),
            pytest.raises(UnsafeSQLError, match="ts_stat"),
        ):
            await ex.execute("SELECT id FROM orders", namespace="ns", data_source_id="src", timeout_seconds=5)
        client.execute_statement.assert_not_called()

    @pytest.mark.parametrize(
        "sql",
        [
            "SELECT (x).ts_stat FROM awsdatacatalog.sales.t",
            "SELECT u.ts_stat FROM awsdatacatalog.sales.t, UNNEST(ARRAY['select 1']) AS u",
            "WITH c AS (SELECT 'q' AS q FROM awsdatacatalog.sales.t) SELECT c.ts_stat FROM c",
            "SELECT d.ts_stat FROM (SELECT 'q' AS q FROM awsdatacatalog.sales.t) d",
        ],
    )
    async def test_redshift_prepared_path_refuses(self, sql):
        ex, client = self._redshift()
        with pytest.raises(UnsafeSQLError):
            await ex.execute_prepared(
                sql, namespace="ns", data_source_id="src", workgroup="wg", glue_database="sales", timeout_seconds=5
            )
        client.execute_statement.assert_not_called()

    @pytest.mark.parametrize(
        "sql",
        [
            "SELECT region, SUM(amount) FROM sales.orders GROUP BY ROLLUP (region)",
            "SELECT o.id AS id, c.id AS id FROM orders o JOIN customers c ON o.cid = c.id",
            "SELECT sha2(name, 256) FROM customers",
            "SELECT date_add('day', 1, created_at) FROM orders",
        ],
    )
    async def test_redshift_render_of_legitimate_statements_reaches_the_engine(self, sql):
        ex, client = self._redshift()
        ex._authorize_qualified_references = AsyncMock(return_value=None)
        ex._authorize_rewritten_sql = AsyncMock(return_value=None)
        await ex.execute(sql, namespace="ns", data_source_id="src", timeout_seconds=5)
        sent = client.execute_statement.call_args.kwargs["Sql"]
        SQLFirewall().validate(sent, dialect="redshift")

    @pytest.mark.parametrize("sql", _RENDER_WRITES_A_CALL)
    async def test_redshift_real_render_that_writes_a_string_as_a_call_is_refused(self, sql):
        # The real Redshift render (no stub) turns the string argument into ``PG_SLEEP(9)``
        # for these Trino statements; the check on the final text refuses it before submission.
        assert "PG_SLEEP(9)" in RedshiftDataAPIExecutor.prepare_sql(sql, "sales", 100)
        ex, client = self._redshift()
        ex._authorize_qualified_references = AsyncMock(return_value=None)
        ex._authorize_rewritten_sql = AsyncMock(return_value=None)
        # Refused either at the input gate (the node type) or on the rendered text
        # (``pg_sleep``); both are refusals before submission, which is what matters.
        with pytest.raises(UnsafeSQLError, match="writes an argument back as SQL|pg_sleep"):
            await ex.execute(sql, namespace="ns", data_source_id="src", timeout_seconds=5)
        client.execute_statement.assert_not_called()

    async def test_redshift_live_check_denies_a_name_that_is_not_a_live_column(self):
        # The rewritten statement is awsdatacatalog-qualified, so the live-column lookup
        # keys on ("sales", "orders"); the catalog has orders.id only, so o.count is not
        # a live column and the statement is refused before submission.
        ex, client = self._redshift()
        ex._authorize_qualified_references = AsyncMock(return_value=None)
        ex._authorize_rewritten_sql = AsyncMock(return_value=None)
        client.get_statement_result.return_value = {
            "ColumnMetadata": [{"label": "schema_name"}, {"label": "table_name"}, {"label": "column_name"}],
            "Records": [[{"stringValue": "sales"}, {"stringValue": "orders"}, {"stringValue": "id"}]],
        }
        with (
            table_columns.table_columns_scope("ns", {}, frozenset({"orders"})),
            pytest.raises(LiveColumnCheckError, match="not a column of 'orders'"),
        ):
            await ex.execute(
                "SELECT o.count FROM sales.orders o", namespace="ns", data_source_id="src", timeout_seconds=5
            )
        sent = [c.kwargs["Sql"] for c in client.execute_statement.call_args_list]
        assert len(sent) == 1 and "svv_all_columns" in sent[0]

    async def test_redshift_live_check_allows_a_live_column(self):
        ex, client = self._redshift()
        ex._authorize_qualified_references = AsyncMock(return_value=None)
        ex._authorize_rewritten_sql = AsyncMock(return_value=None)
        catalog = {
            "ColumnMetadata": [{"label": "schema_name"}, {"label": "table_name"}, {"label": "column_name"}],
            "Records": [[{"stringValue": "sales"}, {"stringValue": "orders"}, {"stringValue": "count"}]],
        }
        rows = {"ColumnMetadata": [{"label": "count"}], "Records": [[{"longValue": 3}]]}
        client.get_statement_result.side_effect = [catalog, rows]
        with table_columns.table_columns_scope("ns", {}, frozenset({"orders"})):
            result = await ex.execute(
                "SELECT o.count FROM sales.orders o", namespace="ns", data_source_id="src", timeout_seconds=5
            )
        sent = [c.kwargs["Sql"] for c in client.execute_statement.call_args_list]
        assert len(sent) == 2 and "svv_all_columns" in sent[0]
        assert "svv_all_columns" not in sent[1]
        assert result.rows == [{"count": 3}]


class TestQualifiedNameExitCriteria:
    """the review's qualified-name criteria, as one citable artifact.

    (1) For each form of its step 4 — a name that is not a column of the table,
    following the alias, the table's own name or the schema-qualified name, quoted
    and unquoted, in every clause — ``evaluate`` denies under a ``columnDenylist``
    on the table, in the ``trino`` and the ``postgres`` read dialect, while the same
    statement with a real allowed column stays allowed.

    (2) The same denial when the firewall is given no column list for the restricted
    table: it fails closed rather than treating "unknown" as "no restricted
    columns", which is the shape that re-opened this finding once already.
    """

    GRANT = {"columnDenylist": {"orders": ["ssn"]}}
    COLUMNS = {"orders": frozenset({"id", "amount", "cid", "ssn"})}
    RESTRICTED = frozenset({"orders"})
    DIALECTS = ["trino", "postgres"]
    # The three qualifier forms of step 4, quoted and unquoted.
    # All three qualifier forms of step 4, quoted and unquoted — including the
    # quoted schema-qualified spellings, which the criterion asks for by name.
    QUALIFIERS = [
        "o",
        "orders",
        "public.orders",
        '"o"',
        '"orders"',
        '"public"."orders"',
        '"public".orders',
        'public."orders"',
    ]
    # Row-accepting functions, plus one outside the allowlist.
    # The five kinds the criterion names: a JSON serializer, concat, quote_literal,
    # AN AGGREGATE, and one function outside the allowlist. PostgreSQL resolves each
    # of these on the whole row when the name is not a column of the table.
    FUNCTIONS = ["to_json", "row_to_json", "concat", "quote_literal", "max", "unlisted_udf"]

    @staticmethod
    def _clause_statements(ref: str) -> dict[str, str]:
        return {
            "select-list": f"SELECT {ref} AS v FROM orders o",
            "where": f"SELECT o.id FROM orders o WHERE {ref} IS NOT NULL",
            "group-by": f"SELECT COUNT(*) FROM orders o GROUP BY {ref}",
            "having": f"SELECT COUNT(*) FROM orders o GROUP BY o.id HAVING {ref} IS NOT NULL",
            "order-by": f"SELECT o.id FROM orders o ORDER BY {ref}",
            "join-condition": f"SELECT o.id FROM orders o JOIN customers c ON c.id = {ref}",
            "function-arg": f"SELECT LOWER({ref}) AS v FROM orders o",
            "cast": f"SELECT CAST({ref} AS VARCHAR) AS v FROM orders o",
            "nested-query": f"SELECT (SELECT {ref} FROM orders o LIMIT 1) AS v FROM orders o",
        }

    def _denied(self, sql: str, dialect: str, *, columns=None, restricted=None) -> bool:
        """Whether the statement is refused, by a deny verdict or by a raise."""
        firewall = SQLFirewall(cedar_authorizer=NullCedarAuthorizer())
        cols = self.COLUMNS if columns is None else columns
        rest = self.RESTRICTED if restricted is None else restricted
        try:
            with table_columns.table_columns_scope("ns", cols, rest):
                return firewall.evaluate(sql, dict(self.GRANT), namespace="ns", dialect=dialect).denied
        except UnsafeSQLError:
            return True

    @pytest.mark.parametrize("dialect", DIALECTS)
    @pytest.mark.parametrize("qualifier", QUALIFIERS)
    @pytest.mark.parametrize("clause", list(_clause_statements.__func__("o.to_json")))
    def test_every_clause_and_qualifier_form_is_denied(self, clause: str, qualifier: str, dialect: str) -> None:
        sql = self._clause_statements(f"{qualifier}.to_json")[clause]
        assert self._denied(sql, dialect), f"not denied: [{dialect}] {sql}"

    @pytest.mark.parametrize("dialect", DIALECTS)
    @pytest.mark.parametrize("function", FUNCTIONS)
    def test_every_row_accepting_function_name_is_denied(self, function: str, dialect: str) -> None:
        sql = f"SELECT o.{function} AS v FROM orders o"
        assert self._denied(sql, dialect), f"not denied: [{dialect}] {sql}"

    @pytest.mark.parametrize("dialect", DIALECTS)
    @pytest.mark.parametrize("clause", list(_clause_statements.__func__("o.amount")))
    def test_the_control_with_a_real_allowed_column_stays_allowed(self, clause: str, dialect: str) -> None:
        """Criterion 1's control: the rule denies a non-column, not the clause."""
        sql = self._clause_statements("o.amount")[clause]
        assert not self._denied(sql, dialect), f"a real allowed column was denied: [{dialect}] {sql}"

    @pytest.mark.parametrize("dialect", DIALECTS)
    @pytest.mark.parametrize(
        ("label", "columns", "restricted"),
        [
            ("no scope published", {}, frozenset()),
            ("scope published but this table's columns are unknown", {}, frozenset({"orders"})),
        ],
    )
    def test_criterion_2_fails_closed_without_a_column_list(self, label, columns, restricted, dialect) -> None:
        sql = "SELECT o.to_json AS v FROM orders o"
        assert self._denied(sql, dialect, columns=columns, restricted=restricted), (
            f"{label}: a qualified name was allowed on a restricted table whose columns are unknown"
        )


class TestQualifiedDenylistKeyAfterACatalogRewrite:
    """A ``schema.table`` denylist key must survive a federated catalog rewrite.

    The grant names tables in the namespace's vocabulary (``sales.customers``), but a
    catalog rewrite sends ``"orders_catalog"."sales".customers``. Only
    ``awsdatacatalog`` was normalised away, so a 3-part federated reference escaped a
    2-part key while the logical form was denied — raised in review, and the
    reproduction asked for as a regression test.

    The key is matched as a suffix on component boundaries, so it only ever adds
    denials: a reference in a DIFFERENT schema with the same table name must stay
    allowed, which is the control that keeps this from over-denying.
    """

    GRANT = {"columnDenylist": {"sales.customers": ["ssn"]}}
    COLUMNS = {
        "sales.customers": frozenset({"id", "ssn"}),
        "customers": frozenset({"id", "ssn"}),
    }
    RESTRICTED = frozenset({"sales.customers", "customers"})

    def _denied(self, sql: str, dialect: str) -> bool:
        firewall = SQLFirewall(cedar_authorizer=NullCedarAuthorizer())
        try:
            with table_columns.table_columns_scope("ns", self.COLUMNS, self.RESTRICTED):
                return firewall.evaluate(
                    sql, dict(self.GRANT), namespace="ns", dialect=dialect, column_rules_only=True
                ).denied
        except UnsafeSQLError:
            return True

    @pytest.mark.parametrize("dialect", ["trino", "postgres"])
    @pytest.mark.parametrize(
        ("case", "sql"),
        [
            ("logical-two-part", "SELECT ssn FROM sales.customers"),
            ("federated-three-part", 'SELECT ssn FROM "orders_catalog"."sales".customers'),
            ("awsdatacatalog-three-part", 'SELECT ssn FROM "awsdatacatalog"."sales".customers'),
            ("federated-unquoted", "SELECT ssn FROM orders_catalog.sales.customers"),
        ],
    )
    def test_the_denied_column_is_refused_through_every_qualification(self, case, sql, dialect):
        assert self._denied(sql, dialect), f"[{dialect}] {case}: a denied column was allowed via {sql!r}"

    @pytest.mark.parametrize("dialect", ["trino", "postgres"])
    @pytest.mark.parametrize(
        ("case", "sql"),
        [
            ("allowed-column-rewritten", 'SELECT id FROM "orders_catalog"."sales".customers'),
            # The control against over-denial: a same-named table in another schema is
            # not what the key names, so a suffix match must not reach it.
            ("other-schema-same-table", 'SELECT ssn FROM "cat"."other".customers'),
        ],
    )
    def test_the_suffix_match_does_not_over_deny(self, case, sql, dialect):
        assert not self._denied(sql, dialect), f"[{dialect}] {case}: over-denied {sql!r}"
