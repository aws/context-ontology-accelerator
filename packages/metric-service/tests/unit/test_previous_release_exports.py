# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""A file the previous release exported imports into this one with the same result.

The previous releases, v0.3.6 and 384982ba (the frozen fragments branch), export OSI 1.0 only: ExportOsi is their one
export route. So OSI 1.0 has one previous-release file per release, and Ossie 0.2.0.dev0, COA-native and metric-record
files have none. Each file under ``fixtures/compat/inputs`` was written by that release's own ExportOsi code, and what
that release's own import makes of it is recorded under ``fixtures/compat/previous_release_imports`` (PROVENANCE.md).

This release imports each file through the real route. The stored metrics equal the recorded ones, apart from the
fields this release added, which hold their empty value.
"""

from __future__ import annotations

import json
from typing import Any

import pytest
import yaml

from . import golden_compat

pytestmark = pytest.mark.unit

PREVIOUS = ["osi-1.0-v0.3.6-export.yaml", "osi-1.0-384982ba-fragments-export.yaml"]
RECORDED = golden_compat.COMPAT / "previous_release_imports"
SET_BY_THE_IMPORT = {"defined_by", "effective_from", "updated_by", "created_at", "updated_at"}
ADDED_SINCE = {
    "osi-1.0-v0.3.6-export.yaml": {"fragment": None, "label": None},
    "osi-1.0-384982ba-fragments-export.yaml": {"label": None},
}


def _ours(record: dict[str, Any]) -> dict[str, Any]:
    metrics = [*record["legacy_metrics"], *record["fragment_metrics"]]  # a fragment metric is a governed envelope
    return {m["name"]: {k: v for k, v in m.items() if k not in SET_BY_THE_IMPORT} for m in metrics}


@pytest.mark.parametrize("name", PREVIOUS)
def test_a_previous_release_export_imports_with_that_release_s_result(name: str) -> None:
    record = golden_compat.imported(name)
    assert record["status"] in (200, 201), record["answer"]
    theirs = json.loads((RECORDED / f"{name}.json").read_text(encoding="utf-8"))
    for metric in theirs.values():
        for field, empty in ADDED_SINCE[name].items():
            assert field not in metric
            metric[field] = empty
    assert _ours(record) == theirs


def test_a_reexport_after_that_import_omits_the_null_default() -> None:
    """The round trip is stable: the default the previous release wrote as null is omitted on the way out."""
    text = (golden_compat.INPUTS / "osi-1.0-384982ba-fragments-export.yaml").read_text(encoding="utf-8")
    with golden_compat.local_store():
        status, answer = golden_compat.send("POST", golden_compat.ROUTES["osi"], {"content": text})
        assert status in (200, 201) and not answer.get("warnings"), answer
        exported = yaml.safe_load(golden_compat._export("export-osi"))
    (paid_with,) = [m for m in exported["metrics"] if m["name"] == "paid_with"]
    (extension,) = paid_with["custom_extensions"]
    (parameter,) = extension["data"]["fragment"]["parameters"]
    assert parameter["name"] == "payment_type" and "default" not in parameter
