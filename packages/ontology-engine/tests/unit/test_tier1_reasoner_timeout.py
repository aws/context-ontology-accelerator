# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""The HermiT reasoner call is bounded and isolated per run.

A validation job holds its concurrency slot until the reasoner returns, so a
reasoner that never finishes would keep the slot until the task restarts, and
a reasoner whose input grows with every validation slows every later job.
These tests run the installed owlready2 against stand-in ``java`` scripts, so
they also fail if a new owlready2 stops passing ``_subprocess_kargs`` to its
subprocess call or changes what it hands to the JVM.
"""

from __future__ import annotations

import logging
import os
import shutil
import stat
import tempfile
import time
from pathlib import Path

import owlready2
import pytest
from coa_ontology.validation.schemas import Severity
from coa_ontology.validation.validators import tier1
from coa_ontology.validation.validators.tier1 import ConsistencyValidator
from rdflib import OWL, RDF, RDFS, Graph, URIRef

pytestmark = pytest.mark.unit


def _fake_java(directory: Path, body: str, monkeypatch: pytest.MonkeyPatch) -> None:
    """Point owlready2 at a ``java`` shell script with the given body."""
    script = directory / "java"
    script.write_text("#!/bin/sh\n" + body)
    script.chmod(script.stat().st_mode | stat.S_IXUSR)
    monkeypatch.setattr(owlready2, "JAVA_EXE", os.fspath(script))
    # The validator writes the timeout into owlready2's module state; restore it.
    monkeypatch.setattr(owlready2.reasoning, "_subprocess_kargs", dict(owlready2.reasoning._subprocess_kargs))


def _graph(name: str) -> Graph:
    g = Graph()
    g.add((URIRef(f"http://example.org/{name}#Thing"), RDF.type, OWL.Class))
    return g


def test_a_reasoner_that_never_finishes_is_stopped_and_reported(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    scratch = tmp_path / "tmp"
    scratch.mkdir()
    # Both the validator's and owlready2's temporary files land here.
    monkeypatch.setattr(tempfile, "tempdir", os.fspath(scratch))
    _fake_java(tmp_path, "exec sleep 60\n", monkeypatch)
    monkeypatch.setenv("REASONER_TIMEOUT_SECONDS", "1")

    started = time.monotonic()
    findings = ConsistencyValidator().validate(_graph("timeout-test"))
    elapsed = time.monotonic() - started

    assert elapsed < 30, f"the reasoner call was not stopped (took {elapsed:.1f}s)"
    assert len(findings) == 1
    finding = findings[0]
    assert finding.code == "REASONER_ERROR"
    assert finding.severity == Severity.error
    assert finding.details == {"timeout_seconds": 1}
    assert "did not finish within 1 seconds" in finding.message
    # owlready2 keeps its copy of the input after a failed run; the validator removes it.
    assert list(scratch.iterdir()) == []


@pytest.mark.parametrize("value", [None, "", "   "])
def test_unset_reasoner_timeout_uses_the_default(monkeypatch: pytest.MonkeyPatch, value: str | None) -> None:
    if value is None:
        monkeypatch.delenv("REASONER_TIMEOUT_SECONDS", raising=False)
    else:
        monkeypatch.setenv("REASONER_TIMEOUT_SECONDS", value)
    assert tier1._reasoner_timeout_seconds() == tier1.DEFAULT_REASONER_TIMEOUT_SECONDS == 300


@pytest.mark.parametrize(("value", "expected"), [("1", 1), ("2", 2), ("600", 600), (" 900 ", 900), ("3600", 3600)])
def test_configured_reasoner_timeout_is_used(monkeypatch: pytest.MonkeyPatch, value: str, expected: int) -> None:
    monkeypatch.setenv("REASONER_TIMEOUT_SECONDS", value)
    assert tier1._reasoner_timeout_seconds() == expected


@pytest.mark.parametrize("value", ["abc", "1.5", "-5", "nan", "inf"])
def test_malformed_reasoner_timeout_falls_back_to_the_default(monkeypatch: pytest.MonkeyPatch, value: str) -> None:
    monkeypatch.setenv("REASONER_TIMEOUT_SECONDS", value)
    assert tier1._reasoner_timeout_seconds() == 300


@pytest.mark.parametrize("value", ["0", "3601"])
def test_out_of_range_reasoner_timeout_falls_back_to_the_default(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, value: str
) -> None:
    monkeypatch.setenv("REASONER_TIMEOUT_SECONDS", value)
    with caplog.at_level(logging.WARNING, logger=tier1.__name__):
        assert tier1._reasoner_timeout_seconds() == 300
    assert any("reasoner_timeout_rejected" in r.getMessage() for r in caplog.records)


def test_each_run_gives_the_reasoner_only_its_own_ontology(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Earlier validations, from any namespace, must not reach a later run's input."""
    captured = tmp_path / "captured"
    captured.mkdir()
    # Copy the file:// input argument aside, print nothing, exit 0.
    _fake_java(tmp_path, f'for a; do last="$a"; done\ncp "${{last#file://}}" "{captured}/$$.nt"\n', monkeypatch)

    inputs = []
    for name in ("tenant-a", "tenant-b", "tenant-c"):
        ConsistencyValidator().validate(_graph(name))
        (latest,) = [p for p in captured.iterdir() if p.read_text() not in inputs]
        inputs.append(latest.read_text())

    for name, text in zip(("tenant-a", "tenant-b", "tenant-c"), inputs, strict=True):
        others = {"tenant-a", "tenant-b", "tenant-c"} - {name}
        assert f"http://example.org/{name}#Thing" in text
        assert not any(f"http://example.org/{other}#" in text for other in others), (name, text)


