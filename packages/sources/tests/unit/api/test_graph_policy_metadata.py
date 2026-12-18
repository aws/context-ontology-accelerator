# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Policy edits use the source's existing grant and re-verification lifecycle, with atomic rollback."""

from __future__ import annotations

import importlib
import json
from collections.abc import Iterator
from dataclasses import dataclass
from typing import Any
from unittest.mock import Mock

import boto3
import pytest
from botocore.exceptions import ClientError
from coa_common.dao import DynamoDBDAO
from coa_control_plane_server.models.update_source_metadata_request_content import (
    UpdateSourceMetadataRequestContent,
)
from coa_sources.api import sources_handler as handler
from moto import mock_aws

routes = importlib.import_module("coa_sources.api.database_routes")

pytestmark = pytest.mark.unit
NS = "550e8400-e29b-41d4-a716-446655440000"
SOURCE = "ab2b5c4f-4cdb-4efb-bc16-58b964008856"
KEY = {"PK": f"NS#{NS}", "SK": f"SRC#{SOURCE}"}
PREDICATE = "https://example.test/schema/dma"
CONFIG = {
    "store": "neptune",
    "dataEndpoint": "data.cluster-test.us-east-1.neptune.amazonaws.com",
    "region": "us-east-1",
    "authMode": "sigv4",
    "dataNamedGraph": "https://example.test/data",
}
POLICY = {PREDICATE: {"functional": True}}


@dataclass
class Registry:
    sources: DynamoDBDAO
    scans: DynamoDBDAO
    queue: Mock

    def update(self, config: dict[str, Any], **metadata: Any) -> tuple[int, dict[str, Any]]:
        response = routes._handle_update_metadata(
            {"body": json.dumps({"sparqlConfiguration": config, **metadata})},
            NS,
            SOURCE,
        )
        return response["statusCode"], json.loads(response["body"])


@pytest.fixture
def registry(monkeypatch: pytest.MonkeyPatch) -> Iterator[Registry]:
    with mock_aws():
        ddb = boto3.resource("dynamodb", region_name="us-east-1")
        for table in ("policy-sources", "policy-scans"):
            ddb.create_table(
                TableName=table,
                BillingMode="PAY_PER_REQUEST",
                KeySchema=[
                    {"AttributeName": "PK", "KeyType": "HASH"},
                    {"AttributeName": "SK", "KeyType": "RANGE"},
                ],
                AttributeDefinitions=[
                    {"AttributeName": "PK", "AttributeType": "S"},
                    {"AttributeName": "SK", "AttributeType": "S"},
                ],
            )
        sources = DynamoDBDAO("policy-sources", region="us-east-1")
        scans = DynamoDBDAO("policy-scans", region="us-east-1")
        queue = Mock()
        for module in (routes, handler):
            monkeypatch.setattr(module, "_get_dao", lambda: sources)
            monkeypatch.setattr(module, "_get_scan_dao", lambda: scans)
            monkeypatch.setattr(module, "_get_sqs", lambda: queue)
            monkeypatch.setattr(
                module,
                "_GRAPH_VERIFY_QUEUE_URL",
                "https://sqs.us-east-1.amazonaws.com/123456789012/verify",
            )
        monkeypatch.setattr(routes, "_AWS_REGION", "us-east-1")
        sources.put(
            {
                **KEY,
                "sourceId": SOURCE,
                "namespaceId": NS,
                "name": "graph",
                "sourceType": "DATABASE",
                "sourceSubType": "RDF_SPARQL",
                "status": "APPROVED",
                "queryable": True,
                "configuration": json.dumps(CONFIG),
                "graphClusterClaim": "GRAPHCLUSTER#us-east-1#data",
                "lastScanJobId": "2026-01-01T00:00:00.000000Z",
            }
        )
        yield Registry(sources, scans, queue)


