# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Deadline-controlled local execution behind a trusted operation seam."""

from __future__ import annotations

import multiprocessing
import re
from collections.abc import Callable, Iterable, Mapping
from decimal import InvalidOperation, localcontext
from multiprocessing.connection import Connection
from multiprocessing.process import BaseProcess
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Literal

import rdflib
from pydantic import ValidationError
from rdflib import BNode, Dataset, URIRef, Variable
from rdflib import Literal as RdfLiteral
from rdflib.namespace import RDF, XSD
from rdflib.term import Identifier

from coa_metric_graph import local_numeric
from coa_metric_graph.admission import load_catalog
from coa_metric_graph.compiler import compile_request
from coa_metric_graph.guard import NUMERIC_DATATYPES
from coa_metric_graph.measure_models import MalformedResult, PendingDecision, ResultTooLarge
from coa_metric_graph.models import AdmissionError, Compiled, QueryCell, QueryRows, Success
from coa_metric_graph.query_firewall import check_final_query
from coa_metric_graph.sparql_parsing import PARSE_LOCK, prepared_query

local_numeric.install()  # the local engine promotes mixed numeric types as SPARQL 1.1 (and Neptune) does

QueryOperation = Callable[[str, str], QueryRows]
MAX_RESULT_BYTES = 4 * 1024 * 1024
ILL_FORMED_DATATYPE = "urn:coa-sparql-prototype:ill-formed:"
DECIMAL_LEXICAL = r"[+-]?([0-9]+(\.[0-9]*)?|\.[0-9]+)"
LEXICAL_SPACES = {
    "decimal": re.compile(DECIMAL_LEXICAL, re.ASCII),
    "double": re.compile(rf"{DECIMAL_LEXICAL}([eE][+-]?[0-9]+)?|[+-]?INF|NaN", re.ASCII),
    "float": re.compile(rf"{DECIMAL_LEXICAL}([eE][+-]?[0-9]+)?|[+-]?INF|NaN", re.ASCII),
}
INTEGER_LEXICAL = re.compile(r"[+-]?[0-9]+", re.ASCII)
INTEGER_RANGES: dict[str, tuple[int | None, int | None]] = {
    "integer": (None, None),
    "long": (-(2**63), 2**63 - 1),
    "int": (-(2**31), 2**31 - 1),
    "short": (-(2**15), 2**15 - 1),
    "byte": (-128, 127),
    "nonNegativeInteger": (0, None),
    "nonPositiveInteger": (None, 0),
    "negativeInteger": (None, -1),
    "positiveInteger": (1, None),
    "unsignedLong": (0, 2**64 - 1),
    "unsignedInt": (0, 2**32 - 1),
    "unsignedShort": (0, 65535),
    "unsignedByte": (0, 255),
}
CHILD_REFUSAL_STAGES = {
    "invalid_dataset": "configuration",
    "invalid_member": "execution",
    "resource_limit": "execution",
}
INTEGER_DATATYPES = frozenset(  # xsd:integer and the datatypes derived from it (Neptune: empty SUM is xsd:int)
    str(XSD) + name
    for name in ("integer", "nonPositiveInteger", "negativeInteger", "long", "int", "short", "byte",
                 "nonNegativeInteger", "unsignedLong", "unsignedInt", "unsignedShort", "unsignedByte",
                 "positiveInteger")
)  # fmt: skip


def is_unicode_text(value: str) -> bool:
    """Report whether a string holds only Unicode scalar values (no unpaired surrogates)."""
    try:
        value.encode("utf-8")
    except UnicodeEncodeError:
        return False
    return True


def dataset_iris_are_unicode(dataset_path: str) -> bool:
    """Report whether every subject, predicate, object and graph-name IRI in a local TriG dataset is valid Unicode."""
    dataset = Dataset()
    try:
        with Path(dataset_path).open("rb") as handle:
            dataset.parse(data=handle.read(), format="trig")
        return all(is_unicode_text(term) for quad in dataset.quads() for term in quad if isinstance(term, URIRef))
    finally:
        dataset.close()


