# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Accepting a proposal into the governed-metrics ontology id is refused at the route, before any write.

The id names the metric service's governed-metrics graph. The accept route used to answer 202, flip the
proposal to ``accepting`` and leave the refusal to ingest, so the proposal ended ``accept_failed``; it is now 400
before the proposal is touched.
"""

from __future__ import annotations

from unittest.mock import MagicMock, patch

import pytest
from coa_common.constants import GOVERNED_METRICS_ONTOLOGY_ID
from coa_ontology import proposals
from fastapi import HTTPException

pytestmark = pytest.mark.unit

PENDING = {
    "proposal_id": "p1",
    "job_id": "j1",
    "status": "pending",
    "ontology_turtle": "@prefix ex: <x#> .",
    "ontology_id": "",
}


@pytest.mark.parametrize(
    ("body", "proposal"),
    [
        (proposals.AcceptProposalRequest(ontology_id=GOVERNED_METRICS_ONTOLOGY_ID), PENDING),
        (None, {**PENDING, "ontology_id": GOVERNED_METRICS_ONTOLOGY_ID}),
    ],
    ids=["named-in-the-body", "the-proposal's-own-id"],
)
def test_the_reserved_id_is_refused_before_the_proposal_changes(body, proposal) -> None:
    store = MagicMock()
    store.get_proposal_by_id.return_value = dict(proposal)
    store.get_reviewed_proposal.return_value = None
    with patch.object(proposals, "dynamo_store", store), pytest.raises(HTTPException) as refused:
        proposals.accept_proposal("p1", body, namespace="ns1")
    assert refused.value.status_code == 400
    assert "reserved" in str(refused.value.detail)
    assert not [c for c in store.method_calls if not c[0].startswith("get_")]
