# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Governed objects persisted through the metric-service Neptune store (T5).

The transport is patched onto a local pyoxigraph store, a real SPARQL 1.1 engine; nothing reaches the cloud.
"""

from __future__ import annotations

import ast
import inspect
import json
import re
import textwrap
from collections.abc import Callable, Iterator
from typing import Any
from unittest.mock import patch

import pyoxigraph
import pytest
from coa_common.governed_model import refusals
from coa_common.governed_model.calls import evaluate
from coa_common.governed_model.catalog import Catalog
from coa_common.governed_model.sources import Source
from coa_common.sql_safety import select_tier1_sql_expression
from coa_metrics import governed_store, lookups, ossie
from coa_metrics import neptune_client as neptune_client_module
from coa_metrics.api.list_metrics import handler as list_handler
from coa_metrics.neptune_client import (
    MetricDefinition,
    MetricDialect,
    MetricNeptuneClient,
    _envelope_graph,
    _named_graph,
)

pytestmark = pytest.mark.unit


class FakeNeptune:
    """A local SPARQL 1.1 engine standing in for Neptune; counts update requests.

    What it models: SPARQL 1.1 query and update over named graphs, with each update request applied as one unit, and
    results in the SPARQL JSON format Neptune's endpoint answers. Its parser handles escapes in literal and IRI
    tokens, without a codepoint pre-pass over the whole text. An escaped backslash-u remains literal text.

    What it does not model:
    - Neptune refuses an 8-digit \\UXXXXXXXX escape in a string literal; pyoxigraph accepts it, so the tests check the
      text the store sends instead (``_EIGHT_DIGIT_ESCAPE`` below).
    - Neptune's default graph is the union of its named graphs; here it is a separate graph, initially empty.
    - Aggregate result datatypes: SUM over no rows is "0"^^xsd:integer here, while Neptune 1.4 answers "0"^^xsd:int.
    - Anything outside SPARQL itself: IAM, HTTP errors and throttling, request-size and time limits, query hints, and
      isolation between concurrent requests.
    """

    def __init__(self) -> None:
        self.store = pyoxigraph.Store()
        self.updates: list[str] = []

    def query(self, text: str) -> dict[str, Any]:
        result = self.store.query(text)
        return json.loads(result.serialize(format=pyoxigraph.QueryResultsFormat.JSON))

    def update(self, text: str) -> None:
        self.updates.append(text)
        self.store.update(text)

    def graph_names(self) -> set[str]:
        """The named graphs that hold at least one triple."""
        return {
            g.value
            for g in self.store.named_graphs()
            if any(True for _ in self.store.quads_for_pattern(None, None, None, g))
        }

    def triples(self, graph: str | None = None, subject: str | None = None) -> list[tuple[str, str, str, str]]:
        """Each stored (subject, predicate, object, graph) as text, in one named graph or in all of them."""
        g = pyoxigraph.NamedNode(graph) if graph else None
        s = pyoxigraph.NamedNode(subject) if subject else None
        return [
            (q.subject.value, q.predicate.value, q.object.value, getattr(q.graph_name, "value", ""))
            for q in self.store.quads_for_pattern(s, None, None, g)
        ]


@pytest.fixture
def neptune() -> Iterator[FakeNeptune]:
    fake = FakeNeptune()
    with (
        patch("coa_metrics.neptune_client._sparql_query", fake.query),
        patch("coa_metrics.neptune_client._sparql_update", fake.update),
    ):
        yield fake


_STAFF = {
    "name": "staff",
    "source": {"dataSourceId": "S1", "table": "staff"},
    "primaryKey": ["staff_id"],
    "fields": [{"name": "staff_id", "datatype": "string"}],
}


_LEGACY = {
    "name": "legacy_revenue",
    "description": "Revenue",
    "measure": {
        "sqlStatement": {
            "dialects": {"TRINO": "SELECT SUM(amount) FROM orders"},
            "sourceTable": "orders",
            "dataSourceId": "S1",
        }
    },
}


def _staff_like(name: str) -> dict[str, Any]:
    return {**_STAFF, "name": name, "source": {"dataSourceId": "S1", "table": name}}


def _catalog() -> Catalog:
    catalog = Catalog(store=governed_store.NeptuneEnvelopeStore(["N1"]), require_segment_semantics=False)
    catalog.register_source("N1", Source("S1", "sql", "TRINO"))
    return catalog


def _populate(catalog: Catalog) -> dict[str, str]:
    catalog.create_dataset(
        "N1",
        {
            "name": "orders",
            "source": {"dataSourceId": "S1", "table": "orders"},
            "primaryKey": ["order_id"],
            "fields": [
                {"name": "order_id", "datatype": "string"},
                {"name": "customer_id", "datatype": "string"},
                {"name": "amount", "datatype": "decimal"},
                {"name": "status", "datatype": "string"},
            ],
        },
    )
    catalog.create_dataset(
        "N1",
        {
            "name": "customers",
            "source": {"dataSourceId": "S1", "table": "customers"},
            "primaryKey": ["customer_id"],
            "fields": [{"name": "customer_id", "datatype": "string"}, {"name": "is_test", "datatype": "boolean"}],
        },
    )
    catalog.create_relationship(
        "N1",
        {
            "name": "orders_to_customers",
            "from": "orders",
            "to": "customers",
            "cardinality": "MANY_TO_ONE",
            "fromColumns": ["customer_id"],
            "toColumns": ["customer_id"],
        },
    )
    entity = catalog.create_entity(
        "N1", {"name": "customer", "identity": {"kind": "SQL_KEY", "dataset": "customers", "key": ["customer_id"]}}
    )
    segment = catalog.create_segment(
        "N1",
        {
            "name": "real",
            "scope": {"entityId": entity.entity_id},
            "parameters": [{"name": "t", "type": "number", "default": "0.30000000000000000001"}],
            "body": {"sql": {"predicate": "is_test = FALSE"}},
        },
    )
    target = catalog.create_metric(
        "N1",
        {
            "name": "revenue",
            "dataset": "orders",
            "measure": {"agg": "SUM", "field": "orders.amount"},
            "filters": [{"segment": segment.segment_id}],
        },
        "P",
    )
    legacy = catalog.create_metric("N1", _LEGACY, "P")
    return {
        "entity": entity.entity_id,
        "segment": segment.segment_id,
        "target": target.metric_id,
        "legacy": legacy.metric_id,
    }


def test_governed_objects_persist_and_reload_from_the_store(neptune: FakeNeptune) -> None:
    ids = _populate(_catalog())
    reloaded = _catalog()
    assert reloaded.get_entity("N1", ids["entity"]).name == "customer"
    segment = reloaded.get_segment("N1", ids["segment"])
    assert str(segment.parameters[0].default) == "0.30000000000000000001"
    assert reloaded.get_metric("N1", ids["target"]).filters[0].segment_id == ids["segment"]
    assert [d.name for d in reloaded.datasets("N1")] == ["customers", "orders"]
    assert reloaded.format_version("N1", "metric", ids["target"]) == 1
    assert reloaded.revision_digest("N1", "metric", ids["target"], 1) == _catalog().revision_digest(
        "N1", "metric", ids["target"], 1
    )


@pytest.mark.parametrize("text", ["\\u30ab\\u30ca", "C:\\Users\\U0001F600", "\\\\u0041 and \\\\\\u0042", "ends in \\u"])
def test_text_holding_a_backslash_u_is_stored_and_reloaded_as_written(neptune: FakeNeptune, text: str) -> None:
    """Vendor text holding an escaped backslash-u stays literal rather than being decoded a second time."""
    catalog = _catalog()
    _populate(catalog)
    catalog.carry("N1", "field:orders.amount", [{"vendor_name": "THOUGHTSPOT", "data": text}])
    assert _catalog().carried("N1", "field:orders.amount") == [{"vendor_name": "THOUGHTSPOT", "data": text}]


# Neptune refuses an 8-digit \UXXXXXXXX escape in a string literal, and with it the whole update
# (MalformedQueryException, "Lexical error ... Encountered: "U""; probed on coa-dev's Neptune on 11 Nov).
# FakeNeptune's engine accepts that escape, so a round trip here cannot show it: the SPARQL text the store sends is
# checked instead. An escaping backslash is one preceded by an even run of
# backslashes.
_EIGHT_DIGIT_ESCAPE = re.compile(r"(?<!\\)(?:\\\\)*\\U")

# A governed segment whose IRI holds a non-ASCII letter: its envelope's JSON carries \u00eb, which the store wrote as
# \U00000075 and Neptune refused.
_SMOKE_S2_NONASCII = {
    "absence": "no_row_or_edge",
    "body": {
        "sparql": {
            "languageVersion": "1.1",
            "memberVariable": "member",
            "pattern": [
                {"o": {"var": "a"}, "p": "https://example.test/affinity/schema/appAffinity", "s": {"var": "member"}},
                {
                    "o": {"iri": "https://example.test/affinity/id/app/str\u00ebamflix"},
                    "p": "https://example.test/affinity/schema/target",
                    "s": {"var": "a"},
                },
            ],
        }
    },
    "name": "smoke_s2_nonascii_1514",
    "parameters": [],
    "presets": {},
    "scope": {"entityId": "household"},
}


@pytest.mark.parametrize(
    "data",
    [_SMOKE_S2_NONASCII, {"name": "\u65e5\u672c\u8a9e \u30ab\u30ca\u540d"}, "C:\\Users\\U0001F600", "\\u30ab\\u30ca"],
)
def test_no_literal_the_store_sends_holds_an_eight_digit_escape(neptune: FakeNeptune, data: Any) -> None:
    """Every update the store sends is one Neptune lexes, and the value still round-trips as written."""
    catalog = _catalog()
    _populate(catalog)
    neptune.updates.clear()
    catalog.carry("N1", "field:orders.amount", [{"vendor_name": "THOUGHTSPOT", "data": data}])
    assert neptune.updates
    assert [u for u in neptune.updates if _EIGHT_DIGIT_ESCAPE.search(u)] == []
    assert _catalog().carried("N1", "field:orders.amount") == [{"vendor_name": "THOUGHTSPOT", "data": data}]


_ADVERSARIAL = [
    '" } } ; DROP ALL ; INSERT DATA { <urn:x:a> <urn:x:b> "c" } #',
    "a quote \" and an apostrophe '",
    "a backslash \\ and a trailing one \\",
    "lines\nand CR\r\nand a tab\tend",
    "\\u0022 is a quote, \\U00000022 too",
    "\\\\u0041 and \\\\\\u0042",
    "a backspace \b and a form feed \f",
    "日本語 カナ名",
]


@pytest.mark.parametrize("text", _ADVERSARIAL)
def test_every_literal_is_stored_as_written_and_injects_nothing(neptune: FakeNeptune, text: str) -> None:
    """One escaping function writes every literal; quotes, backslashes, newlines and \\u sequences
    come back as written, and nothing outside the written object reaches the store."""
    catalog = _catalog()
    _populate(catalog)
    graphs = neptune.graph_names()
    catalog.carry("N1", "field:orders.amount", [{"vendor_name": text, "data": text}])
    assert _catalog().carried("N1", "field:orders.amount") == [{"vendor_name": text, "data": text}]
    assert neptune.graph_names() == graphs
    assert not neptune.triples(subject="urn:x:a")


_CONSTANT_LITERAL = re.compile(r'\s"[^"]*" \.|"\^\^')  # a quoted constant in a triple, or a hand-typed literal


def _quoted(node: ast.AST) -> bool:
    return isinstance(node, ast.Constant) and isinstance(node.value, str) and '"' in node.value


def _dumps(node: ast.AST) -> bool:
    return isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "dumps"


_SPARQL_WORDS = re.compile(r" \.|\b(GRAPH|FILTER|SELECT|INSERT|DELETE|WHERE|VALUES)\b|\?")


def _sparql_like(node: ast.JoinedStr) -> bool:
    """An f-string that reads as SPARQL text: a triple's end, a keyword or a variable, or an interpolated IRI."""
    constants = "".join(str(p.value) for p in node.values if isinstance(p, ast.Constant))
    iris = any(
        isinstance(p, ast.FormattedValue)
        and isinstance(p.value, ast.Call)
        and getattr(p.value.func, "attr", getattr(p.value.func, "id", "")) == "_iri"
        for p in node.values
    )
    return iris or bool(_SPARQL_WORDS.search(constants))


