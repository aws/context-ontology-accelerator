# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Fragment inputs the previous release accepted and this one refuses, each named in the import report.

384982ba stored, and its ExportOsi wrote, fragment parameters and presets that this release's contract refuses. They
are kept refused (tightened values, listed in the release notes): an OSI file carrying one imports every other metric
and answers the refused one in its ``warnings`` by name and reason, never only in a log. The wire's
``defaultValue: null``, the eighth, is pinned in test_fragment_exact_numbers.py.
"""

from __future__ import annotations

import copy
from collections.abc import Callable
from typing import Any

import pytest
import yaml

from . import golden_compat

pytestmark = pytest.mark.unit

INEXACT = "99.12345678901234567891"


def _number_parameter(fragment: dict[str, Any]) -> None:
    fragment["parameters"].append({"name": "n", "type": "number", "minimum": 0, "maximum": 100})
    fragment["filters"].append({"column": "o.amount", "op": "gte", "param": "n"})


def _enum_parameter(fragment: dict[str, Any]) -> None:
    fragment["parameters"].append({"name": "e", "type": "enum", "allowed_values": ["a", "b"]})
    fragment["filters"].append({"column": "o.kind", "op": "eq", "param": "e"})


def _with(*changes: Callable[[dict[str, Any]], None]) -> Callable[[dict[str, Any]], None]:
    def change(fragment: dict[str, Any]) -> None:
        for one in changes:
            one(fragment)

    return change


TIGHTENED: dict[str, tuple[Callable[[dict[str, Any]], None], str]] = {
    "preset-value-null": (
        lambda f: f.update({"presets": {"cards": {"payment_type": None}}}),
        "Preset 'cards' value for 'payment_type' is null; omit it instead",
    ),
    "preset-value-not-a-number": (
        _with(_number_parameter, lambda f: f.update({"presets": {"big": {"n": "lots"}}})),
        "Preset 'big' parameter 'n' value 'lots' is not a number.",
    ),
    "preset-value-out-of-bounds": (
        _with(_number_parameter, lambda f: f.update({"presets": {"big": {"n": 500}}})),
        "Preset 'big' parameter 'n' value 500 is outside [0, 100].",
    ),
    "preset-value-not-allowed": (
        _with(_enum_parameter, lambda f: f.update({"presets": {"odd": {"e": "z"}}})),
        "Preset 'odd' parameter 'e' value 'z' is not an allowed value.",
    ),
    "preset-bindings-not-an-object": (
        lambda f: f.update({"presets": {"cards": ["payment_type"]}}),
        "Preset 'cards' bindings must be an object of parameter values.",
    ),
    "bound-a-double-cannot-carry": (
        _with(_number_parameter, lambda f: f["parameters"][-1].update({"maximum": "__INEXACT__"})),
        f"parameter 'n' maximum {INEXACT} cannot be carried exactly by a Double",
    ),
    "time-window-parameter": (
        lambda f: (
            f["parameters"].append({"name": "w", "type": "time_window"})
            or f["filters"].append({"column": "o.created_at", "op": "gt", "param": "w"})
        ),
        "parameter 'w' is a TIME_WINDOW; use timeRange on a declared time dimension",
    ),
}


def _file(change: Callable[[dict[str, Any]], None]) -> str:
    """384982ba's own export, with its fragment metric changed as that release would have stored it."""
    text = (golden_compat.INPUTS / "osi-1.0-384982ba-fragments-export.yaml").read_text(encoding="utf-8")
    document = yaml.safe_load(text)
    (metric,) = [m for m in document["metrics"] if m["name"] == "paid_with"]
    (extension,) = metric["custom_extensions"]
    fragment = copy.deepcopy(extension["data"]["fragment"])
    change(fragment)
    extension["data"]["fragment"] = fragment
    return yaml.safe_dump(document, sort_keys=False).replace("maximum: __INEXACT__", f"maximum: {INEXACT}")


@pytest.mark.parametrize("case", sorted(TIGHTENED))
def test_a_tightened_fragment_is_refused_by_name_and_reason_in_the_import_report(case: str) -> None:
    change, reason = TIGHTENED[case]
    with golden_compat.local_store():
        status, answer = golden_compat.send("POST", golden_compat.ROUTES["osi"], {"content": _file(change)})
        stored = [m["name"] for m in golden_compat._stored()["legacy_metrics"]]
    assert status == 200, answer
    assert stored == ["monthly_revenue", "order_count"]
    (warning,) = [w for w in answer.get("warnings", []) if w.startswith("Metric 'paid_with': skipped")]
    assert reason in warning, warning
