# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Job-starting POST idempotency (StartInduction and friends), enforced in the API proxy Lambda.

The ECS service never sees the caller identity, so the proxy applies the
``clientToken`` guard before forwarding each POST in ``_IDEMPOTENT_POSTS``.
"""

from __future__ import annotations

import io
import json
import re
import time
from collections.abc import Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock, patch
from urllib.error import HTTPError

import boto3
import pytest
from coa_common import idempotency, metric_grant_read
from moto import mock_aws

pytestmark = pytest.mark.unit


@pytest.fixture(autouse=True)
def _set_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ONTOLOGY_ENGINE_ENDPOINT", "http://ontology-engine.ns:8001")
    monkeypatch.setenv("ALLOWED_ORIGIN", "https://app.example.com")


_GRANT = {"resourceId": "11111111-1111-4111-8111-111111111111", "role": "ontology-steward"}


@pytest.fixture(autouse=True)
def grant(monkeypatch: pytest.MonkeyPatch) -> dict:
    """The caller's grant, which the proxy reads on a message before it forwards it; it declares no allowedMetrics."""
    item = dict(_GRANT)
    monkeypatch.setenv("RRM_TABLE_NAME", "rrm-test")
    monkeypatch.setattr(metric_grant_read, "_dao", lambda table: SimpleNamespace(query_all=lambda params: [item]))
    return item


@pytest.fixture
def idem_table(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setenv("IDEMPOTENCY_TABLE", "test-idempotency")
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "testing")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "testing")
    monkeypatch.setenv("AWS_REGION", "us-east-1")
    monkeypatch.setenv("AWS_DEFAULT_REGION", "us-east-1")
    idempotency.reset_store_cache()
    with mock_aws():
        boto3.client("dynamodb", region_name="us-east-1").create_table(
            TableName="test-idempotency",
            KeySchema=[{"AttributeName": "PK", "KeyType": "HASH"}],
            AttributeDefinitions=[{"AttributeName": "PK", "AttributeType": "S"}],
            BillingMode="PAY_PER_REQUEST",
        )
        yield
    idempotency.reset_store_cache()


@pytest.fixture()
def mod(monkeypatch: pytest.MonkeyPatch):
    from coa_ontology import api_proxy_handler

    # The handler snapshots ALLOWED_ORIGIN at import time, and another test
    # module may have imported it first with the variable unset.
    monkeypatch.setitem(api_proxy_handler._CORS_HEADERS, "Access-Control-Allow-Origin", "https://app.example.com")
    return api_proxy_handler


def _ok(body: bytes) -> MagicMock:
    resp = MagicMock()
    resp.status = 202
    resp.read.return_value = body
    resp.__enter__ = MagicMock(return_value=resp)
    resp.__exit__ = MagicMock(return_value=False)
    return resp


def _induce_event(body: dict, *, method: str = "POST") -> dict:
    return {
        "httpMethod": method,
        "resource": "/namespaces/{namespaceId}/induce",
        "pathParameters": {"namespaceId": "11111111-1111-4111-8111-111111111111"},
        "queryStringParameters": None,
        "headers": {"Content-Type": "application/json"},
        # A caller as API Gateway passes it: a message reads the caller's grant before it is forwarded.
        "requestContext": {"authorizer": {"principalId": "steward@example.com", "userId": "steward@example.com"}},
        "body": json.dumps(body),
    }


def test_start_induction_retry_with_token_forwards_once_and_replays(mod, idem_table: None) -> None:
    body = {"dataSourceIds": ["ds-1"], "clientToken": "induce-1"}
    with patch("urllib.request.urlopen", return_value=_ok(b'{"jobId": "job-1"}')) as urlopen:
        first = mod.handler(_induce_event(body), None)
        second = mod.handler(_induce_event(body), None)

    assert first["statusCode"] == 202
    assert (second["statusCode"], second["body"]) == (202, first["body"])
    assert second["headers"]["Access-Control-Allow-Origin"] == "https://app.example.com"
    urlopen.assert_called_once()
    forwarded = json.loads(urlopen.call_args.args[0].data)
    assert forwarded == {"dataSourceIds": ["ds-1"]}


