# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""The last grant and system-catalog decisions, taken on the text an engine receives.

Every executor renders the statement again before it sends it — a dialect
transpile, a catalog rewrite, bare-table qualification, a row cap — and sqlglot
writes the string argument of some typed function nodes back as SQL. The grant,
the namespace scope and the system-catalog check were decided upstream on the
statement as the caller wrote it, in Trino, so without this the last decisions
are taken on a text other than the one that runs, which the review flagged.

Each executor calls these immediately before submission, on the exact bytes it is
about to send, so the text the final checks read IS the text that runs.

The grant comes from the request scope
(:func:`~coa_serve.tier2.table_columns.request_grant_profile`), which every
request entrypoint publishes with the caller's profile, so no caller of an
executor has to pass it down.
"""

from __future__ import annotations

import structlog

from ..tier2.cedar_authorizer import NullCedarAuthorizer
from ..tier2.sql_firewall import NamespaceSQLScopeError, SQLFirewall, UnsafeSQLError
from ..tier2.table_columns import request_grant_profile

logger = structlog.get_logger(__name__)

# Deliberately without the Cedar authorizer. Namespace admission is one decision
# per request on (namespace, action, tables), already taken upstream, and the
# render-reference check proves the sent text reads no table the checked text did
# not — so re-running Cedar here would add a second policy evaluation per query and
# a second way to fail, without deciding anything new.
#
# What IS re-decided here (``column_rules_only``): the column denylist, the
# whole-row rule and the stored-name rules, in the engine's own dialect. NOT the
# table allowlist — the grant names tables in the namespace's logical vocabulary
# while a rendered text carries the physical names a catalog rewrite produced, so
# comparing them here denies every cross-source statement. An added TABLE is
# caught by require_render_within_checked_references instead, which compares bare
# names. NOT the source-visibility rule, for the same per-request reason as Cedar.
_firewall = SQLFirewall(cedar_authorizer=NullCedarAuthorizer())


def reject_system_catalog_on_sent_text(sent_sql: str, *, dialect: str, namespace: str, route: str) -> None:
    """Run the system-catalog check on the sent text, read in the engine's own dialect."""
    try:
        _firewall.reject_engine_system_references(sent_sql, dialect=dialect, read=dialect)
    except NamespaceSQLScopeError as exc:
        logger.warning(
            "sent_sql_denied",
            check="engine_system_catalog",
            route=route,
            namespace=namespace,
            target_dialect=dialect,
            reason=str(exc),
        )
        raise


def authorize_grant_on_sent_text(
    sent_sql: str, *, dialect: str, namespace: str, route: str, data_source_id: str = ""
) -> None:
    """Re-decide the caller's grant on the sent text, in the engine's own dialect.

    With no request scope published there is no profile to apply, and the check
    runs with none: the structural rules that do not depend on a grant (the shape
    and qualified-name rules, whole-row reads, the stored-name rules) are still
    decided on the sent text, and the allowlist and denylist have nothing to
    compare against — which is what a caller with no restrictions means anyway.
    That is logged, because on a request path it means the scope was not published
    and the grant half of this check silently did nothing; it is not raised, so a
    non-request caller of an executor (no grant exists for it) is not broken.
    """
    profile, published = request_grant_profile(namespace)
    if not published:
        logger.warning("sent_sql_grant_unavailable", route=route, namespace=namespace, data_source_id=data_source_id)
    decision = _firewall.evaluate(
        sent_sql,
        dict(profile) if profile else None,
        namespace=namespace,
        dialect=dialect,
        # Only the column rules, whose names survive a render unchanged. The
        # source-visibility rule, namespace admission and the table allowlist are
        # settled upstream on the statement as written - the allowlist in the
        # namespace's logical table names, which a catalog rewrite replaces with
        # physical ones. An added TABLE is caught by the reference comparison.
        column_rules_only=True,
    )
    if decision.denied:
        logger.warning(
            "sent_sql_denied",
            check="grant",
            route=route,
            namespace=namespace,
            data_source_id=data_source_id,
            target_dialect=dialect,
            reason=decision.reason,
        )
        # ``decision.reason`` already begins with "Access denied"; prefixing it again
        # produced "Access denied: Access denied to column(s): ..." for the caller.
        raise UnsafeSQLError(decision.reason)


def check_sent_text(sent_sql: str, *, dialect: str, namespace: str, route: str, data_source_id: str = "") -> None:
    """Both final checks, in the order an operator reads them."""
    reject_system_catalog_on_sent_text(sent_sql, dialect=dialect, namespace=namespace, route=route)
    authorize_grant_on_sent_text(
        sent_sql, dialect=dialect, namespace=namespace, route=route, data_source_id=data_source_id
    )
