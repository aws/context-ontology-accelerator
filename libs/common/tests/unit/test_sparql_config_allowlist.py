# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""A graph source's registration carries the predicate allowlist the graph route enforces.

Until now the allowlist and the predicate policy came only from the bundled catalog of one namespace. Both are
optional on the registration (clients first): a source without them registers as before, and the graph
route refuses to answer from it.
"""

from __future__ import annotations

import pytest
from coa_common.sparql_config import SparqlConfigurationError, parse_sparql_configuration

pytestmark = pytest.mark.unit

_HOST = "db.cluster-abc.us-east-1.neptune.amazonaws.com"
S = "https://example.test/affinity/schema/"


def _config(**extra: object) -> dict[str, object]:
    return {"dataEndpoint": _HOST, "dataNamedGraph": "https://example.test/affinity/graph", **extra}


def test_a_source_without_an_allowlist_parses_as_before() -> None:
    cfg = parse_sparql_configuration(_config())
    assert cfg.allowed_predicates is None and cfg.predicate_policy is None
    assert "allowedPredicates" not in cfg.to_record() and "predicatePolicy" not in cfg.to_record()


def test_the_allowlist_and_policy_round_trip_through_the_stored_record() -> None:
    policy = {S + "dma": {"functional": True, "datatypes": ["http://www.w3.org/2001/XMLSchema#string"]}}
    cfg = parse_sparql_configuration(_config(allowedPredicates=[S + "appAffinity", S + "dma"], predicatePolicy=policy))
    assert cfg.allowed_predicates == (S + "appAffinity", S + "dma")
    record = cfg.to_record()
    assert record["allowedPredicates"] == [S + "appAffinity", S + "dma"]
    assert record["predicatePolicy"] == policy
    assert parse_sparql_configuration(record) == cfg


@pytest.mark.parametrize(
    ("extra", "fragment"),
    [
        ({"allowedPredicates": []}, "allowedPredicates"),
        ({"allowedPredicates": [S + "a", S + "a"]}, "unique"),
        ({"allowedPredicates": ["not an iri"]}, "allowedPredicates"),
        ({"predicatePolicy": {S + "a": {"functional": True}}}, "allowedPredicates"),
        ({"allowedPredicates": [S + "a"], "predicatePolicy": {S + "b": {"functional": True}}}, S + "b"),
        ({"allowedPredicates": [S + "a"], "predicatePolicy": {S + "a": {"cardinality": 1}}}, "cardinality"),
        ({"allowedPredicates": [S + "a"], "predicatePolicy": {S + "a": {"datatypes": ["x"]}}}, "datatypes"),
    ],
)
def test_a_malformed_allowlist_or_policy_is_refused(extra: dict[str, object], fragment: str) -> None:
    with pytest.raises(SparqlConfigurationError) as raised:
        parse_sparql_configuration(_config(**extra))
    assert fragment in str(raised.value)