def _interpolated_by_hand(node: ast.JoinedStr) -> bool:
    """An f-string that quotes an interpolated value itself, or interpolates json.dumps.

    Quoting by hand means a " around the value, or, in SPARQL text, a ' (SPARQL takes both) or !r (repr quotes the
    value; R-1). JSON is not a SPARQL literal: \\u escapes and surrogates break it.
    """
    parts = node.values
    quotes: tuple[str, ...] = ('"', "'") if _sparql_like(node) else ('"',)
    for i, part in enumerate(parts):
        if not isinstance(part, ast.FormattedValue):
            continue
        before = parts[i - 1] if i else None
        after = parts[i + 1] if i + 1 < len(parts) else None
        opens = isinstance(before, ast.Constant) and str(before.value).endswith(quotes)
        closes = isinstance(after, ast.Constant) and str(after.value).startswith(quotes)
        by_repr = part.conversion == ord("r") and len(quotes) == 2
        if opens or closes or by_repr or _dumps(part.value):
            return True
    return False


def _built_by_hand(node: ast.AST) -> bool:
    if isinstance(node, ast.JoinedStr):
        return _interpolated_by_hand(node)
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        return any(_quoted(side) or _dumps(side) for side in (node.left, node.right))
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Mod):
        return _quoted(node.left)
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "format":
        return _quoted(node.func.value)
    return isinstance(node, ast.Constant) and isinstance(node.value, str) and bool(_CONSTANT_LITERAL.search(node.value))


