# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Every read of a model-supplied path names its allowed types, and an upload is named after the opened file."""

from __future__ import annotations

import ast
from pathlib import Path

import pytest
from coa_workflow_agents.tools import ontology
from coa_workflow_agents.tools.ontology import build_ontology_tools

from tests.unit.conftest import FakeOntologyClient

pytestmark = pytest.mark.unit

_TOOLS = Path(ontology.__file__).parent


def test_every_read_of_a_model_supplied_path_names_its_allowed_types():
    calls = [
        (path.name, node.lineno, {kw.arg for kw in node.keywords})
        for path in _TOOLS.glob("*.py")
        if path.name != "_shared.py"
        for node in ast.walk(ast.parse(path.read_text()))
        if isinstance(node, ast.Call) and getattr(node.func, "id", None) == "read_local_file"
    ]
    assert {name for name, _, _ in calls} == {"acceptance.py", "metrics.py", "onboarding.py", "ontology.py", "rules.py"}
    assert all("extensions" in kwargs for _, _, kwargs in calls), [c[:2] for c in calls if "extensions" not in c[2]]


def test_upload_ontology_names_the_upload_after_the_file_that_was_opened(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "a.ttl").write_bytes(b"@prefix ex: <http://example.org/> .")
    (tmp_path / "b.owl").write_bytes(b"<rdf:RDF/>")
    real = ontology.read_local_file
    monkeypatch.setattr(ontology, "read_local_file", lambda _path, **kw: real("b.owl", **kw))
    client = FakeOntologyClient()
    client.ingest_jobs = [{"jobId": "job1", "status": "completed"}]
    tools = build_ontology_tools(client, "ns1")  # type: ignore[arg-type]
    tool = next(t for t in tools if t.tool_name == "upload_ontology")
    tool(file_path="a.ttl", timeout_seconds=5)
    grant = client.calls[0][2]
    assert grant["filename"] == "b.owl" and grant["content_type"] == "application/rdf+xml"
    ingest = next(c for c in client.calls if c[0] == "ingest_ontology_from_s3")
    assert ingest[1][2]["format"] == "owl-xml"
