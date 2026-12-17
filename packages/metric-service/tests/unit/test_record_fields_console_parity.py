# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Every field an exported metric record carries is one the console's paste reader accepts.

The console refuses a record key outside its RECORD_KEYS, so a field added here and not there would make a pasted
COA Ossie export fail with "A metric record has no field ...".
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest
from coa_metrics.api.metric_records import _RECORD_FIELDS

pytestmark = pytest.mark.unit

PASTE = Path(__file__).resolve().parents[3] / "web-app" / "src" / "pages" / "definition-paste.ts"


def test_every_exported_record_field_is_a_console_record_key() -> None:
    block = re.search(r"export const RECORD_KEYS = \[(.*?)\] as const;", PASTE.read_text(encoding="utf-8"), re.S)
    assert block is not None, PASTE
    console = set(re.findall(r'"([A-Za-z]+)"', block[1]))
    assert set(_RECORD_FIELDS) <= console, set(_RECORD_FIELDS) - console
