# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""IAM SigV4 SPARQL executor for a Neptune cluster: POST query= to <endpoint>/sparql over HTTPS.

It sends only a GuardedQuery, re-checked by the firewall just before the POST (remote_engine.recheck), with Neptune's
queryTimeout hint and optional joinOrder hint opening its WHERE group. The executor checks their parsed placement.
The HTTP layer and signer are injectable. Their defaults are urllib with a whole-request deadline and botocore SigV4
with the runtime credentials.
"""

from __future__ import annotations

import contextlib
import json
import math
import os
import queue
import re
import socket
import ssl
import threading
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from http.client import HTTPConnection, HTTPException, HTTPResponse, HTTPSConnection
from typing import NamedTuple
from urllib.parse import urlencode, urlsplit

from botocore.auth import SigV4Auth
from botocore.awsrequest import AWSRequest
from botocore.credentials import Credentials
from botocore.session import get_session
from rdflib import URIRef, Variable
from rdflib.plugins.sparql.parserutils import CompValue

from coa_metric_graph.models import AdmissionError
from coa_metric_graph.query_firewall import NEPTUNE_HINTS, PARSE_ERRORS
from coa_metric_graph.remote_engine import (
    EngineFailure,
    EngineResourceLimit,
    EngineTimeout,
    GuardedQuery,
    recheck,
)
from coa_metric_graph.sparql_parsing import parse_query, query_algebra

ENDPOINT_ENV = "COA_GRAPH_NEPTUNE_ENDPOINT"
REGION_ENV = "COA_GRAPH_NEPTUNE_REGION"
ROW_CAP_ENV = "COA_GRAPH_ROW_CAP"
DEFAULT_ROW_CAP = 10_001  # one past a full default members read (10,000), which shows there are more
MAX_ROW_CAP = 100_000
MAX_BODY_BYTES = 16 * 1024 * 1024
CHUNK_BYTES = 64 * 1024
TLS = ssl.create_default_context()
TIMEOUT_CODES = frozenset({"TimeLimitExceededException"})
_WHERE = re.compile(r"\bWHERE\s*\{", re.IGNORECASE)


def with_query_timeout(text: str, timeout_seconds: float) -> str:
    """The checked text with Neptune's per-query timeout, so the server stops at the deadline the caller waits for.

    Without it a query the caller has given up on runs on to the cluster's own limit. The hint is the first triple of
    the outermost WHERE group (where Neptune reads it); a text with no WHERE group is sent as it is.
    """
    found = _WHERE.search(text)
    if found is None:
        return text
    millis = max(1, math.ceil(timeout_seconds * 1000))
    hint = f" <{NEPTUNE_HINTS}Query> <{NEPTUNE_HINTS}queryTimeout> {millis} ."
    return text[: found.end()] + hint + text[found.end() :]


JOIN_ORDER_SETTING = "METRIC_GRAPH_JOIN_ORDER"  # "false", "0" or "no" leaves the join order to Neptune's planner


def with_join_order(text: str, *, anchored: bool) -> str:
    """Add Neptune's joinOrder "Ordered" hint to an anchored read; any other text is unchanged.

    The hint makes the read start from the anchor's constant instead of every member of the class. ``anchored`` is the
    compiled spec's anchor, carried with the guarded query; the text itself is never searched for one, so a string
    literal cannot turn the hint on.
    """
    found = _WHERE.search(text)
    if not join_order_on() or not anchored or found is None:
        return text
    hint = f' <{NEPTUNE_HINTS}Query> <{NEPTUNE_HINTS}joinOrder> "Ordered" .'
    return text[: found.end()] + hint + text[found.end() :]


_HINT_TRIPLE = re.compile(
    r"\s*<" + re.escape(NEPTUNE_HINTS) + r"[^>]*>\s*<" + re.escape(NEPTUNE_HINTS) + r"[^>]*>\s*[^\s.]+\s*\."
)


def without_query_hints(text: str) -> str:
    """The text as an engine without Neptune's hints evaluates it: the hint triples removed, as Neptune reads them."""
    return _HINT_TRIPLE.sub("", text)


RESOURCE_CODES = frozenset({"MemoryLimitExceededException"})
SERVER_TIMEOUT_MARGIN_MS = 1000
TIMEOUT_HINT = (URIRef(NEPTUNE_HINTS + "Query"), URIRef(NEPTUNE_HINTS + "queryTimeout"))