def _hand_written_literals(source: str) -> list[int]:
    """The lines of ``source`` that build a quoted SPARQL literal other than through ``_literal`` (f-strings,
    str.format, concatenation, % formatting and json.dumps alike)."""
    tree = ast.parse(textwrap.dedent(source))
    exempt = [f for f in ast.walk(tree) if isinstance(f, ast.FunctionDef) and f.name == "_literal"]
    exempt += [r for r in ast.walk(tree) if isinstance(r, ast.Raise)]  # an error message is never SPARQL text
    inside = {id(n) for e in exempt for n in ast.walk(e)}
    return sorted({n.lineno for n in ast.walk(tree) if id(n) not in inside and _built_by_hand(n)})


# One planted hand-built literal of each form the scan must catch.
_PLANTED = {
    "f-string": "triple = f'{s} {p} \"{_esc(x)}\" .'",
    "str.format": "literal = '\"{}\"'.format(_esc(x))",
    "concatenation": "literal = '\"' + _esc(x) + '\"'",
    "% formatting": "literal = '\"%s\"' % _esc(x)",
    "json.dumps in an f-string": "triple = f'{s} {p} {json.dumps(x)} .'",
    "json.dumps concatenated": "triple = s + ' ' + p + ' ' + json.dumps(x) + ' .'",
    # R-1, the cheap two: SPARQL also takes a single-quoted literal, and repr quotes its value.
    "single-quoted f-string": "triple = f\"{s} {p} '{_esc(x)}' .\"",
    "repr in an f-string": "triple = f'{s} {p} {x!r} .'",
}


