# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""The real column names of stored tables, for the firewall's qualified-name check.

PostgreSQL reads ``c.name`` as a column only when the relation ``c`` has a
column ``name``; otherwise it is the call ``name(c)`` on the whole row, which a
row-taking function (``to_json``, ``concat``) turns into every column of the
row. Under a ``columnDenylist`` the firewall therefore has to know a stored
table's real columns to tell a column read from a whole-row reference
(:meth:`~coa_serve.tier2.sql_firewall.SQLFirewall.evaluate`).

The columns come from the source scan: the physical columns it records as each
table's technical metadata in the namespace's DataZone project (the same
assets ``GET /namespaces/{namespaceId}/sources/{sourceId}/tables/{tableId}``
serves). They are loaded per namespace for the tables a caller's
``columnDenylist`` names, cached for a short time, and published for the
request (:func:`table_columns_scope`). A caller without a ``columnDenylist``
causes no load.

Keys are lower-cased ``schema.table``; values are the column names exactly as
the scan recorded them.
"""

from __future__ import annotations

import asyncio
import json
import os
import threading
import time
from collections.abc import AsyncIterator, Iterator, Mapping
from contextlib import asynccontextmanager, contextmanager
from contextvars import ContextVar
from typing import Any

import structlog
from coa_common import resolve_region

logger = structlog.get_logger(__name__)

TableColumns = Mapping[str, frozenset[str]]

# How long a namespace's column lists are reused. A rescan that adds a column is
# visible after at most this long; until then a name on the new column is denied
# under a denylist (fail closed). On PostgreSQL and Redshift the executors also
# re-check against the engine's live columns, so a dropped column never counts.
# ``or`` the default: a templated env var can arrive empty, and float("") raises at
# import, which would stop serve from starting (as sibling source_db.py guards too).
CACHE_TTL_S = max(1.0, float(os.environ.get("SCL_TABLE_COLUMNS_TTL_S", "120") or "120"))
# How long a failed load, a missing project, or a table the scan has not recorded is
# remembered as "no columns" (the firewall denies meanwhile). It is much shorter than
# CACHE_TTL_S so a project or scan that appears shortly after is picked up quickly, yet
# long enough that a failing DataZone is not called again on every request.
NEGATIVE_TTL_S = max(1.0, float(os.environ.get("SCL_TABLE_COLUMNS_NEGATIVE_TTL_S", "10") or "10"))

# DataZone returns at most 50 search results per page; a namespace's denylist names
# few tables, and each is looked up by name, so a small page bound suffices.
_MAX_PAGES = 10
_CLIENT_MAX_AGE_S = 45 * 60

READ_ONLY_SESSION_ACTIONS = ["datazone:Search", "datazone:GetAsset"]
# How long one namespace's column load may take, including the STS assume-role, the
# DynamoDB project lookup and every DataZone Search page. Taken out of the request's
# own budget: past this the load is abandoned and the firewall denies the names it
# could not check, rather than every denylist request in the namespace queueing
# behind the per-namespace load lock past the 29 s API Gateway limit.
LOAD_TIMEOUT_S = max(1.0, float(os.environ.get("SCL_TABLE_COLUMNS_LOAD_TIMEOUT_S", "5") or "5"))
# Request-path AWS clients: explicit timeouts and few retries. The write paths' 10
# adaptive attempts with the default 60 s timeouts belong to a Lambda with minutes
# of budget, not to a serve request with 29 s.
_CLIENT_CONNECT_TIMEOUT_S = 2
_CLIENT_READ_TIMEOUT_S = 3
_CLIENT_MAX_ATTEMPTS = 2


def read_only_session_policy(region: str, account_id: str, domain_id: str) -> str:
    """The DataZone read-only session policy, scoped to one domain when its ARN is known.

    The assumed project-access role also holds ``CreateAsset``, ``DeleteAsset`` and
    ``DeleteProject`` (the namespace stack grants them for the scan and ontology
    paths), so this session policy is what keeps serve's use of it read-only. It is
    scoped to the domain as well, so a later broadening of the role does not widen
    this session. With no account id resolvable the actions still apply, on ``*``.
    """
    resource = (
        f"arn:aws:datazone:{region}:{account_id}:domain/{domain_id}" if region and account_id and domain_id else "*"
    )
    return json.dumps(
        {
            "Version": "2012-10-17",
            "Statement": [{"Effect": "Allow", "Action": READ_ONLY_SESSION_ACTIONS, "Resource": resource}],
        }
    )


_REQUEST_COLUMNS: ContextVar[tuple[str, TableColumns, frozenset[str]] | None] = ContextVar(
    "request_table_columns", default=None
)


def request_table_columns(namespace: str) -> TableColumns | None:
    """The column lists published for this request on ``namespace``, or None when none were."""
    current = _REQUEST_COLUMNS.get()
    if current is None or current[0] != namespace:
        return None
    return current[1]


_REQUEST_GRANT: ContextVar[tuple[str, Mapping[str, Any] | None] | None] = ContextVar("request_grant", default=None)


@contextmanager
def request_grant_scope(namespace: str, profile: Mapping[str, Any] | None) -> Iterator[None]:
    """Publish the caller's grant for one request (tasks created inside inherit it)."""
    token = _REQUEST_GRANT.set((namespace, profile))
    try:
        yield
    finally:
        _REQUEST_GRANT.reset(token)


