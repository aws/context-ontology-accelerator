# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Credential-secret → namespace binding — the single shared implementation.

A JDBC source's credential secret is bound to the namespaces entitled to it by a
``<prefix>:namespace`` resource tag whose value lists one or more namespace UUIDs
(see :mod:`coa_common.constants` for the key derivation and why the value is
parsed strictly). An **in-account** secret is usable for a namespace only if that
namespace is one of the listed entries.

This module is the ONE implementation of that rule. It lives in ``coa_common`` so
every component that reads the secret can enforce the same decision from the same
code:

* **Registration** (``coa_sources.api.database_routes``) — the front door. An ARN
  not bound to the namespace is never persisted.
* **Scan time** (``coa_sources.database.pipeline.discovery_handler`` /
  ``federation_handler``) — re-verified against the stored row before the secret
  is read or a resource policy is written onto it.
* **Serve runtime** (``coa_serve.clients.source_db``) — re-verified on the
  direct-JDBC path before ``GetSecretValue``, so a tag change takes effect for a
  live query rather than only at the next scan.

``coa_sources.database.secret_binding`` re-exports these names for backwards
compatibility; new call sites import from here.

The tag is read with ``DescribeSecret`` — metadata only, never ``GetSecretValue``.
The discovery and federation roles additionally carry IAM ``aws:ResourceTag``
conditions that enforce the binding at the platform layer, but a condition can
only assert the tag EXISTS (a shared execution role has no per-request namespace
identity), so the exact membership test lives here. The serve role is NOT gated
that way: it holds no identity GetSecretValue grant at all and reaches a credential
secret only through that secret's own resource policy, written at scan time, which
names the namespace of the last scan and not the one making the request. A shared
or re-bound secret can therefore leave that grant naming a namespace since removed
from the tag — which is exactly why serve re-checks the tag per request in
:mod:`coa_serve.clients.source_db`.

