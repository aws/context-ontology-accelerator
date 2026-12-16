# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""A graph source's registration carries its predicate policy, and no predicate allowlist.

Graph metrics read any predicate of the source's named graph; the policy declares the facts (functional, datatype,
...) that averages, splits and filters need. A registration stored while sources still declared ``allowedPredicates``
keeps loading: the key is ignored and never written back.
"""

from __future__ import annotations

import json

import pytest
from coa_common.sparql_config import SparqlConfigurationError, parse_sparql_configuration

pytestmark = pytest.mark.unit

_HOST = "db.cluster-abc.us-east-1.neptune.amazonaws.com"
S = "https://example.test/affinity/schema/"


def _config(**extra: object) -> dict[str, object]:
    return {"dataEndpoint": _HOST, "dataNamedGraph": "https://example.test/affinity/graph", **extra}


def test_a_source_without_a_policy_parses_as_before() -> None:
    cfg = parse_sparql_configuration(_config())
    assert cfg.predicate_policy is None
    assert "predicatePolicy" not in cfg.to_record()


def test_the_policy_round_trips_through_the_stored_record() -> None:
    policy = {S + "dma": {"functional": True, "datatypes": ["http://www.w3.org/2001/XMLSchema#string"]}}
    cfg = parse_sparql_configuration(_config(predicatePolicy=policy))
    record = cfg.to_record()
    assert record["predicatePolicy"] == policy
    assert parse_sparql_configuration(record) == cfg


def test_a_policy_needs_no_allowlist() -> None:
    cfg = parse_sparql_configuration(_config(predicatePolicy={S + "dma": {"functional": True}}))
    assert cfg.predicate_policy is not None and cfg.predicate_policy[S + "dma"].functional is True


@pytest.mark.parametrize(
    "stored",
    [
        # A row written while sources declared an allowlist, with a policy inside it ...
        {"allowedPredicates": [S + "appAffinity", S + "dma"], "predicatePolicy": {S + "dma": {"functional": True}}},
        # ... and rows the old validator would now refuse: a policy outside the list, a malformed list.
        {"allowedPredicates": [S + "a"], "predicatePolicy": {S + "b": {"functional": True}}},
        {"allowedPredicates": ["not an iri", "not an iri"]},
        {"allowedPredicates": []},
    ],
    ids=["policy-inside-list", "policy-outside-list", "malformed-list", "empty-list"],
)
def test_an_old_row_with_an_allowlist_loads_and_drops_it(stored: dict[str, object]) -> None:
    cfg = parse_sparql_configuration(_config(**stored))
    record = cfg.to_record()
    assert "allowedPredicates" not in record
    assert not hasattr(cfg, "allowed_predicates")
    assert record.get("predicatePolicy") == stored.get("predicatePolicy")
    assert parse_sparql_configuration(record) == cfg


def test_an_old_row_stored_as_json_text_loads() -> None:

    raw = json.dumps(_config(allowedPredicates=[S + "dma"], predicatePolicy={S + "dma": {"functional": True}}))
    assert "allowedPredicates" not in parse_sparql_configuration(raw).to_record()


@pytest.mark.parametrize(
    ("extra", "fragment"),
    [
        ({"predicatePolicy": {"not an iri": {"functional": True}}}, "predicatePolicy keys must be absolute IRIs"),
        ({"predicatePolicy": {S + "a": {"cardinality": 1}}}, "cardinality"),
        ({"predicatePolicy": {S + "a": {"datatypes": ["x"]}}}, "datatypes"),
    ],
)
def test_a_malformed_policy_is_refused(extra: dict[str, object], fragment: str) -> None:
    with pytest.raises(SparqlConfigurationError) as raised:
        parse_sparql_configuration(_config(**extra))
    assert fragment in str(raised.value)
