# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""An OSI file's fragment that CreateMetric would refuse still imports, and each such point is a named warning.

Clients first: earlier releases' OSI files may hold fragments the API's contract now refuses (more filters than it
allows, a longer name). The import keeps them as written, as it keeps a non-number bound, and names each point the
contract would refuse, so nothing is dropped without a word and a later release can refuse them knowingly.
"""

from __future__ import annotations

from unittest.mock import patch

import pytest
import yaml

from . import golden_compat as gc
from . import h2_recorder as h2

pytestmark = [pytest.mark.unit, pytest.mark.real_metric_grants]


def _with_51_filters() -> str:
    doc = yaml.safe_load((gc.INPUTS / "osi-1.0-fragments.yaml").read_text())
    (first, *_) = [m for m in doc["metrics"] if (m.get("custom_extensions") or [{}])[0].get("data", {}).get("fragment")]
    fragment = first["custom_extensions"][0]["data"]["fragment"]
    fragment["filters"] = [dict(fragment["filters"][0]) for _ in range(51)]
    return yaml.safe_dump(doc, sort_keys=False)


def test_a_fragment_over_the_contract_imports_with_a_warning_naming_it() -> None:
    with gc.local_store(), patch.object(gc._Sources, "items", h2.SOURCES), h2._caller(None):
        answer = h2._send("POST", gc.ROUTES["osi"], {"content": _with_51_filters()})
    assert answer["status"] == 200, answer
    named = [w for w in answer["body"].get("warnings", []) if "fragment.filters" in w]
    assert named and "CreateMetric would refuse" in named[0], answer["body"].get("warnings")