class HttpResponse(NamedTuple):
    """A status and a (bounded) body."""

    status: int
    body: bytes


Http = Callable[[str, bytes, Mapping[str, str], float], HttpResponse]
Signer = Callable[[str, bytes, Mapping[str, str]], dict[str, str]]


class NeptuneConfigError(ValueError):
    """The executor's endpoint, region or row cap is missing or invalid."""


def bounded_body(response: HTTPResponse, started: float, timeout_seconds: float) -> bytes:
    """Read the body in chunks within the whole-request deadline and the body bound."""
    chunks, size = [], 0
    while chunk := response.read1(CHUNK_BYTES):  # returns what one receive brings, so the deadline is seen
        size += len(chunk)
        if size > MAX_BODY_BYTES:
            raise EngineResourceLimit("the engine result exceeds the body bound")
        if time.monotonic() - started > timeout_seconds:
            raise EngineTimeout("the engine result arrived after the deadline")
        chunks.append(chunk)
    return b"".join(chunks)


def connection(url: str, timeout_seconds: float) -> tuple[HTTPConnection, str]:
    """One connection to the URL's host and its path; HTTPS verifies the certificate and the host name."""
    parts = urlsplit(url)
    if parts.scheme == "https":
        secure = HTTPSConnection(parts.hostname or "", parts.port, timeout=timeout_seconds, context=TLS)
        return secure, parts.path or "/"
    return HTTPConnection(parts.hostname or "", parts.port, timeout=timeout_seconds), parts.path or "/"


def post_once(
    link: HTTPConnection, path: str, body: bytes, headers: Mapping[str, str], timeout_seconds: float
) -> HttpResponse:
    """POST once; any status is returned (no redirect is followed); a timeout or failure is raised."""
    started = time.monotonic()
    try:
        link.request("POST", path, body=body, headers=dict(headers))
        response = link.getresponse()
        return HttpResponse(response.status, bounded_body(response, started, timeout_seconds))
    except TimeoutError:
        raise EngineTimeout("no answer before the deadline") from None
    except (OSError, HTTPException) as error:
        raise EngineFailure(f"connection failed ({type(error).__name__})") from None
    finally:
        link.close()


def abort(link: HTTPConnection) -> None:
    """Shut the connection's socket down, so a worker blocked in a receive returns."""
    sock = link.sock
    if sock is not None:
        with contextlib.suppress(OSError):
            sock.shutdown(socket.SHUT_RDWR)


def urllib_post(url: str, body: bytes, headers: Mapping[str, str], timeout_seconds: float) -> HttpResponse:
    """post_once in a worker, waited for at most the deadline: the whole request, not each socket read.

    At the deadline the connection is shut down, so the worker ends instead of waiting on a dripping server.
    """
    link, path = connection(url, timeout_seconds)
    outcome: queue.Queue[HttpResponse | Exception] = queue.Queue(maxsize=1)

    def work() -> None:
        try:
            outcome.put(post_once(link, path, body, headers, timeout_seconds))
        except Exception as error:  # handed to the caller as it is
            outcome.put(error)

    threading.Thread(target=work, name="coa-neptune-post", daemon=True).start()
    try:
        result = outcome.get(timeout=timeout_seconds)
    except queue.Empty:
        abort(link)
        raise EngineTimeout("no complete answer before the deadline") from None
    if isinstance(result, Exception):
        raise result
    return result


def runtime_credentials() -> Credentials | None:
    """The runtime's AWS credentials (botocore's default chain)."""
    found: Credentials | None = get_session().get_credentials()
    return found


def sigv4_signer(region: str, credentials: Credentials | None = None) -> Signer:
    """SigV4 for the neptune-db service in the region, with the given or the runtime's credentials."""

    def sign(url: str, body: bytes, headers: Mapping[str, str]) -> dict[str, str]:
        found = credentials or runtime_credentials()
        if found is None:
            raise EngineFailure("no AWS credentials for SigV4")
        request = AWSRequest(method="POST", url=url, data=body, headers=dict(headers))
        SigV4Auth(found.get_frozen_credentials(), "neptune-db", region).add_auth(request)
        return dict(request.headers.items())

    return sign


