# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""``coa_common``'s ``PdfTextExtraction`` must equal the Smithy enum.

``coa_common.constants`` cannot import the generated model: the
document-ingestion trigger Lambda bundles ``coa_common`` without the generated
control-plane package, and it imports ``coa_common.constants`` at start-up. So
the enum is kept by hand, and this test is what keeps it in step with
``unified-sources.smithy``. ``utils.py`` validates requests against the hand-kept
copy, so a value added only in Smithy would be refused with a 400.
"""

from __future__ import annotations

import pytest
from coa_common.constants import PdfTextExtraction
from coa_control_plane_server.models.pdf_text_extraction import PdfTextExtraction as SmithyPdfTextExtraction


@pytest.mark.unit
def test_the_hand_kept_enum_matches_the_smithy_enum():
    assert {m.name: m.value for m in PdfTextExtraction} == {m.name: m.value for m in SmithyPdfTextExtraction}