def test_generated_update_client_preserves_the_sparql_configuration() -> None:
    request = UpdateSourceMetadataRequestContent.from_dict(
        {
            "sparqlConfiguration": {**CONFIG, "predicatePolicy": POLICY},
        }
    )
    assert request.to_dict()["sparqlConfiguration"] == {
        **CONFIG,
        "predicatePolicy": POLICY,
    }


def test_policy_update_persists_declarations_and_requires_reverification(
    registry: Registry,
) -> None:
    code, result = registry.update({**CONFIG, "predicatePolicy": POLICY}, name="renamed graph")
    assert code == 200, result
    source = registry.sources.get(KEY)
    assert source is not None
    assert json.loads(source["configuration"])["predicatePolicy"] == POLICY
    assert (source["status"], source["queryable"], source["name"]) == (
        "REGISTERED",
        False,
        "renamed graph",
    )
    assert source["graphClusterClaim"] == "GRAPHCLUSTER#us-east-1#data"
    message = json.loads(registry.queue.send_message.call_args.kwargs["MessageBody"])
    job = registry.scans.get({"PK": f"SRC#{SOURCE}", "SK": message["scanJobSK"]})
    assert job and (job["status"], job["scanType"]) == ("IN_PROGRESS", "reachability")


@pytest.mark.parametrize(
    "patch",
    [
        {"predicatePolicy": {"not an iri": {"functional": True}}},
        {"predicatePolicy": {PREDICATE: {"functional": "definitely"}}},
        {"predicatePolicy": {PREDICATE: {"datatypes": ["not-an-iri"]}}},
        {"region": "us-west-2"},
        {"dataEndpoint": "different.cluster-test.us-east-1.neptune.amazonaws.com"},
        {"dataNamedGraph": "https://example.test/other-data"},
    ],
)
def test_invalid_policy_or_changed_connection_is_refused_without_mutation(
    registry: Registry,
    patch: dict[str, Any],
) -> None:
    original = registry.sources.get(KEY)
    code, result = registry.update({**CONFIG, **patch})
    assert code == 400 and result["error"], result
    assert registry.sources.get(KEY) == original
    registry.queue.send_message.assert_not_called()


def test_inflight_verification_refuses_a_policy_edit(registry: Registry) -> None:
    registry.sources.update(KEY, {"status": "REGISTERED"})
    original = registry.sources.get(KEY)
    code, result = registry.update({**CONFIG, "predicatePolicy": POLICY})
    assert code == 409, result
    assert registry.sources.get(KEY) == original
    registry.queue.send_message.assert_not_called()


def test_failed_enqueue_restores_the_previous_policy_and_queryability(
    registry: Registry,
) -> None:
    original = registry.sources.get(KEY)
    registry.queue.send_message.side_effect = ClientError({"Error": {"Code": "InternalError"}}, "SendMessage")
    code, result = registry.update({**CONFIG, "predicatePolicy": POLICY}, name="new name")
    assert code == 500, result
    current = registry.sources.get(KEY)
    assert current is not None and original is not None
    for field in ("configuration", "status", "queryable", "name", "graphClusterClaim"):
        assert current[field] == original[field]


def test_echoing_the_current_policy_does_not_enqueue_another_verify(
    registry: Registry,
) -> None:
    registry.sources.update(KEY, {"configuration": json.dumps({**CONFIG, "predicatePolicy": POLICY})})
    code, result = registry.update({**CONFIG, "predicatePolicy": POLICY})
    assert code == 200, result
    assert registry.sources.get(KEY)["status"] == "APPROVED"
    registry.queue.send_message.assert_not_called()


def test_failed_scan_record_restores_the_previous_source(registry: Registry, monkeypatch: pytest.MonkeyPatch) -> None:
    original = registry.sources.get(KEY)
    monkeypatch.setattr(
        registry.scans, "put", Mock(side_effect=ClientError({"Error": {"Code": "InternalError"}}, "PutItem"))
    )
    code, result = registry.update({**CONFIG, "predicatePolicy": POLICY})
    assert code == 500, result
    assert registry.sources.get(KEY) == original
    registry.queue.send_message.assert_not_called()