def literal_datatype(value: RdfLiteral) -> URIRef:
    """The RDF 1.1 datatype of a literal: simple literals are xsd:string, tagged ones rdf:langString."""
    if value.language is not None:
        return RDF.langString
    return value.datatype or XSD.string


def query_cell(value: Identifier | None) -> QueryCell:
    """Preserve RDF term identity rather than treating every lexical form as an IRI; record an unbound cell."""
    if value is None:
        return QueryCell(kind="unbound")
    if isinstance(value, RdfLiteral):
        return QueryCell(kind="literal", value=str(value), datatype=str(literal_datatype(value)))
    kind: Literal["iri", "blank", "literal"] = (
        "iri" if isinstance(value, URIRef) else "blank" if isinstance(value, BNode) else "literal"
    )
    return QueryCell(kind=kind, value=str(value))


def bounded_rows(
    columns: tuple[str, ...], bindings: Iterable[Mapping[Variable, Identifier]]
) -> tuple[tuple[QueryCell, ...], ...]:
    """Convert every solution by column, an all-unbound one too, stopping at the result byte bound."""
    converted, budget = [], MAX_RESULT_BYTES
    for binding in bindings:
        cells = tuple(query_cell(binding.get(Variable(name))) for name in columns)
        budget -= sum(len(cell.value.encode("utf-8", "surrogatepass")) for cell in cells)
        if budget < 0:
            raise ResultTooLarge("Query result exceeds 4 MiB")
        converted.append(cells)
    return tuple(converted)


def real_query_operation(dataset_path: str, query: str) -> QueryRows:
    """Read a local TriG dataset and evaluate a previously guarded SELECT."""
    dataset = load_trig(dataset_path)
    try:
        prepared = prepared_query(query, dict(dataset.namespaces()))
        with localcontext() as context:
            context.traps[InvalidOperation] = False  # NaN compares false, as SPARQL 1.1 requires, instead of raising
            result = dataset.query(prepared)
            columns = tuple(str(variable) for variable in (result.vars or ()))
            rows = bounded_rows(columns, result.bindings)
        return QueryRows(columns=columns, rows=rows)
    finally:
        dataset.close()


def load_trig(dataset_path: str) -> Dataset:
    """A local TriG snapshot as a dataset, with the source's lexical forms kept for the XSD check.

    RDFLib normalizes literals through one process-wide flag, read whenever a literal is built. The flag is turned off
    only under the parse lock, so no SPARQL parse can see it off. An evaluation runs outside the lock, though, and one
    that builds a literal from a lexical string while another thread loads a snapshot sees it off: STRDT("01",
    xsd:integer) or an xsd cast from a string then keeps "01" instead of "1". The guarded queries are not expected to
    build literals that way; the residual is the lexical form of such a literal, during a local snapshot load only.
    """
    dataset = Dataset()
    with PARSE_LOCK:
        normalize, rdflib.NORMALIZE_LITERALS = rdflib.NORMALIZE_LITERALS, False
        try:
            with Path(dataset_path).open("rb") as handle:
                dataset.parse(data=handle.read(), format="trig")
        finally:
            rdflib.NORMALIZE_LITERALS = normalize
    normalize_plain_literals(dataset)
    retype_ill_formed_numerics(dataset)
    return dataset


def normalize_plain_literals(dataset: Dataset) -> None:
    """Give RDF 1.1 plain strings their xsd:string datatype in RDFLib."""
    replacements = [
        (subject, predicate, target, graph)
        for subject, predicate, target, graph in dataset.quads()
        if isinstance(target, RdfLiteral) and target.datatype is None and target.language is None
    ]
    for subject, predicate, target, graph in replacements:
        context = dataset.graph(graph)
        context.remove((subject, predicate, target))
        context.add((subject, predicate, RdfLiteral(str(target), datatype=XSD.string)))


