# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Unit tests for the Tier-3 OoPS! pitfall validator.

OoPSValidator streams serialized RDF to a remote OoPS! service and parses either
an XML or JSON pitfall report. ``httpx.Client`` is replaced with a fake that
records what was sent and replays a body, a status error or an oversized
response, so no network call is made. Both response formats, the failure paths,
the response size cap and the timeout setting are asserted from the
``ValidationFinding`` list produced. The scan is opt-in: with no
``OOPS_ENDPOINT`` it must make no request at all.
"""

from __future__ import annotations

import gzip
import json
import logging
from unittest.mock import patch

import httpx
import pytest
from coa_ontology.validation.routers.validate import _VALIDATORS
from coa_ontology.validation.schemas import Severity, ValidationTier
from coa_ontology.validation.validators import tier3 as tier3_module
from coa_ontology.validation.validators.tier3 import (
    DEFAULT_OOPS_TIMEOUT_SECONDS,
    MAX_OOPS_RESPONSE_BYTES,
    CompetencyQuestionValidator,
    OoPSValidator,
)
from rdflib import OWL, RDF, RDFS, Graph, Literal, URIRef

from tests.unit.oops_http_fakes import FakeClient, FakeStream, json_stream, xml_stream

pytestmark = pytest.mark.unit

EX = "http://example.org/"
TEST_ENDPOINT = "https://oops.example.test/rest"


@pytest.fixture(autouse=True)
def _oops_endpoint(monkeypatch):
    """Most tests exercise a configured scan; opt-out tests delete the variable."""
    monkeypatch.setenv("OOPS_ENDPOINT", TEST_ENDPOINT)
    monkeypatch.delenv("OOPS_TIMEOUT_SECONDS", raising=False)


def _graph_with_one_class() -> Graph:
    g = Graph()
    g.add((URIRef(EX + "Foo"), RDF.type, OWL.Class))
    g.add((URIRef(EX + "Foo"), RDFS.label, Literal("Foo")))
    # An owl:imports triple that must be stripped before sending to OoPS.
    g.add((URIRef(EX + "ont"), OWL.imports, URIRef("http://remote/ontology")))
    return g


def _run(client: FakeClient) -> list:
    with patch.object(httpx, "Client", return_value=client):
        return OoPSValidator().validate(_graph_with_one_class())


class TestOoPSXmlResponse:
    def test_parses_xml_pitfalls_into_findings(self):
        xml = (
            "<OOPSResponse>"
            "<pitfalls>"
            "<P08><info><title>Missing annotations</title><importance>IMPORTANT</importance></info>"
            "<affectedElements><uri>http://example.org/Foo</uri></affectedElements></P08>"
            "</pitfalls>"
            "</OOPSResponse>"
        )
        findings = _run(FakeClient(xml_stream(xml)))

        assert len(findings) == 1
        f = findings[0]
        assert f.code == "OOPS_P08"
        assert "Missing annotations" in f.message
        # IMPORTANT importance maps to a warning severity.
        assert f.severity == Severity.warning
        assert f.subject == "http://example.org/Foo"

    def test_minor_importance_maps_to_info(self):
        xml = (
            "<OOPSResponse><pitfalls>"
            "<P04><info><title>Unconnected ontology element</title><importance>MINOR</importance></info></P04>"
            "</pitfalls></OOPSResponse>"
        )
        findings = _run(FakeClient(xml_stream(xml)))
        assert findings[0].severity == Severity.info
        assert findings[0].subject is None  # no <uri> elements

    def test_owl_imports_is_stripped_from_the_payload(self):
        client = FakeClient(xml_stream("<OOPSResponse></OOPSResponse>"))
        _run(client)
        assert len(client.calls) == 1
        assert "http://remote/ontology" not in client.calls[0]["content"]
        assert client.calls[0]["headers"] == {"Content-Type": "application/xml", "Accept-Encoding": "identity"}


class TestOoPSJsonResponse:
    def test_parses_json_pitfalls_into_findings(self):
        payload = {
            "pitfalls": {
                "P11": [
                    {
                        "info": {"title": "Missing domain or range", "importance": "CRITICAL"},
                        "resources": [{"uri": "http://example.org/A"}, {"uri": "http://example.org/B"}],
                    }
                ]
            }
        }
        findings = _run(FakeClient(json_stream(payload)))
        assert len(findings) == 1
        f = findings[0]
        assert f.code == "OOPS_P11"
        assert f.severity == Severity.warning  # CRITICAL → warning
        assert f.subject == "http://example.org/A"
        assert "<http://example.org/A>" in f.message

    def test_json_truncates_affected_resource_list(self):
        payload = {
            "pitfalls": {
                "P10": [
                    {
                        "info": {"title": "Missing disjointness", "importance": "MINOR"},
                        "resources": [{"uri": f"http://example.org/R{i}"} for i in range(8)],
                    }
                ]
            }
        }
        findings = _run(FakeClient(json_stream(payload)))
        # 8 resources → 5 shown + "(+3 more)".
        assert "(+3 more)" in findings[0].message
        assert findings[0].severity == Severity.info


class TestOoPSFailurePaths:
    def test_http_error_produces_unavailable_finding(self):
        findings = _run(FakeClient(raises=httpx.ConnectError("connection refused")))
        assert len(findings) == 1
        assert findings[0].code == "OOPS_UNAVAILABLE"
        assert findings[0].severity == Severity.info

    def test_http_status_error_produces_unavailable_finding(self):
        request = httpx.Request("POST", TEST_ENDPOINT)
        status_exc = httpx.HTTPStatusError("503", request=request, response=httpx.Response(503, request=request))
        findings = _run(FakeClient(FakeStream(b"", status_exc=status_exc)))
        assert [f.code for f in findings] == ["OOPS_UNAVAILABLE"]

    def test_unexpected_error_produces_error_finding(self):
        # Neither XML nor JSON: json.loads raising hits the generic Exception branch.
        findings = _run(FakeClient(FakeStream(b"  {not-json")))
        assert len(findings) == 1
        assert findings[0].code == "OOPS_ERROR"
        assert "OoPS! check failed" in findings[0].message


class TestOoPSResponseBounds:
    """A third party's response must not cost the task unbounded memory or time."""

    def test_oversized_response_is_abandoned_with_a_finding(self):
        # Three chunks past the cap; only the chunks up to the cap are ever read.
        chunk = 256 * 1024
        body = b"<" + b"x" * (MAX_OOPS_RESPONSE_BYTES + 3 * chunk)
        stream = FakeStream(body, chunk_size=chunk)

        findings = _run(FakeClient(stream))

        assert [f.code for f in findings] == ["OOPS_RESPONSE_TOO_LARGE"]
        assert findings[0].severity == Severity.info
        assert findings[0].details == {"limit_bytes": MAX_OOPS_RESPONSE_BYTES}
        # Abandoned as soon as the cap was passed, and the stream was closed.
        assert stream.bytes_yielded <= MAX_OOPS_RESPONSE_BYTES + chunk
        assert stream.bytes_yielded < len(body)
        assert stream.closed is True

    def test_response_exactly_at_the_cap_is_accepted(self):
        empty = json.dumps({"pitfalls": {}, "pad": ""})
        body = json.dumps({"pitfalls": {}, "pad": "y" * (MAX_OOPS_RESPONSE_BYTES - len(empty))}).encode()
        assert len(body) == MAX_OOPS_RESPONSE_BYTES
        assert _run(FakeClient(FakeStream(body))) == []

    def test_a_body_that_trickles_past_its_time_budget_is_abandoned(self, monkeypatch):
        """The client timeout is per read, so a server sending one chunk inside
        every read timeout could otherwise hold the job thread for as long as the
        byte cap lasts."""
        monkeypatch.setenv("OOPS_TIMEOUT_SECONDS", "30")
        stream = FakeStream(b"<" + b"x" * (4 * 1024), chunk_size=1024)
        with patch.object(tier3_module, "time") as fake_time:
            # Request sent at 0, headers at 0, then one chunk every 10 s.
            fake_time.monotonic.side_effect = [0.0, 0.0, 10.0, 20.0, 31.0, 41.0, 51.0]
            findings = _run(FakeClient(stream))

        assert [f.code for f in findings] == ["OOPS_UNAVAILABLE"]
        # Abandoned after the first chunk that arrived past the budget.
        assert stream.bytes_yielded == 3 * 1024
        assert stream.closed is True

    def test_slow_headers_spend_the_same_budget_as_the_body(self, monkeypatch):
        """The budget starts before the request, so headers that arrive after it
        end the call before the body is read, instead of starting a fresh budget.
        (Before the headers only httpx's per-operation timeouts apply.)"""
        monkeypatch.setenv("OOPS_TIMEOUT_SECONDS", "30")
        stream = FakeStream(b"<OOPSResponse></OOPSResponse>")
        now = [0.0]
        with patch.object(tier3_module, "time") as fake_time:
            fake_time.monotonic.side_effect = lambda: now[0]
            # Request sent at 0; the headers arrive at 31, past the 30 s budget.
            # The clock moves while the client waits for them, so a budget that
            # starts after the request is sent would start at 31 and not expire.
            findings = _run(FakeClient(stream, on_stream=lambda: now.__setitem__(0, 31.0)))

        assert [f.code for f in findings] == ["OOPS_UNAVAILABLE"]
        assert stream.bytes_yielded == 0
        assert stream.closed is True

    def test_a_compressed_response_is_refused_without_expanding_it(self):
        """The request asks for ``identity``. A server that compresses anyway is
        refused with a finding that names the encoding, before the body is read,
        so a small compressed body cannot expand past the cap in memory."""
        seen: dict[str, str] = {}
        produced = {"chunks": 0}
        compressed = gzip.compress(b"<" + b"x" * (MAX_OOPS_RESPONSE_BYTES * 4))
        assert len(compressed) < MAX_OOPS_RESPONSE_BYTES

        def body():
            produced["chunks"] += 1
            yield compressed

        def handler(request: httpx.Request) -> httpx.Response:
            seen["accept-encoding"] = request.headers.get("accept-encoding", "")
            return httpx.Response(200, headers={"Content-Encoding": "gzip"}, content=body())

        real_client = httpx.Client

        def client_factory(**kwargs):
            return real_client(transport=httpx.MockTransport(handler), **kwargs)

        with patch.object(httpx, "Client", client_factory):
            findings = OoPSValidator().validate(_graph_with_one_class())

        assert seen["accept-encoding"] == "identity"
        assert [f.code for f in findings] == ["OOPS_ERROR"]
        assert "gzip-encoded" in findings[0].message
        assert produced["chunks"] == 0

    @pytest.mark.parametrize(
        ("content_type", "prefix"),
        [
            # An unknown charset used to parse, because httpx falls back to UTF-8.
            ("application/json; charset=utf8mb4", b""),
            # resp.json() parsed a JSON body that starts with a UTF-8 byte order mark.
            ("application/json", b"\xef\xbb\xbf"),
            ("application/json; charset=utf-8", b"\xef\xbb\xbf"),
        ],
    )
    def test_a_reply_that_parsed_before_streaming_still_parses(self, content_type, prefix):
        """The capped read decodes the way ``resp.text`` and ``resp.json()`` did."""
        body = prefix + json.dumps(
            {"pitfalls": {"P04": [{"info": {"importance": "IMPORTANT", "title": "T"}, "resources": []}]}}
        ).encode("utf-8")

        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, headers={"Content-Type": content_type}, content=iter([body]))

        real_client = httpx.Client

        def client_factory(**kwargs):
            return real_client(transport=httpx.MockTransport(handler), **kwargs)

        with patch.object(httpx, "Client", client_factory):
            findings = OoPSValidator().validate(_graph_with_one_class())

        assert [f.code for f in findings] == ["OOPS_P04"]

    def test_a_real_streamed_oversized_body_is_abandoned(self):
        """Through a real ``httpx.Client`` with only the socket replaced: the
        streamed body stops being produced once the cap is passed."""
        chunk = b"x" * (256 * 1024)
        produced = {"chunks": 0}
        total_chunks = MAX_OOPS_RESPONSE_BYTES // len(chunk) + 8

        def body():
            yield b"<"
            for _ in range(total_chunks):
                produced["chunks"] += 1
                yield chunk

        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, content=body())

        real_client = httpx.Client

        def client_factory(**kwargs):
            return real_client(transport=httpx.MockTransport(handler), **kwargs)

        with patch.object(httpx, "Client", client_factory):
            findings = OoPSValidator().validate(_graph_with_one_class())

        assert [f.code for f in findings] == ["OOPS_RESPONSE_TOO_LARGE"]
        assert produced["chunks"] < total_chunks


