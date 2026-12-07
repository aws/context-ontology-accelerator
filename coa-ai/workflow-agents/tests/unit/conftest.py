# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Suite-wide setup and the shared fakes: the caller, its token provider, and a client on them."""

from __future__ import annotations

import os
from collections.abc import Callable, Iterator
from datetime import UTC, datetime
from typing import Any

import pytest
from coa_control_plane_server.models.create_source_input import CreateSourceInput
from coa_control_plane_server.models.start_induction_request_content import StartInductionRequestContent
from coa_workflow_agents.auth.caller import Caller
from coa_workflow_agents.clients.coa_api_client import LIST_RULES_MAX_RESULTS, CoaApiClient, CoaApiError, _wire_body
from coa_workflow_agents.tools.grants import principal_key

# LOG_LEVEL is a common shell variable. server.py reads it at import (an
# invalid value fails there), and the config tests assert the default, so a
# developer's own value must not leak into the suite. Tests that need a level
# set it with monkeypatch.
for _name in ("LOG_LEVEL",):
    os.environ.pop(_name, None)

# A token expiry no test outlives (year 2100).
FAR_EXPIRY = 4102444800.0
CALLER_TOKEN = "caller.jwt"
BASE_URL = "https://coa.example.com/prod/"


class FakeTokenProvider:
    """Returns a fixed token and counts how often it was asked."""

    def __init__(self, token: str = CALLER_TOKEN) -> None:
        self.token = token
        self.calls = 0

    def get_id_token(self) -> str:
        self.calls += 1
        return self.token


@pytest.fixture
def make_caller() -> Callable[..., Caller]:
    """Build a verified caller; ``expires_at`` defaults to far in the future."""

    def build(*, expires_at: float = FAR_EXPIRY) -> Caller:
        return Caller(email="a@example.com", groups=("g1",), id_token=CALLER_TOKEN, expires_at=expires_at)

    return build


@pytest.fixture
def caller(make_caller: Callable[..., Caller]) -> Caller:
    """A caller whose token outlives every test."""
    return make_caller()


@pytest.fixture
def token_provider() -> FakeTokenProvider:
    return FakeTokenProvider()


@pytest.fixture
def coa_client(token_provider: FakeTokenProvider) -> Iterator[CoaApiClient]:
    """A client on ``token_provider``; patch its ``_session`` to fake the HTTP layer."""
    with CoaApiClient(base_url=BASE_URL, token_provider=token_provider) as client:
        yield client


