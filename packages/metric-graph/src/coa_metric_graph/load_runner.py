# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""The coa-dev graph load runner: load the synthetic affinity graph once, then check the deployed flow.

Its one entry point is handler(event, context), and it takes no parameters: everything comes from the environment the
deployment sets. It reads the load object from S3 and sends it only if its sha256 is the reviewed file's, pinned here
(an environment pin must equal it), and it parses as exactly one INSERT DATA whose every quad is in the affinity graph.
INSERT DATA is idempotent, so it counts nothing first. Then it answers the flow's 7
steps through deployed.evaluate_graph and checks step 8: every answered step's shown query is the text sent. It sends
nothing else, and returns a JSON report; an expected failure raises nothing.
"""

from __future__ import annotations

import dataclasses
import hashlib
import json
import os
import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlencode, urlsplit

from botocore.exceptions import BotoCoreError, ClientError
from botocore.session import get_session
from rdflib import URIRef
from rdflib.plugins.sparql.algebra import translateUpdate

from coa_metric_graph.deployed import evaluate_graph
from coa_metric_graph.neptune_executor import (
    Http,
    NeptuneConfigError,
    NeptuneExecutor,
    Signer,
    failure,
    sigv4_signer,
    urllib_post,
)
from coa_metric_graph.remote_engine import EngineFailure, EngineTimeout, GuardedQuery
from coa_metric_graph.sparql_parsing import parse_update

GRAPH = "https://example.test/affinity/graph"
LOAD_SHA256 = "a97c34ae1f9d89ccac5c3512241d23b469881404dbf899e599325d76fb990a2d"  # neptune/affinity-insert.rq
DEMO_DIR_ENV = "COA_GRAPH_DEMO_DIR"
LOAD_URI_ENV = "COA_GRAPH_LOAD_S3_URI"
LOAD_SHA_ENV = "COA_GRAPH_LOAD_SHA256"
LOAD_MAX_BYTES = 1024 * 1024
UPDATE_TIMEOUT_SECONDS = 25.0
STEP_BUDGET_SECONDS = 20.0
SHA256 = re.compile(r"[0-9a-f]{64}")
CATALOG = ("segments.yaml", "sources.json", "measures.json")
Fetch = Callable[[str, str], bytes]
Report = dict[str, object]


class RunnerError(Exception):
    """An expected failure, reported with its status: error (settings), refused (load object, graph), failed."""

    def __init__(self, status: str, message: str) -> None:
        """Carry the report status."""
        super().__init__(message)
        self.status = status


@dataclass(frozen=True)
class Settings:
    """The runner's environment, validated."""

    demo_dir: Path
    load_uri: str
    load_sha256: str
    executor: NeptuneExecutor


class Recording:
    """The executor, recording the text of every query it is asked to send."""

    def __init__(self, engine: NeptuneExecutor) -> None:
        """Wrap one executor."""
        self.engine = engine
        self.sent: list[str] = []

    @property
    def row_cap(self) -> int:
        """The executor's row cap."""
        return self.engine.row_cap

    def select(self, query: GuardedQuery, timeout_seconds: float) -> bytes:
        """Record, then send through the executor (which re-checks the query)."""
        self.sent.append(query.query)
        return self.engine.select(query, timeout_seconds)


def s3_object(uri: str) -> tuple[str, str]:
    """The bucket and key of an s3://bucket/key URI."""
    parts = urlsplit(uri)
    key = parts.path.lstrip("/")
    if parts.scheme != "s3" or not parts.netloc or not key or key.endswith("/"):
        raise RunnerError("error", f"{LOAD_URI_ENV} must be s3://<bucket>/<key>")
    return parts.netloc, key


def s3_fetch(uri: str, region: str) -> bytes:
    """The load object's bytes, at most LOAD_MAX_BYTES + 1."""
    bucket, key = s3_object(uri)
    try:
        client: Any = get_session().create_client("s3", region_name=region)  # botocore-stubs types no operations
        body = client.get_object(Bucket=bucket, Key=key)["Body"]
        content: bytes = body.read(LOAD_MAX_BYTES + 1)
    except (BotoCoreError, ClientError) as error:
        raise RunnerError("failed", f"the load object could not be read ({type(error).__name__})") from None
    return content


def settings(environ: Mapping[str, str], http: Http, signer: Signer | None) -> Settings:
    """The validated settings, before any call."""
    for name in (DEMO_DIR_ENV, LOAD_URI_ENV, LOAD_SHA_ENV):
        if not environ.get(name):
            raise RunnerError("error", f"{name} is not set")
    s3_object(environ[LOAD_URI_ENV])
    if not SHA256.fullmatch(environ[LOAD_SHA_ENV]):
        raise RunnerError("error", f"{LOAD_SHA_ENV} must be a lowercase hex sha256")
    if environ[LOAD_SHA_ENV] != LOAD_SHA256:
        raise RunnerError("refused", f"{LOAD_SHA_ENV} is not the reviewed load file's sha256 {LOAD_SHA256}")
    try:
        executor = NeptuneExecutor.from_env(environ)
    except NeptuneConfigError as error:
        raise RunnerError("error", str(error)) from None
    return Settings(
        demo_dir=Path(environ[DEMO_DIR_ENV]),
        load_uri=environ[LOAD_URI_ENV],
        load_sha256=LOAD_SHA256,
        executor=dataclasses.replace(executor, http=http, signer=signer),
    )