def source_snapshot(dataset_path: str, directory: Path) -> Path:
    """Copy the trusted source once into task-owned read-only storage, so the check and the query see the same bytes."""
    snapshot = directory / "source.trig"
    snapshot.write_bytes(Path(dataset_path).read_bytes())
    snapshot.chmod(0o400)
    return snapshot


def in_lexical_space(literal: RdfLiteral) -> bool:
    """Whether a numeric literal's lexical form is in its XSD 1.1 lexical space and value range."""
    name, text = str(literal.datatype).removeprefix(str(XSD)), str(literal)
    if name in LEXICAL_SPACES:
        return LEXICAL_SPACES[name].fullmatch(text) is not None
    if INTEGER_LEXICAL.fullmatch(text) is None:
        return False
    low, high = INTEGER_RANGES[name]
    try:
        value = int(text)
    except ValueError:  # past Python's int-string limit: only a one-sided bound can be checked, by sign
        negative = text.startswith("-")
        return (low is None or high is None) and (low is None or not negative) and (high is None or negative)
    return (low is None or value >= low) and (high is None or value <= high)


def retype_ill_formed_numerics(dataset: Dataset) -> None:
    """Retype a numeric literal with an invalid lexical form as non-numeric, so isNumeric is false (SPARQL 1.1)."""
    replacements = [
        (subject, predicate, target, graph)
        for subject, predicate, target, graph in dataset.quads()
        if isinstance(target, RdfLiteral) and target.datatype in NUMERIC_DATATYPES and not in_lexical_space(target)
    ]
    for subject, predicate, target, graph in replacements:
        context = dataset.graph(graph)
        context.remove((subject, predicate, target))
        context.add(
            (subject, predicate, RdfLiteral(str(target), datatype=URIRef(ILL_FORMED_DATATYPE + str(target.datatype))))
        )


def child_operation(operation: QueryOperation, compiled: Compiled, output: Path, connection: Connection) -> None:
    """Check one source snapshot, query that snapshot, then write a complete result before a small notification."""
    try:
        snapshot = str(source_snapshot(compiled.source.dataset_path, output.parent))
        if not dataset_iris_are_unicode(snapshot):
            connection.send(("invalid_dataset", "The trusted dataset has an IRI that is not a valid Unicode string"))
            return
        result = operation(snapshot, compiled.query)
        if not isinstance(result, QueryRows):
            raise TypeError("Trusted query operation must return QueryRows")
        if not all(is_unicode_text(text) for text in (*result.columns, *(c.value for row in result.rows for c in row))):
            connection.send(("invalid_member", "A result cell is not a valid Unicode string"))
            return
        encoded = result.model_dump_json().encode("utf-8")
        if len(encoded) > MAX_RESULT_BYTES:
            connection.send(("resource_limit", "Query result exceeds 4 MiB"))
        else:
            output.write_bytes(encoded)
            connection.send(("ok", ""))
    except ResultTooLarge:
        connection.send(("resource_limit", "Query result exceeds 4 MiB"))
    except Exception as error:
        connection.send(("error", type(error).__name__))
    finally:
        connection.close()


def deadline_rows(compiled: Compiled, operation: QueryOperation) -> QueryRows:
    """Run one execution behind the shared firewall in a child, terminated when its deadline expires.

    An engine failure is a typed engine_error; a result that breaks the result model is malformed.
    """
    check_final_query(compiled.query, compiled.source)
    if "fork" not in multiprocessing.get_all_start_methods():
        raise RuntimeError("This prototype requires a platform with multiprocessing fork")
    context = multiprocessing.get_context("fork")
    receiver, sender = context.Pipe(duplex=False)
    with TemporaryDirectory(prefix="coa-sparql-") as directory:
        output = Path(directory) / "result.json"
        process = context.Process(target=child_operation, args=(operation, compiled, output, sender))
        process.start()
        sender.close()
        try:
            if not receiver.poll(compiled.source.timeout_seconds):
                raise AdmissionError("execution", "timeout", "The configured execution deadline expired")
            try:
                status, message = receiver.recv()
            except EOFError:
                raise PendingDecision("execution", "PD-B6", "The query engine exited without a result") from None
            if status in CHILD_REFUSAL_STAGES:
                raise AdmissionError(CHILD_REFUSAL_STAGES[status], status, message)
            if status != "ok":
                raise PendingDecision("execution", "PD-B6", f"The query operation failed ({message})")
            try:
                return QueryRows.model_validate_json(output.read_bytes())
            except ValidationError:
                raise MalformedResult("The engine result does not match the result model") from None
        finally:
            receiver.close()
            reap_child(process)