class FakeCoaClient:
    """Scripted COA endpoints for the tool tests: records what the tools send, makes no request.

    Induction: ``jobs`` (the polled job, the last repeating), ``started``, ``start_error``.
    Tables: ``tables`` maps a table id to its ``GetSourceTable`` detail (an exception is raised).
    Sources: ``sources`` (each ``get_source`` read, the last repeating; an exception is raised),
    ``created``, ``create_error`` and ``create_headers`` for ``create_source``, and ``errors`` (a method
    name to the exception that call raises) for any other source call; ``create_source`` uses
    ``create_error``. ``update_keys_error`` maps a table id to the exception its key update raises.
    ``pages`` scripts every paged list (an exception page is raised). ``calls`` records each source call as
    ``(name, args, kwargs)``.
    """

    def __init__(
        self,
        jobs: list[dict[str, Any]] | None = None,
        *,
        started: dict[str, Any] | None = None,
        start_error: CoaApiError | None = None,
        pages: list[Any] | None = None,
        sources: list[Any] | None = None,
        created: dict[str, Any] | list[dict[str, Any]] | None = None,
        create_error: Exception | list[Exception | None] | None = None,
        create_headers: dict[str, str] | list[dict[str, str]] | None = None,
        scan_job: dict[str, Any] | None = None,
        errors: dict[str, Exception] | None = None,
        tables: dict[str, Any] | None = None,
    ) -> None:
        self.jobs = jobs or [{"jobId": "j1", "status": "completed"}]
        self.started = {"job_id": "j1"} if started is None else started
        self.start_error = start_error
        self.pages = pages or [{"items": []}]
        self.sources = sources or [{"sourceId": "src1", "status": "APPROVED"}]
        self.created = {"sourceId": "src1", "status": "REGISTERED"} if created is None else created
        self.create_calls = 0
        self.create_error = create_error
        self.create_headers = create_headers or {}
        self.scan_job = scan_job or {}
        self.errors = errors or {}
        self.tables = tables or {}
        self.update_keys_error: dict[str, Exception] = {}
        self.stop_errors: list[Exception | None] = []
        self.bodies: list[dict[str, Any]] = []
        self.tokens: list[str | None] = []
        self.polled: list[tuple[str, str | None]] = []
        self.list_calls: list[dict[str, Any]] = []
        self.calls: list[tuple[str, tuple[Any, ...], dict[str, Any]]] = []

    def _record(self, name: str, *args: Any, **kwargs: Any) -> None:
        self.calls.append((name, args, kwargs))
        if name in self.errors:
            raise self.errors[name]

    def names(self) -> list[str]:
        """The source calls made, in order."""
        return [name for name, _, _ in self.calls]

    # --- induction ---

    def start_induction(self, namespace_id, request, *, client_token=None):
        assert isinstance(request, StartInductionRequestContent)
        self.bodies.append(_wire_body(request))
        self.tokens.append(client_token)
        if self.start_error:
            raise self.start_error
        return self.started

    def get_induction_job(self, namespace_id, job_id, *, include=None):
        self.polled.append((job_id, include))
        return self.jobs.pop(0) if len(self.jobs) > 1 else self.jobs[0]

    def _page(self, **kwargs):
        self.list_calls.append(kwargs)
        if len(self.list_calls) > 5:
            raise AssertionError("pagination did not terminate")
        page = self.pages[min(len(self.list_calls), len(self.pages)) - 1]
        if isinstance(page, Exception):
            raise page
        return page

    def list_induction_jobs(self, namespace_id, *, status=None, next_token=None, max_results=50):
        return self._page(status=status, next_token=next_token, max_results=max_results)

    def list_induced_datasources(self, namespace_id, *, next_token=None, max_results=1000):
        return self._page(next_token=next_token, max_results=max_results)

    # --- sources ---

    def get_source(self, namespace_id, source_id):
        self._record("get_source", namespace_id, source_id)
        response = self.sources.pop(0) if len(self.sources) > 1 else self.sources[0]
        if isinstance(response, Exception):
            raise response
        return response

    def create_source(self, namespace_id, request, *, client_token=None, headers_out=None):
        assert isinstance(request, CreateSourceInput)
        self._record("create_source", namespace_id, client_token=client_token)
        self.bodies.append(_wire_body(request))
        self.tokens.append(client_token)
        n = self.create_calls
        self.create_calls += 1

        def nth(value: Any) -> Any:
            return value[min(n, len(value) - 1)] if isinstance(value, list) and value else value

        if headers_out is not None:
            headers_out.update(nth(self.create_headers))
        error = nth(self.create_error)
        if error is not None:
            raise error
        return dict(nth(self.created))

    def list_sources(self, namespace_id, *, source_type=None, next_token=None, max_results=50):
        return self._page(source_type=source_type, next_token=next_token, max_results=max_results)

    def get_source_scan_job(self, namespace_id, source_id, job_id):
        self._record("get_source_scan_job", namespace_id, source_id, job_id)
        return self.scan_job

    def list_source_scan_jobs(self, namespace_id, source_id, *, next_token=None, max_results=1000):
        return self._page(source_id=source_id, next_token=next_token, max_results=max_results)

    def approve_source(self, namespace_id, source_id):
        self._record("approve_source", namespace_id, source_id)
        return {}

    def reject_source(self, namespace_id, source_id):
        self._record("reject_source", namespace_id, source_id)
        return {}

    def rescan_source(self, namespace_id, source_id, *, confirm_discard_open_review=None, client_token=None):
        self._record(
            "rescan_source",
            namespace_id,
            source_id,
            confirm_discard_open_review=confirm_discard_open_review,
            client_token=client_token,
        )
        return {}

    def delete_source(self, namespace_id, source_id):
        self._record("delete_source", namespace_id, source_id)
        return {}

    def stop_source_ingestion(self, namespace_id, source_id, request):
        self._record("stop_source_ingestion", namespace_id, source_id)
        self.bodies.append(_wire_body(request))
        error = self.stop_errors.pop(0) if self.stop_errors else None
        if error is not None:
            raise error
        return {"sourceId": source_id, "status": "STOPPING"}

    def update_source_metadata(self, namespace_id, source_id, request):
        self._record("update_source_metadata", namespace_id, source_id)
        self.bodies.append(_wire_body(request))
        return {"sourceId": source_id}

    def put_source_rescan_schedule(self, namespace_id, source_id, request):
        self._record("put_source_rescan_schedule", namespace_id, source_id)
        self.bodies.append(_wire_body(request))
        return {"sourceId": source_id}

    def put_source_event_rescan(self, namespace_id, source_id, *, enabled):
        self._record("put_source_event_rescan", namespace_id, source_id, enabled=enabled)
        return {"sourceId": source_id}

    def keep_rescan_removal(self, namespace_id, source_id, table_id, *, column_name=None):
        self._record("keep_rescan_removal", namespace_id, source_id, table_id, column_name=column_name)
        return {"tableId": table_id}

    def get_source_upload_urls(self, namespace_id, files):
        self._record("get_source_upload_urls", namespace_id, files=files)
        return {
            "uploadId": "11111111-2222-4333-8444-555555555555",
            "uploadUrls": [
                {"filename": f["filename"], "uploadUrl": f"https://s3.example/{f['filename']}"} for f in files
            ],
        }

    def put_presigned(self, url, data, content_type):
        self._record("put_presigned", url, len(data), content_type)

    # --- table review ---

    def list_source_tables(self, namespace_id, source_id, *, next_token=None, max_results=50, review_status=None):
        return self._page(
            source_id=source_id, next_token=next_token, max_results=max_results, review_status=review_status
        )

    def get_source_table(self, namespace_id, source_id, table_id):
        self._record("get_source_table", namespace_id, source_id, table_id)
        table = self.tables[table_id]
        if isinstance(table, Exception):
            raise table
        return table

    def review_source_table(self, namespace_id, source_id, table_id, request):
        self._record("review_source_table", namespace_id, source_id, table_id, body=_wire_body(request))
        return {"tableId": table_id}

    def review_source_column(self, namespace_id, source_id, table_id, column_name, request):
        self._record("review_source_column", namespace_id, source_id, table_id, column_name, body=_wire_body(request))
        return {"tableId": table_id}

    def update_source_table_keys(self, namespace_id, source_id, table_id, request):
        self._record("update_source_table_keys", namespace_id, source_id, table_id, body=_wire_body(request))
        if table_id in self.update_keys_error:
            raise self.update_keys_error[table_id]
        return {"tableId": table_id}

    def update_source_table_metadata(self, namespace_id, source_id, table_id, request):
        self._record("update_source_table_metadata", namespace_id, source_id, table_id, body=_wire_body(request))
        return {"tableId": table_id}

    def update_source_column_metadata(self, namespace_id, source_id, table_id, column_name, request):
        self._record(
            "update_source_column_metadata", namespace_id, source_id, table_id, column_name, body=_wire_body(request)
        )
        return {"tableId": table_id, "columnName": column_name}


@pytest.fixture
def instant_polls(monkeypatch: pytest.MonkeyPatch) -> None:
    """Make ``poll_to_terminal`` sleep not at all. Opt in with ``usefixtures``: it patches ``time.sleep`` itself."""
    monkeypatch.setattr("coa_workflow_agents.tools.polling.time.sleep", lambda _s: None)