def test_start_induction_backend_error_releases_token_for_retry(mod, idem_table: None) -> None:
    body = {"dataSourceIds": ["ds-1"], "clientToken": "induce-2"}
    err = HTTPError("http://x", 409, "Conflict", {}, io.BytesIO(b'{"detail": "job running"}'))
    with patch("urllib.request.urlopen", side_effect=[err, _ok(b'{"jobId": "job-2"}')]) as urlopen:
        first = mod.handler(_induce_event(body), None)
        second = mod.handler(_induce_event(body), None)

    assert first["statusCode"] == 409
    assert second["statusCode"] == 202
    assert urlopen.call_count == 2


def test_proxy_other_routes_bypass_idempotency(mod) -> None:
    event = _induce_event({"clientToken": "x"}, method="GET")
    event["resource"] = "/namespaces/{namespaceId}/induce/jobs"
    with (
        patch.object(idempotency, "_get_store") as get_store,
        patch("urllib.request.urlopen", return_value=_ok(b"[]")),
    ):
        mod.handler(event, None)
    get_store.assert_not_called()


_OPENAPI = (
    Path(__file__).resolve().parents[4]
    / "smithy-generated"
    / "openapi"
    / "openapi"
    / "ControlPlaneService.openapi.json"
)

_PATH_PARAMS = {
    "namespaceId": "11111111-1111-4111-8111-111111111111",
    "ontologyId": "urn:o",
    "key": "foaf",
    "proposalId": "p-1",
}


def _event_for(resource: str, body: dict, **path_overrides: str) -> dict:
    params = {name: _PATH_PARAMS[name] for name in re.findall(r"\{(\w+)\}", resource)}
    params.update(path_overrides)
    return {**_induce_event(body), "resource": resource, "pathParameters": params}


# Spelled out (not read from the module) because the proxy reads its endpoint
# from the environment at import time; the list is checked against the module's
# table below.
_WRAPPED_RESOURCES = [
    "/namespaces/{namespaceId}/induce",
    "/namespaces/{namespaceId}/ontologies/{ontologyId}/ingest-from-s3",
    "/namespaces/{namespaceId}/ontology/foundational/{key}/load",
    "/namespaces/{namespaceId}/proposals/{proposalId}/infer-constraints",
    "/namespaces/{namespaceId}/proposals/{proposalId}/validate",
    "/namespaces/{namespaceId}/proposals/{proposalId}/studio/messages",
    "/namespaces/{namespaceId}/rules",
    "/namespaces/{namespaceId}/rules/infer",
    "/namespaces/{namespaceId}/rules/import",
    "/namespaces/{namespaceId}/rules/dry-run",
    "/namespaces/{namespaceId}/rules/publish",
]


def test_wrapped_resource_list_matches_the_proxy(mod) -> None:
    assert sorted(_WRAPPED_RESOURCES) == sorted(mod._IDEMPOTENT_POSTS)


@pytest.mark.parametrize("resource", _WRAPPED_RESOURCES)
def test_wrapped_post_retry_forwards_once_and_replays(mod, idem_table: None, resource: str) -> None:
    body = {"clientToken": "retry-1"}
    with patch("urllib.request.urlopen", return_value=_ok(b'{"job_id": "j-1"}')) as urlopen:
        first = mod.handler(_event_for(resource, body), None)
        second = mod.handler(_event_for(resource, body), None)

    assert (second["statusCode"], second["body"]) == (first["statusCode"], first["body"])
    urlopen.assert_called_once()
    assert "clientToken" not in json.loads(urlopen.call_args.args[0].data)


