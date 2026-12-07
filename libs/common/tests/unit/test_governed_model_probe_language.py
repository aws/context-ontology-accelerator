# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""A probe language is added from outside the package, through one registry."""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest
from coa_common.governed_model import refusals
from coa_common.governed_model.catalog import Catalog
from coa_common.governed_model.languages import LanguageSpec, registered
from coa_common.governed_model.segments import encode_segment
from coa_common.governed_model.sources import Capabilities, Source, encode_capabilities

pytestmark = pytest.mark.unit


@dataclass(frozen=True)
class ProbeBody:
    expression: str


def _decode(value: Any) -> ProbeBody:
    if not isinstance(value, dict) or set(value) != {"expression"}:
        raise refusals.ModelError(refusals.SCHEMA_VALIDATION, "probe body is {expression}")
    return ProbeBody(value["expression"])


PROBE = LanguageSpec(
    name="probe",
    dialects=frozenset({"P1"}),
    dataset_form="table",
    capabilities=Capabilities(("MEMBERS",), (), False, (), 7),
    body_type=ProbeBody,
    decode=_decode,
    encode=lambda body: {"expression": body.expression},
)


@pytest.fixture
def probe() -> Iterator[LanguageSpec]:
    with registered(PROBE):
        yield PROBE


def test_probe_language_end_to_end(probe: LanguageSpec) -> None:
    catalog = Catalog(require_segment_semantics=False)
    catalog.register_source("N1", Source("P", "probe", "P1"))
    catalog.create_dataset(
        "N1",
        {
            "name": "things",
            "source": {"dataSourceId": "P", "table": "things"},
            "primaryKey": ["id"],
            "fields": [{"name": "id", "datatype": "string"}],
        },
    )
    segment = catalog.create_segment(
        "N1", {"name": "all", "scope": {"dataset": "things"}, "body": {"probe": {"expression": "*"}}}
    )
    assert encode_segment(catalog.get_segment("N1", segment.segment_id))["body"] == {"probe": {"expression": "*"}}
    caps = encode_capabilities(catalog.capabilities("N1", "P"))
    assert caps["languages"] == [{"language": "probe", "dialect": "P1"}]
    assert caps["maxRows"] == 7


def test_unregistered_probe_is_unknown_again() -> None:
    with registered(PROBE):
        pass
    with pytest.raises(refusals.ModelError) as caught:
        Catalog(require_segment_semantics=False).register_source("N1", Source("P", "probe", "P1"))
    assert caught.value.code == refusals.UNSUPPORTED_KIND


def test_package_has_no_probe_specific_code() -> None:
    package = Path(__import__("coa_common.governed_model", fromlist=["x"]).__file__).parent
    markers = ('"probe"', "ProbeBody", "P1")
    assert not [p.name for p in package.glob("*.py") if any(m in p.read_text() for m in markers)]
