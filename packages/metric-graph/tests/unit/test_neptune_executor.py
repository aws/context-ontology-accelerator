# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""The Neptune SPARQL executor uses a fake HTTP layer.

Guard first: only a query the execution firewall accepted is sent (ASK, CONSTRUCT, DESCRIBE, updates, SERVICE, other
graphs and untrusted predicates never reach HTTP), the executor sends nothing that is not a GuardedQuery and re-checks
the text it sends. Then the request shape (SigV4-signed POST query=), the error mapping, the timeout and the caps.
"""

from __future__ import annotations

import json
import math
import re
import ssl
import threading
import time
from collections.abc import Iterator, Mapping, Sequence
from http.client import HTTPSConnection
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs

import pytest
from botocore.credentials import Credentials
from neptune_support import timeout_ms, untimed
from rdflib import URIRef, Variable
from rdflib.plugins.sparql.parserutils import CompValue

from coa_metric_graph import measure_runtime, neptune_executor, query_firewall
from coa_metric_graph.admission import load_sources
from coa_metric_graph.models import AdmissionError, Source
from coa_metric_graph.neptune_executor import HttpResponse, NeptuneConfigError, NeptuneExecutor
from coa_metric_graph.remote_engine import (
    EngineFailure,
    EngineResourceLimit,
    EngineTimeout,
    GuardedQuery,
    engine_measure_rows,
    engine_rows,
    guarded,
)

AFFINITY = Path(__file__).resolve().parents[1] / "fixtures" / "affinity" / "prototype"
GRAPH = "https://example.test/affinity/graph"
SCHEMA = "https://example.test/affinity/schema/"
ID = "https://example.test/affinity/id/"
ENDPOINT = "https://coa-g9-acceptance.cluster-example.us-west-2.neptune.amazonaws.com:8182"
SELECT = f"SELECT ?member WHERE {{ GRAPH <{GRAPH}> {{ ?member <{SCHEMA}dma> ?d . }} }}"
COUNT = f"SELECT (COUNT(DISTINCT ?member) AS ?count) WHERE {{ GRAPH <{GRAPH}> {{ ?member <{SCHEMA}dma> ?d . }} }}"
XSD = "http://www.w3.org/2001/XMLSchema#"
REFUSED_BEFORE_SUBMISSION = {
    "ask": (f"ASK {{ GRAPH <{GRAPH}> {{ ?s <{SCHEMA}dma> ?d . }} }}", "unsupported_query"),
    "construct": (f"CONSTRUCT {{ ?s <{SCHEMA}dma> ?d }} WHERE {{ GRAPH <{GRAPH}> {{ ?s <{SCHEMA}dma> ?d }} }}",
                  "unsupported_query"),
    "describe": (f"DESCRIBE ?s WHERE {{ GRAPH <{GRAPH}> {{ ?s <{SCHEMA}dma> ?d }} }}", "unsupported_query"),
    "insert_data": (f'INSERT DATA {{ GRAPH <{GRAPH}> {{ <urn:x> <{SCHEMA}dma> "x" }} }}', "unsupported_query"),
    "delete_where": (f"DELETE WHERE {{ GRAPH <{GRAPH}> {{ ?s <{SCHEMA}dma> ?d }} }}", "unsupported_query"),
    "drop_graph": (f"DROP GRAPH <{GRAPH}>", "unsupported_query"),
    "clear_all": ("CLEAR ALL", "unsupported_query"),
    "load": (f"LOAD <https://example.test/x.nt> INTO GRAPH <{GRAPH}>", "unsupported_query"),
    "service": (f"SELECT ?s WHERE {{ SERVICE <https://example.test/sparql> {{ ?s <{SCHEMA}dma> ?d }} }}",
                "graph_scope"),
    "other_graph": (f"SELECT ?s WHERE {{ GRAPH <https://example.test/other> {{ ?s <{SCHEMA}dma> ?d }} }}",
                    "graph_scope"),
    "default_graph": (f"SELECT ?s WHERE {{ ?s <{SCHEMA}dma> ?d }}", "graph_scope"),
    "from_dataset": (f"SELECT ?s FROM <{GRAPH}> WHERE {{ GRAPH <{GRAPH}> {{ ?s <{SCHEMA}dma> ?d }} }}",
                     "graph_scope"),
    "untrusted_predicate": (f"SELECT ?s WHERE {{ GRAPH <{GRAPH}> {{ ?s <{SCHEMA}secret> ?d }} }}", "predicate_scope"),
    "variable_predicate": (f"SELECT ?s WHERE {{ GRAPH <{GRAPH}> {{ ?s ?p ?d }} }}", "predicate_scope"),
    "not_sparql": ("SELECT WHERE", "invalid_query"),
}  # fmt: skip
IN_SCOPE = f"GRAPH <{GRAPH}> {{ ?m <{SCHEMA}dma> ?d"
SECRET = f"GRAPH <urn:secret> {{ ?m <{SCHEMA}dma> ?x }}"
REFUSED_INSIDE_EXISTS = {  # EXISTS / NOT EXISTS operands are scoped like any pattern
    "notexists_other_graph": (f"SELECT ?m WHERE {{ {IN_SCOPE} FILTER NOT EXISTS {{ {SECRET} }} }} }}", "graph_scope"),
    "notexists_graph_variable": (
        f"SELECT ?m WHERE {{ {IN_SCOPE} FILTER NOT EXISTS {{ GRAPH ?g {{ ?m <{SCHEMA}dma> ?x }} }} }} }}",
        "graph_scope"),
    "notexists_untrusted_predicate": (
        f"SELECT ?m WHERE {{ {IN_SCOPE} FILTER NOT EXISTS {{ ?m <{SCHEMA}secret> ?x }} }} }}", "predicate_scope"),
    "notexists_variable_predicate": (
        f"SELECT ?m WHERE {{ {IN_SCOPE} FILTER NOT EXISTS {{ ?m ?p ?x }} }} }}", "predicate_scope"),
    "exists_untrusted_predicate": (
        f"SELECT ?m WHERE {{ {IN_SCOPE} FILTER EXISTS {{ ?m <{SCHEMA}secret> ?x }} }} }}", "predicate_scope"),
    "exists_default_graph": (
        f"SELECT ?m WHERE {{ {IN_SCOPE} }} FILTER EXISTS {{ ?m <{SCHEMA}dma> ?x }} }}", "graph_scope"),
    "notexists_negated": (f"SELECT ?m WHERE {{ {IN_SCOPE} FILTER (!(NOT EXISTS {{ {SECRET} }})) }} }}", "graph_scope"),
    "notexists_in_bind": (f"SELECT ?m ?leak WHERE {{ {IN_SCOPE} BIND (NOT EXISTS {{ {SECRET} }} AS ?leak) }} }}",
                          "graph_scope"),
    "exists_in_projection": (f"SELECT ?m (EXISTS {{ {SECRET} }} AS ?leak) WHERE {{ {IN_SCOPE} }} }}", "graph_scope"),
    "exists_in_having": (
        f"SELECT ?d (COUNT(?m) AS ?n) WHERE {{ {IN_SCOPE} }} }} GROUP BY ?d HAVING (EXISTS {{ {SECRET} }})",
        "graph_scope"),
    "exists_in_order_by": (f"SELECT ?m WHERE {{ {IN_SCOPE} }} }} ORDER BY (EXISTS {{ {SECRET} }})", "graph_scope"),
    "nested_exists": (
        f"SELECT ?m WHERE {{ {IN_SCOPE} FILTER NOT EXISTS {{ ?m <{SCHEMA}dma> ?y FILTER EXISTS {{ {SECRET} }} }} }} }}",
        "graph_scope"),
    "service_in_notexists": (
        f"SELECT ?m WHERE {{ {IN_SCOPE} FILTER NOT EXISTS {{ SERVICE <https://example.test/sparql> "
        f"{{ ?m <{SCHEMA}dma> ?x }} }} }} }}",
        "graph_scope"),
}  # fmt: skip


def results(columns: list[str], bindings: Sequence[object]) -> bytes:
    return json.dumps({"head": {"vars": columns}, "results": {"bindings": bindings}}).encode()


class FakeHttp:
    """Records every request; answers with a fixed response or raises."""

    def __init__(self, response: HttpResponse | Exception | None = None) -> None:
        self.calls: list[tuple[str, bytes, dict[str, str], float]] = []
        self.response = response or HttpResponse(200, results(["member"], []))

    def __call__(self, url: str, body: bytes, headers: Mapping[str, str], timeout_seconds: float) -> HttpResponse:
        self.calls.append((url, body, dict(headers), timeout_seconds))
        if isinstance(self.response, Exception):
            raise self.response
        return self.response


def fake_signer(url: str, body: bytes, headers: Mapping[str, str]) -> dict[str, str]:
    return {**headers, "Authorization": f"signed {len(body)}"}


def executor(http: FakeHttp, row_cap: int = 10_000) -> NeptuneExecutor:
    return NeptuneExecutor(endpoint=ENDPOINT, region="us-west-2", row_cap=row_cap, http=http, signer=fake_signer)


@pytest.fixture
def source() -> Source:
    return load_sources(AFFINITY / "sources.json")["affinity"]


def refused(error: pytest.ExceptionInfo[AdmissionError]) -> tuple[str, str]:
    return error.value.payload.stage, error.value.payload.code


# Guard first: nothing the firewall did not accept is sent.


@pytest.mark.parametrize("name", sorted(REFUSED_BEFORE_SUBMISSION))
def test_a_query_the_firewall_refuses_is_never_sent(name: str, source: Source) -> None:
    query, code = REFUSED_BEFORE_SUBMISSION[name]
    http = FakeHttp()
    with pytest.raises(AdmissionError) as error:
        engine_rows(query, source, executor(http))
    assert refused(error) == ("guard", code)
    with pytest.raises(AdmissionError):
        engine_measure_rows(query, source, executor(http))
    assert http.calls == []


@pytest.mark.parametrize("name", sorted(REFUSED_INSIDE_EXISTS))
def test_an_exists_operand_out_of_scope_is_never_sent(name: str, source: Source) -> None:
    query, code = REFUSED_INSIDE_EXISTS[name]
    http = FakeHttp()
    with pytest.raises(AdmissionError) as error:
        engine_rows(query, source, executor(http))
    assert refused(error) == ("guard", code)
    issued = guarded(SELECT, source)
    object.__setattr__(issued, "query", query)
    with pytest.raises(AdmissionError):
        executor(http).select(issued, 5.0)
    assert http.calls == []


def test_an_in_scope_exists_operand_is_accepted(source: Source) -> None:
    query = f"SELECT ?m WHERE {{ {IN_SCOPE} FILTER NOT EXISTS {{ ?m <{SCHEMA}appAffinity> ?a }} }} }}"
    http = FakeHttp()
    engine_rows(query, source, executor(http))
    assert len(http.calls) == 1


def parse_tree_exists(pattern: CompValue) -> CompValue:
    return CompValue("Builtin_NOTEXISTS", graph=CompValue("GroupGraphPatternSub", part=[pattern]))


@pytest.mark.parametrize(
    ("pattern", "inside", "code"),
    [
        (CompValue("TriplesBlock", triples=[[Variable("m"), URIRef(SCHEMA + "secret"), Variable("x")]]), True,
         "predicate_scope"),
        (CompValue("TriplesBlock", triples=[[Variable("m"), Variable("p"), Variable("x")]]), True, "predicate_scope"),
        (CompValue("TriplesBlock", triples=[[Variable("m"), URIRef(SCHEMA + "dma"), Variable("x")]]), False,
         "graph_scope"),
        (CompValue("GraphGraphPattern", term=URIRef("urn:secret"), graph=CompValue("GroupGraphPatternSub", part=[])),
         True, "graph_scope"),
    ],
)  # fmt: skip
def test_a_parse_tree_exists_pattern_alone_is_checked(
    pattern: CompValue, inside: bool, code: str, source: Source
) -> None:  # no translated attribute to fall back on
    with pytest.raises(AdmissionError) as error:
        query_firewall.walk(parse_tree_exists(pattern), source, inside=inside)
    assert refused(error) == ("guard", code)
    trusted = CompValue("TriplesBlock", triples=[[Variable("m"), URIRef(SCHEMA + "dma"), Variable("x")]])
    query_firewall.walk(parse_tree_exists(trusted), source, inside=True)


def test_an_unknown_query_node_fails_closed(source: Source) -> None:
    with pytest.raises(AdmissionError) as error:
        query_firewall.walk(CompValue("SomeFutureOperator", p=None), source, inside=True)
    assert refused(error) == ("guard", "unsupported_query")


@pytest.mark.parametrize("value", [SELECT, b"SELECT", None, {"query": SELECT}])
def test_the_executor_sends_only_a_guarded_query(value: object) -> None:
    http = FakeHttp()
    with pytest.raises(AdmissionError) as error:
        executor(http).select(value, 5.0)  # type: ignore[arg-type]
    assert refused(error) == ("guard", "unsupported_query")
    assert http.calls == []


def test_a_guarded_query_is_issued_only_by_the_firewall(source: Source) -> None:
    with pytest.raises(TypeError):
        GuardedQuery(SELECT, source, object())
    issued = guarded(SELECT, source)
    with pytest.raises(AttributeError):
        issued.query = "ASK {}"


@pytest.mark.parametrize("name", ["ask", "insert_data", "other_graph", "untrusted_predicate"])
def test_the_executor_rechecks_the_text_it_sends(name: str, source: Source) -> None:
    issued = guarded(SELECT, source)
    object.__setattr__(issued, "query", REFUSED_BEFORE_SUBMISSION[name][0])  # a tampered issued query
    http = FakeHttp()
    with pytest.raises(AdmissionError) as error:
        executor(http).select(issued, 5.0)
    assert refused(error)[0] == "guard"
    assert http.calls == []


def test_an_issued_query_altered_to_another_in_scope_select_is_refused(source: Source) -> None:
    issued = guarded(SELECT, source)
    object.__setattr__(issued, "query", COUNT)  # in scope, but not the text the firewall issued
    other = guarded(SELECT, source)
    wider = source.model_copy(update={"graph": "urn:secret"})
    object.__setattr__(other, "query", SELECT.replace(GRAPH, "urn:secret"))
    object.__setattr__(other, "source", wider)  # text and source together
    http = FakeHttp()
    for altered in (issued, other):
        with pytest.raises(AdmissionError) as error:
            executor(http).select(altered, 5.0)
        assert refused(error) == ("guard", "unsupported_query")
    assert http.calls == []


# The request: SigV4-signed POST query= to <endpoint>/sparql, bounded by the deadline.


def test_one_signed_post_of_the_exact_guarded_text(source: Source) -> None:
    http = FakeHttp(HttpResponse(200, results(["member"], [{"member": {"type": "uri", "value": "urn:h1"}}])))
    signed: list[tuple[str, bytes, dict[str, str]]] = []

    def signer(url: str, body: bytes, headers: Mapping[str, str]) -> dict[str, str]:
        signed.append((url, body, dict(headers)))
        return {**headers, "Authorization": "AWS4-HMAC-SHA256 fake", "X-Amz-Date": "20261021T060000Z"}

    run = NeptuneExecutor(endpoint=ENDPOINT, region="us-west-2", http=http, signer=signer)
    rows = engine_rows(SELECT, source.model_copy(update={"timeout_seconds": 7.5}), run)
    assert rows.columns == ("member",) and rows.rows[0][0].value == "urn:h1"
    [(url, body, headers, timeout)] = http.calls
    assert url == f"{ENDPOINT}/sparql"
    [sent] = parse_qs(body.decode("ascii"), strict_parsing=True)["query"]
    assert untimed(sent) == SELECT and timeout_ms(sent) == 6500
    assert headers["Content-Type"] == "application/x-www-form-urlencoded"
    assert headers["Accept"] == "application/sparql-results+json"
    assert headers["Authorization"] == "AWS4-HMAC-SHA256 fake"
    assert signed == [(url, body, {"Content-Type": headers["Content-Type"], "Accept": headers["Accept"]})]
    assert timeout == 7.5


def test_the_real_signer_signs_for_neptune_db_in_the_region() -> None:
    sign = neptune_executor.sigv4_signer("us-west-2", Credentials("AKIDEXAMPLE", "secret", "token-1"))
    headers = sign(f"{ENDPOINT}/sparql", b"query=SELECT", {"Content-Type": "application/x-www-form-urlencoded"})
    authorization = headers["Authorization"]
    assert authorization.startswith("AWS4-HMAC-SHA256 Credential=AKIDEXAMPLE/")
    assert "/us-west-2/neptune-db/aws4_request" in authorization
    assert "content-type;host;x-amz-date;x-amz-security-token" in authorization
    assert re.fullmatch(r"\d{8}T\d{6}Z", headers["X-Amz-Date"]) and headers["X-Amz-Security-Token"] == "token-1"


def test_no_credentials_is_an_engine_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(neptune_executor, "runtime_credentials", lambda: None)
    sign = neptune_executor.sigv4_signer("us-west-2")
    with pytest.raises(EngineFailure):
        sign(f"{ENDPOINT}/sparql", b"query=SELECT", {})


# Error mapping: Neptune's error codes, the transport's timeout, malformed and oversized results.


@pytest.mark.parametrize(
    ("status", "body", "expected"),
    [
        (500, {"code": "TimeLimitExceededException", "detailedMessage": "x"}, ("execution", "timeout")),
        (500, {"code": "MemoryLimitExceededException"}, ("execution", "resource_limit")),
        (400, {"code": "MalformedQueryException"}, ("execution", "engine_error")),
        (403, {"code": "AccessDeniedException"}, ("execution", "engine_error")),
        (429, {"code": "ThrottlingException"}, ("execution", "engine_error")),
        (503, "<html>unavailable</html>", ("execution", "engine_error")),
    ],
)
def test_engine_errors_are_typed_refusals(status: int, body: object, expected: tuple[str, str], source: Source) -> None:
    text = body if isinstance(body, str) else json.dumps(body)
    with pytest.raises(AdmissionError) as error:
        engine_rows(SELECT, source, executor(FakeHttp(HttpResponse(status, text.encode()))))
    assert refused(error) == expected


@pytest.mark.parametrize(
    ("raised", "expected"),
    [
        (EngineTimeout("read"), ("execution", "timeout")),
        (EngineResourceLimit("body"), ("execution", "resource_limit")),
        (EngineFailure("connect"), ("execution", "engine_error")),
    ],
)
def test_transport_failures_are_typed_refusals(raised: Exception, expected: tuple[str, str], source: Source) -> None:
    with pytest.raises(AdmissionError) as error:
        engine_measure_rows(SELECT, source, executor(FakeHttp(raised)))
    assert refused(error) == expected


@pytest.mark.parametrize(
    "body",
    [
        b"not json",
        b"[]",
        json.dumps({"head": {}, "results": {"bindings": []}}).encode(),
        json.dumps({"head": {"vars": ["member"]}, "results": {}}).encode(),
        json.dumps({"head": {"vars": [1]}, "results": {"bindings": []}}).encode(),
        results(["member"], ["uri"]),
        results(["member"], [{"member": {"type": "triple", "value": "x"}}]),
        results(["member"], [{"member": {"type": "uri"}}]),
        results(["member"], [{"member": {"type": "literal", "value": "x", "datatype": 7}}]),
        b'{"boolean": true}',
    ],
)
def test_a_malformed_results_document_is_malformed_result(body: bytes, source: Source) -> None:
    with pytest.raises(AdmissionError) as error:
        engine_rows(SELECT, source, executor(FakeHttp(HttpResponse(200, body))))
    assert refused(error) == ("execution", "malformed_result")


def test_the_row_cap_refuses_a_longer_result(source: Source) -> None:
    rows = [{"member": {"type": "uri", "value": f"urn:h{i}"}} for i in range(3)]
    run = executor(FakeHttp(HttpResponse(200, results(["member"], rows))), row_cap=2)
    with pytest.raises(AdmissionError) as error:
        engine_rows(SELECT, source, run)
    assert refused(error) == ("execution", "resource_limit")
    two = executor(FakeHttp(HttpResponse(200, results(["member"], rows[:2]))), row_cap=2)
    assert len(engine_rows(SELECT, source, two).rows) == 2


def test_the_result_byte_bound_refuses_a_larger_result(source: Source) -> None:
    big = [{"member": {"type": "literal", "value": "x" * (1024 * 1024)}} for _ in range(5)]
    with pytest.raises(AdmissionError) as error:
        engine_measure_rows(SELECT, source, executor(FakeHttp(HttpResponse(200, results(["member"], big)))))
    assert refused(error) == ("execution", "resource_limit")


def test_a_lone_surrogate_cell_is_invalid_member(source: Source) -> None:
    body = b'{"head": {"vars": ["member"]}, "results": {"bindings": [{"member": {"type": "uri", "value": "\\ud800"}}]}}'
    with pytest.raises(AdmissionError) as error:
        engine_rows(SELECT, source, executor(FakeHttp(HttpResponse(200, body))))
    assert refused(error) == ("execution", "invalid_member")


def test_cells_decode_as_the_local_operations_record_them(source: Source) -> None:
    binding = {
        "i": {"type": "uri", "value": "urn:h1"},
        "s": {"type": "literal", "value": "Metro West"},
        "l": {"type": "literal", "value": "chat", "xml:lang": "fr"},
        "n": {"type": "literal", "value": "0", "datatype": XSD + "int"},
        "t": {"type": "typed-literal", "value": "0.8", "datatype": XSD + "decimal"},
        "b": {"type": "bnode", "value": "b0"},
    }
    columns = ["i", "s", "l", "n", "t", "b", "u"]
    rows = engine_measure_rows(COUNT, source, executor(FakeHttp(HttpResponse(200, results(columns, [binding])))))
    cells = [(cell.kind, cell.value, cell.datatype) for cell in rows.rows[0]]
    assert cells == [
        ("iri", "urn:h1", None),
        ("literal", "Metro West", XSD + "string"),
        ("literal", "chat", "http://www.w3.org/1999/02/22-rdf-syntax-ns#langString"),
        ("literal", "0", XSD + "int"),
        ("literal", "0.8", XSD + "decimal"),
        ("blank", "b0", None),
        ("unbound", None, None),
    ]
    counted = engine_rows(COUNT, source, executor(FakeHttp(HttpResponse(200, results(["n"], [binding])))))
    assert (counted.rows[0][0].value, counted.rows[0][0].datatype) == ("0", XSD + "int")


# Configuration: endpoint, region and row cap, from the Lambda environment.


@pytest.mark.parametrize(
    "environ",
    [
        {},
        {"COA_GRAPH_NEPTUNE_ENDPOINT": "", "AWS_REGION": "us-west-2"},
        {"COA_GRAPH_NEPTUNE_ENDPOINT": "http://host:8182", "AWS_REGION": "us-west-2"},
        {"COA_GRAPH_NEPTUNE_ENDPOINT": "https://host:8182/sparql", "AWS_REGION": "us-west-2"},
        {"COA_GRAPH_NEPTUNE_ENDPOINT": "https://host:8182?x=1", "AWS_REGION": "us-west-2"},
        {"COA_GRAPH_NEPTUNE_ENDPOINT": "https://:8182", "AWS_REGION": "us-west-2"},
        {"COA_GRAPH_NEPTUNE_ENDPOINT": ENDPOINT},
        {"COA_GRAPH_NEPTUNE_ENDPOINT": ENDPOINT, "AWS_REGION": "us-west-2", "COA_GRAPH_ROW_CAP": "0"},
        {"COA_GRAPH_NEPTUNE_ENDPOINT": ENDPOINT, "AWS_REGION": "us-west-2", "COA_GRAPH_ROW_CAP": "many"},
        {"COA_GRAPH_NEPTUNE_ENDPOINT": ENDPOINT, "AWS_REGION": "us-west-2", "COA_GRAPH_ROW_CAP": "100001"},
        {"COA_GRAPH_NEPTUNE_ENDPOINT": ENDPOINT, "AWS_REGION": "us-west-2", "COA_GRAPH_ROW_CAP": "007"},
        {"COA_GRAPH_NEPTUNE_ENDPOINT": "https://c.example", "AWS_REGION": "us-west-2"},
        {"COA_GRAPH_NEPTUNE_ENDPOINT": "https://c.example:99999", "AWS_REGION": "us-west-2"},
        {"COA_GRAPH_NEPTUNE_ENDPOINT": "https://c.example:abc", "AWS_REGION": "us-west-2"},
        {"COA_GRAPH_NEPTUNE_ENDPOINT": "https://c.example:0", "AWS_REGION": "us-west-2"},
    ],
)
def test_a_missing_or_invalid_configuration_is_refused(environ: dict[str, str]) -> None:
    with pytest.raises(NeptuneConfigError):
        NeptuneExecutor.from_env(environ)


def test_the_configuration_from_the_environment() -> None:
    run = NeptuneExecutor.from_env({"COA_GRAPH_NEPTUNE_ENDPOINT": ENDPOINT + "/", "AWS_REGION": "us-east-1"})
    assert (run.endpoint, run.region, run.row_cap) == (ENDPOINT, "us-east-1", 10_000)
    run = NeptuneExecutor.from_env(
        {"COA_GRAPH_NEPTUNE_ENDPOINT": ENDPOINT, "COA_GRAPH_NEPTUNE_REGION": "us-west-2", "AWS_REGION": "us-east-1",
         "COA_GRAPH_ROW_CAP": "500"}
    )  # fmt: skip
    assert (run.region, run.row_cap) == ("us-west-2", 500)


# The real transport, against a local HTTP server.


seen: list[str] = []


class Handler(BaseHTTPRequestHandler):
    def do_POST(self) -> None:  # noqa: N802
        length = int(self.headers["Content-Length"])
        received = self.rfile.read(length)
        seen.append(self.path)
        if self.path == "/slow":
            time.sleep(2.0)
        if self.path == "/redirect":
            self.send_response(302)
            self.send_header("Location", "/ok")
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        if self.path == "/header-drip":
            self.wfile.write(b"HTTP/1.1 200 OK\r\nX-Drip: ")
            for _ in range(12):
                self.wfile.write(b"x")
                self.wfile.flush()
                time.sleep(0.4)
            return
        if self.path == "/drip":
            self.send_response(200)
            self.send_header("Content-Length", "12")
            self.end_headers()
            for _ in range(12):
                self.wfile.write(b"x")
                self.wfile.flush()
                time.sleep(0.4)
            return
        status = 400 if self.path == "/bad" else 200
        payload = b"x" * 4096 if self.path == "/big" else received
        self.send_response(status)
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def log_message(self, *args: object) -> None:
        pass


@pytest.fixture
def server() -> Iterator[str]:
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    yield f"http://127.0.0.1:{httpd.server_address[1]}"
    httpd.shutdown()
    httpd.server_close()


def test_the_transport_posts_and_returns_status_and_body(server: str) -> None:
    response = neptune_executor.urllib_post(server + "/ok", b"query=SELECT", {"X-Test": "1"}, 5.0)
    assert response == HttpResponse(200, b"query=SELECT")
    assert neptune_executor.urllib_post(server + "/bad", b"q", {}, 5.0).status == 400


def test_the_transport_times_out(server: str) -> None:
    with pytest.raises(EngineTimeout):
        neptune_executor.urllib_post(server + "/slow", b"q", {}, 0.3)


def test_the_transport_bounds_the_body(server: str, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(neptune_executor, "MAX_BODY_BYTES", 1024)
    with pytest.raises(EngineResourceLimit):
        neptune_executor.urllib_post(server + "/big", b"q", {}, 5.0)


def test_an_unreachable_endpoint_is_an_engine_failure() -> None:
    with pytest.raises(EngineFailure):
        neptune_executor.urllib_post("http://127.0.0.1:9/sparql", b"q", {}, 2.0)


def test_the_transport_does_not_follow_a_redirect(server: str, source: Source) -> None:
    seen.clear()
    response = neptune_executor.urllib_post(server + "/redirect", b"q", {"Authorization": "x"}, 5.0)
    assert response.status == 302 and seen == ["/redirect"]  # the signed headers go nowhere else
    run = NeptuneExecutor(endpoint=ENDPOINT, region="us-west-2", http=lambda *a: response, signer=fake_signer)
    with pytest.raises(AdmissionError) as error:
        engine_rows(SELECT, source, run)
    assert refused(error) == ("execution", "engine_error")


def test_the_whole_request_meets_the_deadline_against_a_dripping_server(server: str) -> None:
    started = time.monotonic()
    with pytest.raises(EngineTimeout):
        neptune_executor.urllib_post(server + "/drip", b"q", {}, 1.0)
    assert time.monotonic() - started < 3.0  # the drip lasts 4.8 s: the 1 s deadline, not the drip, ends it


def test_a_timed_out_request_does_not_keep_its_worker(server: str) -> None:
    with pytest.raises(EngineTimeout):
        neptune_executor.urllib_post(server + "/drip", b"q", {}, 1.0)
    time.sleep(1.0)
    assert not [thread for thread in threading.enumerate() if thread.name == "coa-neptune-post" and thread.is_alive()]


def test_a_header_drip_does_not_keep_the_worker(server: str) -> None:
    started = time.monotonic()
    with pytest.raises(EngineTimeout):
        neptune_executor.urllib_post(server + "/header-drip", b"q", {}, 1.0)
    assert time.monotonic() - started < 3.0  # the drip lasts 4.8 s: the 1 s deadline, not the drip, ends it
    time.sleep(1.0)
    assert not [thread for thread in threading.enumerate() if thread.name == "coa-neptune-post" and thread.is_alive()]


@pytest.mark.parametrize("budget", [math.nan, math.inf, -math.inf])
def test_a_non_finite_budget_is_refused(budget: float, source: Source) -> None:
    http = FakeHttp()
    request = {"segments": [{"segment": "appAffinity", "params": {"app": ID + "app/youtube", "minScore": 0.8}}],
               "metrics": ["member_count"]}  # fmt: skip
    metrics, sources, measures = (AFFINITY / name for name in ("segments.yaml", "sources.json", "measures.json"))
    result = measure_runtime.execute_measure(
        metrics, sources, measures, request, engine=executor(http), budget_seconds=budget
    )
    assert (result["status"], result["stage"], result["code"]) == ("refused", "configuration", "invalid_type")
    assert http.calls == []


def test_an_https_endpoint_is_reached_over_tls_that_verifies_the_certificate_and_host_name() -> None:
    """Production reaches Neptune over HTTPS; the transport tests above run over plain HTTP on 127.0.0.1."""
    link, path = neptune_executor.connection(f"{ENDPOINT}/sparql", 5.0)
    assert isinstance(link, HTTPSConnection)
    assert path == "/sparql"
    context = link._context
    assert (context.verify_mode, context.check_hostname) == (ssl.CERT_REQUIRED, True)
