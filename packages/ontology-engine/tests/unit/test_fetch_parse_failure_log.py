# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""/fetch logs why a fetched document failed to parse, on one bounded line."""

from __future__ import annotations

import contextlib
import gzip
import json
import logging
import zlib
from unittest.mock import MagicMock, patch

import pytest
from fastapi import HTTPException

pytestmark = pytest.mark.unit

_FAILED = "ontology_fetch_parse_failed"
_REFUSED = "ontology_fetch_jsonld_remote_context_refused"


def _fetch(tmp_path, monkeypatch, caplog, body: bytes, content_type: str, graph_cls=None) -> list[str]:
    """Run /fetch on ``body`` and return the route's warning lines."""
    from coa_ontology.catalog.routers import ontologies

    monkeypatch.setattr(ontologies, "ONTOLOGY_STORAGE_PATH", str(tmp_path))
    graph = MagicMock()
    graph.get_ontology.return_value = {
        "format": "turtle",
        "uri": "https://example.com/o",
        "source_url": "https://example.com/o.ttl",
    }
    resp = MagicMock()
    resp.status_code = 200
    resp.headers = {"content-type": content_type}
    resp.iter_raw.return_value = [body]
    with (
        patch.object(ontologies, "_graph", return_value=graph),
        patch.object(
            ontologies,
            "_resolve_and_validate_url",
            return_value=("https://93.184.216.34:443/o.ttl", "example.com", "443"),
        ),
        patch("httpx.Client") as client_cls,
        patch("rdflib.Graph", graph_cls) if graph_cls else contextlib.nullcontext(),
    ):
        client_cls.return_value.__enter__.return_value.stream.return_value.__enter__.return_value = resp
        caplog.set_level(logging.WARNING, logger=ontologies.log.name)
        ontologies.fetch_ontology_from_source("https://example.com/o", None, namespace="nsa")

    assert graph.update_ontology.call_args[0][1]["parse_status"] == "parse_error"
    return [r.getMessage() for r in caplog.records if r.name == ontologies.log.name]


def test_a_parse_failure_is_logged_with_its_type(tmp_path, monkeypatch, caplog) -> None:
    lines = _fetch(tmp_path, monkeypatch, caplog, b"this is not turtle {{{", "text/turtle")
    failures = [line for line in lines if line.startswith(_FAILED)]
    assert len(failures) == 1
    assert "format=turtle" in failures[0]
    assert "error_type=BadSyntax" in failures[0]


def test_the_log_line_escapes_newlines_from_the_document(tmp_path, monkeypatch, caplog) -> None:
    graph_cls = MagicMock()
    graph_cls.return_value.parse.side_effect = ValueError(f"bad token\n{_FAILED}: forged")
    lines = _fetch(tmp_path, monkeypatch, caplog, b"{}", "text/turtle", graph_cls=graph_cls)
    failures = [line for line in lines if line.startswith(_FAILED)]
    assert len(failures) == 1
    assert "\n" not in failures[0]


def test_a_large_broken_document_is_not_logged_whole(tmp_path, monkeypatch, caplog) -> None:
    # rdflib's BadSyntax keeps the whole input, and its repr prints all of it.
    marker = "x:leaked-document-body"
    doc = ("@prefix x: <http://example.org/> .\n" + f"{marker} x:b x:c .\n" * 20_000 + "broken {{{").encode()
    lines = _fetch(tmp_path, monkeypatch, caplog, doc, "text/turtle")
    failures = [line for line in lines if line.startswith(_FAILED)]
    assert len(failures) == 1
    assert len(failures[0]) < 1_000
    assert failures[0].count(marker) <= 1


