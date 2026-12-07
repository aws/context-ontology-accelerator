# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""The dedicated Bedrock role's credentials.

Every model, embedding and AgentCore Memory call of serve runs on a session that assumes ``COA_BEDROCK_ROLE_ARN``.
There is no fallback: an unset role refuses before any client exists, and a failed assume raises on the call.
"""

from __future__ import annotations

import os
import threading
import uuid
from collections.abc import Callable
from typing import Any

import boto3
import botocore.session
from botocore.credentials import AssumeRoleCredentialFetcher, DeferredRefreshableCredentials

ROLE_ENV = "COA_BEDROCK_ROLE_ARN"
SESSION_SECONDS = 3600
_SESSION_NAME = f"coa-serve-{uuid.uuid4().hex[:12]}"
_lock = threading.Lock()
_sessions: dict[tuple[str, str], boto3.Session] = {}


class BedrockRoleUnavailable(RuntimeError):
    """Serve has no dedicated Bedrock role to call a model or the memory with."""


def bedrock_session(region: str, *, sts_client: Callable[[], Any] | None = None) -> boto3.Session:
    """The cached session on the dedicated Bedrock role for ``region``; botocore refreshes it before expiry.

    ``sts_client`` replaces the STS client the assume uses (tests).
    """
    role_arn = os.environ.get(ROLE_ENV, "").strip()
    if not role_arn:
        raise BedrockRoleUnavailable(f"{ROLE_ENV} is not set: serve calls Bedrock only through its dedicated role")
    key = (region, role_arn)
    with _lock:
        if key not in _sessions:
            _sessions[key] = _assumed_session(region, role_arn, sts_client)
        return _sessions[key]


def reset_cache() -> None:
    """Forget every cached session (tests)."""
    with _lock:
        _sessions.clear()


def _assumed_session(region: str, role_arn: str, sts_client: Callable[[], Any] | None) -> boto3.Session:
    base = boto3.Session(region_name=region)

    def client_creator(*args: Any, **kwargs: Any) -> Any:
        return sts_client() if sts_client else base.client(*args, **kwargs)

    fetcher = AssumeRoleCredentialFetcher(
        client_creator=client_creator,
        source_credentials=base.get_credentials(),
        role_arn=role_arn,
        extra_args={"RoleSessionName": _SESSION_NAME, "DurationSeconds": SESSION_SECONDS},
    )
    core = botocore.session.Session()
    # botocore has no public setter for a session's credentials.
    core._credentials = DeferredRefreshableCredentials(  # type: ignore[attr-defined]  # noqa: SLF001
        refresh_using=fetcher.fetch_credentials, method="assume-role"
    )
    return boto3.Session(botocore_session=core, region_name=region)
