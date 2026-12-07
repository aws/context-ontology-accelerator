# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""The source constants ``coa_common.run_visibility`` uses must equal the Smithy enums.

``libs/common`` does not depend on the generated models, so this check lives in
a package that does.
"""

from __future__ import annotations

import pytest
from coa_common import constants
from coa_control_plane_server.models.source_status import SourceStatus
from coa_control_plane_server.models.source_type import SourceType


@pytest.mark.unit
def test_deletion_statuses_and_document_type_match_smithy() -> None:
    assert SourceStatus.DELETING.value == constants.SOURCE_STATUS_DELETING
    assert SourceStatus.DELETE_FAILED.value == constants.SOURCE_STATUS_DELETE_FAILED
    assert SourceType.DOCUMENTS.value == constants.SOURCE_TYPE_DOCUMENTS
