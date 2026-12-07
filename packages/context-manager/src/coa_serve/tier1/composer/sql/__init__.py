# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""The SQL composer mode: a ``ResolvedCall`` as one Trino statement over the member table."""

from __future__ import annotations

from coa_serve.tier1.composer.base import ComposeResult
from coa_serve.tier1.composer.sql.composer import compose
from coa_serve.tier1.metric_types import ResolvedCall


class SqlComposer:
    """:class:`~coa_serve.tier1.composer.base.Composer` rendering SQL."""

    def compose(self, call: ResolvedCall) -> ComposeResult:
        """Render ``call`` as SQL (see ``composer.compose``)."""
        return compose(call)


__all__ = ["SqlComposer", "compose"]