class FakeProposalClient:
    """Scripted proposal endpoints for the acceptance tools: records each call, makes no request.

    ``calls`` holds ``(name, args, kwargs)``. Scripts: ``proposals`` (``get_proposal`` answers, the last
    one repeats), ``presigned`` (URL to bytes), ``validation_jobs`` and ``infer_jobs`` (polled, the last
    repeats), ``pages`` (every ``list_proposals`` page), ``validate_response``, ``reject_response`` and
    ``upload_grant``. An exception in a script is raised, and ``errors`` maps a method name to the
    exception that call raises after it is recorded.
    """

    def __init__(self) -> None:
        self.calls: list[tuple[str, tuple[Any, ...], dict[str, Any]]] = []
        self.errors: dict[str, Exception] = {}
        self.proposals: list[Any] = [{"proposal_id": "p1", "status": "pending"}]
        self.presigned: dict[str, Any] = {}
        self.validate_response: dict[str, Any] = {"jobId": "v1"}
        self.validation_jobs: list[Any] = [
            {"jobId": "v1", "status": "completed", "report": {"passed": True, "findings": [], "tiersRun": []}}
        ]
        self.infer_jobs: list[Any] = []
        self.pages: list[Any] = [{"proposals": [{"proposal_id": "p1"}]}]
        self.reject_response: dict[str, Any] = {}
        self.upload_grant: dict[str, Any] = {"revisionId": "rev-1", "ontologyPutUrl": "u1", "r2rmlPutUrl": "u2"}

    @property
    def proposal(self) -> Any:
        return self.proposals[0]

    @proposal.setter
    def proposal(self, value: Any) -> None:
        self.proposals = [value]

    @property
    def tokens(self) -> list[Any]:
        """The ``next_token`` of each ``list_proposals`` call."""
        return [c[2]["next_token"] for c in self.calls if c[0] == "list_proposals"]

    @property
    def page_sizes(self) -> list[Any]:
        """The ``max_results`` of each ``list_proposals`` call."""
        return [c[2]["max_results"] for c in self.calls if c[0] == "list_proposals"]

    def names(self) -> list[str]:
        return [c[0] for c in self.calls]

    def _record(self, name: str, *args: Any, **kwargs: Any) -> None:
        self.calls.append((name, args, kwargs))
        if name in self.errors:
            raise self.errors[name]

    @staticmethod
    def _next(script: list[Any]) -> Any:
        item = script.pop(0) if len(script) > 1 else script[0]
        if isinstance(item, Exception):
            raise item
        return item

    def get_proposal(self, namespace_id, proposal_id):
        self._record("get_proposal", namespace_id, proposal_id)
        return self._next(self.proposals)

    def list_proposals(self, namespace_id, **kwargs):
        self._record("list_proposals", namespace_id, **kwargs)
        if len(self.tokens) > 5:
            raise AssertionError("pagination did not terminate")
        page = self.pages[min(len(self.tokens), len(self.pages)) - 1]
        if isinstance(page, Exception):
            raise page
        return page

    def accept_proposal(self, namespace_id, proposal_id, *, ontology_id=None):
        self._record("accept_proposal", namespace_id, proposal_id, ontology_id=ontology_id)
        return {}

    def reject_proposals(self, namespace_id, proposal_ids, reason):
        self._record("reject_proposals", namespace_id, proposal_ids, reason)
        return self.reject_response

    def cancel_proposal(self, namespace_id, proposal_id):
        self._record("cancel_proposal", namespace_id, proposal_id)
        return {"proposal_id": proposal_id, "status": "cancelled"}

    def download_presigned_prefix(self, url, max_bytes, *, offset=0):
        self._record("download_presigned_prefix", url, max_bytes=max_bytes, offset=offset)
        body = self.presigned[url]
        if isinstance(body, Exception):
            raise body
        rest = body[offset:]
        return rest[:max_bytes], len(rest) > max_bytes

    def validate_proposal(self, namespace_id, proposal_id, *, client_token=None, shacl_shapes_turtle=None, **options):
        self._record(
            "validate_proposal",
            namespace_id,
            proposal_id,
            client_token=client_token,
            shacl_shapes_turtle=shacl_shapes_turtle,
            **options,
        )
        return self.validate_response

    def get_proposal_validation_job(self, namespace_id, proposal_id, job_id):
        self._record("get_proposal_validation_job", namespace_id, proposal_id, job_id)
        return self._next(self.validation_jobs)

    def update_proposal(self, namespace_id, body):
        self._record("update_proposal", namespace_id, body)
        return {"proposal_id": body["proposalId"], "status": "updated"}

    def get_proposal_upload_urls(self, namespace_id, proposal_id):
        self._record("get_proposal_upload_urls", namespace_id, proposal_id)
        return self.upload_grant

    def put_presigned(self, url, data, content_type, *, extra_headers=None):
        self._record("put_presigned", url, data, content_type, extra_headers=extra_headers)

    def infer_constraints(self, namespace_id, proposal_id, *, client_token=None):
        self._record("infer_constraints", namespace_id, proposal_id, client_token=client_token)
        return {"job_id": "j1", "proposal_id": proposal_id, "status": "pending"}

    def get_infer_constraints_job(self, namespace_id, proposal_id, job_id):
        self._record("get_infer_constraints_job", namespace_id, proposal_id, job_id)
        return self._next(self.infer_jobs)

    def compile_constraints(self, namespace_id, proposal_id, config, custom_turtle=None):
        self._record("compile_constraints", namespace_id, proposal_id, config, custom_turtle)
        return {"proposal_id": proposal_id, "shapes_turtle": "@prefix sh: <x#> ."}

    def repair_proposal_datatypes(self, namespace_id, proposal_id, *, dry_run):
        self._record("repair_proposal_datatypes", namespace_id, proposal_id, dry_run=dry_run)
        return {"proposal_id": proposal_id, "repaired_count": 1, "changes": [], "dry_run": dry_run}