@pytest.mark.skipif(shutil.which("java") is None, reason="needs a Java runtime for the real HermiT")
def test_an_inconsistent_ontology_does_not_fail_later_runs(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """With a shared world, one inconsistent ontology made every later run fail."""
    # owlready2 leaves its input copy behind after a failed run; keep it out of /tmp.
    monkeypatch.setattr(tempfile, "tempdir", os.fspath(tmp_path))
    ns = "http://example.org/inconsistent#"
    bad = Graph()
    a, b, i = URIRef(ns + "A"), URIRef(ns + "B"), URIRef(ns + "i")
    bad.add((a, RDF.type, OWL.Class))
    bad.add((b, RDF.type, OWL.Class))
    bad.add((a, OWL.disjointWith, b))
    bad.add((i, RDF.type, OWL.NamedIndividual))
    bad.add((i, RDF.type, a))
    bad.add((i, RDF.type, b))

    assert [f.code for f in ConsistencyValidator().validate(bad)] == ["REASONER_ERROR"]
    assert [f.code for f in ConsistencyValidator().validate(_graph("after-inconsistent"))] == ["CONSISTENT"]


@pytest.mark.skipif(shutil.which("java") is None, reason="needs a Java runtime for the real HermiT")
def test_an_unsatisfiable_class_is_reported_with_its_iri(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The IRIs are read while the run's world is open; ``World.close()`` drops its entities."""
    monkeypatch.setattr(tempfile, "tempdir", os.fspath(tmp_path))
    ns = "http://example.org/unsatisfiable#"
    g = Graph()
    a, b, c = URIRef(ns + "A"), URIRef(ns + "B"), URIRef(ns + "C")
    for cls in (a, b, c):
        g.add((cls, RDF.type, OWL.Class))
    g.add((a, OWL.disjointWith, b))
    g.add((c, RDFS.subClassOf, a))
    g.add((c, RDFS.subClassOf, b))

    findings = ConsistencyValidator().validate(g)

    assert {f.code for f in findings} == {"UNSATISFIABLE_CLASS"}
    assert str(c) in {f.subject for f in findings}
