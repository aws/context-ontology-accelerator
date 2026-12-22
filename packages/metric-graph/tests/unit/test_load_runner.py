# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""The coa-dev graph load runner: load the pinned affinity file once, then check the 8 flow steps.

The fake endpoint is an RDFLib dataset that answers query= and applies update=, so the runner's load, its guarded
count and the 7 answers run end to end without a cluster; the fake S3 returns the committed load file.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping
from functools import cache
from pathlib import Path
from urllib.parse import parse_qs

import pytest
from rdflib import Dataset
from rdflib.plugins.sparql.algebra import translateUpdate
from rdflib.plugins.sparql.parser import parseUpdate
from rdflib.plugins.sparql.sparql import Update

from coa_metric_graph import load_runner
from coa_metric_graph.neptune_executor import HttpResponse, without_query_hints

AFFINITY = Path(__file__).resolve().parents[2] / "demo" / "affinity"
INSERT = (AFFINITY / "neptune" / "affinity-insert.rq").read_bytes()
ENDPOINT = "https://coa-dev-graph.cluster-example.us-west-2.neptune.amazonaws.com:8182"
URI = "s3://example-graph-load/neptune-load/affinity-insert.rq"


def environment(sha: str = hashlib.sha256(INSERT).hexdigest()) -> dict[str, str]:
    return {
        "COA_GRAPH_NEPTUNE_ENDPOINT": ENDPOINT,
        "AWS_REGION": "us-west-2",
        "COA_GRAPH_DEMO_DIR": str(AFFINITY),
        "COA_GRAPH_LOAD_S3_URI": URI,
        "COA_GRAPH_LOAD_SHA256": sha,
    }


@cache
def translated_update(text: str) -> Update:
    """rdflib's translation of a large INSERT DATA is quadratic in its triples, so each text is translated once."""
    return translateUpdate(parseUpdate(text))


class Endpoint:
    """A SPARQL endpoint over an RDFLib dataset: query= answers, update= applies; every call recorded."""

    def __init__(self, status: int = 200) -> None:
        self.dataset = Dataset()
        self.calls: list[tuple[str, str]] = []
        self.update_status = status

    def __call__(self, url: str, body: bytes, headers: Mapping[str, str], timeout_seconds: float) -> HttpResponse:
        assert url == f"{ENDPOINT}/sparql" and headers["Authorization"] == "signed" and timeout_seconds > 0
        [(kind, [text])] = parse_qs(body.decode("ascii"), strict_parsing=True).items()
        self.calls.append((kind, text))
        if kind == "update":
            if self.update_status == 200:
                self.dataset.update(translated_update(text))
            return HttpResponse(
                self.update_status, b'{"code": "BadRequestException"}' if self.update_status != 200 else b"{}"
            )
        answer = self.dataset.query(without_query_hints(text)).serialize(format="json")
        assert isinstance(answer, bytes)
        return HttpResponse(200, answer)


def signer(url: str, body: bytes, headers: Mapping[str, str]) -> dict[str, str]:
    return {**headers, "Authorization": "signed"}


def fetched(content: bytes = INSERT) -> tuple[list[tuple[str, str]], load_runner.Fetch]:
    seen: list[tuple[str, str]] = []

    def fetch(uri: str, region: str) -> bytes:
        seen.append((uri, region))
        return content

    return seen, fetch