Every uncertainty fails closed, but not every refusal is final. A refusal is
either DEFINITE — a malformed ARN, an absent tag, a tag that will not parse, a tag
that does not list the namespace, or a DescribeSecret the role is refused outright
(AccessDenied/ResourceNotFound) — or RETRYABLE: an unresolvable deployment account,
or a DescribeSecret that throttled, timed out or 5xx'd. A definite refusal is a
revocation (``retryable`` False): the caller marks the source not-queryable and
400s the registration. A retryable one is an infrastructure hiccup (``retryable``
True): the caller fails closed for this attempt but leaves the source alone and
returns a 5xx, because the next scan or request can succeed unchanged. An
uncertainty is never resolved as "cross-account, skip".
"""

from __future__ import annotations

import logging
import os
from dataclasses import dataclass

import boto3
from botocore.exceptions import BotoCoreError, ClientError

from .aws_config import sync_boto_config
from .constants import namespace_tag_key, parse_namespace_tag

logger = logging.getLogger(__name__)

NAMESPACE_TAG_KEY = namespace_tag_key()

AWS_REGION: str = os.environ.get("AWS_REGION", "") or os.environ.get("AWS_DEFAULT_REGION", "us-east-1")

_deployment_account: str | None = None

# DescribeSecret failure codes that are a transient infrastructure hiccup, not a
# decision about the tag: a retry (or the next scan) can succeed unchanged, so
# they must NOT be read as a revocation. Every other ClientError code
# (AccessDenied, ResourceNotFound, validation, …) is a definite, non-retryable
# failure that fails closed — a 400 at registration, `queryable=False` at scan.
_TRANSIENT_DESCRIBE_ERROR_CODES: frozenset[str] = frozenset(
    {
        "ThrottlingException",
        "Throttling",
        "ThrottledException",
        "TooManyRequestsException",
        "RequestLimitExceeded",
        "InternalServiceError",
        "InternalServiceErrorException",
        "InternalFailure",
        "ServiceUnavailable",
        "ServiceUnavailableException",
        "RequestTimeout",
        "RequestTimeoutException",
    }
)


def _is_transient_describe_error(exc: ClientError | BotoCoreError) -> bool:
    """Whether a DescribeSecret failure is a transient hiccup, not a verdict.

    Any ``BotoCoreError`` (connection/read timeout, endpoint resolution) is
    transient. A ``ClientError`` is transient for throttling, a 5xx, or a request
    timeout; every other code (AccessDenied, ResourceNotFound, validation) is a
    definite, non-retryable failure.
    """
    if not isinstance(exc, ClientError):
        return True  # BotoCoreError: network / timeout / endpoint — always transient
    response = getattr(exc, "response", None) or {}
    if str((response.get("Error") or {}).get("Code", "")) in _TRANSIENT_DESCRIBE_ERROR_CODES:
        return True
    status = (response.get("ResponseMetadata") or {}).get("HTTPStatusCode")
    return isinstance(status, int) and status >= 500


@dataclass(frozen=True)
class BindingVerdict:
    """Outcome of a binding check.

    ``ok`` is the only thing a caller must branch on. ``reason`` is a stable
    machine-readable code for logs and tests; ``message`` is caller-facing prose;
    ``retryable`` marks a failure that is an infrastructure hiccup rather than a
    refusal, so an API caller gets a 5xx and a re-scan can succeed unchanged.
    """

    ok: bool
    reason: str
    message: str = ""
    retryable: bool = False


class SecretNamespaceBindingError(RuntimeError):
    """Raised by :func:`require_secret_namespace_binding` on a refusal.

    Subclasses ``RuntimeError`` so existing scan-pipeline handling (and tests that
    match on the message) is unchanged. Carries the :class:`BindingVerdict` so a
    caller can tell a non-retryable refusal (the namespace is no longer entitled
    to the secret) from a retryable one (an infrastructure hiccup) — only the
    former should mark the source not-queryable.
    """

    def __init__(self, message: str, verdict: BindingVerdict):
        """Record the refusal ``message`` and the ``verdict`` that caused it."""
        super().__init__(message)
        self.verdict = verdict


def arn_account(arn: str) -> str:
    """Account-id segment of an ARN, or ``""`` when it has no parsable one."""
    parts = (arn or "").split(":")
    return parts[4] if len(parts) > 5 else ""


def arn_region(arn: str) -> str:
    """Region segment of an ARN, or ``""`` when it has no parsable one."""
    parts = (arn or "").split(":")
    return parts[3] if len(parts) > 5 else ""


def deployment_account_id() -> str:
    """This deployment's AWS account id (cached STS lookup)."""
    global _deployment_account
    if _deployment_account is None:
        sts = boto3.client("sts", region_name=AWS_REGION, config=sync_boto_config())
        _deployment_account = sts.get_caller_identity()["Account"]
    return _deployment_account


def describe_secret_tags(secret_arn: str, region: str) -> dict[str, str]:
    """Return the secret's tags as a ``{key: value}`` map via DescribeSecret.

    Metadata only — this never calls GetSecretValue. Raises ``ClientError`` /
    ``BotoCoreError`` on failure; callers fail closed on those.
    """
    client = boto3.client("secretsmanager", region_name=region, config=sync_boto_config())
    described = client.describe_secret(SecretId=secret_arn)
    return {t["Key"]: t.get("Value", "") for t in described.get("Tags", []) if "Key" in t}


