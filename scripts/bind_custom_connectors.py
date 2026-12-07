#!/usr/bin/env python3
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Set ``queryable: false`` on existing CUSTOM_CONNECTOR sources whose connector is unbound.

A ``CUSTOM_CONNECTOR`` source's connector Lambda must carry a
``<prefix>:namespace`` tag listing the source's namespace (see
``coa_sources.database.connector_binding`` for the rule and
``coa_common.constants`` for the key derivation). That is enforced at
registration and re-checked on every scan. But a row that already scanned once
holds ``queryable: True``, and serve routes on that attribute, not on
``status`` — so a failed next scan alone does not stop serve routing SQL to an
unbound connector's catalog until the re-check runs. This script closes that gap
for an existing deployment without waiting for a rescan.

It reads the sources table, and for every ``CUSTOM_CONNECTOR`` row runs the SAME
binding check the API and the scan pipeline use. A row whose connector is NOT
bound to the row's namespace and which is currently ``queryable`` is reported;
``--apply`` then writes ``queryable: false`` and ``status: SCAN_FAILED`` on it —
the SCAN_FAILED so the operator can tag the connector and re-scan to restore it
(re-scan is permitted only from SCAN_FAILED), keeping its discovered tables and
steward edits instead of losing them to a re-create.

A row whose binding cannot be VERIFIED — the tag could not be read (ListTags
denied, throttled, or the operator's own credentials lack lambda:ListTags on a
cross-account function) or the ARN is malformed — is reported in its own
``unverifiable`` bucket and is NOT disabled, because "could not check" is not
"unbound": disabling on it would switch off correctly bound cross-account sources
whose owner granted ListTags to the sources roles, not to the operator. Pass
``--disable-unverifiable`` to disable those too.

It is idempotent: a row already not-queryable, or one whose connector is bound,
is left untouched, so a second run over a migrated deployment changes nothing.

Usage
-----
    # Report only. Safe, read-only, makes no changes.
    scripts/bind_custom_connectors.py --table coa-dev-sources --region us-east-1

    # Apply: set queryable=false on each unbound, still-queryable row.
    scripts/bind_custom_connectors.py --table coa-dev-sources --region us-east-1 --apply

The binding tag KEY carries the deployment's prefix. It is derived from the
``--table`` name's first segment (``<prefix>-<env>-sources``) when ``--tag-prefix``
is not given, rather than silently defaulting to the brand — reading the wrong key
would report every connector as unbound.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from collections import defaultdict
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import boto3
from boto3.dynamodb.types import TypeDeserializer
from botocore.exceptions import BotoCoreError, ClientError

_REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(_REPO_ROOT / "libs" / "common" / "src"))
sys.path.insert(0, str(_REPO_ROOT / "packages" / "sources" / "src"))

from coa_sources.database.connector_binding import check_connector_namespace_binding  # noqa: E402

# The only sub-type whose connector is bound by a per-function tag.
# DATABRICKS_SQL_WAREHOUSE is connector-backed too, but its one managed connector
# is bound through the customer's role, not a tag, so it is out of scope here.
_CUSTOM_CONNECTOR = "CUSTOM_CONNECTOR"

# A verdict with one of these reasons could NOT be verified either way: ListTags was
# denied/throttled/pointed at the wrong region, or the ARN is missing/malformed. It is
# NOT counted as unbound — disabling on it would turn an operator's own missing
# lambda:ListTags grant (the normal cross-account case: the resource policy grants
# ListTags to the sources roles, not to the operator) into every cross-account source
# being switched off. Reported on its own and left queryable unless the operator passes
# --disable-unverifiable.
_UNVERIFIABLE_REASONS = frozenset({"unreadable", "malformed-arn"})

# The status a disabled row is left in, so that tagging the connector and re-scanning
# (permitted only from SCAN_FAILED) restores it with its discovered tables and steward
# edits intact — a re-create would throw those away. A literal rather than an import of
# coa_control_plane_server SourceStatus.SCAN_FAILED, so the script runs standalone.
_SCAN_FAILED_STATUS = "SCAN_FAILED"

# Worst-first so the report leads with what --apply would change. `unverifiable` leads:
# it is the bucket an operator must resolve before trusting the rest.
_STATUS_ORDER = ("unverifiable", "to-disable", "already-not-queryable", "bound")