@pytest.mark.parametrize("form", sorted(_PLANTED))
def test_the_literal_scan_catches_every_hand_built_form(form: str) -> None:
    assert _hand_written_literals(_PLANTED[form] + "\n") != [], form


def test_every_store_literal_goes_through_the_one_escaping_function() -> None:
    """No SPARQL text in the metric store writes a quoted literal by hand: each goes through ``_literal``."""
    for module in (neptune_client_module, governed_store, lookups):
        hand_written = _hand_written_literals(inspect.getsource(module))
        assert hand_written == [], f"{module.__name__}: {hand_written}"


def test_one_update_per_write_and_none_for_a_refused_write(neptune: FakeNeptune) -> None:
    catalog = _catalog()
    _populate(catalog)
    before = len(neptune.updates)
    catalog.create_dataset("N1", _STAFF)
    assert len(neptune.updates) == before + 1
    with pytest.raises(refusals.ModelError):
        catalog.create_metric(
            "N1", {"name": "bad", "dataset": "orders", "measure": {"agg": "SUM", "field": "orders.status"}}, "P"
        )
    with pytest.raises(refusals.ModelError):
        catalog.delete("N1", "dataset", "customers")
    assert len(neptune.updates) == before + 1


def test_list_metrics_excludes_segments_and_target_metrics(neptune: FakeNeptune) -> None:
    _populate(_catalog())
    with patch("coa_metrics.api.list_metrics._get_neptune", return_value=MetricNeptuneClient()):
        response = list_handler({"pathParameters": {"namespaceId": "N1"}, "queryStringParameters": None}, None)
    names = [m["name"] for m in json.loads(response["body"])["metrics"]]
    assert names == ["legacy_revenue"]
    listed = json.loads(response["body"])["metrics"][0]
    assert (listed["dataSourceId"], listed["sourceTable"], listed["description"]) == ("S1", "orders", "Revenue")