def check_secret_namespace_binding(secret_arn: str | None, namespace_id: str) -> BindingVerdict:
    """Verify ``secret_arn`` is bound to ``namespace_id``.

    Returns an ``ok`` verdict when the namespace is one of the tag's entries, when
    there is no secret to check, or when the secret is cross-account (not bindable
    by a tag this deployment controls — authorization there comes from the
    secret's own resource policy plus the cross-account assume-role, validated by
    connectivity at scan time). Otherwise returns a refusal.
    """
    if not secret_arn:
        return BindingVerdict(ok=True, reason="no-secret")

    # Fail closed on an unattributable ARN rather than treating it as
    # cross-account and skipping (defense in depth — the Smithy pattern normally
    # rejects a malformed ARN upstream, but this must not depend on that).
    secret_account = arn_account(secret_arn)
    if not secret_account:
        return BindingVerdict(
            ok=False,
            reason="malformed-arn",
            message="credentialSecretArn is malformed: cannot determine its AWS account.",
        )

    # Resolving this deployment's account is what tells in-account from
    # cross-account. If STS is unavailable we cannot make that call safely, so we
    # fail closed and retryable instead of skipping the check (which would bypass
    # the binding).
    try:
        deployment_account = deployment_account_id()
    except (ClientError, BotoCoreError):
        logger.warning("deployment_account_resolution_failed", exc_info=True)
        return BindingVerdict(
            ok=False,
            reason="account-unresolved",
            message="Could not verify credentialSecretArn binding (account resolution failed); retry.",
            retryable=True,
        )

    if secret_account != deployment_account:
        return BindingVerdict(ok=True, reason="cross-account")

    region = arn_region(secret_arn) or AWS_REGION
    try:
        tags = describe_secret_tags(secret_arn, region)
    except (ClientError, BotoCoreError) as exc:
        # A failure to READ the tag is not a decision about it. A transient hiccup
        # (throttling, a 5xx, a network/endpoint timeout) is retryable and must NOT
        # be read as a revocation: the tag may well still list the namespace, so a
        # later scan or request can succeed unchanged. A definite failure
        # (AccessDenied, ResourceNotFound, …) stays non-retryable and fails closed.
        transient = _is_transient_describe_error(exc)
        logger.warning("credential_secret_binding_unverifiable", extra={"retryable": transient}, exc_info=True)
        return BindingVerdict(
            ok=False,
            reason="unverifiable",
            message=(
                "credentialSecretArn could not be verified. The secret must exist in this "
                "account and be readable (secretsmanager:DescribeSecret) and carry a "
                f"'{NAMESPACE_TAG_KEY}' tag listing '{namespace_id}'."
            ),
            retryable=transient,
        )

    raw_tag = tags.get(NAMESPACE_TAG_KEY)
    if raw_tag is None:
        logger.warning("credential_secret_binding_rejected", extra={"reason": "tag_absent"})
        return BindingVerdict(
            ok=False,
            reason="tag-absent",
            message=(
                f"credentialSecretArn must be bound to this namespace: tag the secret with "
                f"'{NAMESPACE_TAG_KEY}={namespace_id}'. A secret may only be used by the "
                "namespaces it is tagged for; list several by separating their IDs with a space."
            ),
        )

    # A tag we cannot parse is not a binding. Reject rather than guess: the value
    # is written by whoever owns the secret, and the IAM conditions that enforce
    # the same binding downstream match whole space-delimited entries.
    try:
        bound_namespaces = parse_namespace_tag(raw_tag)
    except ValueError as exc:
        logger.warning("credential_secret_binding_malformed", extra={"reason": str(exc)})
        return BindingVerdict(
            ok=False,
            reason="malformed-tag",
            message=(
                f"credentialSecretArn tag '{NAMESPACE_TAG_KEY}' is malformed: {exc} "
                f"Expected one or more namespace UUIDs separated by a single space, "
                f"including '{namespace_id}'."
            ),
        )

    if namespace_id not in bound_namespaces:
        logger.warning(
            "credential_secret_binding_rejected",
            extra={"reason": "namespace_not_listed", "bound_namespace_count": len(bound_namespaces)},
        )
        return BindingVerdict(
            ok=False,
            reason="not-listed",
            message=(
                f"credentialSecretArn must be bound to this namespace: add '{namespace_id}' to the "
                f"secret's '{NAMESPACE_TAG_KEY}' tag (namespace UUIDs separated by a single space). "
                "A secret may only be used by the namespaces it is tagged for."
            ),
        )

    return BindingVerdict(ok=True, reason="bound")


def require_secret_namespace_binding(secret_arn: str | None, namespace_id: str, datasource_id: str) -> None:
    """Raise :class:`SecretNamespaceBindingError` unless the secret is bound.

    Used where there is no caller to return a status code to (the scan pipeline).
    Raising fails the Lambda, so the scan-pipeline Catch marks the scan FAILED and
    the source SCAN_FAILED — the outcome the operator needs to see: the secret's
    tag must list this namespace before the source can scan. The raised error
    carries the :class:`BindingVerdict` so a caller can tell a non-retryable
    refusal from a retryable one.
    """
    verdict = check_secret_namespace_binding(secret_arn, namespace_id)
    if verdict.ok:
        return
    raise SecretNamespaceBindingError(
        f"Credential secret is not bound to namespace {namespace_id} ({datasource_id}): "
        f"{verdict.message} [{verdict.reason}]",
        verdict,
    )