GRAPH = "<https://example.test/affinity/graph>"
H01 = "<https://example.test/affinity/id/hh/H01>"
DMA = "<https://example.test/affinity/schema/dma>"
INSERT_TEXT = INSERT.decode("ascii")
SMALL_INSERT = f'INSERT DATA {{\n  GRAPH {GRAPH} {{\n    {H01} {DMA} "Metro West" .\n    {H01} {DMA} "x" .\n  }}\n}}\n'
NOT_ONE_INSERT = {  # anything but one INSERT DATA into the affinity graph is refused
    "then_drop_all": SMALL_INSERT + " ; DROP ALL",
    "then_clear_default": SMALL_INSERT + " ; CLEAR DEFAULT",
    "then_drop_graph": SMALL_INSERT + f" ; DROP GRAPH {GRAPH}",
    "then_load": SMALL_INSERT + f" ; LOAD <https://evil.test/x.nt> INTO GRAPH {GRAPH}",
    "then_default_insert": SMALL_INSERT + f' ; INSERT DATA {{ {H01} {DMA} "x" }}',
    "then_copy_all": SMALL_INSERT + f" ; INSERT {{ GRAPH {GRAPH} {{ ?s ?p ?o }} }} WHERE {{ GRAPH ?g {{ ?s ?p ?o }} }}",
    "two_inserts": SMALL_INSERT + " ; " + SMALL_INSERT,
    "default_graph_triple": f'INSERT DATA {{ {H01} {DMA} "x" . GRAPH {GRAPH} {{ {H01} {DMA} "y" }} }}',
    "other_graph": f'INSERT DATA {{ GRAPH <urn:other> {{ {H01} {DMA} "x" }} }}',
    "insert_where": f"INSERT {{ GRAPH {GRAPH} {{ ?s {DMA} ?o }} }} WHERE {{ GRAPH {GRAPH} {{ ?s {DMA} ?o }} }}",
    "delete_data": f'DELETE DATA {{ GRAPH {GRAPH} {{ {H01} {DMA} "Metro West" }} }}',
    "not_sparql": "INSERT DATA {",
    "comment_cr_then_drop": SMALL_INSERT + " # c\r; DROP ALL",  # rdflib reads one comment, SPARQL two operations
    "carriage_return": SMALL_INSERT.replace("\n", "\r\n", 1),
    "comment": SMALL_INSERT + "# a comment\n",
    "unicode_escape_in_iri": SMALL_INSERT.replace("<https://example.test/affinity/graph>",
                                                 "<https://example.test/affinity/gr\\u0061ph>", 1),
    "control_character": SMALL_INSERT + "\x0b",
    "non_ascii": SMALL_INSERT.replace("Metro West", "Metro W\u00e9st", 1),
    "empty": "",  # refused, not raised
    "unknown_prefix": f'INSERT DATA {{ GRAPH undefined:g {{ {H01} {DMA} "x" }} }}',
    "empty_insert": "INSERT DATA { }",
    "empty_graph_insert": f"INSERT DATA {{ GRAPH {GRAPH} {{ }} }}",
}  # fmt: skip


def test_the_affinity_graph_is_loaded_the_flow_answers_and_a_second_run_changes_nothing() -> None:
    endpoint = Endpoint()
    seen, fetch = fetched()
    report = load_runner.run(environment(), http=endpoint, signer=signer, fetch=fetch)
    assert seen == [(URI, "us-west-2")]
    assert (report["status"], report["loaded"], report["load_sha256"]) == ("ok", True, load_runner.LOAD_SHA256)
    assert (report["passed"], report["total"], report["shown_query_is_sent"]) == (7, 7, True)
    kinds = [kind for kind, _ in endpoint.calls]
    assert kinds == ["update"] + ["query"] * 6  # the load, then the 6 answered steps; nothing else
    assert endpoint.calls[0][1] == INSERT_TEXT and len(endpoint.dataset) == 1476
    steps = report["steps"]
    assert isinstance(steps, dict) and all(step["ok"] for step in steps.values())
    assert steps["7_refusal"]["executions"] == 0 and steps["1_single"]["executions"] == 1
    assert "before" not in report and "after" not in report
    json.dumps(report)  # the Lambda returns it as JSON

    # A second run is the same load and changes nothing.
    endpoint.dataset.update(f'INSERT DATA {{ GRAPH {GRAPH} {{ {H01} <urn:foreign> "kept" }} }}')
    report = load_runner.run(environment(), http=endpoint, signer=signer, fetch=fetched()[1])
    assert (report["status"], report["passed"]) == ("ok", 7)
    assert len(endpoint.dataset) == 1477  # INSERT DATA adds nothing twice and removes nothing


def test_the_pin_is_in_the_code() -> None:
    assert load_runner.LOAD_SHA256 == "a97c34ae1f9d89ccac5c3512241d23b469881404dbf899e599325d76fb990a2d"
    assert hashlib.sha256(INSERT).hexdigest() == load_runner.LOAD_SHA256


@pytest.mark.parametrize("name", sorted(NOT_ONE_INSERT))
def test_an_object_pinned_only_by_the_environment_sends_nothing(name: str) -> None:
    content = NOT_ONE_INSERT[name].encode("utf-8")
    endpoint = Endpoint()
    report = load_runner.run(
        environment(hashlib.sha256(content).hexdigest()), http=endpoint, signer=signer, fetch=fetched(content)[1]
    )
    assert report["status"] in ("error", "refused") and endpoint.calls == []


