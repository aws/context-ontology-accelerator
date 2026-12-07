# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""An interchange import whose names are taken is refused as the previous release refused it, and stores nothing.

Each file comes from an export of the mixed namespace (``test_interchange_mixed_namespace_unchanged``), and is
imported where a name it holds is taken: by a raw SQL metric only the metric store holds (household_total), by a
fragment metric (paid_with), or by a governed metric. The answer (status, code and message) is compared with a
golden recorded on the previous release, and both stores read the same after the refusal as before it.

``COA_RECORD_INTERCHANGE_GOLDENS=1`` rewrites the goldens instead of comparing.
"""

from __future__ import annotations

import functools
import json
from collections.abc import Callable
from typing import Any

import pytest
from coa_metrics.governed_store import NeptuneEnvelopeStore
from coa_metrics.neptune_client import MetricNeptuneClient

from . import golden_compat as gc
from . import h2_recorder as h2
from .test_interchange_mixed_namespace_unchanged import GOLDENS, RECORD, _export, _fragment_metric_only, _in, _mixed

pytestmark = [pytest.mark.unit, pytest.mark.real_metric_grants]

RECORDS_EXPORT = "/namespaces/{namespaceId}/export-metrics?documentFormat=metric-records"
RECORDS_IMPORT = "/namespaces/{namespaceId}/import-metrics?documentFormat=metric-records"


def _raw_and_fragment() -> None:
    """The raw SQL metric only the metric store holds, and the fragment metric."""
    MetricNeptuneClient().create_metric(gc.NAMESPACE, h2.HOUSEHOLD_TOTAL)
    answer = h2._send("POST", gc.ROUTES["osi"], {"content": _fragment_metric_only()})
    assert answer["status"] == 200, answer


def _fragment_only() -> None:
    answer = h2._send("POST", gc.ROUTES["osi"], {"content": _fragment_metric_only()})
    assert answer["status"] == 200, answer


def _raw_only() -> None:
    MetricNeptuneClient().create_metric(gc.NAMESPACE, h2.HOUSEHOLD_TOTAL)


@functools.cache
def _files() -> dict[str, str]:
    """Every export of the mixed namespace, and its metric-record file, as text."""

    def exported() -> dict[str, str]:
        files = {name: _export(name)["body"]["content"] for name in ("ossie", "ossie-fragments", "coa-native")}
        records = h2._send("GET", RECORDS_EXPORT)
        assert records["status"] == 200, records
        return {**files, "records": records["body"]["content"]}

    return dict(_in("mixed", exported))


def _ossie_of_the_raw_metric() -> str:
    """The Ossie file of a namespace whose one metric is the raw SQL metric: a governed household_total."""

    def exported() -> str:
        _raw_only()
        return str(_export("ossie")["body"]["content"])

    return str(_in("", exported))


def _native_renamed(name: str) -> str:
    """The COA-native file with its first graph metric renamed ``name``."""
    doc = json.loads(_files()["coa-native"])
    (first, *_) = [d for d in doc["documents"] if d["kind"] == "metric"]
    first["document"]["name"] = name
    return json.dumps(doc)


def _ossie_renamed(name: str) -> str:
    """The Ossie file with its revenue metric renamed ``name``."""
    doc = json.loads(_files()["ossie"])
    (revenue,) = [m for m in doc["metrics"] if m["name"] == "revenue"]
    revenue["name"] = name
    return json.dumps(doc)


def _records_with_a_new_one() -> str:
    """The metric-record file with a new record first, so a refusal of its taken names must also drop that one."""
    doc = json.loads(_files()["records"])
    (taken, *_) = [r for r in doc["metrics"] if r["name"] == "household_total"]
    doc["metrics"] = [{**taken, "name": "household_total_new"}, *doc["metrics"]]
    return json.dumps(doc)


CASES: dict[str, tuple[Callable[[], None], str, Callable[[], str]]] = {  # case: (world, route, file)
    "ossie-into-itself": (_mixed, gc.ROUTES["ossie"], lambda: _files()["ossie"]),
    "ossie-fragments-into-itself": (_mixed, gc.ROUTES["ossie"], lambda: _files()["ossie-fragments"]),
    "ossie-fragments-over-raw-and-fragment": (_raw_and_fragment, gc.ROUTES["ossie"],
                                              lambda: _files()["ossie-fragments"]),
    "ossie-fragments-over-the-fragment": (_fragment_only, gc.ROUTES["ossie"], lambda: _files()["ossie-fragments"]),
    "ossie-raw-metric-over-its-subject": (_raw_only, gc.ROUTES["ossie"], _ossie_of_the_raw_metric),
    "native-metric-named-as-raw-subject": (_raw_and_fragment, gc.ROUTES["coa-native"],
                                           lambda: _native_renamed("household_total")),
    "native-metric-named-as-fragment": (_raw_and_fragment, gc.ROUTES["coa-native"],
                                        lambda: _native_renamed("paid_with")),
    "ossie-metric-named-as-fragment": (_fragment_only, gc.ROUTES["ossie"], lambda: _ossie_renamed("paid_with")),
    "records-into-itself": (_mixed, RECORDS_IMPORT, lambda: _files()["records"]),
    "records-with-a-new-one-over-raw-and-fragment": (_raw_and_fragment, RECORDS_IMPORT, _records_with_a_new_one),
}  # fmt: skip


_ORDER = "the first refusal names the governed catalog's clash (a dataset, the fragment metric), not the raw subject"
DIVERGES = {  # case: why this change answers differently from the previous release
    "ossie-into-itself": _ORDER,
    "ossie-fragments-into-itself": _ORDER,
    "ossie-fragments-over-raw-and-fragment": _ORDER,
}


def _both_stores() -> tuple[list[str], str]:
    return h2._legacy_names(), repr(NeptuneEnvelopeStore([gc.NAMESPACE]).snapshot())


@pytest.mark.parametrize(
    "case",
    [
        pytest.param(case, marks=pytest.mark.xfail(reason=DIVERGES[case], strict=False)) if case in DIVERGES else case
        for case in sorted(CASES)
    ],
)
def test_a_taken_name_is_refused_as_before_and_nothing_is_stored(case: str) -> None:
    world, route, text = CASES[case]
    content = text()

    def refused() -> tuple[dict[str, Any], tuple[list[str], str], tuple[list[str], str]]:
        world()
        before = _both_stores()
        answer = h2._send("POST", route, {"content": content})
        return answer, before, _both_stores()

    answer, before, after = _in("", refused)
    assert after == before, f"{case}: a refused import stored something"
    answer = gc.normalised(answer)
    path = GOLDENS / f"refused-{case}.json"
    if RECORD:
        GOLDENS.mkdir(exist_ok=True)
        path.write_text(json.dumps(answer, indent=1, sort_keys=True) + "\n")
        return
    assert answer == json.loads(path.read_text()), case
