# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Each member of a members read carries its entity's identity kind and its typed value, on both routes.

The Smithy member list is open (a Document per member), so a generated client that meets a kind it does not know
still reads it and every other member.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

import pytest
from coa_control_plane_server.models.evaluate_metrics_response_content import (  # type: ignore[import-untyped]
    EvaluateMetricsResponseContent,
)

from .test_evaluate_metrics_language_neutral import BODIES, _graph, _sql

pytestmark = pytest.mark.unit

SMITHY = (Path(__file__).resolve().parents[4] / "models/src/main/smithy/metric-service.smithy").read_text()


def test_the_smithy_member_list_is_open() -> None:
    body = re.search(r"list EvaluateMemberList \{\n(.*?)\n\}", SMITHY, re.S)
    assert body is not None and body.group(1).strip() == "member: Document"


def test_a_generated_client_reads_a_member_of_a_kind_it_does_not_know() -> None:
    members = [{"kind": "SQL_KEY", "value": "C1"}, {"kind": "CYPHER_NODE", "value": {"id": 7}}, {"kind": "RDF_IRI"}]
    parsed = EvaluateMetricsResponseContent.model_validate({"status": "ok", "members": members, "answerExecutions": 1})
    assert parsed.members == members


def test_each_route_tags_its_members_with_the_entity_identity_kind(tmp_path: Path) -> None:
    text = json.dumps(BODIES["members"])
    answers: dict[str, Any] = {"SQL_KEY": _sql(text)[1], "RDF_IRI": _graph(tmp_path, text)[1]}
    for kind, answer in answers.items():
        assert answer["status"] == "ok" and answer["members"], answer
        assert {m["kind"] for m in answer["members"]} == {kind}
        assert all(set(m) == {"kind", "value"} and isinstance(m["value"], str) for m in answer["members"])