def request_grant_profile(namespace: str) -> tuple[Mapping[str, Any] | None, bool]:
    """The grant published for this request on ``namespace``, and whether one was published.

    The second element is what lets a caller tell "an unrestricted caller" from "no
    request scope here": the first is a legitimate ``None`` profile, the second means
    the executor cannot re-decide the grant and must not pretend it did.

    Returned as a pair rather than raising so each executor decides what to do.
    Today they LOG (``sent_sql_grant_unavailable``) and proceed with the rules that
    do not need a grant — they do not fail closed, because an executor also serves
    non-request callers that have no grant at all. An earlier version of this
    docstring said they fail closed, which was wrong; the degraded path is kept
    alarm-able instead, and ``TestHandlersPublishTheScope`` asserts every request
    handler publishes a scope so the degraded path is not reached on a request.
    """
    current = _REQUEST_GRANT.get()
    if current is None or current[0] != namespace:
        return None, False
    return current[1], True


def request_restricted_tables() -> frozenset[str]:
    """Bare names of the tables the request's ``columnDenylist`` restricts (empty when none was published).

    The direct-JDBC and Redshift Data executors read it to re-check a statement's
    qualified names against the engine's live columns before they run it.
    """
    current = _REQUEST_COLUMNS.get()
    return current[2] if current is not None else frozenset()


def request_restricted_columns() -> frozenset[str] | None:
    """Every column name of the restricted tables published for this request, folded lower-case.

    A bare column name in this set can bind to a restricted table's column on
    PostgreSQL and Redshift, so the render-reference check will not exempt it
    (:meth:`~.sql_firewall.SQLFirewall.require_render_within_checked_references`).
    Namespace-independent, because that check sees only the two SQL texts.

    Returns None when a restricted table's columns are NOT available — the load
    failed, timed out, or the scan never recorded them. Nothing can be proven safe
    then, so the caller must exempt nothing rather than treat "no known columns" as
    "no restricted columns", which would fail open on exactly the error path the
    load timeout makes reachable. An empty set means there is nothing to protect:
    no ``columnDenylist`` was published for this request.
    """
    current = _REQUEST_COLUMNS.get()
    if current is None:
        return frozenset()
    columns, restricted = current[1], current[2]
    known = {table.rsplit(".", 1)[-1] for table in columns}
    if any(table not in known for table in restricted):
        return None
    return frozenset(
        column.lower()
        for table, table_columns in columns.items()
        if table.rsplit(".", 1)[-1] in restricted
        for column in table_columns
    )


@contextmanager
def table_columns_scope(
    namespace: str, columns: TableColumns | None, restricted: frozenset[str] = frozenset()
) -> Iterator[None]:
    """Publish ``columns`` and the restricted table names for one request (tasks created inside inherit them)."""
    if columns is None:
        yield
        return
    token = _REQUEST_COLUMNS.set((namespace, columns, restricted))
    try:
        yield
    finally:
        try:
            _REQUEST_COLUMNS.reset(token)
        except ValueError:
            logger.debug("table_columns_scope_reset_skipped")


def denylisted_tables(profile: Mapping[str, Any] | None) -> frozenset[str]:
    """Lower-cased bare names of the tables a profile's ``columnDenylist`` restricts."""
    raw = (profile or {}).get("columnDenylist")
    if not isinstance(raw, Mapping):
        return frozenset()
    names = set()
    for key, denied in raw.items():
        if isinstance(key, str) and key and denied:
            names.add(key.rsplit(".", 1)[-1].strip().strip('"').lower())
    return frozenset(names)


