# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""require_readable refuses a grant on the namespace whose restrictions the merge could not read."""

from __future__ import annotations

from typing import Any

import pytest
from coa_common.data_restrictions import UnreadableGrantError, require_readable

pytestmark = pytest.mark.unit

NS = "ns"


@pytest.mark.parametrize(
    "grant",
    [
        {"resourceId": NS},
        {"resourceId": NS, "allowedMetrics": None, "tableAllowlist": None, "columnDenylist": None},
        {"resourceId": NS, "allowedMetrics": ["m"], "tableAllowlist": ["t"], "columnDenylist": {"t": ["c"]}},
        {"resourceId": "other", "allowedMetrics": {"m"}, "columnDenylist": "t.c"},
    ],
    ids=["no-restrictions", "omitted-fields", "readable", "unreadable-on-another-namespace"],
)
def test_a_readable_grant_passes(grant: dict[str, Any]) -> None:
    require_readable([grant], NS)


@pytest.mark.parametrize(
    "field,value",
    [
        ("allowedMetrics", {"m"}),
        ("allowedMetrics", "m"),
        ("tableAllowlist", {"t"}),
        ("columnDenylist", ["t.c"]),
        ("columnDenylist", {"t": "c"}),
        ("columnDenylist", {"t": {"c"}}),
    ],
)
def test_an_unreadable_restriction_on_the_namespace_is_refused(field: str, value: Any) -> None:
    with pytest.raises(UnreadableGrantError, match=field):
        require_readable([{"resourceId": NS, field: value}], NS)