def test_deleting_a_legacy_metric_removes_its_legacy_triples(neptune: FakeNeptune) -> None:
    catalog = _catalog()
    ids = _populate(catalog)
    catalog.delete("N1", "metric", ids["legacy"])
    assert MetricNeptuneClient().get_metric("N1", "legacy_revenue") is None
    assert ids["legacy"] not in _catalog().metric_ids("N1")


def _rewrite(neptune: FakeNeptune, key: str, predicate: str, value: str | None, kind: str = "") -> None:
    graph = _envelope_graph("N1")
    typed = f"; a <{kind}> " if kind else ""
    insert = f"INSERT {{ GRAPH <{graph}> {{ ?s <{predicate}> {value} }} }} " if value is not None else ""
    neptune.update(
        f"DELETE {{ GRAPH <{graph}> {{ ?s <{predicate}> ?v }} }} {insert}"
        f'WHERE {{ GRAPH <{graph}> {{ ?s <{governed_store.KEY}> "{key}" {typed}; <{predicate}> ?v }} }}'
    )


def _flagged(catalog: Catalog) -> dict[tuple[str, str], str | None]:
    return {(r.kind, r.key): r.code for r in catalog.listing("N1") if r.status != "ok"}


def test_version_stamps_and_corrupt_envelopes_are_reported(neptune: FakeNeptune) -> None:
    ids = _populate(_catalog())
    _rewrite(neptune, ids["segment"], governed_store.FORMAT_VERSION, "2")
    _rewrite(neptune, ids["target"], governed_store.ENVELOPE, '"{not json"')
    catalog = _catalog()
    with pytest.raises(refusals.ModelError) as newer:
        catalog.get_segment("N1", ids["segment"])
    assert newer.value.code == refusals.SCHEMA_VALIDATION
    assert _flagged(catalog)[("metric", ids["target"])] == refusals.CORRUPT_RECORD
    with pytest.raises(refusals.ModelError) as call:
        evaluate(catalog, "N1", {"read": "MEASURE", "metrics": [ids["target"]]}, lambda plan: plan)
    assert call.value.code == refusals.SCHEMA_VALIDATION


def test_an_atomic_import_is_one_update_and_reloads(neptune: FakeNeptune) -> None:
    source = Catalog(require_segment_semantics=False)
    source.register_source("N1", Source("S1", "sql", "TRINO"))
    _populate(source)
    document, _ = ossie.export_ossie(source, "N1", name="n1")
    target = _catalog()
    before = len(neptune.updates)
    ossie.import_ossie(ossie.dump(document), target, "N1", principal="R")
    assert len(neptune.updates) == before + 1
    again, _ = ossie.export_ossie(_catalog(), "N1", name="n1")
    assert ossie.dump(again) == ossie.dump(document)


def test_a_failed_store_write_rolls_back_and_can_be_retried(neptune: FakeNeptune) -> None:
    catalog = _catalog()
    real_update = neptune.update
    calls = {"n": 0}

    def failing_once(text: str) -> None:
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("Neptune unavailable")
        real_update(text)

    with patch("coa_metrics.neptune_client._sparql_update", failing_once):
        with pytest.raises(RuntimeError):
            catalog.create_dataset("N1", _STAFF)
        assert catalog.datasets("N1") == []
        assert catalog.create_dataset("N1", _STAFF).name == "staff"
    assert [d.name for d in _catalog().datasets("N1")] == ["staff"]


def test_a_governed_metric_never_merges_onto_a_main_metric_of_the_same_name(neptune: FakeNeptune) -> None:
    client = MetricNeptuneClient()
    client.create_metric(
        "N1",
        MetricDefinition(
            name="legacy_revenue",
            description="main's",
            data_source_id="S9",
            source_table="t",
            expression_dialects=[MetricDialect(dialect="TRINO", expression="SELECT 9")],
        ),
    )
    catalog = _catalog()
    before = len(neptune.updates)
    with pytest.raises(refusals.ModelError) as caught:
        catalog.create_metric(
            "N1",
            {
                "name": "legacy_revenue",
                "measure": {
                    "sqlStatement": {"dialects": {"TRINO": "SELECT 1"}, "sourceTable": "orders", "dataSourceId": "S1"}
                },
            },
            "P",
        )
    assert caught.value.code == refusals.DUPLICATE_NAME
    assert len(neptune.updates) == before
    main = client.get_metric("N1", "legacy_revenue")
    assert main is not None and main.description == "main's" and main.data_source_id == "S9"
    assert catalog.metric_ids("N1") == []