@pytest.mark.parametrize("name", sorted(NOT_ONE_INSERT))
def test_only_one_insert_data_into_the_affinity_graph_is_accepted(name: str) -> None:
    with pytest.raises(load_runner.RunnerError) as error:
        load_runner.insert_only(NOT_ONE_INSERT[name])
    assert error.value.status == "refused"


def test_the_committed_load_file_is_one_insert_data_into_the_affinity_graph() -> None:
    assert load_runner.insert_only(INSERT_TEXT) == 1476


def test_the_insert_the_refused_variants_start_from_is_accepted() -> None:
    assert load_runner.insert_only(SMALL_INSERT) == 2


def test_a_load_object_that_does_not_match_the_pin_sends_nothing() -> None:
    endpoint = Endpoint()
    report = load_runner.run(environment(), http=endpoint, signer=signer, fetch=fetched(INSERT + b"\n")[1])
    assert report["status"] == "refused" and "sha256" in str(report["message"])
    assert endpoint.calls == []


def test_a_failed_load_is_reported_and_not_verified() -> None:
    endpoint = Endpoint(status=400)
    report = load_runner.run(environment(), http=endpoint, signer=signer, fetch=fetched()[1])
    assert (report["status"], report["loaded"]) == ("failed", False)
    assert "HTTP 400" in str(report["message"]) and "steps" not in report
    assert [kind for kind, _ in endpoint.calls] == ["update"]


@pytest.mark.parametrize("missing", ["COA_GRAPH_DEMO_DIR", "COA_GRAPH_LOAD_S3_URI", "COA_GRAPH_LOAD_SHA256",
                                     "COA_GRAPH_NEPTUNE_ENDPOINT"])  # fmt: skip
def test_a_missing_setting_is_an_error_before_any_call(missing: str) -> None:
    environ = environment()
    del environ[missing]
    endpoint = Endpoint()
    seen, fetch = fetched()
    report = load_runner.run(environ, http=endpoint, signer=signer, fetch=fetch)
    assert report["status"] == "error" and missing in str(report["message"])
    assert endpoint.calls == [] and seen == []


@pytest.mark.parametrize("event", [{"sparql": "DROP ALL"}, {"load": True}, [], "load", 1])
def test_the_handler_takes_no_parameters(event: object, monkeypatch: pytest.MonkeyPatch) -> None:
    def never(*args: object, **kwargs: object) -> dict[str, object]:
        raise AssertionError("ran")

    monkeypatch.setattr(load_runner, "run", never)
    report = load_runner.handler(event, None)
    assert report["status"] == "refused"


@pytest.mark.parametrize("event", [{}, None])
def test_the_handler_runs_on_an_empty_event(event: object, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(load_runner, "run", lambda environ: {"status": "ok"})
    assert load_runner.handler(event, None) == {"status": "ok"}


@pytest.mark.parametrize("uri", ["https://bucket/key", "s3://", "s3://bucket", "s3://bucket/"])
def test_the_load_uri_must_name_an_s3_object(uri: str) -> None:
    environ = {**environment(), "COA_GRAPH_LOAD_S3_URI": uri}
    endpoint = Endpoint()
    report = load_runner.run(environ, http=endpoint, signer=signer, fetch=fetched()[1])
    assert report["status"] == "error" and endpoint.calls == []


@pytest.mark.parametrize("name", sorted(NOT_ONE_INSERT))
def test_with_the_code_pin_on_a_bad_object_the_parse_still_sends_nothing(
    name: str, monkeypatch: pytest.MonkeyPatch
) -> None:  # the parse in the run path, not only the digest, refuses
    content = NOT_ONE_INSERT[name].encode("utf-8")
    monkeypatch.setattr(load_runner, "LOAD_SHA256", hashlib.sha256(content).hexdigest())
    endpoint = Endpoint()
    report = load_runner.run(
        environment(hashlib.sha256(content).hexdigest()), http=endpoint, signer=signer, fetch=fetched(content)[1]
    )
    assert report["status"] == "refused" and endpoint.calls == []


def test_a_wrong_environment_pin_fetches_nothing() -> None:  # refused before any call
    seen, fetch = fetched()
    endpoint = Endpoint()
    report = load_runner.run(environment("0" * 64), http=endpoint, signer=signer, fetch=fetch)
    assert report["status"] == "refused" and seen == [] and endpoint.calls == []
