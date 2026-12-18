# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Open enums on read; the server still refuses an unknown kind on write."""

from __future__ import annotations

import pytest
from coa_common.governed_model import refusals
from coa_common.governed_model.catalog import Catalog
from coa_common.governed_model.sources import Source

pytestmark = pytest.mark.unit


def test_server_still_refuses_unknown_on_write() -> None:
    catalog = Catalog()
    with pytest.raises(refusals.ModelError) as caught:
        catalog.register_source("N1", Source("X", "openCypher", ""))
    assert caught.value.code == refusals.UNSUPPORTED_KIND
