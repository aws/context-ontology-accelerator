# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""The ontology engine's structured 409 bodies match the error shapes of the Smithy model.

FastAPI answers an ``HTTPException`` with ``{"detail": <detail>}`` and the API proxy passes the body
through, so a refusal whose detail is an object reaches the client as ``{"detail": {...}}``. Two flows
read its fields: a deploy refused for governed metrics lists them in ``detail.breakingMetrics``, and
an Ontology designer refusal says what happened in ``detail.code``, with ``revision``, ``failures``
and the other fields of that code. The model describes these bodies as
``BreakingMetricsConflictError`` and ``StudioConflictError``.

The checks read the generated ``ControlPlaneService.openapi.json`` as a client generated from it
would. Its conversion keeps one response per status code, the error an operation lists last, so an
operation that also lists ``ConflictError`` for its plain refusals must list the structured shape
after it. The codes and fields of the designer's 409s are read from the engine, so a new one fails
here until the model has it.
"""

from __future__ import annotations

import ast
import importlib
import json
import pkgutil
from functools import cache
from pathlib import Path
from typing import Any
from unittest.mock import patch

import coa_ontology.studio
import pytest
from coa_ontology import proposals
from coa_ontology.studio import changes, changesets, chat_store, rebase
from coa_ontology.studio import draft as store
from coa_ontology.studio import router as studio_router
from coa_ontology.versions import deploy
from coa_ontology.versions import router as versions_router
from fastapi import FastAPI
from fastapi.testclient import TestClient

pytestmark = pytest.mark.unit

_OPENAPI = Path(__file__).resolve().parents[4] / "smithy-generated/openapi/openapi/ControlPlaneService.openapi.json"
_ENGINE_SRC = Path(store.__file__).resolve().parents[1]

NS = "11111111-2222-3333-4444-555555555555"
PROPOSAL = "0f1e2d3c-4b5a-4968-8776-655443322110"

# Operations whose 409s include designer refusals, alone or next to plain ones.
_DESIGNER_409_OPERATIONS = [
    "OpenStudioDraft",
    "ApplyStudioChanges",
    "UndoStudioChange",
    "RedoStudioChange",
    "RebaseStudioDraft",
    "SendStudioMessage",
    "ApplyStudioChangeSet",
    "DiscardStudioChangeSet",
    "RunStudioQuery",
    "PutStudioQuestion",
    "CheckStudioQuestion",
    "SuggestStudioQuestions",
    "AcceptProposal",
    "RepairProposalDatatypes",
    "UpdateProposal",
    "GetProposalUploadUrls",
]

# Designer 409 codes that never reach an HTTP response, and why.
_NOT_SENT = {
    "QuestionChanged": "raised while an assistant turn records a verdict; the turn's tool hands it to the assistant",
}

# One refusal for each set of fields a designer 409 carries, built as the engine builds it.
_DESIGNER_REFUSALS = [
    store.DraftConflict(7),
    store.RebaseRequired(None, 2),
    rebase.RebaseFailed(
        "1 change(s) do not apply to v2; skip them to update to the latest version",
        failures=[
            {"opId": "3:0", "op": {"op": "delete_class", "iri": "http://example.com/o#A"}, "error": "no such class"}
        ],
        revision=5,
    ),
    store.NotEditable("The proposal is accepted; its draft can no longer change", status="accepted"),
    changes.InvalidChange("Change 1: no such class", opIndex=0),
    changesets.ChangeSetNotPending("This change set was already applied", status="applied"),
    changesets.ChangeSetStale("The draft changed after the assistant proposed this change set", opIndex=1, revision=4),
    chat_store.TurnInProgress("The assistant is still working on the previous message", turnId="t-1"),
    changes.NothingToUndo("There is no change to undo"),
]


@cache
def _spec() -> dict[str, Any]:
    if not _OPENAPI.is_file():
        pytest.skip(f"{_OPENAPI} not found; it is generated, not committed. Run `make generate`.")
    return json.loads(_OPENAPI.read_text())


def _resolved(schema: dict[str, Any]) -> dict[str, Any]:
    while "$ref" in schema:
        schema = _spec()["components"]["schemas"][schema["$ref"].rsplit("/", 1)[1]]
    return schema


def _response_409(operation_id: str) -> dict[str, Any]:
    for item in _spec()["paths"].values():
        for op in item.values():
            if isinstance(op, dict) and op.get("operationId") == operation_id:
                response = op["responses"].get("409")
                assert response, f"{operation_id} has no 409 response"
                return _resolved(response["content"]["application/json"]["schema"])
    raise AssertionError(f"{operation_id} is not in the spec")


def _problems(schema: dict[str, Any], value: Any, where: str = "body") -> list[str]:
    """Where ``value`` departs from ``schema``: a required member missing, one the model lacks, a wrong type.

    Covers what the Smithy conversion emits: ``$ref``, objects, maps (``additionalProperties``),
    arrays, strings and enums, numbers, booleans, and a document as a schema with no ``type``. A null
    member counts as absent, as restJson1 reads it.
    """
    schema = _resolved(schema)
    kind = schema.get("type")
    if kind == "object":
        if not isinstance(value, dict):
            return [f"{where} is not an object"]
        properties = schema.get("properties", {})
        found = [f"{where}.{name} is missing" for name in schema.get("required", []) if value.get(name) is None]
        for name, member in value.items():
            if member is None:
                continue
            if name in properties:
                found += _problems(properties[name], member, f"{where}.{name}")
            elif "additionalProperties" in schema:
                found += _problems(schema["additionalProperties"], member, f"{where}.{name}")
            else:
                found.append(f"{where}.{name} is not in the model")
        return found
    if kind == "array":
        if not isinstance(value, list):
            return [f"{where} is not an array"]
        return [p for i, item in enumerate(value) for p in _problems(schema["items"], item, f"{where}[{i}]")]
    expected = {"string": str, "integer": int, "number": (int, float), "boolean": bool}.get(kind)
    if expected is not None and (not isinstance(value, expected) or (kind != "boolean" and isinstance(value, bool))):
        return [f"{where} is not a {kind}"]
    if "enum" in schema and value not in schema["enum"]:
        return [f"{where} {value!r} is not one of {schema['enum']}"]
    return []


def _deploy_refusal(error: Exception) -> dict[str, Any]:
    """The body ``POST /ontology/versions/2/deploy`` answers when starting the deployment raises ``error``."""
    app = FastAPI()
    app.include_router(versions_router.router, prefix="/ontology")
    with patch.object(deploy, "start_deployment", side_effect=error):
        r = TestClient(app).post("/ontology/versions/2/deploy", params={"namespace": NS}, json={})
    assert r.status_code == 409, r.text
    return r.json()


@cache
def _designer_refusals() -> list[dict[str, Any]]:
    """The bodies a designer route answers for ``_DESIGNER_REFUSALS`` (an undo here), and ``StudioDraftOpen``."""
    app = FastAPI()
    app.include_router(studio_router.router, prefix="/ontology/proposals/{proposal_id}/studio")
    client = TestClient(app)
    bodies = []
    for error in _DESIGNER_REFUSALS:
        with patch.object(changes, "undo", side_effect=error):
            r = client.post(
                f"/ontology/proposals/{PROPOSAL}/studio/undo", params={"namespace": NS}, json={"expectedRevision": 7}
            )
        assert r.status_code == 409, r.text
        bodies.append(r.json())
    # UpdateProposal and GetProposalUploadUrls refuse a proposal open in the designer with this detail.
    return [*bodies, {"detail": proposals._STUDIO_OPEN}]


def _designer_409s() -> list[type[store.StudioError]]:
    """Every designer refusal that answers 409, with each studio module imported so all of them are found."""
    for module in pkgutil.iter_modules(coa_ontology.studio.__path__):
        importlib.import_module(f"coa_ontology.studio.{module.name}")
    found: set[type[store.StudioError]] = set()
    pending = [store.StudioError]
    while pending:
        cls = pending.pop()
        pending.extend(cls.__subclasses__())
        if cls.status == 409:
            found.add(cls)
    return sorted(found, key=lambda cls: cls.__name__)


def _name(func: ast.expr) -> str | None:
    if isinstance(func, ast.Attribute):
        return func.attr
    return func.id if isinstance(func, ast.Name) else None


def _is_super_init(call: ast.Call) -> bool:
    func = call.func
    return (
        isinstance(func, ast.Attribute)
        and func.attr == "__init__"
        and isinstance(func.value, ast.Call)
        and _name(func.value.func) == "super"
    )


def _fields_raised_with(names: set[str]) -> set[str]:
    """The keyword fields the engine raises the classes named ``names`` with.

    ``StudioError(message, **extra)`` puts ``extra`` into the ``detail``. A subclass passes its own to
    ``super().__init__`` (``DraftConflict``'s ``revision``); a raise site passes the rest
    (``RebaseFailed(..., failures=..., revision=...)``).
    """
    fields: set[str] = set()
    for path in _ENGINE_SRC.rglob("*.py"):
        for node in ast.walk(ast.parse(path.read_text())):
            if isinstance(node, ast.ClassDef) and node.name in names:
                calls = [c for c in ast.walk(node) if isinstance(c, ast.Call) and _is_super_init(c)]
            elif isinstance(node, ast.Call) and _name(node.func) in names:
                calls = [node]
            else:
                continue
            fields.update(k.arg for call in calls for k in call.keywords if k.arg)
    return fields


def test_a_deploy_refused_for_breaking_metrics_is_the_409_the_model_describes() -> None:
    metric = {"metricId": "monthly_revenue", "name": "Monthly revenue", "missingClassIri": "http://example.com/o#Order"}
    body = _deploy_refusal(deploy.BreakingMetricsError([metric]))
    assert body["detail"]["breakingMetrics"] == [metric]
    assert _problems(_response_409("DeployOntologyVersion"), body) == []


@pytest.mark.parametrize("operation_id", _DESIGNER_409_OPERATIONS)
def test_designer_refusals_are_the_409_the_model_describes(operation_id: str) -> None:
    schema = _response_409(operation_id)
    failing = {body["detail"]["code"]: found for body in _designer_refusals() if (found := _problems(schema, body))}
    assert not failing


def test_every_code_of_a_designer_409_is_a_modelled_code() -> None:
    sent = {cls.code for cls in _designer_409s()}
    assert set(_NOT_SENT) <= sent, "an entry of _NOT_SENT no longer names a designer 409"
    sent = (sent - set(_NOT_SENT)) | {proposals._STUDIO_OPEN["code"]}
    modelled = _spec()["components"]["schemas"].get("StudioConflictCode", {}).get("enum", [])
    assert sent == set(modelled)


def test_every_field_of_a_designer_409_is_a_modelled_field() -> None:
    raised = _fields_raised_with({cls.__name__ for cls in _designer_409s() if cls.code not in _NOT_SENT})
    detail = _resolved(_response_409("RebaseStudioDraft").get("properties", {}).get("detail", {}))
    assert raised == set(detail.get("properties", {})) - {"code", "message"}
