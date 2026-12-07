# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Custom-connector Lambda → namespace binding.

A ``CUSTOM_CONNECTOR`` source names a connector Lambda the customer deployed in
their own account, and the roles that invoke it are shared by every namespace.
So naming a connector in the request says nothing about whether the calling
namespace is entitled to it. A source manager in one namespace could otherwise
attach a connector another namespace onboarded and read its schema and rows.

The binding is the same ``<prefix>:namespace`` resource tag that binds a
credential secret (:mod:`coa_sources.database.secret_binding`) and a Glue
database (:mod:`coa_sources.database.glue_ownership`): the connector's **own**
Lambda function must carry a ``<prefix>:namespace`` tag whose value LISTS the
registering namespace. The key and the value format are the shared ones —
``namespace_tag_key()`` and ``parse_namespace_tag()`` from
``coa_common.constants`` — so the value is a single-space-separated list of
namespace UUIDs, parsed identically, and a connector may serve several
namespaces.

This module is the single implementation of that rule, because it is enforced at
three points that must not drift:

* **Registration** (:mod:`coa_sources.api.database_routes`) — the front door. An
  unbound ARN is refused with a 403 before the source row is stored or any Athena
  data catalog is registered.
* **Scan time** (:mod:`~coa_sources.database.pipeline.discovery_handler` before
  ``test_connection``, and :mod:`~coa_sources.database.pipeline.federation_handler`
  before it writes ``queryable: True``) — re-verified against the STORED ARN.
  Registration alone cannot cover a row written before the rule existed, nor a
  connector whose tag changed after registration.

Two things set it apart from the credential-secret rule:

* **The tag is read on the UNQUALIFIED function ARN.** The request model accepts a
  version or alias qualifier, but Lambda tags apply to the function, not a version
  or alias, so the qualifier is stripped before ``lambda:ListTags`` is called.
* **There is no cross-account exemption.** A connector in another account is the
  normal topology, and the binding must still hold there — the connector owner
  grants ``lambda:ListTags`` to this deployment's sources roles in the function's
  resource policy so the tag is readable.

Every uncertainty fails closed. A missing or malformed ARN, a function whose tag
cannot be read (AccessDenied, not found, throttling), an absent tag, a tag that
will not parse, and a tag that does not list the namespace are all refusals. The
caller-facing message names the tag and the namespace, never the ARN's account.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass

import boto3
from botocore.exceptions import BotoCoreError, ClientError
from coa_common import sync_boto_config
from coa_common.constants import namespace_tag_key, parse_namespace_tag

from coa_sources.client_errors import ClientSafeError, client_safe_error

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class ConnectorBindingVerdict:
    """Outcome of a connector-binding check.

    ``ok`` is the only thing a caller must branch on. ``reason`` is a stable
    machine-readable code for logs and tests; ``message`` is caller-facing prose
    naming the tag and the namespace (never the ARN's account), written so a 403
    body or a stored scan error can return it unchanged.
    """

    ok: bool
    reason: str
    message: str = ""


def arn_region(arn: str) -> str:
    """Region segment of an ARN, or ``""`` when it has no parsable one."""
    parts = (arn or "").split(":")
    return parts[3] if len(parts) > 5 else ""


def unqualified_function_arn(arn: str) -> str:
    """Return the function ARN with any ``:version`` / ``:alias`` qualifier stripped.

    Lambda tags apply to the function, not a version or alias, so ``ListTags``
    must be called on the unqualified ARN. A function ARN is
    ``arn:aws:lambda:<region>:<account>:function:<name>`` with an optional
    trailing ``:<qualifier>``; a function name cannot contain a colon, so the
    first seven colon-separated segments are the unqualified ARN. A value that is
    not a full function ARN is returned unchanged, and the caller's ARN check
    refuses it.
    """
    parts = (arn or "").split(":")
    if len(parts) < 7:
        return arn or ""
    return ":".join(parts[:7])


def list_function_tags(function_arn: str, region: str) -> dict[str, str]:
    """Return the function's tags as a ``{key: value}`` map via Lambda ``ListTags``.

    ``ListTags`` reads the UNQUALIFIED function ARN. Raises ``ClientError`` /
    ``BotoCoreError`` on failure; callers fail closed on those.
    """
    client = boto3.client("lambda", region_name=region, config=sync_boto_config())
    return client.list_tags(Resource=function_arn).get("Tags", {}) or {}