class TestOoPSTimeout:
    @staticmethod
    def _client_timeout(monkeypatch, value: str | None) -> float:
        """Run one scan with ``OOPS_TIMEOUT_SECONDS`` set to ``value``; return the client timeout."""
        if value is None:
            monkeypatch.delenv("OOPS_TIMEOUT_SECONDS", raising=False)
        else:
            monkeypatch.setenv("OOPS_TIMEOUT_SECONDS", value)
        with patch.object(httpx, "Client", return_value=FakeClient()) as client_cls:
            findings = OoPSValidator().validate(_graph_with_one_class())
        assert findings == []
        return client_cls.call_args.kwargs["timeout"]

    @pytest.mark.parametrize("value", [None, "", "   "])
    def test_unset_timeout_uses_the_default(self, monkeypatch, value):
        assert self._client_timeout(monkeypatch, value) == DEFAULT_OOPS_TIMEOUT_SECONDS == 120.0

    @pytest.mark.parametrize(("value", "expected"), [("45", 45.0), (" 7.5 ", 7.5), ("1", 1.0), ("300", 300.0)])
    def test_configured_timeout_is_used(self, monkeypatch, value, expected):
        assert self._client_timeout(monkeypatch, value) == expected

    @pytest.mark.parametrize("value", ["abc", "0", "-5", "0.5", "301", "nan", "inf", "-inf", "1e400"])
    def test_invalid_timeout_falls_back_to_the_default(self, monkeypatch, caplog, value):
        with caplog.at_level(logging.WARNING, logger=tier3_module.__name__):
            assert self._client_timeout(monkeypatch, value) == DEFAULT_OOPS_TIMEOUT_SECONDS
        assert any("oops_timeout_rejected" in r.getMessage() for r in caplog.records)


