# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""/fetch logs why a fetched document failed to parse, on one bounded line."""

from __future__ import annotations

import contextlib
import json
import logging
from unittest.mock import MagicMock, patch

import pytest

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
    resp.iter_bytes.return_value = [body]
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