class FakeOntologyClient:
    """Scripted ontology endpoints for the ontology tools: records each call, makes no request.

    ``calls`` holds ``(name, args, kwargs)``. ``listings`` is one full ``list_ontologies`` answer per call (the
    last repeats); ``relist`` replaces them and starts over. ``paged`` maps a ``next_token`` to its page and
    ``stored_uri_filter`` makes the ``uri`` filter match each row's stored ``uri`` the way COA's does, while the
    listing fills a missing one with the id. ``ingest_jobs`` is each ``get_ingest_status`` job, the last
    repeating; an exception in it is raised. ``errors`` maps a method name to the exception that call raises
    after it is recorded.
    """

    def __init__(self, listings: list[list[dict[str, Any]]] | None = None) -> None:
        self.calls: list[tuple[str, tuple[Any, ...], dict[str, Any]]] = []
        self.errors: dict[str, Exception] = {}
        self.listings: list[list[dict[str, Any]]] = listings or [[]]
        self.paged: dict[str | None, dict[str, Any]] | None = None
        self.stored_uri_filter = False
        self.proposals: list[dict[str, Any]] = []
        self.ingest_jobs: list[Any] = []
        self.upload_grant: dict[str, Any] = {
            "uploadUrl": "https://bucket.s3.amazonaws.com/k?sig",
            "s3Key": "ontology-uploads/ns1/u1/x.ttl",
            "ontologyId": "urn:ontology:upload-1",
        }
        self.ingest_start: dict[str, Any] = {"result": {"jobId": "job1", "ontologyId": "urn:ontology:upload-1"}}
        self.load_start: dict[str, Any] = {
            "result": {"job_id": "job2", "ontology_id": "https://schema.org/", "status": "pending"}
        }
        self.download_link: dict[str, Any] = {"downloadUrl": "https://bucket.s3.amazonaws.com/d?sig"}
        self.download: bytes = b"@prefix ex: <http://example.org/> ."
        self.fetch_response: dict[str, Any] = {"result": {"parse_status": "ok"}}
        self._listed = 0

    def names(self) -> list[str]:
        return [c[0] for c in self.calls]

    def relist(self, *listings: list[dict[str, Any]]) -> None:
        """Serve ``listings`` from the next ``list_ontologies`` call on."""
        self.listings = list(listings)
        self._listed = 0

    def _record(self, name: str, *args: Any, **kwargs: Any) -> None:
        self.calls.append((name, args, kwargs))
        if len(self.calls) > 200:
            raise AssertionError("runaway call loop")
        if name in self.errors:
            raise self.errors[name]

    def list_ontologies(self, namespace_id, *, next_token=None, max_results=100, **filters):
        self._record("list_ontologies", namespace_id, next_token=next_token, max_results=max_results, **filters)
        if self.paged is not None:
            return self.paged[next_token]
        rows = self.listings[min(self._listed, len(self.listings) - 1)]
        self._listed += 1
        if self.stored_uri_filter:
            uri = filters.get("uri")
            rows = [{**r, "uri": r.get("uri") or r["ontologyId"]} for r in rows if uri is None or r.get("uri") == uri]
        return {"ontologies": rows}

    def list_proposals(self, namespace_id, **kwargs):
        self._record("list_proposals", namespace_id, **kwargs)
        return {"proposals": self.proposals}

    def delete_ontology(self, namespace_id, ontology_id):
        self._record("delete_ontology", namespace_id, ontology_id)
        return {}

    def get_ontology(self, namespace_id, ontology_id):
        self._record("get_ontology", namespace_id, ontology_id)
        return {"ontologyId": ontology_id}

    def get_ontology_download_url(self, namespace_id, ontology_id):
        self._record("get_ontology_download_url", namespace_id, ontology_id)
        return self.download_link

    def download_presigned(self, url, max_bytes):
        self._record("download_presigned", url, max_bytes=max_bytes)
        return self.download

    def get_ontology_upload_url(self, namespace_id, **kwargs):
        self._record("get_ontology_upload_url", namespace_id, **kwargs)
        return self.upload_grant

    def put_presigned(self, url, data, content_type):
        self._record("put_presigned", url, data, content_type)

    def ingest_ontology_from_s3(self, namespace_id, ontology_id, body, *, client_token=None):
        self._record("ingest_ontology_from_s3", namespace_id, ontology_id, body, client_token=client_token)
        return self.ingest_start

    def load_foundational_ontology(self, namespace_id, key, *, client_token=None):
        self._record("load_foundational_ontology", namespace_id, key, client_token=client_token)
        return self.load_start

    def get_ingest_status(self, namespace_id, ontology_id, job_id):
        self._record("get_ingest_status", namespace_id, ontology_id, job_id)
        job = self.ingest_jobs.pop(0) if len(self.ingest_jobs) > 1 else self.ingest_jobs[0]
        if isinstance(job, Exception):
            raise job
        return {"result": job}

    def fetch_ontology(self, namespace_id, ontology_id, *, source_url=None):
        self._record("fetch_ontology", namespace_id, ontology_id, source_url=source_url)
        return self.fetch_response

    def graph_search(self, namespace_id, q, **kwargs):
        self._record("graph_search", namespace_id, q, **kwargs)
        return {"hits": [], "totalCount": 0}

    def get_graph_vertex(self, namespace_id, kind, uri):
        self._record("get_graph_vertex", namespace_id, kind, uri)
        return {"uri": uri, "kind": kind}

    def get_ontology_overview(self, namespace_id, ontology_id, **kwargs):
        self._record("get_ontology_overview", namespace_id, ontology_id, **kwargs)
        return {"ontologyId": ontology_id}

    def describe_schema(self, namespace_id, **kwargs):
        self._record("describe_schema", namespace_id, **kwargs)
        return {"classes": []}

    def list_foundational_ontologies(self, namespace_id):
        self._record("list_foundational_ontologies", namespace_id)
        return {"items": [{"key": "schema-org"}]}