def test_a_remote_jsonld_context_keeps_its_own_log_line(tmp_path, monkeypatch, caplog) -> None:
    doc = json.dumps(
        {
            "@context": "http://169.254.169.254/latest/meta-data/",
            "@graph": [{"@id": "https://example.com/o#A", "@type": "http://www.w3.org/2002/07/owl#Class"}],
        }
    ).encode()
    lines = _fetch(tmp_path, monkeypatch, caplog, doc, "application/ld+json")
    assert [line for line in lines if line.startswith(_REFUSED)]
    assert not [line for line in lines if line.startswith(_FAILED)]
    assert "169.254" not in " ".join(lines)


_TTL = b"@prefix owl: <http://www.w3.org/2002/07/owl#> .\n<https://example.com/o#A> a owl:Class .\n"


def _fetch_encoded(tmp_path, monkeypatch, raw_chunks: list[bytes], encoding: str, cap: int | None = None):
    """Run /fetch on a response sent with ``Content-Encoding: encoding``; return (result, graph, response, client)."""
    from coa_ontology.catalog.routers import ontologies

    monkeypatch.setattr(ontologies, "ONTOLOGY_STORAGE_PATH", str(tmp_path))
    if cap is not None:
        monkeypatch.setattr(ontologies, "_FETCH_MAX_RESPONSE_BYTES", cap)
    graph = MagicMock()
    graph.get_ontology.return_value = {
        "format": "turtle",
        "uri": "https://example.com/o",
        "source_url": "https://example.com/o.ttl",
    }
    resp = MagicMock()
    resp.status_code = 200
    resp.headers = {"content-type": "text/turtle", "content-encoding": encoding}
    resp.iter_raw.return_value = iter(raw_chunks)
    with (
        patch.object(ontologies, "_graph", return_value=graph),
        patch.object(
            ontologies,
            "_resolve_and_validate_url",
            return_value=("https://93.184.216.34:443/o.ttl", "example.com", "443"),
        ),
        patch("httpx.Client") as client_cls,
    ):
        client = client_cls.return_value.__enter__.return_value
        client.stream.return_value.__enter__.return_value = resp
        try:
            result = ontologies.fetch_ontology_from_source("https://example.com/o", None, namespace="nsa")
        except HTTPException as exc:
            result = exc
    return result, graph, resp, client


@pytest.mark.parametrize("encoding", ["gzip", "deflate", " GZIP"])
def test_a_compressed_ontology_is_inflated_and_parsed(tmp_path, monkeypatch, encoding) -> None:
    raw = gzip.compress(_TTL) if "gzip" in encoding.lower() else zlib.compress(_TTL)
    result, graph, _, client = _fetch_encoded(tmp_path, monkeypatch, [raw[:10], raw[10:]], encoding)
    assert not isinstance(result, HTTPException), result.detail
    assert graph.update_ontology.call_args[0][1]["parse_status"] == "ok"
    assert client.stream.call_args.kwargs["headers"]["Accept-Encoding"] == "identity"


def test_a_gzip_bomb_stops_at_the_cap(tmp_path, monkeypatch) -> None:
    raw = gzip.compress(b"\0" * 10_000_000)
    result, graph, _, _ = _fetch_encoded(tmp_path, monkeypatch, [raw], "gzip", cap=1_000)
    assert isinstance(result, HTTPException)
    assert result.status_code == 413
    graph.update_ontology.assert_not_called()


@pytest.mark.parametrize("encoding", ["br", "zstd", "gzip, br"])
def test_an_unsupported_encoding_is_refused_before_it_is_read(tmp_path, monkeypatch, encoding) -> None:
    result, _, resp, _ = _fetch_encoded(tmp_path, monkeypatch, [b"x"], encoding)
    assert isinstance(result, HTTPException)
    assert result.status_code == 502
    resp.iter_raw.assert_not_called()


def test_a_corrupt_gzip_body_is_a_502(tmp_path, monkeypatch) -> None:
    result, _, _, _ = _fetch_encoded(tmp_path, monkeypatch, [b"not gzip at all"], "gzip")
    assert isinstance(result, HTTPException)
    assert result.status_code == 502