def _tag_hint(namespace_id: str) -> str:
    key = namespace_tag_key()
    return (
        f"The connector Lambda is not bound to namespace '{namespace_id}'. A custom "
        f"connector may only be used by the namespaces its function is tagged for. As the "
        f"connector owner, tag the function and retry:\n"
        f"  aws lambda tag-resource --resource <connector-function-arn> "
        f"--tags '{key}=<existing ids> {namespace_id}'\n"
        f"The tag is a single space-separated list of namespace ids: if the function already "
        f"carries this tag for other namespaces, APPEND this id to the existing value rather "
        f"than replacing it — tag-resource overwrites the key, and dropping another namespace's "
        f"id unbinds its source at the next scan. If the function is in another account, also "
        f"allow lambda:ListTags to this deployment's sources roles in the function's resource policy."
    )


def _unreadable_hint(namespace_id: str, detail: str) -> str:
    key = namespace_tag_key()
    return (
        f"Could not read the connector Lambda's '{key}' tag, so the request was refused. "
        f"The binding that would authorize namespace '{namespace_id}' to use this connector "
        f"could not be verified.\n"
        f"Underlying error: {detail}\n"
        f"Check that the function exists in this deployment's region, that this deployment's "
        f"sources roles hold lambda:ListTags, and — for a function in another account — that "
        f"the function's resource policy allows lambda:ListTags to those roles."
    )


def check_connector_namespace_binding(connector_function_arn: str | None, namespace_id: str) -> ConnectorBindingVerdict:
    """Verify ``connector_function_arn`` is bound to ``namespace_id``.

    Returns an ``ok`` verdict only when the function carries a
    ``<prefix>:namespace`` tag listing the namespace. Every other outcome — a
    missing or malformed ARN, an unreadable tag, an absent tag, a tag that will
    not parse, or a tag that lists only other namespaces — is a refusal, because
    an uncertainty must never be resolved as "allowed".

    This function does not log: a refusal is logged once by its caller
    (:func:`require_connector_namespace_binding` on the scan path, the API route on
    create), so that one refusal does not produce two or three log lines.
    """
    arn = (connector_function_arn or "").strip()
    region = arn_region(arn)
    if not arn or not region:
        return ConnectorBindingVerdict(
            ok=False,
            reason="malformed-arn",
            message=_unreadable_hint(namespace_id, "connectorFunctionArn is missing or malformed"),
        )

    function_arn = unqualified_function_arn(arn)
    try:
        tags = list_function_tags(function_arn, region)
    except (ClientError, BotoCoreError) as exc:
        return ConnectorBindingVerdict(
            ok=False,
            reason="unreadable",
            message=_unreadable_hint(namespace_id, client_safe_error(exc)),
        )

    raw_tag = tags.get(namespace_tag_key())
    if raw_tag is None:
        return ConnectorBindingVerdict(ok=False, reason="tag-absent", message=_tag_hint(namespace_id))

    # A tag we cannot parse is not a binding. Reject rather than guess: the value
    # is written by whoever owns the connector, and the shared parser requires
    # whole, canonical, single-space-separated namespace UUIDs.
    try:
        bound_namespaces = parse_namespace_tag(raw_tag)
    except ValueError:
        return ConnectorBindingVerdict(ok=False, reason="malformed-tag", message=_tag_hint(namespace_id))

    if namespace_id not in bound_namespaces:
        return ConnectorBindingVerdict(ok=False, reason="not-listed", message=_tag_hint(namespace_id))

    return ConnectorBindingVerdict(ok=True, reason="bound")


class ConnectorBindingError(ClientSafeError):
    """A connector Lambda is not bound to the source's namespace.

    A :class:`~coa_sources.client_errors.ClientSafeError` so the pipeline stores
    its message unredacted — it names the tag and the namespace and carries the
    command that fixes the problem, and names no ARN or account.
    """


def require_connector_namespace_binding(
    connector_function_arn: str | None, namespace_id: str, datasource_id: str
) -> None:
    """Scan-pipeline form of :func:`check_connector_namespace_binding`: raise on refusal.

    Used by the discovery and federation handlers, where there is no caller to
    return a status code to. Callers catch :class:`ConnectorBindingError`, write
    ``queryable: false`` so serve (which gates on that attribute) stops routing to
    the catalog, then re-raise to fail the step.

    This is the single place a scan-time refusal is logged (the checker itself is
    silent): one ``connector_binding_refused`` warning carrying the reason, the
    namespace, the datasource and the function name/region — never the account.
    """
    verdict = check_connector_namespace_binding(connector_function_arn, namespace_id)
    if verdict.ok:
        return
    arn = (connector_function_arn or "").strip()
    logger.warning(
        "connector_binding_refused",
        extra={
            "reason": verdict.reason,
            "namespace_id": namespace_id,
            "datasource_id": datasource_id,
            "function_name": unqualified_function_arn(arn).rsplit(":", 1)[-1],
            "region": arn_region(arn),
        },
    )
    raise ConnectorBindingError(verdict.message)