def _digests(neptune: FakeNeptune, key: str) -> list[tuple[str, str]]:
    rows = neptune.query(
        f"SELECT ?rev ?d WHERE {{ GRAPH <{_envelope_graph('N1')}> {{ ?h a <{governed_store.GOVERNED_REVISION}> ; "
        f'<{governed_store.KEY}> "{key}" ; <{governed_store.REVISION}> ?rev ; <{governed_store.DIGEST}> ?d }} }}'
    )
    return sorted((r["rev"]["value"], r["d"]["value"]) for r in rows["results"]["bindings"])


def test_a_stale_catalog_instance_cannot_create_a_duplicate_name(neptune: FakeNeptune) -> None:
    first, stale = _catalog(), _catalog()
    first.create_dataset("N1", _STAFF)
    with pytest.raises(refusals.ModelError) as caught:
        stale.create_dataset("N1", _STAFF)
    assert caught.value.code == refusals.REVISION_CONFLICT
    assert [d.name for d in _catalog().datasets("N1")] == ["staff"]
    assert len(_digests(neptune, "staff")) == 1
    entity = {"name": "staffer", "identity": {"kind": "SQL_KEY", "dataset": "staff", "key": ["staff_id"]}}
    one, other = _catalog(), _catalog()
    one.create_entity("N1", entity)
    with pytest.raises(refusals.ModelError) as again:
        other.create_entity("N1", entity)
    assert again.value.code == refusals.REVISION_CONFLICT
    assert [e.name for e in _catalog().entities("N1")] == ["staffer"]
    with pytest.raises(refusals.ModelError) as retried:
        other.create_entity("N1", entity)
    assert retried.value.code == refusals.DUPLICATE_NAME


def test_two_instances_updating_from_one_revision_bind_one_digest(neptune: FakeNeptune) -> None:
    _catalog().create_dataset("N1", _STAFF)
    first, stale = _catalog(), _catalog()
    team, grade = {"name": "team", "datatype": "string"}, {"name": "grade", "datatype": "string"}
    widened = {**_STAFF, "fields": [*_STAFF["fields"], team]}
    first.update("N1", "dataset", "staff", widened, 1, "P")
    with pytest.raises(refusals.ModelError) as caught:
        stale.update("N1", "dataset", "staff", {**_STAFF, "fields": [*_STAFF["fields"], grade]}, 1, "Q")
    assert caught.value.code == refusals.REVISION_CONFLICT
    assert [rev for rev, _ in _digests(neptune, "staff")] == ["1", "2"]
    assert _catalog().get_dataset("N1", "staff").field("team") is not None
    assert stale.revision("N1", "dataset", "staff") == 2
    stale.update("N1", "dataset", "staff", {**_STAFF, "fields": [*_STAFF["fields"], team, grade]}, 2, "Q")
    assert [rev for rev, _ in _digests(neptune, "staff")] == ["1", "2", "3"]


def test_ill_typed_store_triples_are_corrupt_records_not_a_crashed_load(neptune: FakeNeptune) -> None:
    ids = _populate(_catalog())
    _rewrite(neptune, ids["segment"], governed_store.FORMAT_VERSION, '"one"')
    _rewrite(neptune, ids["entity"], governed_store.REVISION, '"x"', governed_store.GOVERNED_REVISION)
    catalog = _catalog()
    flagged = _flagged(catalog)
    assert flagged[("segment", ids["segment"])] == refusals.CORRUPT_RECORD
    assert flagged[("entity", ids["entity"])] == refusals.CORRUPT_RECORD
    with pytest.raises(refusals.ModelError) as caught:
        catalog.get_segment("N1", ids["segment"])
    assert caught.value.code == refusals.CORRUPT_RECORD


