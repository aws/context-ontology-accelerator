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


def _names_read_local_file(func: ast.expr) -> bool:
    """``read_local_file(...)`` or ``<module>.read_local_file(...)``."""
    return getattr(func, "id", None) == "read_local_file" or getattr(func, "attr", None) == "read_local_file"


def _limits_types(call: ast.Call) -> bool:
    """The call passes ``extensions``, and not as a literal ``None``."""
    given = next((kw.value for kw in call.keywords if kw.arg == "extensions"), None)
    return given is not None and not (isinstance(given, ast.Constant) and given.value is None)


def _read_calls(root: Path) -> list[tuple[str, int, bool]]:
    return [
        (path.relative_to(root).as_posix(), node.lineno, _limits_types(node))
        for path in root.rglob("*.py")
        if path.name != "_shared.py"
        for node in ast.walk(ast.parse(path.read_text()))
        if isinstance(node, ast.Call) and _names_read_local_file(node.func)
    ]


def test_every_read_of_a_model_supplied_path_names_its_allowed_types():
    calls = _read_calls(_TOOLS)
    assert {name for name, _, _ in calls} == {"acceptance.py", "metrics.py", "onboarding.py", "ontology.py", "rules.py"}
    assert all(limited for _, _, limited in calls), [c[:2] for c in calls if not c[2]]


def test_the_read_check_finds_attribute_calls_none_and_subpackages(tmp_path):
    (tmp_path / "sub").mkdir()
    (tmp_path / "a.py").write_text("_shared.read_local_file(p, label='x')\n")
    (tmp_path / "sub" / "b.py").write_text("read_local_file(p, label='x', extensions=None)\n")
    (tmp_path / "c.py").write_text("read_local_file(p, label='x', extensions=('.ttl',))\n")
    assert sorted(_read_calls(tmp_path)) == [("a.py", 1, False), ("c.py", 1, True), ("sub/b.py", 1, False)]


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
