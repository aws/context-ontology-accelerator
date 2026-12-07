# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""A profile-limit refusal names the served profile that imposed the limit.

The registry's ``profileVersion`` is the version that introduced a code; the response's is the profile this server
serves (0.1.0), so a later profile that still imposes the limit is named, not the one the code first appeared in.
"""

from __future__ import annotations

from unittest.mock import patch

import pytest
from coa_common.refusal_registry import REGISTRY

from .test_evaluate_metrics_handler import CALL, _governed
from .test_evaluate_metrics_segment_logic import _segments, _sql
from .test_governed_store import neptune  # noqa: F401  (the local SPARQL engine fixture)

pytestmark = [pytest.mark.unit, pytest.mark.usefixtures("neptune")]


def test_the_limit_names_the_served_profile_not_the_code_s_first_version() -> None:
    _governed()
    introduced = {**REGISTRY["unsupported_composition"], "profileVersion": "0.0.1"}
    with patch.dict(REGISTRY, {"unsupported_composition": introduced}):
        _, body, _, _ = _sql({**CALL, "segments": _segments(9)})
    assert (body["code"], body["profileVersion"]) == ("unsupported_composition", "0.1.0"), body