def test_incomplete_store_records_are_listed_corrupt_not_dropped(neptune: FakeNeptune) -> None:
    ids = _populate(_catalog())
    _rewrite(neptune, ids["segment"], governed_store.FORMAT_VERSION, None)
    _rewrite(neptune, ids["target"], governed_store.ENVELOPE, None)
    catalog = _catalog()
    flagged = _flagged(catalog)
    assert flagged[("segment", ids["segment"])] == refusals.CORRUPT_RECORD
    assert flagged[("metric", ids["target"])] == refusals.CORRUPT_RECORD
    with pytest.raises(refusals.ModelError) as caught:
        catalog.get_segment("N1", ids["segment"])
    assert caught.value.code == refusals.CORRUPT_RECORD
    with pytest.raises(refusals.ModelError) as call:
        evaluate(catalog, "N1", {"read": "MEASURE", "metrics": [ids["target"]]}, lambda plan: plan)
    assert call.value.code == refusals.SCHEMA_VALIDATION


def test_a_stamp_that_disagrees_with_its_envelope_is_corrupt(neptune: FakeNeptune) -> None:
    ids = _populate(_catalog())
    graph = _envelope_graph("N1")
    row = neptune.query(
        f'SELECT ?s ?e WHERE {{ GRAPH <{graph}> {{ ?s <{governed_store.KEY}> "{ids["segment"]}" ; '
        f"<{governed_store.ENVELOPE}> ?e }} }}"
    )["results"]["bindings"][0]
    envelope = json.loads(row["e"]["value"]) | {"formatVersion": 2}
    literal = json.dumps(json.dumps(envelope))
    _rewrite(neptune, ids["segment"], governed_store.ENVELOPE, literal)
    with pytest.raises(refusals.ModelError) as caught:
        _catalog().get_segment("N1", ids["segment"])
    assert caught.value.code == refusals.CORRUPT_RECORD


def test_a_revision_bound_to_two_digests_is_corrupt(neptune: FakeNeptune) -> None:
    _catalog().create_dataset("N1", _STAFF)
    graph = _envelope_graph("N1")
    neptune.update(
        f'INSERT {{ GRAPH <{graph}> {{ ?h <{governed_store.DIGEST}> "{"0" * 64}" }} }} '
        f'WHERE {{ GRAPH <{graph}> {{ ?h a <{governed_store.GOVERNED_REVISION}> ; <{governed_store.KEY}> "staff" }} }}'
    )
    assert _flagged(_catalog())[("dataset", "staff")] == refusals.CORRUPT_RECORD


def _main_metric(name: str, **extra: Any) -> MetricDefinition:
    fields: dict[str, Any] = {
        "description": f"main's {name}",
        "data_source_id": "S1",
        "source_table": "orders",
        "expression_dialects": [MetricDialect(dialect="TRINO", expression=f"SELECT SUM(amount) AS {name} FROM orders")],
        "default_time_grain": "MONTH",
        "return_type": "decimal",
        "defined_by": "alice",
    }
    return MetricDefinition(name=name, **(fields | extra))


def _subject_triples(neptune: FakeNeptune, name: str) -> list[tuple[str, str]]:
    """Every (predicate, object) of the metric's subject in the governed graph: what main's reader and Tier 1 read."""
    uri = governed_store.nc._metric_uri("N1", name)
    rows = neptune.query(f"SELECT ?p ?o WHERE {{ GRAPH <{_named_graph('N1')}> {{ <{uri}> ?p ?o }} }}")
    return sorted((r["p"]["value"], r["o"]["value"]) for r in rows["results"]["bindings"])


def test_deleting_and_recreating_a_legacy_name_in_one_flush_is_admitted(neptune: FakeNeptune) -> None:
    catalog = _catalog()
    ids = _populate(catalog)

    def swap() -> None:
        catalog.delete("N1", "metric", ids["legacy"])
        catalog.create_metric(
            "N1", {**_LEGACY, "description": "Revenue v2"}, "P", metric_id="01J0000000000000000000SWAP"
        )

    catalog.atomically(swap)
    served = MetricNeptuneClient().get_metric("N1", "legacy_revenue")
    assert served is not None and served.description == "Revenue v2"
    assert [m.metric_id for m in _catalog().metrics("N1") if m.name == "legacy_revenue"] == [
        "01J0000000000000000000SWAP"
    ]


