# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""A failed Neptune request is logged without its text.

The text can hold data the namespace's grants protect and its log group does not: an ontology
PATCH puts the new values into the update. Neptune's own message can quote the request as well
(a parse error quotes the token it stopped at). The ERROR line keeps what an operator needs: the
status, Neptune's error code and request id, the duration and the request size.
"""

from __future__ import annotations

import logging

import httpx
import pytest
from coa_ontology.stores import neptune_db_graph as ndb

pytestmark = pytest.mark.unit

SECRET = "Jane Patient"
_real_client = httpx.Client


@pytest.fixture
def neptune(monkeypatch):
    """Answer the store's Neptune calls from a list of responses; no signing."""
    responses: list[httpx.Response] = []
    monkeypatch.setattr(ndb, "NDB_ENDPOINT", "https://fake:8182")
    monkeypatch.setattr(ndb, "_sign", lambda *a, **k: {})
    monkeypatch.setattr(
        ndb.httpx,
        "Client",
        lambda **kw: _real_client(transport=httpx.MockTransport(lambda _request: responses.pop(0)), **kw),
    )
    return responses


@pytest.fixture
def log(caplog):
    caplog.set_level(logging.INFO, logger=ndb.log.name)
    return caplog


def _neptune_error(status: int, code: str, message: str) -> httpx.Response:
    return httpx.Response(status, json={"requestId": "rid-42", "code": code, "detailedMessage": message})


def _errors(log) -> list[str]:
    return [r.getMessage() for r in log.records if r.name == ndb.log.name and r.levelno >= logging.ERROR]


def test_a_failed_query_logs_no_query_text(neptune, log):
    neptune.append(_neptune_error(500, "TimeLimitExceededException", "A timeout occurred within the query timeout."))

    with pytest.raises(httpx.HTTPStatusError):
        ndb._sparql_query(f'SELECT ?s WHERE {{ ?s ?p "{SECRET}" }}')

    [line] = _errors(log)
    assert SECRET.lower() not in log.text.lower()
    assert "500" in line
    assert "TimeLimitExceededException" in line
    assert "requestId=rid-42" in line
    assert "ms" in line and "bytes" in line


_SENDS = {
    "query": lambda: ndb._sparql_query(f'SELECT ?s WHERE {{ ?s ?p "{SECRET}" }}'),
    "update": lambda: ndb._sparql_update(f'INSERT DATA {{ GRAPH <urn:g> {{ <urn:s> <urn:p> "{SECRET}" }} }}'),
    "gsp post": lambda: ndb._gsp_post_turtle("urn:g", f'<urn:s> <urn:p> "{SECRET}" .'),
    "gsp get": lambda: ndb._gsp_get_turtle("urn:g"),
}


@pytest.mark.parametrize("send", _SENDS.values(), ids=_SENDS.keys())
def test_neptune_message_quoting_the_request_is_not_logged(neptune, log, send):
    neptune.append(_neptune_error(400, "MalformedQueryException", f'Encountered "{SECRET}" at line 1, column 30.'))

    with pytest.raises(httpx.HTTPStatusError):
        send()

    [line] = _errors(log)
    assert SECRET not in log.text
    assert "400" in line
    assert "MalformedQueryException" in line
    assert "requestId=rid-42" in line


def test_a_body_that_is_not_neptune_json_is_not_logged(neptune, log):
    neptune.append(httpx.Response(502, text=f"<html>{SECRET}</html>"))

    with pytest.raises(httpx.HTTPStatusError):
        ndb._sparql_query("SELECT * WHERE { ?s ?p ?o }")

    [line] = _errors(log)
    assert SECRET not in log.text
    assert "502" in line