def test_a_retried_message_of_a_caller_who_may_not_see_the_governed_metrics_is_forwarded_once_and_marked(
    mod, idem_table: None, grant: dict
) -> None:
    grant["allowedMetrics"] = ["revenue"]
    resource = "/namespaces/{namespaceId}/proposals/{proposalId}/studio/messages"
    body = {"clientToken": "retry-1", "text": "Check the draft", "selection": []}
    with patch("urllib.request.urlopen", return_value=_ok(b'{"turnId": "t-1", "seq": 1}')) as urlopen:
        first = mod.handler(_event_for(resource, body), None)
        second = mod.handler(_event_for(resource, body), None)

    assert (second["statusCode"], second["body"]) == (first["statusCode"], first["body"])
    urlopen.assert_called_once()
    assert urlopen.call_args.args[0].get_header("X-coa-governed-metrics") == "hidden"


def test_a_message_token_retried_after_the_caller_s_metric_visibility_changed_is_409(
    mod, idem_table: None, grant: dict
) -> None:
    """A message's turn reads the governed metrics as its caller then could, so a retry after that changed, either
    way, is not answered with that turn."""
    resource = "/namespaces/{namespaceId}/proposals/{proposalId}/studio/messages"
    body = {"text": "Check the draft", "selection": []}
    with patch("urllib.request.urlopen", return_value=_ok(b'{"turnId": "t-1", "seq": 1}')) as urlopen:
        shown = mod.handler(_event_for(resource, {**body, "clientToken": "retry-1"}), None)
        grant["allowedMetrics"] = ["revenue"]
        narrowed = mod.handler(_event_for(resource, {**body, "clientToken": "retry-1"}), None)
        hidden = mod.handler(_event_for(resource, {**body, "clientToken": "retry-2"}), None)
        del grant["allowedMetrics"]
        widened = mod.handler(_event_for(resource, {**body, "clientToken": "retry-2"}), None)

    assert (shown["statusCode"], hidden["statusCode"]) == (202, 202)
    assert (narrowed["statusCode"], widened["statusCode"]) == (409, 409)
    assert urlopen.call_count == 2


_MESSAGES = "/namespaces/{namespaceId}/proposals/{proposalId}/studio/messages"


# What the proxy at commit 9adc6fa7a, the release before this one, fingerprinted for each request below (the body
# without its clientToken, and the path parameters) and the fingerprint it stored; it marked no caller's token.
# Fixed here rather than computed, so that a change to how fingerprints are computed cannot make the old records
# match by changing on both sides.
_EARLIER_RECORDS = {
    "SendStudioMessage": (
        {"text": "Check the draft", "selection": []},
        {"namespaceId": "11111111-1111-4111-8111-111111111111", "proposalId": "p-1"},
        "80f74b6e49fdd3c85dd0044cd03bbdf40a76dfb2650432436b65f20dc7b396fd",
    ),
    "StartInduction": (
        {"dataSourceIds": ["ds-1"]},
        {"namespaceId": "11111111-1111-4111-8111-111111111111"},
        "dc64f09badc8c9c4923484ccb4fab415f710c59c9fc483f7f7761a761d8b9142",
    ),
}


def _record_as_before(resource: str, operation: str, body: dict) -> None:
    """Store the completed record the proxy of the earlier release left for this token, as that proxy stored it."""
    event = _event_for(resource, body)
    fingerprinted_body, fingerprinted_path, fingerprint = _EARLIER_RECORDS[operation]
    assert {name: value for name, value in body.items() if name != "clientToken"} == fingerprinted_body
    assert event["pathParameters"] == fingerprinted_path
    key = idempotency.record_key(
        operation=operation,
        principal=idempotency.get_caller_identity(event),
        scope=event["pathParameters"]["namespaceId"],
        token=body["clientToken"],
    )
    now = int(time.time())
    boto3.resource("dynamodb", region_name="us-east-1").Table("test-idempotency").put_item(
        Item={
            "PK": key,
            "operation": operation,
            "status": idempotency.STATUS_COMPLETED,
            "fingerprint": fingerprint,
            "created_at": now,
            "ttl": now + idempotency.RECORD_TTL_SECONDS,
            "status_code": 202,
            "headers": {},
            "body": json.dumps({"turnId": "t-0", "seq": 1}),
        }
    )