def load_text(config: Settings, fetch: Fetch) -> str:
    """The load object's text: the pinned bytes, one INSERT DATA into the affinity graph only."""
    content = fetch(config.load_uri, config.executor.region)
    if len(content) > LOAD_MAX_BYTES:
        raise RunnerError("refused", "the load object is larger than 1 MiB")
    if hashlib.sha256(content).hexdigest() != LOAD_SHA256:
        raise RunnerError("refused", "the load object's sha256 is not the reviewed load file's")
    try:
        text = content.decode("ascii")
    except UnicodeDecodeError:
        raise RunnerError("refused", "the load object is not ASCII") from None
    insert_only(text)
    return text


def plain_text(text: str) -> None:
    """Printable ASCII, newline and tab only, with no backslash, so no escape or carriage return."""
    if any(not (" " <= char <= "~" or char in "\n\t") or char == "\\" for char in text):
        raise RunnerError("refused", "the load object holds a character outside printable ASCII, or an escape")


def no_comment(text: str) -> None:
    """No # outside an IRI or a string: a comment could hide an operation from one parser and not another."""
    closing = ""
    for char in text:
        if closing:
            closing = "" if char == closing else closing
        elif char == "<":
            closing = ">"
        elif char in "\"'":
            closing = char
        elif char == "#":
            raise RunnerError("refused", "the load object holds a comment")


def insert_only(text: str) -> int:
    """The number of quads, if the text is exactly one INSERT DATA whose every quad is in the affinity graph."""
    plain_text(text)
    no_comment(text)
    try:
        operations = list(translateUpdate(parse_update(text)).algebra)
    except Exception:  # rdflib raises bare Exception and AttributeError too; any failure is a refusal
        raise RunnerError("refused", "the load object is not a SPARQL update") from None
    one = operations[0] if len(operations) == 1 else None
    quads = one.get("quads") if one is not None and one.name == "InsertData" else None
    if one is None or not isinstance(quads, dict) or one.get("triples") or set(quads) != {URIRef(GRAPH)}:
        raise RunnerError("refused", f"the load object must be exactly one INSERT DATA into <{GRAPH}> only")
    return sum(len(triples) for triples in quads.values())


def send_update(config: Settings, text: str) -> None:
    """One signed POST update= of the load text."""
    executor = config.executor
    url = f"{executor.endpoint}/sparql"
    body = urlencode({"update": text}).encode("ascii")
    headers = {"Content-Type": "application/x-www-form-urlencoded"}
    try:
        signed = (executor.signer or sigv4_signer(executor.region))(url, body, headers)
        response = executor.http(url, body, signed, UPDATE_TIMEOUT_SECONDS)
    except (EngineTimeout, EngineFailure) as error:
        raise RunnerError("failed", f"the load failed ({type(error).__name__}: {error})") from None
    if response.status != 200:
        raise RunnerError("failed", f"the load failed ({failure(response)})")


def outcome(result: Mapping[str, object]) -> dict[str, object]:
    """An answer in the expected file's shape."""
    if result["status"] != "ok":
        return {key: result[key] for key in ("status", "stage", "code")}
    if "members" in result:
        members = result["members"]
        return {"status": "ok", "members": [item["value"] for item in members]} if isinstance(members, list) else {}
    return {"status": "ok", **({"groups": result["groups"]} if "groups" in result else {"value": result["value"]})}


def verify(config: Settings) -> Report:
    """The 7 flow steps through evaluate_graph, each against its expected answer, and step 8."""
    expected = json.loads((config.demo_dir / "DEPLOYED_FLOW_EXPECTED.json").read_text())
    metrics, sources, measures = (config.demo_dir / "prototype" / name for name in CATALOG)
    steps: dict[str, dict[str, object]] = {}
    shown_is_sent = True
    for name, call in expected["calls"].items():
        engine = Recording(config.executor)
        result = evaluate_graph(metrics, sources, measures, call["request"], executor=engine,
                                budget_seconds=STEP_BUDGET_SECONDS)  # fmt: skip
        shown = [result["query"]] if result["status"] == "ok" else []
        shown_is_sent = shown_is_sent and engine.sent == shown
        observed = outcome(result)
        steps[name] = {
            "ok": observed == call["expected"] and engine.sent == shown,
            "observed": observed,
            "expected": call["expected"],
            "executions": len(engine.sent),
            "query_sha256": [hashlib.sha256(text.encode("utf-8")).hexdigest() for text in engine.sent],
        }
    passed = sum(1 for step in steps.values() if step["ok"])
    return {"steps": steps, "passed": passed, "total": len(steps), "shown_query_is_sent": shown_is_sent}


def load_and_verify(config: Settings, text: str, report: Report) -> None:
    """The one load (idempotent), then the flow's checks; fills the report."""
    report["loaded"] = False
    send_update(config, text)
    report["loaded"] = True
    report.update(verify(config))
    complete = report["passed"] == report["total"] and report["shown_query_is_sent"]
    report["status"] = "ok" if complete else "failed"


def run(
    environ: Mapping[str, str], *, http: Http = urllib_post, signer: Signer | None = None, fetch: Fetch = s3_fetch
) -> Report:
    """Load once and verify; an expected failure is a report with its status and message."""
    report: Report = {"graph": GRAPH}
    try:
        config = settings(environ, http, signer)
        report["load_uri"], report["load_sha256"] = config.load_uri, config.load_sha256
        load_and_verify(config, load_text(config, fetch), report)
    except RunnerError as error:
        report.update(status=error.status, message=str(error))
    return report


def handler(event: object, context: object) -> Report:
    """The Lambda entry point; any event other than {} (or none) is refused before anything runs."""
    if event is not None and event != {}:
        return {"status": "refused", "message": "the load runner takes no parameters; invoke it with {}"}
    return run(os.environ)