# Failures of a bulk delete after which COA may already have deleted some metrics.
MAY_HAVE_DELETED_FAILURES = [
    CoaApiError("POST", "/x", 504, "timed out"),
    CoaApiError("POST", "/x", 200, "<html>"),
    OSError("connection reset"),
]


def metric_not_found() -> CoaApiError:
    return CoaApiError("GET", "/x", 404, '{"message": "Metric not found in namespace"}')


def _as_model(metric: dict[str, Any]) -> dict[str, Any]:
    """A stored metric as COA's ``models`` member reads it: a ``fragment`` key makes it a fragment metric."""
    body = {"dataSourceId": metric["dataSourceId"], "sourceTable": metric["sourceTable"]}
    kind, member = ("fragment", "fragment") if "fragment" in metric else ("raw", "sql")
    body |= {"spec": metric["fragment"]} if kind == "fragment" else {"expression": metric.get("expression")}
    meta = {k: v for k, v in metric.items() if k not in ("expression", "fragment", "dataSourceId", "sourceTable")}
    return {"metricId": f"id-{metric['name']}", **meta, "kind": kind, "revision": 1, member: body}


class FakeMetricsClient:
    """In-memory metric store with the CoaApiClient metric method signatures."""

    def __init__(self, metrics: list[dict[str, Any]] | None = None, page_size: int = 2) -> None:
        self.store = {m["name"]: m for m in metrics or []}
        self.page_size = page_size
        self.calls: list[tuple[str, Any]] = []
        self.import_jobs: list[dict[str, Any]] = []
        self.import_response: dict[str, Any] = {"jobId": "job1", "status": "IN_PROGRESS"}
        self.export_content: str | None = "osi_spec_version: '1.0'\n"
        self.export_extra: dict[str, Any] = {}
        self.validate_warnings: list[dict[str, Any]] = []
        self.segments: dict[str, dict[str, Any]] = {}
        self.segment_delete_error: CoaApiError | None = None
        self.segment_route_error: CoaApiError | None = None
        self.interchange_error: CoaApiError | None = None
        self.import_metrics_response: dict[str, Any] = {
            "documentFormat": "metric-records",
            "result": {"metricRecords": {"created": ["a"], "warnings": []}},
        }

    def list_segments(self, namespace_id, *, next_token=None, max_results=200):
        self.calls.append(("list_segments", next_token))
        if self.segment_route_error is not None:
            raise self.segment_route_error
        rows = [self.segments[k] for k in sorted(self.segments)]
        start = int(next_token or 0)
        page: dict[str, Any] = {"segments": rows[start : start + self.page_size]}
        if start + self.page_size < len(rows):
            page["nextToken"] = str(start + self.page_size)
        return page

    def get_segment(self, namespace_id, segment_id):
        self.calls.append(("get_segment", segment_id))
        if self.segment_route_error is not None:
            raise self.segment_route_error
        if segment_id not in self.segments:
            raise CoaApiError("GET", "/x", 404, '{"message": "Segment not found"}')
        return {"segment": dict(self.segments[segment_id])}

    def delete_segment(self, namespace_id, segment_id):
        self.calls.append(("delete_segment", segment_id))
        if self.segment_route_error is not None:
            raise self.segment_route_error
        if self.segment_delete_error is not None:
            raise self.segment_delete_error
        del self.segments[segment_id]
        return {}

    def list_metrics(self, namespace_id, *, data_source_id=None, source_table=None, next_token=None, max_results=200):
        self.calls.append(("list_metrics", (data_source_id, source_table, next_token)))
        rows = [
            m
            for m in sorted(self.store.values(), key=lambda m: m["name"])
            if (data_source_id is None or m["dataSourceId"] == data_source_id)
            and (source_table is None or m["sourceTable"] == source_table)
        ]
        start = int(next_token or 0)
        shown = rows[start : start + self.page_size]
        page = {"metrics": [m for m in shown if "fragment" not in m], "models": [_as_model(m) for m in shown]}
        if start + self.page_size < len(rows):
            page["nextToken"] = str(start + self.page_size)
        return page

    def get_metric(self, namespace_id, name):
        self.calls.append(("get_metric", name))
        if name not in self.store:
            raise metric_not_found()
        stored = self.store[name]
        return {"model": _as_model(stored), **({} if "fragment" in stored else {"metric": dict(stored)})}

    def create_metric(self, namespace_id, request, *, client_token):
        body = _wire_body(request)
        self.calls.append(("create_metric", (body, client_token)))
        return {"metric": body}

    def update_metric(self, namespace_id, name, request):
        body = _wire_body(request)
        self.calls.append(("update_metric", (name, body)))
        # COA keeps the stored ontologyConcepts when the body omits them; only [] clears them.
        old = self.store[name]
        kept = {"ontologyConcepts": old["ontologyConcepts"]} if "ontologyConcepts" in old else {}
        self.store[name] = {"name": name, **kept, **body}
        return {"metric": self.store[name]}

    def delete_metric(self, namespace_id, name):
        self.calls.append(("delete_metric", name))
        self.store.pop(name)
        return {}

    def validate_metric(self, namespace_id, request):
        self.calls.append(("validate_metric", _wire_body(request)))
        return {"warnings": self.validate_warnings}

    def bulk_delete_metrics_by_name(self, namespace_id, names):
        self.calls.append(("bulk_delete", list(names)))
        found = [n for n in names if self.store.pop(n, None) is not None]
        resp: dict[str, Any] = {"deleted": len(found)}
        missing = [n for n in names if n not in found]
        if missing:
            resp["notFound"] = missing
        return resp

    def bulk_delete_metrics(self, namespace_id, *, criteria=None, delete_all=False):
        """COA's server-side modes: delete whatever matches now."""
        self.calls.append(("bulk_delete_server", {"deleteAll": True} if delete_all else {"filter": criteria}))
        crit = criteria or {}
        hits = [
            n
            for n, m in self.store.items()
            if delete_all
            or (
                (crit.get("dataSourceId") is None or m["dataSourceId"] == crit["dataSourceId"])
                and (crit.get("sourceTable") is None or m["sourceTable"] == crit["sourceTable"])
                and n.startswith(crit.get("namePrefix") or "")
            )
        ]
        for n in hits:
            del self.store[n]
        return {"deleted": len(hits)}

    def get_osi_upload_url(self, namespace_id, filename):
        self.calls.append(("get_osi_upload_url", filename))
        return {"uploadUrl": "https://s3.example/put?X-Amz-Signature=abc", "s3Key": f"ns1/imports/u/{filename}"}

    def put_presigned(self, url, data, content_type, *, extra_headers=None):
        self.calls.append(("put_presigned", (len(data), content_type)))

    def import_osi(self, namespace_id, request, *, client_token):
        self.calls.append(("import_osi", (_wire_body(request), client_token)))
        return self.import_response

    def get_import_job(self, namespace_id, job_id):
        self.calls.append(("get_import_job", job_id))
        job = self.import_jobs.pop(0)
        if isinstance(job, Exception):
            raise job
        return job

    def import_metrics(self, namespace_id, request):
        self.calls.append(("import_metrics", _wire_body(request)))
        if self.interchange_error is not None:
            raise self.interchange_error
        return self.import_metrics_response

    def export_metrics(self, namespace_id, *, document_format, **options):
        self.calls.append(("export_metrics", (document_format.value, {k: v for k, v in options.items() if v})))
        if self.interchange_error is not None:
            raise self.interchange_error
        if self.export_content is None:
            raise metric_not_found()
        return {"content": self.export_content, **self.export_extra}

    def export_osi(self, namespace_id, *, names=None):
        self.calls.append(("export_osi", names))
        if self.export_content is None:
            raise metric_not_found()
        return {"content": self.export_content, **self.export_extra}