def test_a_message_token_recorded_before_is_replayed_to_a_caller_who_sees_the_governed_metrics(
    mod, idem_table: None
) -> None:
    """The message turns of earlier releases always ran with the governed metrics visible, so their records match a
    caller who sees them."""
    body = {"clientToken": "retry-1", "text": "Check the draft", "selection": []}
    _record_as_before(_MESSAGES, "SendStudioMessage", body)
    with patch("urllib.request.urlopen") as urlopen:
        retried = mod.handler(_event_for(_MESSAGES, body), None)

    assert (retried["statusCode"], json.loads(retried["body"])) == (202, {"turnId": "t-0", "seq": 1})
    urlopen.assert_not_called()


def test_a_message_token_recorded_before_is_409_for_a_caller_whose_grant_hides_the_governed_metrics(
    mod, idem_table: None, grant: dict
) -> None:
    body = {"clientToken": "retry-1", "text": "Check the draft", "selection": []}
    _record_as_before(_MESSAGES, "SendStudioMessage", body)
    grant["allowedMetrics"] = ["revenue"]
    with patch("urllib.request.urlopen") as urlopen:
        retried = mod.handler(_event_for(_MESSAGES, body), None)

    assert retried["statusCode"] == 409
    urlopen.assert_not_called()


def test_a_message_whose_metric_visibility_was_not_decided_counts_as_hidden(
    mod, idem_table: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Only a grant read as not hiding the governed metrics shows them: the message goes as a hidden caller's, and a
    retry matches neither a record of an earlier release nor one of a caller who sees them."""
    body = {"clientToken": "retry-1", "text": "Check the draft", "selection": []}
    _record_as_before(_MESSAGES, "SendStudioMessage", body)
    with patch("urllib.request.urlopen", return_value=_ok(b'{"turnId": "t-1", "seq": 1}')) as urlopen:
        shown = mod.handler(_event_for(_MESSAGES, {**body, "clientToken": "retry-2"}), None)
        monkeypatch.setattr(mod, "_governed_visibility", lambda event: (None, None))
        before = mod.handler(_event_for(_MESSAGES, body), None)
        after_shown = mod.handler(_event_for(_MESSAGES, {**body, "clientToken": "retry-2"}), None)
        undecided = mod.handler(_event_for(_MESSAGES, {**body, "clientToken": "retry-3"}), None)

    assert (shown["statusCode"], undecided["statusCode"]) == (202, 202)
    assert (before["statusCode"], after_shown["statusCode"]) == (409, 409)
    assert urlopen.call_count == 2
    assert urlopen.call_args.args[0].get_header("X-coa-governed-metrics") == "hidden"


def test_a_message_token_recorded_with_the_hidden_metrics_is_replayed_only_while_they_stay_hidden(
    mod: Any, idem_table: None, grant: dict
) -> None:
    """The record a message of a caller whose grant hides the governed metrics leaves (its fingerprint carries that
    visibility): the same caller's retry is replayed, and a retry once the grant shows the metrics is refused."""
    resource = "/namespaces/{namespaceId}/proposals/{proposalId}/studio/messages"
    body = {"clientToken": "retry-1", "text": "Check the draft", "selection": []}
    event = _event_for(resource, body)
    now = int(time.time())
    boto3.resource("dynamodb", region_name="us-east-1").Table("test-idempotency").put_item(
        Item={
            "PK": idempotency.record_key(
                operation="SendStudioMessage",
                principal=idempotency.get_caller_identity(event),
                scope=event["pathParameters"]["namespaceId"],
                token="retry-1",
            ),
            "operation": "SendStudioMessage",
            "status": idempotency.STATUS_COMPLETED,
            # The body without its clientToken and the path above, with {"governedMetrics": "hidden"} as the
            # replay context.
            "fingerprint": "f1a4b38da763b6b18aaa5e16ebcb2f21e8e26e6378c83686578a8b175b80ccd4",
            "created_at": now,
            "ttl": now + idempotency.RECORD_TTL_SECONDS,
            "status_code": 202,
            "headers": {},
            "body": json.dumps({"turnId": "t-0", "seq": 1}),
        }
    )
    grant["allowedMetrics"] = ["revenue"]
    with patch("urllib.request.urlopen") as urlopen:
        hidden = mod.handler(_event_for(resource, body), None)
        del grant["allowedMetrics"]
        shown = mod.handler(_event_for(resource, body), None)

    assert (hidden["statusCode"], json.loads(hidden["body"])) == (202, {"turnId": "t-0", "seq": 1})
    assert shown["statusCode"] == 409
    urlopen.assert_not_called()


def test_a_token_of_another_post_recorded_before_is_still_replayed(mod, idem_table: None) -> None:
    """Only a message marks the token of a caller whose grant hides the governed metrics; the other posts match as
    before."""
    resource = "/namespaces/{namespaceId}/induce"
    body = {"clientToken": "retry-1", "dataSourceIds": ["ds-1"]}
    _record_as_before(resource, "StartInduction", body)
    with patch("urllib.request.urlopen") as urlopen:
        retried = mod.handler(_event_for(resource, body), None)

    assert (retried["statusCode"], json.loads(retried["body"])) == (202, {"turnId": "t-0", "seq": 1})
    urlopen.assert_not_called()


def test_token_reused_for_another_proposal_is_409(mod, idem_table: None) -> None:
    resource = "/namespaces/{namespaceId}/proposals/{proposalId}/validate"
    with patch("urllib.request.urlopen", return_value=_ok(b'{"job_id": "j-1"}')) as urlopen:
        mod.handler(_event_for(resource, {"clientToken": "t"}, proposalId="p-1"), None)
        other = mod.handler(_event_for(resource, {"clientToken": "t"}, proposalId="p-2"), None)

    assert other["statusCode"] == 409
    urlopen.assert_called_once()


def test_backend_timeout_releases_the_token(mod, idem_table: None) -> None:
    """The proxy answers 504 itself (before the Lambda dies), so the claim is released and a retry runs."""
    resource = "/namespaces/{namespaceId}/ontology/foundational/{key}/load"
    with patch("urllib.request.urlopen", side_effect=[TimeoutError(), _ok(b'{"result": {}}')]) as urlopen:
        first = mod.handler(_event_for(resource, {"clientToken": "t"}), None)
        second = mod.handler(_event_for(resource, {"clientToken": "t"}), None)

    assert (first["statusCode"], second["statusCode"]) == (504, 202)
    assert urlopen.call_count == 2
    assert {c.kwargs["timeout"] for c in urlopen.call_args_list} == {mod._IDEMPOTENT_BACKEND_TIMEOUT_SECONDS}
    assert mod._IDEMPOTENT_BACKEND_TIMEOUT_SECONDS < mod._BACKEND_TIMEOUT_SECONDS


def test_wrapped_posts_match_the_operations_that_declare_client_token() -> None:
    """The proxy table and the Smithy model agree on which engine POSTs take a ``clientToken``."""
    from coa_ontology import api_proxy_handler

    if not _OPENAPI.is_file():
        pytest.skip(f"{_OPENAPI} not found — run `make generate`")
    spec = json.loads(_OPENAPI.read_text())
    schemas = spec["components"]["schemas"]
    declared: dict[str, str] = {}
    for path in api_proxy_handler._PATH_MAP:
        op = spec["paths"].get(path, {}).get("post")
        ref = ((op or {}).get("requestBody") or {}).get("content", {}).get("application/json", {}).get("schema", {})
        props = schemas.get(ref.get("$ref", "").rsplit("/", 1)[-1], {}).get("properties", {})
        if "clientToken" in props:
            declared[path] = op["operationId"]
    assert declared == api_proxy_handler._IDEMPOTENT_POSTS