@dataclass
class SourceRow:
    """One CUSTOM_CONNECTOR source row and the verdict for its connector."""

    pk: str
    sk: str
    namespace_id: str
    source_id: str
    name: str
    connector_arn: str
    queryable: bool
    status: str = ""
    reason: str = ""
    detail: str = ""


def _iter_custom_connector_sources(ddb: Any, table: str):
    """Yield a :class:`SourceRow` per CUSTOM_CONNECTOR source in the table.

    ``configuration`` is a JSON string on current records but a DynamoDB map on
    older ones, so items are unwrapped with ``TypeDeserializer`` and the blob is
    parsed either way.
    """
    deserializer = TypeDeserializer()
    for page in ddb.get_paginator("scan").paginate(TableName=table):
        for raw in page.get("Items", []):
            item = {k: deserializer.deserialize(v) for k, v in raw.items()}
            if item.get("sourceSubType") != _CUSTOM_CONNECTOR:
                continue
            config: Any = item.get("configuration") or "{}"
            if isinstance(config, str):
                try:
                    config = json.loads(config)
                except (json.JSONDecodeError, TypeError):
                    config = {}
            if not isinstance(config, dict):
                config = {}
            pk = str(item.get("PK", ""))
            yield SourceRow(
                pk=pk,
                sk=str(item.get("SK", "")),
                namespace_id=item.get("namespaceId") or pk.removeprefix("NS#"),
                source_id=item.get("sourceId") or str(item.get("SK", "")).removeprefix("SRC#"),
                name=item.get("name", "(unnamed)"),
                connector_arn=config.get("connectorFunctionArn") or "",
                queryable=bool(item.get("queryable")),
            )


def _unverifiable_detail(verdict: Any) -> str:
    """Report line for an unverifiable verdict, carrying the underlying error.

    The binding checker folds the real cause (AccessDenied, throttling, wrong region,
    a malformed ARN) into an ``Underlying error:`` line of its message; surface it so
    the operator can tell a permissions problem from a real binding gap.
    """
    underlying = next(
        (line.strip() for line in verdict.message.splitlines() if line.strip().lower().startswith("underlying error:")),
        "",
    )
    base = f"binding could not be verified ({verdict.reason})"
    return f"{base}; {underlying}" if underlying else base


def _classify(rows: list[SourceRow]) -> None:
    """Assign a status to every row. Read-only — runs the live binding check only."""
    for row in rows:
        verdict = check_connector_namespace_binding(row.connector_arn, row.namespace_id)
        row.reason = verdict.reason
        if verdict.ok:
            row.status = "bound"
            row.detail = "connector is tagged for this namespace"
        elif verdict.reason in _UNVERIFIABLE_REASONS:
            row.status = "unverifiable"
            row.detail = _unverifiable_detail(verdict)
        elif row.queryable:
            row.status = "to-disable"
            row.detail = f"unbound ({verdict.reason}) and currently queryable"
        else:
            row.status = "already-not-queryable"
            row.detail = f"unbound ({verdict.reason}) but already not queryable"


def _apply(
    ddb: Any, table: str, rows: list[SourceRow], *, disable_statuses: tuple[str, ...] = ("to-disable",)
) -> tuple[int, int]:
    """Write ``queryable: false`` and ``status: SCAN_FAILED`` on each still-queryable row
    whose status is in ``disable_statuses``. Returns ``(disabled, failed)``.

    ``status: SCAN_FAILED`` is written alongside so the operator can tag the connector
    and re-scan to restore the source (re-scan is permitted only from SCAN_FAILED), which
    keeps its discovered tables and steward edits rather than losing them to a re-create.
    """
    disabled = failed = 0
    for row in rows:
        if row.status not in disable_statuses or not row.queryable:
            continue
        try:
            ddb.update_item(
                TableName=table,
                Key={"PK": {"S": row.pk}, "SK": {"S": row.sk}},
                UpdateExpression="SET #q = :false, #s = :failed",
                ExpressionAttributeNames={"#q": "queryable", "#s": "status"},
                ExpressionAttributeValues={":false": {"BOOL": False}, ":failed": {"S": _SCAN_FAILED_STATUS}},
                ConditionExpression="attribute_exists(PK)",
            )
        except ClientError as exc:
            code = exc.response.get("Error", {}).get("Code", "ClientError")
            message = exc.response.get("Error", {}).get("Message", "")
            if code == "ConditionalCheckFailedException":
                # The row was deleted between the scan and this write: harmless, nothing
                # left to disable — not a failure, so it does not flip the exit code.
                row.status = "gone"
                row.detail = "row no longer exists (deleted since the scan)"
                continue
            row.detail = f"update failed: {code}: {message}" if message else f"update failed: {code}"
            failed += 1
            continue
        except BotoCoreError as exc:
            row.detail = f"update failed: {type(exc).__name__}: {exc}"
            failed += 1
            continue
        row.status = "disabled"
        row.detail = "set queryable=false, status=SCAN_FAILED"
        disabled += 1
    return disabled, failed


