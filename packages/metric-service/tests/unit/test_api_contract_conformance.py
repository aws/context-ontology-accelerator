# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Every metric-service operation's Smithy input members are read by the handler that serves it.

Guards two drift classes between ``metric-service.smithy`` and the Lambda:

* **Declared but inert** — a member the model advertises (path label, query
  parameter or body member) that the handler never reads is silently dropped:
  the caller gets a 2xx computed without it.
* **Read but undeclared** — a parameter the handler honours that the model does
  not declare is invisible to generated clients and the published OpenAPI.

Source of truth is the generated ``ControlPlaneService.openapi.json`` (what API
Gateway and clients are told). Each operation declared in
``metric-service.smithy`` is dispatched through the real router
(``metric_api_handler.handler``) with every per-operation handler patched, so
the routing under test is the production routing. The chosen module's
``handler`` — plus every module-level helper it calls, transitively — is
AST-scanned for reads:

* ``body.get("x")`` / ``body["x"]`` — request body;
* ``query_params.get("x")`` / ``multi_value_params.get("x")`` — query string;
* ``.get("x")`` on ``pathParameters`` — path label;
* ``<GeneratedModel>.model_validate(body)`` — every field of the generated
  model counts as read from the body, and each field must then be used as
  ``request.<field>`` somewhere in the scanned code;
* ``@idempotent(...)`` on ``handler`` — ``clientToken`` is consumed by the
  idempotency layer before the handler runs.

