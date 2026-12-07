# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Credential-secret → namespace binding (compatibility re-export).

The one implementation of this rule now lives in :mod:`coa_common.secret_binding`
so the serve runtime can enforce the same decision from the same code (it depends
on ``coa-common`` and not on ``coa-sources``). This module re-exports it so the
sources package's existing call sites and tests keep their import paths.
"""

from __future__ import annotations

from coa_common.secret_binding import (
    NAMESPACE_TAG_KEY,
    BindingVerdict,
    SecretNamespaceBindingError,
    arn_account,
    arn_region,
    check_secret_namespace_binding,
    deployment_account_id,
    describe_secret_tags,
    require_secret_namespace_binding,
)

__all__ = [
    "NAMESPACE_TAG_KEY",
    "BindingVerdict",
    "SecretNamespaceBindingError",
    "arn_account",
    "arn_region",
    "check_secret_namespace_binding",
    "deployment_account_id",
    "describe_secret_tags",
    "require_secret_namespace_binding",
]