class FakeRulesClient:
    """In-memory rule store with the CoaApiClient rule method signatures.

    ``fail`` maps a method name to the exception its call raises (once); every call is in ``calls``.
    ``jobs`` maps a job kind (``infer``, ``import``, ``dry_run``) to the polled records, the last repeating
    (an exception is raised).
    """

    def __init__(self, rules: list[dict[str, Any]] | None = None, page_size: int = 2) -> None:
        self.store = {r["ruleId"]: r for r in rules or []}
        self.page_size = page_size
        self.calls: list[tuple[str, Any]] = []
        self.page_sizes: list[int] = []
        self.fail: dict[str, Exception] = {}
        self.jobs: dict[str, list[Any]] = {
            "infer": [{"jobId": "j1", "status": "COMPLETED", "inferredCount": 2}],
            "import": [{"jobId": "j1", "status": "COMPLETED", "importedCount": 2, "skippedUnchanged": 0}],
            "dry_run": [{"jobId": "j1", "status": "completed", "results": []}],
        }
        self.started: dict[str, Any] = {"jobId": "j1", "status": "IN_PROGRESS"}
        self.draft: dict[str, Any] = {"turtle": "@prefix : <x> .", "spec": {"constraint_type": "range_min"}}
        self.publish_response: dict[str, Any] = {"constraintsPublished": 1, "rulesPublished": 0}
        # ``confirm_empty`` of each publish, and the first-page ListRules flags.
        self.confirm_empty: list[bool] = []
        self.list_flags: dict[str, Any] = {}
        self.uploaded: list[tuple[bytes, str]] = []
        self.upload_urls: list[str] = []
        self.edits = 0

    def _call(self, name: str, detail: Any = None) -> None:
        self.calls.append((name, detail))
        if name in self.fail:
            raise self.fail.pop(name)

    def _job(self, kind: str, job_id: str) -> dict[str, Any]:
        records = self.jobs[kind]
        record = records.pop(0) if len(records) > 1 else records[0]
        if isinstance(record, Exception):
            raise record
        return {**record, "jobId": job_id}

    def list_rules(self, namespace_id, *, kind=None, status=None, next_token=None, max_results=LIST_RULES_MAX_RESULTS):
        self._call("list_rules", (kind, status, next_token))
        self.page_sizes.append(max_results)
        rows = [
            r
            for r in sorted(self.store.values(), key=lambda r: r["ruleId"])
            if (kind is None or r["kind"] == kind) and (status is None or r["status"] == status)
        ]
        start = int(next_token or 0)
        page: dict[str, Any] = {"rules": rows[start : start + self.page_size]}
        if next_token is None:
            page.update(self.list_flags)
        if start + self.page_size < len(rows):
            page["nextToken"] = str(start + self.page_size)
        return page

    def get_rule(self, namespace_id, rule_id):
        self._call("get_rule", rule_id)
        if rule_id not in self.store:
            raise CoaApiError("GET", "/x", 404, '{"message": "Rule not found"}')
        return {"rule": dict(self.store[rule_id])}

    def get_rule_turtle(self, namespace_id, rule_id):
        self._call("get_rule_turtle", rule_id)
        if rule_id not in self.store:
            raise CoaApiError("GET", "/x", 404, '{"message": "Rule not found"}')
        return {"turtle": self.store[rule_id].get("turtle") or "@prefix : <x> ."}

    def create_rule(self, namespace_id, request, *, client_token):
        body = _wire_body(request)
        self._call("create_rule", (body, client_token))
        rule = {
            "ruleId": f"r{len(self.store) + 1}",
            "source": "user_added",
            "status": "active",
            "updatedAt": "t0",
            **body,
        }
        self.store[rule["ruleId"]] = rule
        return {"rule": rule, "warnings": []}

    def draft_rule(self, namespace_id, request):
        self._call("draft_rule", _wire_body(request))
        return dict(self.draft)

    def update_rule(self, namespace_id, rule_id, request):
        body = _wire_body(request)
        self._call("update_rule", (rule_id, dict(body)))
        expected = body.pop("expectedUpdatedAt", None)
        if expected is not None and expected != self.store[rule_id].get("updatedAt"):
            # COA's coded 409 for an edit from an out-of-date copy.
            raise CoaApiError("PUT", "/x", 409, '{"detail": "This rule was changed", "code": "rule_changed"}')
        # A new stamp per edit, as COA's updatedAt: an edit changes the publish code each time.
        self.edits += 1
        self.store[rule_id] = {**self.store[rule_id], **body, "updatedAt": f"t{self.edits}"}
        return {"rule": dict(self.store[rule_id]), "warnings": []}

    def delete_rule(self, namespace_id, rule_id):
        self._call("delete_rule", rule_id)
        if rule_id not in self.store:
            raise CoaApiError("DELETE", "/x", 404, '{"message": "Rule not found"}')
        del self.store[rule_id]
        return {}

    def publish_rules(self, namespace_id, *, client_token, confirm_empty=False):
        self._call("publish_rules", client_token)
        self.confirm_empty.append(confirm_empty)
        if not confirm_empty and not any(r["status"] == "active" for r in self.store.values()):
            # COA refuses a publish with no Active rule unless it is confirmed.
            raise CoaApiError(
                "POST",
                "/x",
                422,
                '{"detail": "no rule is Active ...; send confirmEmpty: true", "code": "confirm_empty_required"}',
            )
        return dict(self.publish_response)

    def infer_rules(self, namespace_id, *, client_token):
        self._call("infer_rules", (None, client_token))
        return dict(self.started)

    def get_infer_rules_job(self, namespace_id, job_id):
        self._call("get_infer_rules_job", job_id)
        return self._job("infer", job_id)

    def get_rule_upload_url(self, namespace_id, filename):
        self._call("get_rule_upload_url", filename)
        return {"uploadUrl": "https://s3.example/put?X-Amz-Signature=abc", "s3Key": f"rules-import/ns1/u/{filename}"}

    def put_presigned(self, url, data, content_type, *, extra_headers=None):
        self._call("put_presigned", (len(data), content_type))
        self.uploaded.append((data, content_type))
        self.upload_urls.append(url)

    def import_rules(self, namespace_id, request, *, client_token):
        body = _wire_body(request)
        self._call("import_rules", (body, client_token))
        if body.get("s3Key") and not self.uploaded:
            raise CoaApiError("POST", "/x", 404, '{"message": "uploaded file not found"}')
        return dict(self.started)

    def get_rule_import_job(self, namespace_id, job_id):
        self._call("get_rule_import_job", job_id)
        return self._job("import", job_id)

    def dry_run_rules(self, namespace_id, request, *, client_token):
        self._call("dry_run_rules", (_wire_body(request), client_token))
        return dict(self.started)

    def get_dry_run_rules_job(self, namespace_id, job_id):
        self._call("get_dry_run_rules_job", job_id)
        return self._job("dry_run", job_id)