def test_an_applied_flush_whose_response_is_lost_is_committed(neptune: FakeNeptune) -> None:
    catalog = _catalog()
    real_update = neptune.update

    def applied_then_lost(text: str) -> None:
        real_update(text)
        raise RuntimeError("connection reset after the request was sent")

    with patch("coa_metrics.neptune_client._sparql_update", applied_then_lost):
        assert catalog.create_dataset("N1", _STAFF).name == "staff"
    assert [d.name for d in catalog.datasets("N1")] == ["staff"]
    assert [d.name for d in _catalog().datasets("N1")] == ["staff"]
    catalog.create_dataset("N1", _staff_like("staff2"))
    assert [d.name for d in _catalog().datasets("N1")] == ["staff", "staff2"]


def _tier1(metric: MetricDefinition) -> str:
    return select_tier1_sql_expression(
        [{"dialect": d.dialect, "expression": d.expression} for d in metric.expression_dialects]
    )


_OTHER = _staff_like("other")


def test_a_committed_write_overtaken_before_its_read_back_succeeds(neptune: FakeNeptune) -> None:
    writer = _catalog()
    real_update = neptune.update
    first = {"call": True}

    def overtaken(text: str) -> None:
        real_update(text)
        if first["call"]:
            first["call"] = False
            _catalog().create_dataset("N1", _OTHER)

    with patch("coa_metrics.neptune_client._sparql_update", overtaken):
        assert writer.create_dataset("N1", _STAFF).name == "staff"
    assert sorted(d.name for d in _catalog().datasets("N1")) == ["other", "staff"]
    with pytest.raises(refusals.ModelError) as again:
        writer.create_dataset("N1", _staff_like("third"))
    assert again.value.code == refusals.REVISION_CONFLICT
    assert writer.create_dataset("N1", _staff_like("third"))


def test_a_corrupt_catalog_revision_is_reported(neptune: FakeNeptune) -> None:
    _catalog().create_dataset("N1", _STAFF)
    graph = _envelope_graph("N1")
    subject = f"{governed_store.nc.COA}N1:governedCatalog"
    neptune.update(
        f"DELETE {{ GRAPH <{graph}> {{ <{subject}> <{governed_store.CATALOG_REVISION}> ?r }} }} "
        f'INSERT {{ GRAPH <{graph}> {{ <{subject}> <{governed_store.CATALOG_REVISION}> "x" }} }} '
        f"WHERE {{ GRAPH <{graph}> {{ <{subject}> <{governed_store.CATALOG_REVISION}> ?r }} }}"
    )
    catalog = _catalog()
    assert [d.name for d in catalog.datasets("N1")] == ["staff"]
    with pytest.raises(refusals.ModelError) as caught:
        catalog.create_dataset("N1", _OTHER)
    assert caught.value.code == refusals.CORRUPT_RECORD
    assert "catalog revision" in caught.value.message


def _main_writes_first(neptune: FakeNeptune, main_write: Callable[[], object]) -> Callable[[str], None]:
    """An update transport where main writes just before the first governed flush lands."""
    real_update, armed = neptune.update, {"on": True}

    def update(text: str) -> None:
        if armed["on"] and "governedCatalog" in text:
            armed["on"] = False
            main_write()
        real_update(text)

    return update


def test_flush_markers_never_outlive_their_flush(neptune: FakeNeptune) -> None:
    stale = _catalog()
    _populate(_catalog())
    with pytest.raises(refusals.ModelError):
        stale.create_dataset("N1", _STAFF)
    markers = neptune.query(
        f"SELECT ?s WHERE {{ GRAPH <{_envelope_graph('N1')}> {{ ?s ?p ?o FILTER(CONTAINS(STR(?s), ':flush:')) }} }}"
    )
    assert markers["results"]["bindings"] == []


def test_a_main_create_racing_a_governed_create_never_merges(neptune: FakeNeptune) -> None:
    client = MetricNeptuneClient()
    catalog = _catalog()
    racing = _main_writes_first(neptune, lambda: client.create_metric("N1", _main_metric("legacy_revenue")))
    with patch("coa_metrics.neptune_client._sparql_update", racing), pytest.raises(refusals.ModelError) as caught:
        catalog.create_metric("N1", _LEGACY, "P")
    assert caught.value.code == refusals.REVISION_CONFLICT
    served = client.get_metric("N1", "legacy_revenue")
    assert served is not None and served.description == "main's legacy_revenue"
    assert len(served.expression_dialects) == 1
    assert _catalog().metric_ids("N1") == []
