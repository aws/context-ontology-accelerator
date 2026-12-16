# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Create and edit source policy through the Sources API, then compile a real grouped graph call."""

from __future__ import annotations

import importlib
import json
from typing import Any
from unittest.mock import Mock, patch

import pytest
from coa_control_plane_server.models.sparql_configuration import SparqlConfiguration
from coa_sources.api import sources_handler

from .registered_graph_source import (
    BUNDLED_SOURCES,
    CLAIM_PK,
    GRAPH,
    HOST,
    NS,
    SOURCE_ID,
    _documents,
    _send,
)
from .test_governed_store import neptune  # noqa: F401
from .test_graph_source_usable import LAMBDA, REQUEST

database_routes = importlib.import_module("coa_sources.api.database_routes")

pytestmark = [pytest.mark.unit, pytest.mark.usefixtures("neptune")]
GROUPED = {
    "entity": "housemate",
    "metrics": ["member_count"],
    "segments": REQUEST["segments"],
    "groupBy": [{"field": "housemates.dma"}],
}
CONFIG = {
    "store": "neptune",
    "dataEndpoint": HOST,
    "region": "us-west-2",
    "authMode": "sigv4",
    "dataNamedGraph": GRAPH,
    "allowedPredicates": BUNDLED_SOURCES["allowed_predicates"],
}
POLICY = BUNDLED_SOURCES["predicate_policy"]


@pytest.mark.parametrize("policy_at_create", [True, False])
def test_created_or_updated_policy_allows_grouping_after_verification(
    policy_at_create: bool,
) -> None:
    rows: dict[str, Any] = {}
    dao, scans, queue = Mock(), Mock(), Mock()
    dao.put.side_effect = rows.update
    dao.get.side_effect = lambda *_: dict(rows)
    dao.update.side_effect = lambda _, fields, **kw: rows.update(fields)
    with (
        patch.object(database_routes, "_get_dao", return_value=dao),
        patch.object(sources_handler, "_get_dao", return_value=dao),
        patch.object(database_routes, "_get_scan_dao", return_value=scans),
        patch.object(sources_handler, "_get_scan_dao", return_value=scans),
        patch.object(database_routes, "_get_sqs", return_value=queue),
        patch.object(sources_handler, "_get_sqs", return_value=queue),
        patch.object(
            database_routes,
            "_GRAPH_VERIFY_QUEUE_URL",
            "https://sqs.us-west-2.amazonaws.com/123456789012/verify",
        ),
        patch.object(
            sources_handler,
            "_GRAPH_VERIFY_QUEUE_URL",
            "https://sqs.us-west-2.amazonaws.com/123456789012/verify",
        ),
        patch.object(database_routes, "_AWS_REGION", "us-west-2"),
        patch.object(database_routes, "adjust_namespace_source_count"),
    ):
        requested = {
            **CONFIG,
            **({"predicatePolicy": POLICY} if policy_at_create else {}),
        }
        with patch.object(database_routes.uuid, "uuid4", return_value=SOURCE_ID):
            response = database_routes._create_sparql_source(SparqlConfiguration.from_dict(requested), "affinity", NS)
        assert response["statusCode"] == 202, response
        # The separate verify worker's result: importing/evaluating waits for approval and its namespace claim.
        rows.update(status="APPROVED", queryable=True, graphClusterClaim=CLAIM_PK)
        code, imported = _send(
            "/namespaces/{namespaceId}/import-metrics?documentFormat=governed-documents",
            {"dataSourceId": SOURCE_ID, "documents": _documents(), "loss": []},
            rows,
        )
        assert code == 200, imported
        code, compiled = _send("/namespaces/{namespaceId}/evaluate-metrics/compile", GROUPED, rows, LAMBDA)
        assert code == 200, compiled
        if not policy_at_create:
            assert compiled["code"] == "graph_source_unusable", compiled
            queue.reset_mock()
            response = database_routes._handle_update_metadata(
                {"body": json.dumps({"sparqlConfiguration": {**CONFIG, "predicatePolicy": POLICY}})},
                NS,
                SOURCE_ID,
            )
            assert response["statusCode"] == 200, response
            assert (rows["status"], rows["queryable"]) == ("REGISTERED", False)
            queue.send_message.assert_called_once()
            _, waiting = _send(
                "/namespaces/{namespaceId}/evaluate-metrics/compile",
                GROUPED,
                rows,
                LAMBDA,
            )
            # Nothing is sent by a compile: the updated policy confines it before the source is verified again.
            assert waiting["status"] == "ok", waiting
            rows.update(status="APPROVED", queryable=True)
            code, compiled = _send(
                "/namespaces/{namespaceId}/evaluate-metrics/compile",
                GROUPED,
                rows,
                LAMBDA,
            )
            assert code == 200, compiled
        assert compiled["status"] == "ok" and compiled["language"] == "SPARQL", compiled
        assert "GROUP BY" in compiled["query"] and "https://example.test/affinity/schema/dma" in compiled["query"]