class TestCompetencyQuestionValidator:
    def test_no_questions_returns_empty(self):
        assert CompetencyQuestionValidator().validate(Graph()) == []

    def test_questions_flagged_as_not_evaluated(self):
        findings = CompetencyQuestionValidator().validate(
            Graph(), competency_questions=["What agreements exist?", "Who are the parties?"]
        )
        assert len(findings) == 2
        assert all(f.code == "CQ_NOT_EVALUATED" for f in findings)
        assert findings[0].details["question"] == "What agreements exist?"


class TestOoPSOptIn:
    @pytest.mark.parametrize("value", [None, "", "   "])
    def test_no_endpoint_makes_no_request(self, monkeypatch, value):
        if value is None:
            monkeypatch.delenv("OOPS_ENDPOINT", raising=False)
        else:
            monkeypatch.setenv("OOPS_ENDPOINT", value)
        with patch.object(httpx, "Client") as client_cls:
            findings = OoPSValidator().validate(_graph_with_one_class())
        client_cls.assert_not_called()
        assert [f.code for f in findings] == ["OOPS_NOT_CONFIGURED"]
        assert findings[0].severity == Severity.info
        assert "OOPS_ENDPOINT" in findings[0].message

    def test_configured_endpoint_is_read_at_call_time(self, monkeypatch):
        monkeypatch.setenv("OOPS_ENDPOINT", "https://self-hosted.example.test/oops/rest")
        client = FakeClient(xml_stream("<OOPSResponse></OOPSResponse>"))
        findings = _run(client)
        assert [(call["method"], call["url"]) for call in client.calls] == [
            ("POST", "https://self-hosted.example.test/oops/rest")
        ]
        assert findings == []

    def test_validate_router_default_tiers_send_nothing_without_endpoint(self, monkeypatch):
        """The standalone validate router's Tier-3 list (shared with proposal validation) stays local."""
        monkeypatch.delenv("OOPS_ENDPOINT", raising=False)
        tier3 = _VALIDATORS[ValidationTier.tier3_review]
        assert any(isinstance(v, OoPSValidator) for v in tier3)
        findings = []
        with patch.object(httpx, "Client") as client_cls:
            for v in tier3:
                findings.extend(v.validate(_graph_with_one_class(), competency_questions=["Q?"]))
        client_cls.assert_not_called()
        codes = [f.code for f in findings]
        assert codes.count("OOPS_NOT_CONFIGURED") == 1
        # The other Tier-3 validators still ran.
        assert any(f.validator != "oops" for f in findings)