def reap_child(process: BaseProcess) -> None:
    """Bound owned-worker termination, escalate to kill, and confirm reaping."""
    if process.is_alive():
        process.terminate()
    process.join(timeout=0.1)
    if process.is_alive():
        process.kill()
        process.join(timeout=0.5)
    if process.is_alive():
        raise RuntimeError("Owned query worker could not be reaped after kill")
    process.close()


def invalid_member() -> AdmissionError:
    """Refuse a cohort with a non-IRI member identically in the members and count reads."""
    return AdmissionError("execution", "invalid_member", "A result member is not an RDF IRI")


def member_result(compiled: Compiled, rows: QueryRows) -> Success:
    """Return complete distinct members; any RDF IRI term is a member (IRI syntax checks are for caller values)."""
    if rows.columns != ("member",) or any(len(row) != 1 or row[0].kind == "unbound" for row in rows.rows):
        raise MalformedResult("The member result does not have one bound member column")
    members: set[str] = set()
    for row in rows.rows:
        if row[0].kind != "iri":
            raise invalid_member()
        members.add(row[0].value)
    if len(members) > compiled.source.max_rows:
        raise AdmissionError("execution", "row_limit", "Complete member output exceeds max_rows")
    return Success(read="members", source_id=compiled.source_id, query=compiled.query, members=tuple(sorted(members)))


def nonnegative_integer(cell: QueryCell) -> int:
    """Read one aggregate cell as an ASCII nonnegative integer literal, of an integer datatype if one is recorded."""
    if cell.kind != "literal" or (cell.datatype is not None and cell.datatype not in INTEGER_DATATYPES):
        raise MalformedResult("A count cell is not an xsd:integer literal")
    if not cell.value.isascii() or not cell.value.isdecimal():
        raise MalformedResult("A count cell is not a nonnegative integer")
    return int(cell.value)


def count_result(compiled: Compiled, rows: QueryRows) -> Success:
    """Validate the full distinct-member count and refuse any qualifying non-IRI member."""
    if rows.columns != ("count", "invalid") or len(rows.rows) != 1 or len(rows.rows[0]) != 2:
        raise MalformedResult("The count result is not one row of count and invalid")
    count, invalid = (nonnegative_integer(cell) for cell in rows.rows[0])
    if invalid:
        raise invalid_member()
    return Success(read="count", source_id=compiled.source_id, query=compiled.query, count=count)


def one_entity(metrics_path: str | Path, request: object) -> None:
    """The conditions' declared entities are one; this API names no read entity to compare one against."""
    conditions = request.get("conditions") if isinstance(request, dict) else None
    items = conditions if isinstance(conditions, list) else []
    named = {item.get("metric") for item in items if isinstance(item, dict)}
    entities = {metric.entity for metric in load_catalog(metrics_path).metrics if metric.name in named} - {None}
    if len(entities) > 1:
        raise AdmissionError("composition", "incompatible_member", "Conditions declare different entities")


def execute(
    metrics_path: str | Path,
    sources_path: str | Path,
    request: object,
    *,
    operation: QueryOperation | None = None,
) -> dict[str, object]:
    """Return typed refusals or complete results; unexpected failures propagate."""
    try:
        compiled = compile_request(metrics_path, sources_path, request)
        one_entity(metrics_path, request)
        rows = deadline_rows(compiled, operation or real_query_operation)
        result = member_result(compiled, rows) if compiled.read == "members" else count_result(compiled, rows)
        return result.model_dump(mode="json", exclude_none=True)
    except AdmissionError as error:
        return error.payload.model_dump(mode="json")