# ── the admin agent's fakes: namespaces, then namespace and platform grants ──────────────────────────

# What COA answers a caller without viewSource when it lists the namespace's sources.
BLIND = CoaApiError("GET", "/sources", 403, '{"message": "Forbidden"}')
GRANT_NS = "11111111-1111-4111-8111-111111111111"


def namespace_row(status: str = "ACTIVE", **extra: Any) -> dict[str, Any]:
    return {
        "namespaceId": GRANT_NS,
        "name": "sales",
        "status": status,
        "displayName": "Sales",
        "description": "d",
        **extra,
    }


class FakeNamespaceClient:
    """Fake COA namespace API: status transitions and an async delete."""

    def __init__(self, status: str = "ACTIVE", delete_error: CoaApiError | None = None) -> None:
        self.record: dict[str, Any] | None = namespace_row(status)
        self.calls: list[tuple[str, Any]] = []
        self.delete_error = delete_error
        self.polls_until_gone = 1

    def get_namespace(self, namespace_id):
        self.calls.append(("get", namespace_id))
        if self.record is None:
            raise CoaApiError("GET", "/x", 404, '{"message": "Namespace not found"}')
        if self.record["status"] == "DELETING":
            self.polls_until_gone -= 1
            if self.polls_until_gone < 0:
                self.record = None
                raise CoaApiError("GET", "/x", 404, '{"message": "Namespace not found"}')
        return {"namespace": dict(self.record)}

    def list_namespaces(self, *, next_token=None, max_results=100):
        self.calls.append(("list", next_token))
        if next_token is None:
            return {"namespaces": [namespace_row()], "nextToken": "2"}
        return {"namespaces": [namespace_row(namespaceId="other")]}

    def create_namespace(self, request, *, client_token):
        body = _wire_body(request)
        self.calls.append(("create", (body, client_token)))
        return {"namespace": {"namespaceId": "new", **body, "status": "ACTIVE"}}

    def update_namespace(self, namespace_id, body):
        self.calls.append(("update", body))
        assert self.record is not None
        self.record.update(body)
        return {"namespace": dict(self.record)}

    def update_namespace_status(self, namespace_id, status):
        self.calls.append(("status", status))
        assert self.record is not None
        self.record["status"] = status
        return {"namespace": dict(self.record)}

    def delete_namespace(self, namespace_id):
        self.calls.append(("delete", namespace_id))
        if self.delete_error:
            raise self.delete_error
        assert self.record is not None
        self.record["status"] = "DELETING"
        return {"namespaceId": namespace_id, "status": "DELETING"}

    def list_sources(self, namespace_id, *, next_token=None, max_results=50):
        return {"items": [{"sourceId": "s1"}, {"sourceId": "s2"}]}

    def list_ontologies(self, namespace_id, *, next_token=None, max_results=100):
        return {"ontologies": [{"ontologyId": "o"}]}

    def list_metrics(self, namespace_id, *, next_token=None, max_results=200):
        raise CoaApiError("GET", "/m", 503, "down")

    def health_check(self):
        return {"status": "ok"}

    def get_system_health(self):
        return {"status": "degraded", "neptuneKg": "error"}

    def list_platform_roles(self):
        return {"roles": [{"roleId": "platform-admin"}]}

    def list_namespace_roles(self, namespace_id):
        return {"roles": [{"roleId": "data-analyst"}]}

    def get_namespace_role(self, namespace_id, role_id):
        self.calls.append(("role", role_id))
        return {"role": {"roleId": role_id, "cedarPolicy": "permit(...);"}}