Reading a member is necessary, not sufficient: ``test_contract_bounds.py`` checks
the bounds, and the handler tests check behaviour.
"""

from __future__ import annotations

import ast
import importlib
import inspect
import json
import re
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

import pytest
from coa_common import request_validation
from coa_metrics.api import metric_api_handler

pytestmark = pytest.mark.unit

_REPO = Path(__file__).resolve().parents[4]
_OPENAPI = _REPO / "smithy-generated" / "openapi" / "openapi" / "ControlPlaneService.openapi.json"
_SMITHY = _REPO / "models" / "src" / "main" / "smithy" / "metric-service.smithy"

_BODY_NAMES = {"body"}
_QUERY_NAMES = {"query", "query_params", "multi_value_params"}
_PATH_NAMES = {"path_params"}
_REQUEST_NAMES = {"request"}

# (operationId, member) -> why a declared member is not read. Keep empty unless a
# gap is deliberate; every entry is a member the contract promises and the
# service does not honour.
# our operations, listed here instead of changed inside the main catch-up; the clients-first change
# revisits them. Each reason says why the field is not read via request.<field> in the scanned module.
_SCHEMA_ONLY_EVALUATE = (
    "schema-only by design: EvaluateMetrics validates the body against the model, then reads the exact JSON "
    "body so numbers keep their written precision"
)
_TYPED_REFUSAL = (
    "a typed refusal, not schema-only: EvaluateMetrics answers unsupported_feature for this member "
    "(coa_common.request_validation._RESERVED_KEYS); the clients-first change decides whether to support or "
    "undeclare it"
)
_KNOWN_GAPS: dict[tuple[str, str], str] = {
    # declared, but EvaluateMetrics refuses them with a typed unsupported_feature
    # (coa_common.request_validation._RESERVED_KEYS): read, in order to refuse, but not honoured.
    ("EvaluateMetrics", "orderBy"): _TYPED_REFUSAL,
}

# (operationId, field) -> why a field of the generated model is checked by the
# model's own schema validation only and never used afterwards.
_SCHEMA_ONLY_FIELDS: dict[tuple[str, str], str] = {
    # ValidateMetric persists nothing: these members carry no rule beyond their
    # type / bounds, which model_validate already enforces (out-of-contract
    # values get a 400). They are accepted so a create payload validates as-is.
    ("ValidateMetric", "aiContext"): "schema-only: no semantic check beyond the model's bounds",
    ("ValidateMetric", "defaultTimeGrain"): "schema-only: enum checked by the model",
    ("ValidateMetric", "returnType"): "schema-only: no semantic check beyond the model's bounds",
    ("ValidateMetric", "unit"): "schema-only: no semantic check beyond the model's bounds",
    ("EvaluateMetrics", "entity"): _SCHEMA_ONLY_EVALUATE,
    ("EvaluateMetrics", "expectedMetricRevisions"): _SCHEMA_ONLY_EVALUATE,
    ("EvaluateMetrics", "filters"): _SCHEMA_ONLY_EVALUATE,
    ("EvaluateMetrics", "groupBy"): _SCHEMA_ONLY_EVALUATE,
    ("EvaluateMetrics", "limit"): _SCHEMA_ONLY_EVALUATE,
    ("EvaluateMetrics", "maxMembers"): _SCHEMA_ONLY_EVALUATE,
    ("EvaluateMetrics", "metrics"): _SCHEMA_ONLY_EVALUATE,
    ("EvaluateMetrics", "read"): _SCHEMA_ONLY_EVALUATE,
    ("EvaluateMetrics", "segmentLogic"): _SCHEMA_ONLY_EVALUATE,
    ("EvaluateMetrics", "segmentGroups"): (
        "route-judged like segmentLogic: the shared request validator reads it from the exact body; "
        "no route serves it until its compiler does"
    ),
    ("EvaluateMetrics", "segments"): _SCHEMA_ONLY_EVALUATE,
    ("EvaluateMetrics", "timeRange"): _SCHEMA_ONLY_EVALUATE,
    ("EvaluateMetrics", "timeoutMs"): _SCHEMA_ONLY_EVALUATE,
}
# CompileMetrics takes the EvaluateMetrics call (the EvaluateCall mixin) through the same handler flow, so each
# member is unread for the same reason; it has no timeoutMs, since nothing is executed.
_SCHEMA_ONLY_FIELDS |= {
    ("CompileMetrics", member): reason
    for (operation, member), reason in list(_SCHEMA_ONLY_FIELDS.items())
    if operation == "EvaluateMetrics" and member != "timeoutMs"
}
_KNOWN_GAPS |= {
    ("CompileMetrics", member): reason
    for (operation, member), reason in list(_KNOWN_GAPS.items())
    if operation == "EvaluateMetrics"
}

# (operationId, "body"|"query"|"path", key) -> why the handler reads a parameter
# the model does not declare (legacy aliases kept for existing callers).
_UNDECLARED_READS: dict[tuple[str, str, str], str] = {}

# (module, helper) -> why the scan does not follow it: the helper validates the records inside an uploaded file, not
# the request body, so its model and reads are the file format's, not the operation's input.
_FILE_RECORD_VALIDATORS: dict[tuple[str, str], str] = {
    ("coa_metrics.api.metric_records", "admit_metric"): (
        "ImportMetrics checks each parsed metric record as a CreateMetric body; the request envelope itself "
        "is read by model_transport, independently of the uploaded file"
    ),
    ("coa_metrics.api.import_osi", "contract_warnings"): (
        "ImportOsi checks each parsed metric's fragment against CreateMetric's contract to name what it would refuse; "
        "the request body itself is {content | s3Key}"
    ),
}


def _spec() -> dict[str, Any]:
    if not _OPENAPI.is_file():
        pytest.skip(
            f"{_OPENAPI} not found — it is generated, not committed. Run `make generate` "
            "to produce it (CI generates it before the unit-test jobs)."
        )
    return json.loads(_OPENAPI.read_text())


def _metric_operations() -> list[str]:
    return re.findall(r"^operation\s+(\w+)", _SMITHY.read_text(), re.MULTILINE)


def _operations(spec: dict[str, Any]) -> dict[str, tuple[str, str, dict[str, Any]]]:
    ops: dict[str, tuple[str, str, dict[str, Any]]] = {}
    for path, item in spec["paths"].items():
        for method, op in item.items():
            if isinstance(op, dict) and "operationId" in op:
                ops[op["operationId"]] = (method.upper(), path, op)
    return ops


def _declared(spec: dict[str, Any], op: dict[str, Any]) -> dict[str, set[str]]:
    params = op.get("parameters", [])
    body: set[str] = set()
    schema = op.get("requestBody", {}).get("content", {}).get("application/json", {}).get("schema", {})
    if "$ref" in schema:
        schema = spec["components"]["schemas"][schema["$ref"].rsplit("/", 1)[-1]]
    body.update(schema.get("properties", {}))
    return {
        "body": body,
        "query": {p["name"] for p in params if p.get("in") == "query"},
        "path": {p["name"] for p in params if p.get("in") == "path"},
    }


def _routed_module(method: str, path: str) -> tuple[str, str]:
    """The module and function the production router dispatches ``method path`` to.

    Our modules export more than one handler (``segment_discovery.list_handler``/``get_handler``, the
    interchange handlers), so the function name is returned with its module. A lazily loaded route names the
    function it serves (``target``); its module is loaded only when the route is served.
    """
    lazy = getattr(metric_api_handler._action_route(path, method), "target", None)
    if lazy is not None:
        return lazy
    targets = {
        name: obj
        for name, obj in vars(metric_api_handler).items()
        if name.endswith("_handler") and callable(obj) and getattr(obj, "__module__", "").startswith("coa_metrics.api")
    }
    labels = {label: "sample" for label in re.findall(r"\{(\w+)\}", path)}
    event = {"httpMethod": method, "resource": path, "pathParameters": labels}
    mocks = {name: MagicMock(return_value={"statusCode": 200}) for name in targets}
    with patch.multiple(metric_api_handler, **mocks):
        metric_api_handler.handler(event, None)
    called = [name for name, mock in mocks.items() if mock.called]
    assert len(called) == 1, f"{method} {path} dispatched to {called or 'nothing'}"
    target = targets[called[0]]
    return target.__module__, target.__name__


class _Reads:
    def __init__(self) -> None:
        self.keys: dict[str, set[str]] = {"body": set(), "query": set(), "path": set()}
        self.request_attrs: set[str] = set()
        self.models: list[str] = []
        self.idempotent = False
        self.model_modules: dict[str, str] = {}
        self.dumped_request = False


def _module_scope(module_name: str) -> tuple[dict[str, ast.FunctionDef], dict[str, str]]:
    """Top-level functions and imports, including lazy imports inside a handler."""
    tree = ast.parse(inspect.getsource(importlib.import_module(module_name)))
    funcs = {n.name: n for n in tree.body if isinstance(n, ast.FunctionDef)}
    imported = {
        alias.asname or alias.name: f"{node.module}.{alias.name}"
        for node in ast.walk(tree)
        if isinstance(node, ast.ImportFrom) and (node.module or "").startswith("coa_metrics.")
        for alias in node.names
    }
    imported.update(
        {
            alias.asname or alias.name: alias.name
            for node in ast.walk(tree)
            if isinstance(node, ast.Import)
            for alias in node.names
            if alias.name.startswith("coa_metrics.")
        }
    )
    return funcs, imported


def _call_target(
    mod: str, function: ast.expr, funcs: dict[str, ast.FunctionDef], imported: dict[str, str]
) -> tuple[str, str] | None:
    if isinstance(function, ast.Name):
        if function.id in funcs:
            return mod, function.id
        qualified = imported.get(function.id)
    elif isinstance(function, ast.Attribute) and isinstance(function.value, ast.Name):
        module = imported.get(function.value.id)
        qualified = f"{module}.{function.attr}" if module else None
    else:
        qualified = None
    if not qualified:
        return None
    module, _, name = qualified.rpartition(".")
    try:
        target = getattr(importlib.import_module(module), name)
    except (ImportError, AttributeError):
        return None
    return (target.__module__, target.__name__) if inspect.isfunction(target) else None


def _kind(node: ast.AST, bindings: dict[str, str]) -> str | None:
    if isinstance(node, ast.Name):
        return bindings.get(node.id)
    if isinstance(node, ast.Dict):
        if any(isinstance(k, ast.Constant) and k.value == "body" for k in node.keys):
            return "event"
        return next((_kind(v, bindings) for v in node.values if _kind(v, bindings)), None)
    if isinstance(node, ast.DictComp):
        return next((_kind(g.iter, bindings) for g in node.generators if _kind(g.iter, bindings)), None)
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
        if node.func.attr == "model_dump":
            return "body" if _kind(node.func.value, bindings) == "request" else None
        if node.func.attr == "get" and node.args and isinstance(node.args[0], ast.Constant):
            if _kind(node.func.value, bindings) == "event":
                return {
                    "queryStringParameters": "query",
                    "multiValueQueryStringParameters": "query",
                    "pathParameters": "path",
                }.get(node.args[0].value)
            return None  # a scalar read is consumed here; it is not another request container
        # An event-transforming helper retains the request event for the delegated handler.
        if any(_kind(arg, bindings) == "event" for arg in node.args):
            return "event"
    if isinstance(node, ast.BoolOp):
        return next((_kind(v, bindings) for v in node.values if _kind(v, bindings)), None)
    return None


def _literal_keys(node: ast.AST, constants: dict[str, set[str]]) -> set[str]:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return {node.value}
    if isinstance(node, ast.Name):
        return constants.get(node.id, set())
    if isinstance(node, (ast.Tuple, ast.List, ast.Set)):
        return set().union(*(_literal_keys(v, constants) for v in node.elts))
    return set()


def _scalar_contexts(nodes: list[ast.AST]) -> dict[ast.AST, set[str]]:
    """A scalar type-guard body reads characters or values, not request-container members."""
    narrowed: dict[ast.AST, set[str]] = {}
    for node in nodes:
        if not isinstance(node, ast.If):
            continue
        test = node.test
        if not (
            isinstance(test, ast.Call)
            and isinstance(test.func, ast.Name)
            and test.func.id == "isinstance"
            and len(test.args) == 2
            and isinstance(test.args[0], ast.Name)
            and isinstance(test.args[1], ast.Name)
            and test.args[1].id in {"str", "int", "float", "bool"}
        ):
            continue
        for statement in node.body:
            for child in ast.walk(statement):
                narrowed.setdefault(child, set()).add(test.args[0].id)
    return narrowed


def _scan(module_name: str, function: str = "handler") -> _Reads:
    scopes = {module_name: _module_scope(module_name)}
    reads = _Reads()
    defaults = {
        **dict.fromkeys(_BODY_NAMES, "body"),
        **dict.fromkeys(_QUERY_NAMES, "query"),
        **dict.fromkeys(_PATH_NAMES, "path"),
        **dict.fromkeys(_REQUEST_NAMES, "request"),
        "event": "event",
    }
    pending = [(module_name, function, defaults, {})]
    visited = set()
    while pending:
        mod, name, incoming, given = pending.pop()
        if (mod, name) in _FILE_RECORD_VALIDATORS:
            continue
        funcs, imported = scopes.setdefault(mod, _module_scope(mod))
        if name not in funcs:
            continue
        identity = (
            mod,
            name,
            tuple(sorted(incoming.items())),
            tuple(sorted((k, tuple(sorted(v))) for k, v in given.items())),
        )
        if identity in visited:
            continue
        visited.add(identity)
        bindings, constants = {**defaults, **incoming}, dict(given)
        nodes = list(ast.walk(funcs[name]))
        scalar_contexts = _scalar_contexts(nodes)
        # Propagate container aliases and literal loop/member arguments, independently of traversal order.
        for _ in range(2):
            for node in nodes:
                if isinstance(node, ast.Assign):
                    for target in node.targets:
                        if isinstance(target, ast.Name) and (kind := _kind(node.value, bindings)):
                            bindings[target.id] = defaults.get(target.id, kind)
                        if isinstance(target, ast.Name) and (keys := _literal_keys(node.value, constants)):
                            constants[target.id] = keys
                if isinstance(node, (ast.For, ast.comprehension)) and isinstance(node.target, ast.Name):
                    constants.setdefault(node.target.id, set()).update(_literal_keys(node.iter, constants))
        reads.idempotent |= any(
            isinstance(d, ast.Call) and isinstance(d.func, ast.Name) and d.func.id == "idempotent"
            for d in funcs[name].decorator_list
        )
        for node in nodes:
            scalars = scalar_contexts.get(node, set())
            node_bindings = {key: value for key, value in bindings.items() if key not in scalars}
            before = len(reads.models)
            _record(node, reads, node_bindings, constants)
            for model in reads.models[before:]:
                reads.model_modules[model] = mod
            if not isinstance(node, ast.Call) or (target := _call_target(mod, node.func, funcs, imported)) is None:
                continue
            target_mod, target_name = target
            target_funcs, _ = scopes.setdefault(target_mod, _module_scope(target_mod))
            if target_name not in target_funcs:
                continue
            parameters = target_funcs[target_name].args
            positional = [*parameters.posonlyargs, *parameters.args]
            args = {p.arg: v for p, v in zip(positional, node.args, strict=False)}
            args.update({kw.arg: kw.value for kw in node.keywords if kw.arg is not None})
            containers = {key: kind for key, value in args.items() if (kind := _kind(value, node_bindings))}
            literals = {key: keys for key, value in args.items() if (keys := _literal_keys(value, constants))}
            # Follow request containers, not decoded file objects or catalog/storage values.
            if containers or not positional:
                pending.append((target_mod, target_name, containers, literals))
    return reads


def _record(node: ast.AST, reads: _Reads, bindings: dict[str, str], constants: dict[str, set[str]]) -> None:
    target: ast.AST | None = None
    keys: set[str] = set()
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "get" and node.args:
        target, keys = node.func.value, _literal_keys(node.args[0], constants)
    elif isinstance(node, ast.Subscript):
        target, keys = node.value, _literal_keys(node.slice, constants)
    elif isinstance(node, ast.Compare) and len(node.ops) == 1 and isinstance(node.ops[0], (ast.In, ast.NotIn)):
        target, keys = node.comparators[0], _literal_keys(node.left, constants)
    if target is not None and (kind := _kind(target, bindings)) in reads.keys:
        reads.keys[kind].update(keys)
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "model_dump":
        reads.dumped_request |= _kind(node.func.value, bindings) == "request"
    if (
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == "model_validate"
        and isinstance(node.func.value, ast.Name)
        and node.func.value.id != "model"  # validate_request's own parameter; its callers name the model (below)
    ):
        reads.models.append(node.func.value.id)
    # our create_metric.validate_request(body, <GeneratedModel>) wraps model_validate for the 400 response.
    if (
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id == "validate_request"
        and len(node.args) == 2
        and isinstance(node.args[1], ast.Name)
    ):
        reads.models.append(node.args[1].id)
    if (
        isinstance(node, ast.Attribute)
        and isinstance(node.value, ast.Name)
        and bindings.get(node.value.id) == "request"
    ):
        reads.request_attrs.add(node.attr)


def _model_fields(module_name: str, class_name: str) -> dict[str, str]:
    """``alias -> python attribute`` for a generated model the module validates the body with."""
    cls = getattr(importlib.import_module(module_name), class_name)
    return {(field.alias or attr): attr for attr, field in cls.model_fields.items()}


def _effective_reads(module_name: str, reads: _Reads) -> dict[str, set[str]]:
    keys = {kind: set(values) for kind, values in reads.keys.items()}
    for class_name in reads.models:
        keys["body"].update(_model_fields(reads.model_modules.get(class_name, module_name), class_name))
    if reads.idempotent:
        keys["body"].add("clientToken")
    return keys


def _case(operation: str) -> tuple[str, dict[str, set[str]], dict[str, set[str]], _Reads]:
    spec = _spec()
    ops = _operations(spec)
    assert operation in ops, f"{operation} not found in ControlPlaneService.openapi.json"
    method, path, op = ops[operation]
    module_name, function = _routed_module(method, path)
    reads = _scan(module_name, function)
    return module_name, _declared(spec, op), _effective_reads(module_name, reads), reads


@pytest.mark.parametrize("operation", _metric_operations())
def test_every_declared_input_member_is_read(operation: str) -> None:
    module_name, declared, read, _ = _case(operation)
    missing = sorted(
        f"{kind}.{member}"
        for kind in ("body", "query", "path")
        for member in declared[kind] - read[kind]
        if (operation, member) not in _KNOWN_GAPS
    )
    assert not missing, (
        f"{operation}: members declared in metric-service.smithy but never read by "
        f"{module_name}.handler (silently dropped): {missing}"
    )


@pytest.mark.parametrize("operation", _metric_operations())
def test_handler_reads_no_undeclared_parameter(operation: str) -> None:
    module_name, declared, read, _ = _case(operation)
    extra = sorted(
        f"{kind}.{key}"
        for kind in ("body", "query", "path")
        for key in read[kind] - declared[kind]
        if (operation, kind, key) not in _UNDECLARED_READS
    )
    assert not extra, (
        f"{operation}: {module_name}.handler reads parameters metric-service.smithy does not "
        f"declare (declare them, or allowlist a legacy alias with a reason): {extra}"
    )


@pytest.mark.parametrize("operation", _metric_operations())
def test_every_validated_model_field_is_used(operation: str) -> None:
    """A field the generated model parses but the handler never touches is dropped too."""
    module_name, _, _, reads = _case(operation)
    for class_name in reads.models:
        unused = sorted(
            alias
            for alias, attr in _model_fields(reads.model_modules.get(class_name, module_name), class_name).items()
            if attr not in reads.request_attrs
            and not (
                reads.dumped_request and (alias in reads.keys["body"] or (reads.idempotent and alias == "clientToken"))
            )
            and (operation, alias) not in _SCHEMA_ONLY_FIELDS
            and (operation, alias) not in _KNOWN_GAPS  # a known gap is not honoured, so it is not used either
            # Stripped from the body by @idempotent before validation.
            and not (reads.idempotent and alias == "clientToken")
        )
        assert not unused, f"{operation}: {class_name} fields parsed but never read via request.<field>: {unused}"


def test_known_gaps_and_allowlist_are_still_needed() -> None:
    for module_name, helper in _FILE_RECORD_VALIDATORS:
        funcs, imported = _module_scope(module_name)
        assert helper in imported or helper in funcs, f"drop stale file-record validator {module_name}.{helper}"
    for operation, alias in _SCHEMA_ONLY_FIELDS:
        module_name, _, _, reads = _case(operation)
        attrs = {
            a: f for c in reads.models for a, f in _model_fields(reads.model_modules.get(c, module_name), c).items()
        }
        assert alias in attrs and attrs[alias] not in reads.request_attrs, f"drop stale entry {operation}.{alias}"
    for operation, member in _KNOWN_GAPS:
        _, _, read, _ = _case(operation)
        if _KNOWN_GAPS[(operation, member)] is _TYPED_REFUSAL:
            # A typed refusal reads the member in order to refuse it; the gap holds while it is still refused.
            assert member in request_validation._RESERVED_KEYS, (
                f"{operation}.{member} is no longer refused — drop the gap"
            )
            continue
        assert all(member not in keys for keys in read.values()), f"{operation}.{member} is now read — drop the gap"
    for operation, kind, key in _UNDECLARED_READS:
        _, declared, read, _ = _case(operation)
        assert key in read[kind] and key not in declared[kind], f"drop stale allowlist entry {operation}.{kind}.{key}"


def test_scanner_detects_reads_and_follows_helpers() -> None:
    """Negative control: reads in called helpers are seen; absent keys stay absent."""
    bulk = _scan("coa_metrics.api.bulk_delete_metrics")
    assert {"names", "filter", "deleteAll"} <= bulk.keys["body"]
    assert "phantomMember" not in bulk.keys["body"]
    create = _scan("coa_metrics.api.create_metric")
    assert create.idempotent and "CreateMetricRequestContent" in create.models
    # ontology_concepts is read inside the _validate_soft / _build_metric_definition helpers.
    assert "ontology_concepts" in create.request_attrs
    assert "namespaceId" in _scan("coa_metrics.api.get_metric").keys["path"]


def test_scanner_follows_unified_transport_without_reading_file_fields() -> None:
    imports = _scan("coa_metrics.api.import_metrics")
    assert _effective_reads("coa_metrics.api.import_metrics", imports)["body"] == {
        "documentFormat",
        "content",
        "s3Key",
        "documents",
        "loss",
        "dataSourceId",
        "replace",
        "acceptLosses",
        "dryRun",
        "clientToken",
    }
    assert imports.keys["path"] == {"namespaceId"}
    assert not imports.keys["query"]
    assert "expression" not in imports.keys["body"]  # a metric record in the file, outside the envelope
    exports = _scan("coa_metrics.api.export_metrics")
    assert exports.keys["query"] == {
        "documentFormat",
        "format",
        "as",
        "fragmentMetrics",
        "kind",
        "key",
        "name",
        "names",
        "dataSourceId",
    }
    assert exports.keys["path"] == {"namespaceId"}
    assert not exports.keys["body"]


def test_dumping_a_validated_model_does_not_hide_an_unused_field(monkeypatch: pytest.MonkeyPatch) -> None:
    reads = _Reads()
    reads.models = ["ExampleRequest"]
    reads.dumped_request = True
    reads.keys["body"] = {"used"}
    monkeypatch.setattr(
        f"{__name__}._case",
        lambda _operation: ("example.handler", {}, {}, reads),
    )
    monkeypatch.setattr(
        f"{__name__}._model_fields",
        lambda _module, _model: {"used": "used", "inert": "inert"},
    )
    with pytest.raises(AssertionError, match="inert"):
        test_every_validated_model_field_is_used("ImportMetrics")


def test_scanner_distinguishes_string_characters_from_request_members(monkeypatch: pytest.MonkeyPatch) -> None:
    function = ast.parse(
        "def handler(body):\n"
        "    if isinstance(body, str):\n"
        '        return "\\x00" in body\n'
        '    return body.get("actualMember")\n'
    ).body[0]
    monkeypatch.setattr(f"{__name__}._module_scope", lambda _module: ({"handler": function}, {}))
    assert _scan("example.handler").keys["body"] == {"actualMember"}