def failure(response: HttpResponse) -> Exception:
    """Neptune's error code as the engine exception the runtime maps to a typed refusal."""
    try:
        code = json.loads(response.body).get("code")
    except (ValueError, AttributeError, UnicodeDecodeError):
        code = None
    if code in TIMEOUT_CODES:
        return EngineTimeout(code)
    if code in RESOURCE_CODES:
        return EngineResourceLimit(code)
    return EngineFailure(f"HTTP {response.status}{f' {code}' if isinstance(code, str) else ''}")


def endpoint_url(value: str) -> str:
    """An https://host[:port] cluster endpoint, without a path, query or credentials."""
    parts = urlsplit(value.strip().rstrip("/"))
    if parts.scheme != "https" or not parts.hostname or parts.path or parts.query or parts.fragment:
        raise NeptuneConfigError(f"{ENDPOINT_ENV} must be https://<cluster endpoint>[:port]")
    if parts.username or parts.password:
        raise NeptuneConfigError(f"{ENDPOINT_ENV} must not carry credentials")
    try:
        port = parts.port
    except ValueError:
        port = None
    if port is None or not 1 <= port <= 65535:
        raise NeptuneConfigError(f"{ENDPOINT_ENV} must name the cluster port (8182 by default)")
    return parts.geturl()


def server_timeout_ms(timeout_seconds: float) -> int:
    """The per-query timeout Neptune enforces: below the whole-request deadline, so the engine gives up first."""
    deadline_ms = timeout_seconds * 1000
    return max(1, int(max(deadline_ms - SERVER_TIMEOUT_MARGIN_MS, deadline_ms / 2)))


def where_group(text: str) -> int:
    """The offset of the first ``{`` outside a literal, an IRI, a comment and parentheses; -1 when there is none."""
    depth, at, quote = 0, 0, ""
    while at < len(text):
        char = text[at]
        if quote:
            if char == "\\":
                at += 2
            elif text.startswith(quote, at):
                at, quote = at + len(quote), ""
            else:
                at += 1
            continue
        if char in "\"'":
            quote = text[at : at + 3] if text[at : at + 3] in ('"""', "'''") else char
            at += len(quote)
            continue
        if char == "<" and (end := text.find(">", at)) != -1 and not any(c.isspace() for c in text[at:end]):
            at = end
        elif char == "#":
            at = len(text) if (end := text.find("\n", at)) == -1 else end
        elif char in "()":
            depth += 1 if char == "(" else -1
        elif char == "{" and depth == 0:
            return at
        at += 1
    return -1


def _outer_triples(text: str) -> list[list[object]]:
    """The first triples of the outer WHERE, preserving predicate paths and RDF literal types."""
    first = parse_query(text)[1].where.part[0]
    return [row.as_list() for row in first.triples] if first.name == "TriplesBlock" else []


def join_order_on() -> bool:
    """Whether the operator left the joinOrder hint on (``METRIC_GRAPH_JOIN_ORDER``, default on)."""
    return os.environ.get(JOIN_ORDER_SETTING, "true").strip().lower() not in {"false", "0", "no"}


def timed(text: str, timeout_ms: int, *, anchored: bool | None = None, dfe: bool = False) -> str:
    """Insert only executor-owned triples at the start of the rechecked query's outer WHERE.

    The hints are the server timeout, joinOrder "Ordered" for an anchored read and useDFE for a flat read. ``anchored``
    and ``dfe`` are the compiled spec's decisions carried with the guarded query; with ``anchored`` left out the text's
    own anchor shape decides. The hinted text is parsed again and sent only when its outer WHERE starts with exactly
    these triples, so a hint can never land in an inner group.
    """
    hints = f"<{TIMEOUT_HINT[0]}> <{TIMEOUT_HINT[1]}> {int(timeout_ms)} ."
    ordered = needs_join_order(text) if anchored is None else anchored
    if ordered and join_order_on():
        hints += f'  <{NEPTUNE_HINTS}Query> <{NEPTUNE_HINTS}joinOrder> "Ordered" .'
    if dfe:
        hints += f"  <{NEPTUNE_HINTS}Query> <{NEPTUNE_HINTS}useDFE> true ."
    at = where_group(text)
    hinted = f"{text[: at + 1]} {hints} {text[at + 1 :]}"
    try:
        # The original passed the firewall, which refuses caller hints and data triples outside GRAPH.
        # Compare the parsed outer triples, including every value and RDF type.
        expected = _outer_triples(f"SELECT * WHERE {{ {hints} }}")
        if at >= 0 and expected and _outer_triples(hinted) == expected:
            return hinted
    except (*PARSE_ERRORS, AttributeError, IndexError):
        pass
    raise AdmissionError("guard", "unsupported_query", "The engine hints cannot be added to the outer WHERE group")