def _report(rows: list[SourceRow], applied: bool) -> None:
    by_status: dict[str, list[SourceRow]] = defaultdict(list)
    for row in rows:
        by_status[row.status].append(row)

    print(f"\n{len(rows)} CUSTOM_CONNECTOR source(s)\n")
    for status in (*_STATUS_ORDER, "disabled", "gone"):
        group = sorted(by_status.get(status, []), key=lambda r: (r.namespace_id, r.name))
        if not group:
            continue
        print(f"  {status.upper()} ({len(group)})")
        for row in group:
            print(f"    {row.name}  (namespace {row.namespace_id}, source {row.source_id})")
            print(f"      {row.detail}")
        print()

    pending = by_status.get("to-disable", [])
    if pending and not applied:
        print(f"{len(pending)} source(s) would be set queryable=false — re-run with --apply.\n")

    unverifiable = by_status.get("unverifiable", [])
    if unverifiable:
        print(
            f"{len(unverifiable)} source(s) could NOT be verified (the connector tag was unreadable, or "
            f"the ARN is malformed). They are LEFT queryable: fix lambda:ListTags or the ARN and re-run, "
            f"or pass --disable-unverifiable to switch them off anyway.\n"
        )

    if not pending and not unverifiable and not by_status.get("disabled"):
        print("Nothing to do — every queryable custom-connector source is bound to its namespace.\n")


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--table", required=True, help="Sources table name, e.g. coa-dev-sources")
    ap.add_argument("--region", required=True, help="Region the sources table lives in")
    ap.add_argument(
        "--tag-prefix",
        default=None,
        help="Deployment's BARE resource prefix keying the namespace tag. Default: derived from the "
        "--table name's first segment (`<prefix>-<env>-sources`), else RESOURCE_TAG_PREFIX env, else coa.",
    )
    ap.add_argument(
        "--apply",
        action="store_true",
        help="Set queryable=false on the unbound, still-queryable rows. Without this the run is read-only.",
    )
    ap.add_argument(
        "--disable-unverifiable",
        action="store_true",
        help="Also disable rows whose binding could not be verified (unreadable tag or malformed ARN). "
        "Off by default, so a missing lambda:ListTags grant does not switch off correctly bound connectors.",
    )
    args = ap.parse_args(argv)

    # The binding helper derives the tag key from RESOURCE_TAG_PREFIX per call, so set it
    # before any check runs. Reading the wrong key reports every row unbound and --apply
    # would switch them all off — so derive it from the table name (`<prefix>-<env>-sources`)
    # when not given, rather than silently falling back to the brand default.
    if args.tag_prefix is not None:
        tag_prefix = args.tag_prefix
        if not args.table.startswith(f"{tag_prefix}-"):
            print(
                f"WARNING: --tag-prefix '{tag_prefix}' does not match the --table name '{args.table}' "
                f"(expected it to start with '{tag_prefix}-'); reading tag key '{tag_prefix}:namespace'."
            )
    else:
        tag_prefix = args.table.split("-", 1)[0]
        print(f"--tag-prefix not given; using '{tag_prefix}' derived from --table '{args.table}'.")
    os.environ["RESOURCE_TAG_PREFIX"] = tag_prefix

    ddb = boto3.client("dynamodb", region_name=args.region)
    rows = list(_iter_custom_connector_sources(ddb, args.table))
    if not rows:
        print("\nNo CUSTOM_CONNECTOR sources — nothing to migrate.\n")
        return 0

    _classify(rows)
    disable_statuses = ("to-disable",) + (("unverifiable",) if args.disable_unverifiable else ())
    failed = 0
    if args.apply:
        disabled, failed = _apply(ddb, args.table, rows, disable_statuses=disable_statuses)
        print(f"\nApplied: {disabled} set queryable=false, {failed} failed")
    _report(rows, applied=args.apply)

    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