def test_a_missing_verify_queue_refuses_before_mutation(registry: Registry, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(handler, "_GRAPH_VERIFY_QUEUE_URL", "")
    original = registry.sources.get(KEY)
    code, result = registry.update({**CONFIG, "predicatePolicy": POLICY})
    assert code == 500, result
    assert registry.sources.get(KEY) == original
    registry.queue.send_message.assert_not_called()


def test_a_concurrent_policy_edit_is_not_overwritten(registry: Registry, monkeypatch: pytest.MonkeyPatch) -> None:
    original_update = registry.sources.update
    other_config = json.dumps({**CONFIG, "predicatePolicy": {PREDICATE: {"functional": False}}})

    def concurrent_update(key: dict[str, Any], fields: dict[str, Any], **kwargs: Any) -> bool:
        if fields.get("status") == "REGISTERED":
            original_update(KEY, {"configuration": other_config})
        return original_update(key, fields, **kwargs)

    monkeypatch.setattr(registry.sources, "update", concurrent_update)
    code, result = registry.update({**CONFIG, "predicatePolicy": POLICY})
    assert code == 409, result
    assert registry.sources.get(KEY)["configuration"] == other_config
    registry.queue.send_message.assert_not_called()


def test_enqueue_failure_cannot_roll_back_a_completed_verification(registry: Registry) -> None:
    def completed_then_error(**kwargs: Any) -> None:
        registry.sources.update(KEY, {"status": "APPROVED", "queryable": True})
        raise ClientError({"Error": {"Code": "InternalError"}}, "SendMessage")

    registry.queue.send_message.side_effect = completed_then_error
    code, result = registry.update({**CONFIG, "predicatePolicy": POLICY})
    assert code == 500, result
    current = registry.sources.get(KEY)
    assert current["status"] == "APPROVED"
    assert current["queryable"] is True
    assert json.loads(current["configuration"])["predicatePolicy"] == POLICY


def test_an_update_from_an_older_client_with_allowed_predicates_is_accepted_and_the_list_is_not_stored(
    registry: Registry,
) -> None:
    """Graph sources have no predicate allowlist: an older client's ``allowedPredicates`` is accepted and ignored.

    Its predicate policy need not lie inside the list, and the stored configuration never carries it.
    """
    other = "https://example.test/schema/other"
    code, result = registry.update({**CONFIG, "allowedPredicates": [other], "predicatePolicy": POLICY})
    assert code == 200, result
    stored = json.loads(registry.sources.get(KEY)["configuration"])
    assert "allowedPredicates" not in stored
    assert stored["predicatePolicy"] == POLICY


def test_a_record_stored_with_allowed_predicates_is_updated_without_writing_the_list_back(
    registry: Registry,
) -> None:
    registry.sources.update(KEY, {"configuration": json.dumps({**CONFIG, "allowedPredicates": [PREDICATE]})})
    code, result = registry.update({**CONFIG, "predicatePolicy": POLICY})
    assert code == 200, result
    stored = json.loads(registry.sources.get(KEY)["configuration"])
    assert "allowedPredicates" not in stored
    assert stored["predicatePolicy"] == POLICY


def test_echoing_a_stored_allowlist_with_the_current_policy_does_not_enqueue_another_verify(
    registry: Registry,
) -> None:
    """An older client echoing what it read (allowlist included) changes nothing: no re-verification."""
    registry.sources.update(
        KEY, {"configuration": json.dumps({**CONFIG, "allowedPredicates": [PREDICATE], "predicatePolicy": POLICY})}
    )
    code, result = registry.update({**CONFIG, "allowedPredicates": [PREDICATE], "predicatePolicy": POLICY})
    assert code == 200, result
    registry.queue.send_message.assert_not_called()
    source = registry.sources.get(KEY)
    assert (source["status"], source["queryable"]) == ("APPROVED", True)