_ANCHORED = re.compile(r"GRAPH <[^<>\s]+> \{\s*\{ SELECT DISTINCT \?member WHERE \{")


def _has_anchor(node: object) -> bool:
    """A fixed graph whose first pattern is the compiler's distinct-member subquery."""
    if isinstance(node, CompValue):
        if node.name == "Graph" and isinstance(node.term, URIRef):
            first = node.p
            while isinstance(first, CompValue):
                if first.name == "Join":
                    first = first.p1
                elif first.name in ("Filter", "Extend"):
                    first = first.p
                else:
                    break
            if (
                isinstance(first, CompValue)
                and first.name == "ToMultiSet"
                and getattr(first.p, "name", "") == "Distinct"
                and getattr(first.p.p, "name", "") == "Project"
                and [Variable("member")] == first.p.p.PV
            ):
                return True
        return any(_has_anchor(value) for key, value in node.items() if key != "_vars")
    if isinstance(node, (list, tuple)):
        return any(_has_anchor(value) for value in node)
    return False


def needs_join_order(text: str) -> bool:
    """Whether the compiler placed its selective member anchor first."""
    if _ANCHORED.search(text) is None:
        return False
    try:
        return _has_anchor(query_algebra(text))
    except PARSE_ERRORS:
        return False


def parsed_row_cap(value: str | None) -> int:
    """The configured row cap, 1 to MAX_ROW_CAP (default DEFAULT_ROW_CAP)."""
    if value is None:
        return DEFAULT_ROW_CAP
    if not value.isascii() or not value.isdecimal() or value != str(int(value)) or not 1 <= int(value) <= MAX_ROW_CAP:
        raise NeptuneConfigError(f"{ROW_CAP_ENV} must be an integer from 1 to {MAX_ROW_CAP}")
    return int(value)


@dataclass(frozen=True)
class NeptuneExecutor:
    """Sends a guarded SELECT to one Neptune cluster and returns the SPARQL 1.1 JSON results document."""

    endpoint: str
    region: str
    row_cap: int = DEFAULT_ROW_CAP
    http: Http = urllib_post
    signer: Signer | None = None

    def __post_init__(self) -> None:
        """Validate the endpoint, region and row cap."""
        object.__setattr__(self, "endpoint", endpoint_url(self.endpoint))
        if not self.region:
            raise NeptuneConfigError(f"{REGION_ENV} or AWS_REGION must name the cluster's region")
        parsed_row_cap(str(self.row_cap))

    @classmethod
    def from_env(cls, environ: Mapping[str, str] | None = None) -> NeptuneExecutor:
        """The executor the metric Lambda's environment configures."""
        env = os.environ if environ is None else environ
        endpoint = env.get(ENDPOINT_ENV, "")
        if not endpoint:
            raise NeptuneConfigError(f"{ENDPOINT_ENV} is not set")
        region = env.get(REGION_ENV) or env.get("AWS_REGION", "")
        return cls(endpoint=endpoint, region=region, row_cap=parsed_row_cap(env.get(ROW_CAP_ENV)))

    def select(self, query: GuardedQuery, timeout_seconds: float) -> bytes:
        """One signed POST of the re-checked guarded text, bounded by the deadline on both sides of the wire.

        Neptune's own timeout is a margin below the client deadline (``server_timeout_ms``), so the engine stops first.
        """
        text = timed(recheck(query), server_timeout_ms(timeout_seconds), anchored=query.anchored, dfe=query.dfe)
        url = f"{self.endpoint}/sparql"
        body = urlencode({"query": text}).encode("ascii")
        headers = {"Content-Type": "application/x-www-form-urlencoded", "Accept": "application/sparql-results+json"}
        signed = (self.signer or sigv4_signer(self.region))(url, body, headers)
        response = self.http(url, body, signed, timeout_seconds)
        if response.status != 200:
            raise failure(response)
        return response.body