def grant_row(gid: str, role: str, ptype: str = "User", pid: str = "a@x.com", **extra: Any) -> dict[str, Any]:
    return {"grantId": gid, "namespaceId": GRANT_NS, "principalType": ptype, "principalId": pid, "role": role, **extra}


class FakeGrantClient:
    def __init__(self, grants: list[dict[str, Any]] | None = None) -> None:
        self.grants = list(grants or [grant_row("g-owner", "namespace-owner", pid="owner@x.com")])
        self.ids = {(g["principalType"], g["principalId"], g["role"]): g["grantId"] for g in self.grants}
        self.calls: list[tuple[str, Any]] = []
        # ``sources_error`` is what the sources listing raises (a caller without viewSource gets ``BLIND``); ``mine``
        # replaces the caller's own grants.
        self.sources_error: Exception | None = None
        self.mine: list[dict[str, Any]] | None = None

    def list_sources(self, namespace_id, *, next_token=None, max_results=50, source_type=None):
        self.calls.append(("sources", namespace_id))
        if self.sources_error is not None:
            raise self.sources_error
        return {"sources": []}

    def list_namespace_grants(self, namespace_id, *, principal=None, next_token=None, max_results=100):
        self.calls.append(("list", (principal, next_token)))
        rows = [
            g
            for g in self.grants
            if principal is None or principal_key(g["principalType"], g["principalId"]) == principal
        ]
        if next_token is None and len(rows) > 1:
            return {"grants": rows[:1], "nextToken": "2"}
        return {"grants": rows[1:] if next_token else rows}

    def list_namespace_roles(self, namespace_id):
        self.calls.append(("roles", namespace_id))
        return {
            "roles": [
                {"roleId": r} for r in ("namespace-owner", "namespace-maintainer", "data-steward", "data-analyst")
            ]
        }

    def create_grant(self, namespace_id, request, *, client_token):
        # Like COA: a grant's id is derived from its key (so a re-created grant
        # keeps the original's id), every create stamps a fresh grantedAt, and a
        # create for a key that is still granted answers 409.
        body = _wire_body(request)
        self.calls.append(("create", (body, client_token)))
        key = (body["principalType"], body["principalId"], body["role"])
        if any((g["principalType"], g["principalId"], g["role"]) == key for g in self.grants):
            raise CoaApiError("POST", "/grants", 409, '{"message": "Grant already exists for this principal and role"}')
        if key not in self.ids:
            self.ids[key] = f"g-new-{len(self.ids)}" if "g-new" in self.ids.values() else "g-new"
        grant_id = self.ids[key]
        grant = {"grantId": grant_id, "namespaceId": namespace_id, **body, "grantedAt": datetime.now(UTC).isoformat()}
        self.grants.append(grant)
        return {"grant": grant}

    def delete_grant(self, namespace_id, grant_id):
        self.calls.append(("delete", grant_id))
        self.grants = [g for g in self.grants if g["grantId"] != grant_id]
        return {}

    def list_my_grants(self, *, next_token=None, max_results=1000):
        self.calls.append(("mine", next_token))
        if self.mine is not None:
            return {"grants": self.mine}
        if next_token is None:
            return {"grants": [{"namespaceId": "GLOBAL", "role": "platform-admin"}], "nextToken": "2"}
        return {"grants": [{"namespaceId": GRANT_NS, "role": "data-analyst"}]}


def platform_grant_row(gid: str, role: str, ptype: str = "Group", pid: str = "Admin", **extra: Any) -> dict[str, Any]:
    return {"grantId": gid, "principalType": ptype, "principalId": pid, "role": role, **extra}


class FakePlatformGrantClient(FakeGrantClient):
    def __init__(self, platform: list[dict[str, Any]] | None = None) -> None:
        super().__init__()
        self.platform = list(platform or [platform_grant_row("p-seed", "platform-admin", grantedBy="system")])

    def list_platform_roles(self):
        self.calls.append(("platform_roles", None))
        return {"roles": [{"roleId": "platform-admin"}, {"roleId": "platform-viewer"}]}

    def list_platform_grants(self, *, principal=None, next_token=None, max_results=100):
        self.calls.append(("plist", (principal, next_token, max_results)))
        rows = [
            g
            for g in self.platform
            if principal is None or principal_key(g["principalType"], g["principalId"]) == principal
        ]
        if next_token is None and len(rows) > 1:
            return {"grants": rows[:1], "nextToken": "2"}
        return {"grants": rows[1:] if next_token else rows}

    def create_platform_grant(self, request, *, client_token):
        body = _wire_body(request)
        self.calls.append(("create", (body, client_token)))
        grant = {"grantId": "p-new", **body}
        self.platform.append(grant)
        return {"grant": grant}

    def delete_platform_grant(self, grant_id):
        self.calls.append(("delete", grant_id))
        self.platform = [g for g in self.platform if g["grantId"] != grant_id]
        return {}
