# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""``coa_common``'s ``ExtractionMode`` must equal the Smithy enum.

It is kept by hand for the reason ``test_pdf_text_extraction_contract`` gives.
``utils.py`` validates requests against the hand-kept copy and ``graph_build``
parses ``EXTRACTION_MODE`` with it, so a value added only in Smithy would be
refused with a 400.
"""

from __future__ import annotations

import pytest
from coa_common.constants import ExtractionMode
from coa_control_plane_server.models.extraction_mode import ExtractionMode as SmithyExtractionMode


@pytest.mark.unit
def test_the_hand_kept_enum_matches_the_smithy_enum():
    assert {m.name: m.value for m in ExtractionMode} == {m.name: m.value for m in SmithyExtractionMode}