class TableColumnCatalog:
    """Loads and caches scan columns per namespace from the namespace's DataZone project."""

    def __init__(
        self,
        *,
        domain_id: str | None = None,
        project_access_role_arn: str | None = None,
        namespaces_table: str | None = None,
        region: str | None = None,
        smus_client_factory: Any = None,
        project_resolver: Any = None,
    ) -> None:
        """Configure the DataZone domain, project-access role and namespace table (env defaults)."""
        self._domain_id = domain_id if domain_id is not None else os.environ.get("SMUS_DOMAIN_ID", "")
        self._role_arn = (
            project_access_role_arn
            if project_access_role_arn is not None
            else os.environ.get("PROJECT_ACCESS_ROLE_ARN", "")
        )
        self._namespaces_table = (
            namespaces_table if namespaces_table is not None else os.environ.get("NAMESPACES_TABLE", "")
        )
        self._region = region or resolve_region()
        self._client_factory = smus_client_factory
        self._project_resolver = project_resolver
        self._client: Any = None
        self._client_created = 0.0
        # (namespace, bare table) -> (loaded_at, {schema.table: columns})
        self._cache: dict[tuple[str, str], tuple[float, dict[str, frozenset[str]]]] = {}
        # (namespace, bare table) -> when the lookup last failed or found nothing
        self._negative: dict[tuple[str, str], float] = {}
        self._lock = threading.Lock()
        # One load per namespace at a time: concurrent misses wait and then read the cache.
        self._load_locks: dict[str, threading.Lock] = {}

    @property
    def configured(self) -> bool:
        """Whether a DataZone domain is configured; without one every load returns nothing."""
        if self._client_factory is not None:
            return True
        self._resolve_settings()
        return bool(self._domain_id)

    def _resolve_settings(self) -> None:
        """Read the domain id and project-access role from SSM (``SSM_PREFIX``) when not set.

        The serve runtime carries them as SSM parameters rather than environment
        variables. A failed read leaves them empty, so every load returns nothing
        and the firewall denies the names it cannot check (fail closed); it is
        retried on the next load.
        """
        prefix = os.environ.get("SSM_PREFIX", "")
        if (self._domain_id and self._role_arn) or not prefix:
            return
        try:
            import boto3

            ssm = boto3.client("ssm", region_name=self._region)
            if not self._domain_id:
                self._domain_id = ssm.get_parameter(Name=f"{prefix}/smus/domain-id")["Parameter"]["Value"]
            if not self._role_arn:
                self._role_arn = ssm.get_parameter(Name=f"{prefix}/smus/dz-project-access-role-arn")["Parameter"][
                    "Value"
                ]
        except Exception as exc:
            logger.warning("table_columns_settings_unavailable", error=type(exc).__name__)

    def _cached(self, namespace: str, tables: frozenset[str]) -> tuple[dict[str, frozenset[str]], list[str]]:
        now = time.monotonic()
        result: dict[str, frozenset[str]] = {}
        missing = []
        for table in sorted(tables):
            cached = self._cache.get((namespace, table))
            if cached is not None and now - cached[0] < CACHE_TTL_S:
                result.update(cached[1])
                continue
            failed_at = self._negative.get((namespace, table))
            if failed_at is not None and now - failed_at < NEGATIVE_TTL_S:
                continue
            missing.append(table)
        return result, missing

    def _fetch(self, namespace: str, missing: list[str]) -> dict[str, frozenset[str]]:
        """Fetch and cache ``missing``; a failure leaves them absent (the firewall then denies).

        Loads for one namespace run one at a time. A caller that waited re-reads the
        cache first, so concurrent misses for the same tables cause one DataZone
        fan-out. A failed load, a missing project and a table with no recorded
        columns are remembered for ``NEGATIVE_TTL_S`` only.
        """
        if not self.configured:
            logger.warning("table_columns_unconfigured", namespace=namespace, tables=len(missing))
            return {}
        with self._lock:
            namespace_lock = self._load_locks.setdefault(namespace, threading.Lock())
        with namespace_lock:
            result, missing = self._cached(namespace, frozenset(missing))
            if not missing:
                return result
            started = time.monotonic()
            try:
                loaded = self._load_sync(namespace, missing)
            except Exception as exc:
                logger.warning(
                    "table_columns_load_failed", namespace=namespace, tables=len(missing), error=type(exc).__name__
                )
                with self._lock:
                    for table in missing:
                        self._negative[(namespace, table)] = started
                return result
            with self._lock:
                for table in missing:
                    columns = loaded.get(table) or {}
                    if columns:
                        self._cache[(namespace, table)] = (started, columns)
                        self._negative.pop((namespace, table), None)
                        result.update(columns)
                    else:
                        self._negative[(namespace, table)] = started
            return result

    async def load(
        self, namespace: str, tables: frozenset[str], timeout_s: float | None = None
    ) -> dict[str, frozenset[str]]:
        """Column lists for every scanned table whose bare name is in ``tables``.

        A table the scan has not recorded, or a failed lookup, is simply absent:
        the firewall then denies a qualified name on that table (fail closed).

        The load is bounded by ``timeout_s`` (default :data:`LOAD_TIMEOUT_S`). On
        timeout the cached part is returned and the rest left absent, so a throttling
        or hanging DataZone denies rather than holding the request past its own
        deadline. The abandoned thread keeps running and still fills the cache, so
        the next request in the namespace is served from it.
        """
        if not tables or not namespace:
            return {}
        result, missing = self._cached(namespace, tables)
        if not missing:
            return result
        budget = LOAD_TIMEOUT_S if timeout_s is None else max(0.0, timeout_s)
        try:
            loaded = await asyncio.wait_for(asyncio.to_thread(self._fetch, namespace, missing), timeout=budget)
        except TimeoutError:
            logger.warning(
                "table_columns_load_timeout", namespace=namespace, tables=len(missing), timeout_s=round(budget, 3)
            )
            return result
        result.update(loaded)
        return result

    def load_blocking(self, namespace: str, tables: frozenset[str]) -> dict[str, frozenset[str]]:
        """:meth:`load` for a synchronous caller with no lists published for its request.

        The request entrypoints publish the lists (:func:`request_columns_scope`),
        so on the request path this is served entirely from the cache. It fetches
        only for a table not yet cached, and only off the event loop: a serve
        request runs ``evaluate`` synchronously on the loop thread, so a blocking
        DataZone fetch there would stall the loop. When a running loop is detected
        and a fetch would be needed, it returns only what is cached and leaves the
        rest absent, so the firewall denies the uncached restricted tables (fail
        closed) rather than blocking. Every request path publishes, so this only
        matters for a path that did not.
        """
        if not tables or not namespace:
            return {}
        result, missing = self._cached(namespace, tables)
        if not missing:
            return result
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            logger.info("table_columns_load_inline", namespace=namespace, tables=len(missing))
            result.update(self._fetch(namespace, missing))
            return result
        logger.warning("table_columns_unpublished_on_loop", namespace=namespace, tables=len(missing))
        return result

    def invalidate(self, namespace: str | None = None) -> None:
        """Drop cached lists (all, or one namespace's).

        There is no rescan hook today: the cache relies on ``CACHE_TTL_S``, after
        which a new column becomes queryable under a denylist. This method exists
        for a future rescan-event wiring and for tests that need a cold cache.
        """
        if namespace is None:
            self._cache.clear()
            self._negative.clear()
        else:
            for store in (self._cache, self._negative):
                for key in [k for k in store if k[0] == namespace]:
                    del store[key]

    def _smus(self) -> Any:
        # The assumed-role session lasts an hour; build a new client well before that.
        if self._client is not None and time.monotonic() - self._client_created > _CLIENT_MAX_AGE_S:
            self._client = None
        if self._client is None:
            self._client_created = time.monotonic()
            if self._client_factory is not None:
                self._client = self._client_factory()
            else:
                from botocore.config import Config
                from coa_common.metadata_store.smus import SMUSClient

                self._client = SMUSClient(
                    domain_id=self._domain_id,
                    region_name=self._region,
                    assume_role_arn=self._role_arn or None,
                    session_name="serve-table-columns",
                    session_policy=read_only_session_policy(self._region, self._role_account_id(), self._domain_id),
                    config=Config(
                        connect_timeout=_CLIENT_CONNECT_TIMEOUT_S,
                        read_timeout=_CLIENT_READ_TIMEOUT_S,
                        retries={"max_attempts": _CLIENT_MAX_ATTEMPTS, "mode": "standard"},
                    ),
                )
        return self._client

    def _role_account_id(self) -> str:
        """The account of the project-access role ARN, for the session policy's domain ARN."""
        parts = (self._role_arn or "").split(":")
        return parts[4] if len(parts) > 5 else ""

    def _project_id(self, namespace: str) -> str | None:
        if self._project_resolver is not None:
            return self._project_resolver(namespace)
        if not self._namespaces_table:
            return None
        import boto3

        item = (
            boto3.resource("dynamodb", region_name=self._region)
            .Table(self._namespaces_table)
            .get_item(Key={"PK": f"NS#{namespace}", "SK": "METADATA"}, ConsistentRead=True)
            .get("Item")
        )
        project_id = (item or {}).get("dataZoneProjectId")
        return str(project_id) if project_id else None

    def _load_sync(self, namespace: str, tables: list[str]) -> dict[str, dict[str, frozenset[str]]]:
        from coa_common.datazone_forms import FORM_TYPE_NAME, deserialize_form

        project_id = self._project_id(namespace)
        loaded: dict[str, dict[str, frozenset[str]]] = {table: {} for table in tables}
        if not project_id:
            logger.warning("table_columns_no_project", namespace=namespace)
            return loaded
        client = self._smus()
        for table in tables:
            token: str | None = None
            for _ in range(_MAX_PAGES):
                page = client.search_assets(
                    project_id=project_id,
                    search_text=table,
                    max_results=50,
                    next_token=token,
                    search_in_attributes=["name"],
                    include_forms=True,
                )
                for item in page.items:
                    for form in item.forms_output or []:
                        if form.get("formName") != FORM_TYPE_NAME:
                            continue
                        try:
                            parsed = deserialize_form(json.loads(form["content"]))
                        except (KeyError, TypeError, ValueError) as exc:
                            logger.warning(
                                "table_columns_form_unparseable",
                                namespace=namespace,
                                table=table,
                                error=type(exc).__name__,
                            )
                            continue
                        if parsed.name.lower() != table:
                            continue
                        key = f"{parsed.database}.{parsed.name}".lower() if parsed.database else parsed.name.lower()
                        names = frozenset(col.name for col in parsed.columns if col.name)
                        if not names:
                            logger.warning("table_columns_form_no_columns", namespace=namespace, table=table)
                        if names:
                            # Two sources can scan the same schema.table: keep only names both record.
                            previous = loaded[table].get(key)
                            loaded[table][key] = names if previous is None else previous & names
                token = page.next_token
                if not token:
                    break
            else:
                # The asset search was cut off at the page bound before the token ran out,
                # so a matching asset past it is missed and the table reads as "no columns".
                logger.warning("table_columns_search_truncated", namespace=namespace, table=table, pages=_MAX_PAGES)
        logger.info(
            "table_columns_loaded",
            namespace=namespace,
            tables=len(tables),
            entries=sum(len(v) for v in loaded.values()),
        )
        return loaded


_catalog: TableColumnCatalog | None = None


def default_catalog() -> TableColumnCatalog:
    """The process-wide catalog (configured from the environment)."""
    global _catalog
    if _catalog is None:
        _catalog = TableColumnCatalog()
    return _catalog


@asynccontextmanager
async def request_columns_scope(
    namespace: str, profile: Mapping[str, Any] | None, timeout_s: float | None = None
) -> AsyncIterator[None]:
    """Load and publish the column lists for one request; a caller with no ``columnDenylist`` loads nothing.

    ``timeout_s`` bounds the load with a slice of the caller's own budget; without
    one :data:`LOAD_TIMEOUT_S` applies. Either way the load cannot run past the
    request: a table whose columns did not arrive is denied, not waited for.

    The caller's grant is published for the whole request too
    (:func:`request_grant_profile`), whether or not it carries a ``columnDenylist``,
    so the executors can re-decide it on the exact text they send without every
    caller of ``execute`` having to pass it down (the review's sent-text requirement).
    """
    with request_grant_scope(namespace, profile):
        tables = denylisted_tables(profile)
        if not tables:
            yield
            return
        columns = await default_catalog().load(namespace, tables, timeout_s)
        with table_columns_scope(namespace, columns, tables):
            yield
