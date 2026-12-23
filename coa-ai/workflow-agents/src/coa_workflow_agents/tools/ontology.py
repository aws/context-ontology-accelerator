# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Strands tools for the OntologyAgent: manage and query the ontologies in a namespace.

Wraps COA's ontology catalog and graph API
(``models/src/main/smithy/ontology-graph.smithy``, the foundational catalog in
``ontology-induction.smithy`` and ``DescribeSchema`` in ``serve.smithy``). The induction workflow
(induce -> review -> accept a proposal) stays on the Induction and Acceptance
agents; this module covers the ontologies once they exist: list, inspect,
download, query the graph, upload or load new ones, and delete.

Same determinism contract as the phase tools: the async operations (upload +
ingest, foundational load, delete) poll to a terminal state internally, so the
agent gets one call and one outcome.

``delete_ontology`` is a dry run unless ``apply=True``, and the delete needs the
``confirmationCode`` the dry run returns; its docstring has the guards.
"""

from __future__ import annotations

import json
import os
import re
import uuid
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any, Literal

from coa_control_plane_server.models.ingest_job_state import IngestJobState
from coa_control_plane_server.models.ontology_file_format import OntologyFileFormat
from coa_control_plane_server.models.ontology_type import OntologyType
from coa_control_plane_server.models.proposal_status import ProposalStatus
from strands import tool
from strands.types.tools import AgentTool

from coa_workflow_agents.clients.coa_api_client import (
    LIST_ONTOLOGIES_MAX_RESULTS,
    LIST_PROPOSALS_MAX_RESULTS,
    CoaApiClient,
    CoaApiError,
)
from coa_workflow_agents.tools._shared import (
    MAX_UPLOAD_BYTES,
    clamp,
    collect_pages,
    confirmation_code,
    datasource_ids,
    first_present,
    has_hidden_part,
    read_local_file,
    refuse_existing,
    safe_relative_path,
    tolerate_initial_not_found,
    write_new_local_file,
)
from coa_workflow_agents.tools.polling import ignore_stale_failure, poll_to_terminal, read_job_id

# GraphVertexKind and OntologyType (ontology-graph.smithy), as Literals for the tool schemas.
# A unit test pins each to the generated enum.
GraphVertexKind = Literal[
    "class",
    "object-property",
    "datatype-property",
    "annotation-property",
    "ontology",
    "property",
    "literal",
    "blank-node",
    "unknown",
]
OntologyTypeName = Literal["foundational", "induced", "user_created", "user_uploaded"]

# VertexIri (ontology-graph.smithy): an http(s) IRI with a host, or a urn:,
# with no whitespace or SPARQL-forbidden characters. Checked locally so a
# malformed IRI fails with a clear message instead of a 400.
_VERTEX_IRI = re.compile(r"^(?:https?://[^/\s<>\"{}|\\^`]|urn:)[^\s<>\"{}|\\^`]*$")
_VERTEX_IRI_MAX_LEN = 2048
_ONTOLOGY_ID_MAX_LEN = 2048

# Bounds from the Smithy model (out-of-range values are a 400).
_GRAPH_SEARCH_MAX_LIMIT = 500
_MAX_OFFSET = 1_000_000
_OVERVIEW_MAX_LIMIT = 10_000
_DESCRIBE_SCHEMA_MAX_RESULTS = 1000
_FILTER_MAX_LEN = 256
_GRAPH_SEARCH_MAX_QUERY = 4000
# GraphSearch lists the namespace's entities for "*"; a blank query is sent as "*".
_GRAPH_SEARCH_LIST_ALL = "*"

# Upload: file extension -> (content type the URL is signed for, ingest format).
# The content types are the ones GetOntologyUploadUrl accepts; the formats are OntologyFileFormat members.
_UPLOAD_FORMATS: dict[str, tuple[str, str]] = {
    ".ttl": ("text/turtle", OntologyFileFormat.TURTLE.value),
    ".rdf": ("application/rdf+xml", OntologyFileFormat.RDF_MINUS_XML.value),
    ".owl": ("application/rdf+xml", OntologyFileFormat.OWL_MINUS_XML.value),
    ".xml": ("application/rdf+xml", OntologyFileFormat.XML.value),
    ".jsonld": ("application/ld+json", OntologyFileFormat.JSON_MINUS_LD.value),
    ".json": ("application/ld+json", OntologyFileFormat.JSON_MINUS_LD.value),
}
_TURTLE_SUFFIXES = (".ttl", ".turtle")
_SOURCE_URL_MAX_LEN = 2048
_FOUNDATIONAL_KEY_MAX_LEN = 128

# IngestJobState (ontology-graph.smithy); embeddings_sync is still in flight.
_INGEST_COMPLETED = IngestJobState.COMPLETED.value
_INGEST_FAILED = IngestJobState.FAILED.value
_DEFAULT_INGEST_TIMEOUT_S = 1800
# COA reads ingest jobs from DynamoDB without a consistent read, so the first
# GetIngestStatus right after the 202 can 404. Treat a 404 as "not visible
# yet" for this long, then as a real error.
_INGEST_VISIBILITY_GRACE_S = 15.0

_INDUCED = OntologyType.INDUCED.value
# delete_ontology refuses foundational (and untyped) ontologies: they are
# COA's curated grounding catalog, reloaded with load_foundational_ontology.
_DELETABLE_TYPES = frozenset({_INDUCED, OntologyType.USER_UPLOADED.value, OntologyType.USER_CREATED.value})
# What deleting the induced ontology does to what the namespace serves; its delete preview says it.
_INDUCED_DELETE_NOTE = (
    "Deleting the induced ontology also stops serving it: its ontology versions stay listed as retired and "
    "can no longer be deployed, nothing is served until a new proposal is accepted and deployed, and that "
    "accept starts a new version history, without the Ontology designer's edits."
)
# Ontology registry row markers (OntologyRecord): status "deleting" while an
# async delete runs; deleteError set when that teardown failed.
_ROW_DELETING = "deleting"
_GONE_SENTINEL = "GONE"
_DEFAULT_DELETE_TIMEOUT_S = 1800
# A resend is refused while the 'deleting' row's updatedAt is less than this many seconds old, whatever wait the
# model asks for.
_RESEND_AFTER_S = 1800
# Longest wait a model-supplied ``timeout_seconds`` may ask for; the run deadline bounds it further.
_MAX_WAIT_S = 3600


def _require_ontology_id(ontology_id: Any, label: str = "ontology_id") -> str:
    """Return ``ontology_id`` if it is a non-blank string within COA's length limit, else raise (naming ``label``)."""
    if not isinstance(ontology_id, str) or not ontology_id.strip() or len(ontology_id) > _ONTOLOGY_ID_MAX_LEN:
        raise ValueError(f"{label} must be a non-blank IRI or URN of at most {_ONTOLOGY_ID_MAX_LEN} characters")
    return ontology_id


def _optional_ontology_id(ontology_id: Any, label: str) -> str | None:
    """``None``, or ``ontology_id`` checked like ``_require_ontology_id``."""
    return None if ontology_id is None else _require_ontology_id(ontology_id, label)


def _optional_filter(value: Any, label: str) -> str | None:
    """``None``, or a 1-256 character, non-blank filter value (COA answers 400 otherwise)."""
    if value is None:
        return None
    if not isinstance(value, str) or not value.strip() or len(value) > _FILTER_MAX_LEN:
        raise ValueError(f"{label} must be 1-{_FILTER_MAX_LEN} characters and not blank")
    return value


def _require_vertex_iri(uri: Any) -> str:
    """Return ``uri`` if it is a valid COA VertexIri, else raise ``ValueError``."""
    if not isinstance(uri, str) or len(uri) > _VERTEX_IRI_MAX_LEN or not _VERTEX_IRI.fullmatch(uri):
        raise ValueError(f"uri must be an http(s):// IRI with a host or a urn:, without spaces, got {uri!r}")
    return uri


def _ingest_job(response: dict[str, Any]) -> dict[str, Any]:
    """The IngestJob inside a COA ingest response (``{result: IngestJob}``), tolerating a bare job."""
    result = response.get("result")
    return result if isinstance(result, dict) else response


def _ontology_id_of(record: dict[str, Any]) -> Any:
    """The record's ontology id, tolerating snake_case."""
    return first_present(record, "ontologyId", "ontology_id")


def _ingest_done(job: dict[str, Any]) -> bool:
    return job.get("status") == _INGEST_COMPLETED


def _ingest_failed(job: dict[str, Any]) -> bool:
    return job.get("status") == _INGEST_FAILED


def _find_ontology(records: list[dict[str, Any]], ontology_id: str) -> dict[str, Any] | None:
    """The record whose id is exactly ``ontology_id``."""
    return next((o for o in records if _ontology_id_of(o) == ontology_id), None)


def _proposals_deleted_with(proposals: list[dict[str, Any]], ontology_id: str) -> list[dict[str, Any]]:
    """The proposals COA deletes together with ``ontology_id``, as far as the API shows them.

    Mirrors COA's ``_proposal_ids_to_delete_with_ontology``: accepted
    proposals for the ontology, plus every proposal whose
    ``metadata.grounding_ontologies_used`` lists it. (COA also unions the
    registry row's ``source_proposals``, which no API returns.)
    """
    selected = []
    for p in proposals:
        raw_metadata = p.get("metadata")
        metadata: dict[str, Any] = raw_metadata if isinstance(raw_metadata, dict) else {}
        grounded = first_present(metadata, "grounding_ontologies_used", "groundingOntologiesUsed") or []
        accepted_here = p.get("status") == ProposalStatus.ACCEPTED.value and _ontology_id_of(p) == ontology_id
        if accepted_here or (isinstance(grounded, list) and ontology_id in grounded):
            selected.append(p)
    return selected


def _seconds_since(timestamp: Any) -> float | None:
    """Seconds since an ISO-8601 timestamp (COA's ``updatedAt``), or None if it can't be parsed."""
    if not isinstance(timestamp, str) or not timestamp:
        return None
    try:
        then = datetime.fromisoformat(timestamp)
    except ValueError:
        return None
    if then.tzinfo is None:
        then = then.replace(tzinfo=UTC)
    return (datetime.now(UTC) - then).total_seconds()


def _confirmation_code(namespace_id: str, ontology: dict[str, Any], proposals: list[dict[str, Any]]) -> str:
    """Short code binding an ``apply=True`` delete to the preview: the ontology and proposals it showed."""
    canonical = json.dumps([namespace_id, ontology, proposals], sort_keys=True)
    return confirmation_code(canonical)


def build_ontology_tools(client: CoaApiClient, namespace_id: str) -> list[AgentTool]:
    """Build the OntologyAgent's tool set, bound to one namespace + API client."""

    def all_ontologies(**filters: Any) -> list[dict[str, Any]]:
        return collect_pages(
            lambda tok: client.list_ontologies(
                namespace_id, next_token=tok, max_results=LIST_ONTOLOGIES_MAX_RESULTS, **filters
            ),
            "ontologies",
        )

    def ingest_fetch(ontology_id: str, job_id: str) -> Callable[[], dict[str, Any]]:
        return tolerate_initial_not_found(
            lambda: _ingest_job(client.get_ingest_status(namespace_id, ontology_id, job_id)),
            {"jobId": job_id, "status": IngestJobState.PENDING.value},
            _INGEST_VISIBILITY_GRACE_S,
        )

    @tool
    def list_ontologies(
        ontology_type: OntologyTypeName | None = None,
        domain_tag: str | None = None,
        uri: str | None = None,
        source_registry: str | None = None,
        license_tier: str | None = None,
    ) -> dict[str, Any]:
        """List EVERY ontology registered in this namespace (``ListOntologies``, read-only).

        Pages through all of them (COA can return an empty page that still has
        a ``nextToken``; it is followed). Optional filters are exact matches.

        Args:
            ontology_type: ``foundational``, ``induced``, ``user_created`` or
                ``user_uploaded``.
            domain_tag: Only ontologies carrying this domain tag.
            uri: Only the ontology with exactly this canonical IRI.
            source_registry: e.g. ``induced`` or ``document``.
            license_tier: e.g. ``restricted``.

        Returns:
            ``{ontologies: [OntologyRecord, ...], count}``. Each record has
            ``ontologyId``, ``uri``, ``title``, ``ontologyType``,
            ``parseStatus`` (``pending``/``ok``/``parse_error``), ``status``
            (``deleting`` during a delete), counts, ``graphUri`` and timestamps.
        """
        ontologies = all_ontologies(
            ontology_type=ontology_type,
            domain_tag=_optional_filter(domain_tag, "domain_tag"),
            uri=_optional_ontology_id(uri, "uri"),
            source_registry=_optional_filter(source_registry, "source_registry"),
            license_tier=_optional_filter(license_tier, "license_tier"),
        )
        return {"ontologies": ontologies, "count": len(ontologies)}

    @tool
    def get_ontology(ontology_id: str) -> dict[str, Any]:
        """Get one ontology's registry record and graph metadata (``GetOntology``, read-only).

        Args:
            ontology_id: The ``ontologyId`` from ``list_ontologies``.
        """
        return client.get_ontology(namespace_id, _require_ontology_id(ontology_id))

    @tool
    def download_ontology(ontology_id: str, out_path: str) -> dict[str, Any]:
        """Download an ontology as Turtle to a NEW local file (``DownloadOntology``).

        Reads COA and writes a file on the machine this server runs on. COA
        serializes the ontology's named graph and serves it through a
        short-lived presigned S3 URL; this tool fetches it and writes the file,
        so the URL (a bearer credential) is never returned. It never replaces
        a file: if ``out_path`` exists the call is refused, so a second backup
        needs a new name.

        Args:
            ontology_id: The ``ontologyId`` from ``list_ontologies``.
            out_path: Output file path, RELATIVE to the working directory
                (absolute paths and ``..`` escapes are rejected). It must be a
                visible ``.ttl`` or ``.turtle`` file in an existing directory;
                ``.ttl`` is appended when the path has no extension. The file must
                not exist yet.

        Returns:
            ``{ontologyId, path, bytes}``.

        Raises:
            ValueError: ``out_path`` is not allowed or already exists, or the ontology is over 100 MiB.
            OSError: the directory of ``out_path`` does not exist, or the file cannot be written.
            RuntimeError: COA answered 404: the ontology does not exist, or
                its graph holds no triples yet (e.g. its ingest failed or is
                still running, or no accepted version of it is deployed yet).
                Nothing is written then. COA also answering with no content raises.
        """
        _require_ontology_id(ontology_id)
        if not os.path.splitext(out_path)[1]:
            out_path = f"{out_path}.ttl"
        safe_path = safe_relative_path(out_path, label="download path")
        if has_hidden_part(safe_path) or not safe_path.lower().endswith(_TURTLE_SUFFIXES):
            raise ValueError(f"download path must be a .ttl or .turtle file that is not hidden: {out_path!r}")
        refuse_existing(safe_path, f"download path {out_path!r}")
        try:
            link = client.get_ontology_download_url(namespace_id, ontology_id)
        except CoaApiError as exc:
            if exc.status_code != 404:
                raise
            raise RuntimeError(
                f"nothing to download for {ontology_id!r}: COA has no such ontology, or its graph holds no "
                "triples yet (an ingest that failed or is still running, or no accepted version deployed yet). Check "
                "list_ontologies / get_ingest_status; no file was written"
            ) from exc
        url = first_present(link, "downloadUrl", "download_url")
        if not url:
            raise RuntimeError(f"DownloadOntology returned no download URL (keys: {sorted(link.keys())})")
        data = client.download_presigned(str(url), max_bytes=MAX_UPLOAD_BYTES)
        if not data:
            raise RuntimeError(f"DownloadOntology served an empty file for {ontology_id!r}; nothing was written")
        write_new_local_file(safe_path, data, f"download path {out_path!r}")
        return {"ontologyId": ontology_id, "path": safe_path, "bytes": len(data)}

    @tool
    def list_foundational_ontologies() -> dict[str, Any]:
        """List COA's curated catalog of foundational ontologies (read-only).

        These are well-known public ontologies (Schema.org, FOAF, PROV-O, FIBO
        modules, ...) that can be loaded into the namespace for grounding with
        ``load_foundational_ontology``. Not paged: the catalog is a short,
        fixed list.

        Returns:
            ``{items: [{key, ...display metadata}, ...]}``. Pass ``key`` to
            ``load_foundational_ontology``.
        """
        return client.list_foundational_ontologies(namespace_id)

    @tool
    def get_ingest_status(ontology_id: str, job_id: str) -> dict[str, Any]:
        """Get an ontology ingest/load job's status (``GetIngestStatus``, read-only).

        ``upload_ontology`` and ``load_foundational_ontology`` already wait for
        their job; use this for a job started in an earlier call.

        Args:
            ontology_id: The ontology the job belongs to (``ontologyId``).
            job_id: The ``jobId`` of the ingest or load job.

        Returns:
            The ``IngestJob``: ``jobId``, ``ontologyId``, ``status``
            (``pending``/``running``/``embeddings_sync``/``completed``/
            ``failed``), ``error`` and ``result`` counts.
        """
        return _ingest_job(client.get_ingest_status(namespace_id, _require_ontology_id(ontology_id), job_id))

    @tool
    def graph_search(
        query: str = _GRAPH_SEARCH_LIST_ALL,
        kind: GraphVertexKind | None = None,
        ontology_id: str | None = None,
        exclude_ontology_id: str | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> dict[str, Any]:
        """Substring-search entity IRIs and labels across the namespace's graphs (``GraphSearch``, read-only).

        Args:
            query: Text matched against IRIs and labels (at most 4000
                characters). ``"*"`` (the default) or an empty query lists the
                namespace's entities, page by page. Combine with ``kind`` /
                ``ontology_id`` to browse, e.g. every class of one ontology.
            kind: Restrict to one vertex kind, e.g. ``class``.
            ontology_id: Only hits from this ontology's named graph.
            exclude_ontology_id: Leave out hits from this ontology's graph.
            limit: Page size (default 50, clamped to 1-500).
            offset: Hits to skip, for paging (clamped to 0-1,000,000).

        Returns:
            ``{hits: [{uri, label, kind, graphUris}], totalCount?}``.
            ``totalCount`` (the match count across all pages) is in the
            Smithy model but a response may omit it.
        """
        if not isinstance(query, str) or len(query) > _GRAPH_SEARCH_MAX_QUERY:
            raise ValueError(f"query must be at most {_GRAPH_SEARCH_MAX_QUERY} characters")
        return client.graph_search(
            namespace_id,
            query.strip() or _GRAPH_SEARCH_LIST_ALL,
            kind=kind,
            ontology_id=_optional_ontology_id(ontology_id, "ontology_id"),
            exclude_ontology_id=_optional_ontology_id(exclude_ontology_id, "exclude_ontology_id"),
            limit=clamp(limit, 1, _GRAPH_SEARCH_MAX_LIMIT),
            offset=clamp(offset, 0, _MAX_OFFSET),
        )

    @tool
    def get_graph_class(uri: str) -> dict[str, Any]:
        """Look up one class in the graph by IRI (``GetGraphClass``, read-only).

        Args:
            uri: The class IRI, an ``http(s)://`` IRI or a ``urn:``.

        Returns:
            The ``GraphVertex``: ``uri``, ``kind``, ``labels``, ``comments``,
            ``altLabels``, ``types``, ``graphUris``, ``isMapped`` (backed by an
            R2RML mapping), ``superseded`` annotations and outgoing ``edges``.
        """
        return client.get_graph_vertex(namespace_id, "class", _require_vertex_iri(uri))

    @tool
    def get_graph_object_property(uri: str) -> dict[str, Any]:
        """Look up one object property (a relationship) in the graph by IRI (read-only).

        Args:
            uri: The property IRI, an ``http(s)://`` IRI or a ``urn:``.

        Returns:
            The ``GraphVertex`` (same shape as ``get_graph_class``).
        """
        return client.get_graph_vertex(namespace_id, "object-property", _require_vertex_iri(uri))

    @tool
    def get_graph_datatype_property(uri: str) -> dict[str, Any]:
        """Look up one datatype property (an attribute) in the graph by IRI (read-only).

        Args:
            uri: The property IRI, an ``http(s)://`` IRI or a ``urn:``.

        Returns:
            The ``GraphVertex`` (same shape as ``get_graph_class``).
        """
        return client.get_graph_vertex(namespace_id, "datatype-property", _require_vertex_iri(uri))

    @tool
    def get_ontology_overview(
        ontology_id: str, limit: int | None = None, offset: int = 0, sample: bool = False
    ) -> dict[str, Any]:
        """Classes and properties actually stored in one ontology's graph (``GetOntologyOverview``, read-only).

        Read from the graph store, so it shows what landed in the knowledge
        graph. Each collection is paged independently by ``limit``/``offset``;
        the ``total*`` counts give the full sizes.

        Args:
            ontology_id: The ontology to summarize.
            limit: Max entries per collection (clamped to 1-10000; omit for
                COA's default).
            offset: Zero-based offset into each collection.
            sample: Return a small taxonomy seed (top roots and some
                descendants, no properties) for a very large ontology.

        Returns:
            ``{ontologyId, namespace, graphUri, classes, objectProperties,
            datatypeProperties, totalClasses, totalObjectProperties,
            totalDatatypeProperties}``. A class's ``groundedTo``/``matchType``
            show what it was grounded to.
        """
        return client.get_ontology_overview(
            namespace_id,
            _require_ontology_id(ontology_id),
            limit=None if limit is None else clamp(limit, 1, _OVERVIEW_MAX_LIMIT),
            offset=clamp(offset, 0, _MAX_OFFSET),
            sample=sample,
        )

    @tool
    def describe_schema(include_properties: bool = False, max_results: int | None = None) -> dict[str, Any]:
        """The namespace's queryable schema: classes (and optionally their properties) across every ontology.

        ``DescribeSchema``, read-only; the same view COA's MCP
        ``describe_schema`` serves to query agents.

        Args:
            include_properties: Include each class's properties.
            max_results: Max classes to return (clamped to 1-1000; omit for
                COA's default).

        Returns:
            ``{classes: [...], ontologyVersion}``.
        """
        return client.describe_schema(
            namespace_id,
            include_properties=include_properties,
            max_results=None if max_results is None else clamp(max_results, 1, _DESCRIBE_SCHEMA_MAX_RESULTS),
        )

    @tool
    def upload_ontology(
        file_path: str,
        ontology_id: str | None = None,
        title: str | None = None,
        ontology_type: Literal["user_uploaded", "user_created"] = "user_uploaded",
        timeout_seconds: int = _DEFAULT_INGEST_TIMEOUT_S,
    ) -> dict[str, Any]:
        """Upload a local ontology file into the namespace and WAIT for it to be ingested.

        Three COA steps in one call: ``GetOntologyUploadUrl`` (a presigned S3
        URL), the file PUT to that URL, then ``IngestOntologyFromS3`` (parse,
        store in the graph, embed), polled via ``GetIngestStatus`` to
        ``completed`` or ``failed``. The ingest sends a fresh ``clientToken``,
        so a transient retry can't start a second ingest.

        Args:
            file_path: The ontology file, RELATIVE to the working directory
                (absolute paths and ``..`` escapes are rejected, and so are hidden
                files and files in hidden directories). Format comes
                from the extension: ``.ttl`` (Turtle), ``.rdf``/``.owl``/``.xml``
                (RDF/XML), ``.jsonld``/``.json`` (JSON-LD). Up to 100 MiB.
            ontology_id: IRI/URN to register it under; omit and COA assigns
                ``urn:ontology:upload-<id>``.
            title: Display title.
            ontology_type: ``user_uploaded`` (default) or ``user_created``.
            timeout_seconds: Give up waiting for the ingest after this long (clamped to 1-3600).

        Returns:
            The terminal ``IngestJob`` (``status == "completed"``) plus
            ``ontologyId``.

        Raises:
            RuntimeError: the ingest job failed (its ``error`` says why) or the
                poll timed out.
            CoaApiError: COA refused the upload, e.g. 409 while an ontology
                delete runs in the namespace (nothing was started; retry once it
                has ended), while another upload of the same ontology runs
                (retry once it has finished; one that stopped reads as failed
                after six hours, and the ontology must then be deleted before
                it is uploaded again), or while a delete of this
                ontology has not finished (delete it again first; when
                list_ontologies does not show it, COA runs that delete again
                itself: upload once it has finished).
        """
        timeout_seconds = clamp(timeout_seconds, 1, _MAX_WAIT_S)
        safe_path = safe_relative_path(file_path, label="ontology file path")
        extension = os.path.splitext(safe_path)[1].lower()
        if extension not in _UPLOAD_FORMATS:
            raise ValueError(f"unsupported ontology file extension {extension!r}; use one of {sorted(_UPLOAD_FORMATS)}")
        if has_hidden_part(safe_path):
            raise ValueError(
                f"ontology file path must not be a hidden file or inside a hidden directory: {file_path!r}"
            )
        _optional_ontology_id(ontology_id, "ontology_id")
        opened, data = read_local_file(file_path, label="ontology file path", extensions=tuple(_UPLOAD_FORMATS))
        content_type, file_format = _UPLOAD_FORMATS[os.path.splitext(opened)[1].lower()]

        grant = client.get_ontology_upload_url(
            namespace_id,
            filename=os.path.basename(opened),
            content_type=content_type,
            ontology_id=ontology_id,
            title=title,
        )
        upload_url = first_present(grant, "uploadUrl", "upload_url")
        s3_key = first_present(grant, "s3Key", "s3_key")
        registered_id = _ontology_id_of(grant) or ontology_id
        if not upload_url or not s3_key or not registered_id:
            raise RuntimeError(f"GetOntologyUploadUrl response is incomplete (keys: {sorted(grant.keys())})")
        client.put_presigned(str(upload_url), data, content_type)

        ingest_body: dict[str, Any] = {"s3Key": s3_key, "format": file_format, "ontologyType": ontology_type}
        if title:
            ingest_body["title"] = title
        started = _ingest_job(
            client.ingest_ontology_from_s3(
                namespace_id, str(registered_id), ingest_body, client_token=str(uuid.uuid4())
            )
        )
        job_id = read_job_id(started, "jobId")
        if not job_id:
            raise RuntimeError(f"IngestOntologyFromS3 returned no job id (keys: {sorted(started.keys())})")
        job = poll_to_terminal(
            f"ontology {registered_id} ingest",
            ingest_fetch(str(registered_id), job_id),
            operation="ontology_ingest",
            is_terminal=_ingest_done,
            is_failure=_ingest_failed,
            timeout_s=float(timeout_seconds),
        )
        return {**job, "ontologyId": registered_id}

    @tool
    def fetch_ontology(ontology_id: str, source_url: str | None = None) -> dict[str, Any]:
        """Refresh an already-registered ontology's catalog record from its source URL (``FetchOntology``).

        COA fetches the source (``ontology_id`` must already be registered, or
        COA returns 404), caches the file, and updates the record's parse
        status, class, property and axiom counts and ``last_fetched``. It does
        NOT rewrite the ontology's graph or embeddings: for that, upload the
        file again. Uses the stored source URL, or ``source_url`` when given,
        which is then stored as the new source URL. Synchronous (30 s limit,
        no retry). To add a NEW ontology use ``upload_ontology`` or
        ``load_foundational_ontology``.

        Args:
            ontology_id: The registered ontology to refresh.
            source_url: Override URL to fetch from; must be ``https://`` (COA
                refuses hosts that do not resolve to public addresses, redirects
                with 400, a body over 64 MB with 413, and a compressed body other
                than gzip or deflate with 502).

        Returns:
            COA's fetch summary as COA sent it, minus the server-side
            ``file_path``: ``parse_status``, ``class_count``,
            ``property_count``, ``axiom_count`` and ``last_fetched`` (the
            deployed API sends them at the top level; its Smithy model wraps
            them in ``result``). A parse error is reported there, not raised.

        Raises:
            RuntimeError: COA's answer has neither a ``result`` object nor a ``parse_status``.
        """
        _require_ontology_id(ontology_id)
        if source_url is not None and (not source_url.startswith("https://") or len(source_url) > _SOURCE_URL_MAX_LEN):
            raise ValueError(f"source_url must be an https:// URL of at most {_SOURCE_URL_MAX_LEN} characters")
        fetched = client.fetch_ontology(namespace_id, ontology_id, source_url=source_url)
        if not isinstance(fetched.get("result"), dict) and "parse_status" not in fetched:
            raise RuntimeError(f"FetchOntology returned no result (keys: {sorted(fetched.keys())})")
        # Withhold the server-side cache path the flat summary carries.
        return {k: v for k, v in fetched.items() if k not in ("file_path", "filePath")}

    @tool
    def load_foundational_ontology(key: str, timeout_seconds: int = _DEFAULT_INGEST_TIMEOUT_S) -> dict[str, Any]:
        """Load a curated foundational ontology into the namespace and WAIT for it (``LoadFoundationalOntology``).

        Foundational ontologies are what induction grounds new classes
        against. Loading one that is already present refreshes it. COA runs
        the fetch, parse and embedding in the background; this tool polls the
        ingest job to ``completed`` or ``failed``. Sends a fresh
        ``clientToken`` per call.

        Args:
            key: The catalog ``key`` from ``list_foundational_ontologies``.
            timeout_seconds: Give up waiting after this long (clamped to 1-3600;
                large ontologies such as FIBO or Schema.org take a while to embed).

        Returns:
            The terminal ``IngestJob`` plus ``ontologyId`` (the ontology's IRI).

        Raises:
            RuntimeError: the load failed or the poll timed out.
        """
        if not isinstance(key, str) or not key.strip() or len(key) > _FOUNDATIONAL_KEY_MAX_LEN:
            raise ValueError(
                "key must be a catalog key from list_foundational_ontologies "
                f"(1-{_FOUNDATIONAL_KEY_MAX_LEN} characters)"
            )
        timeout_seconds = clamp(timeout_seconds, 1, _MAX_WAIT_S)
        started = _ingest_job(client.load_foundational_ontology(namespace_id, key, client_token=str(uuid.uuid4())))
        job_id = read_job_id(started, "jobId")
        ontology_id = _ontology_id_of(started)
        if not job_id or not ontology_id:
            raise RuntimeError(f"LoadFoundationalOntology returned no job handle (keys: {sorted(started.keys())})")
        job = poll_to_terminal(
            f"foundational ontology {key} load",
            ingest_fetch(str(ontology_id), job_id),
            operation="foundational_ontology_load",
            is_terminal=_ingest_done,
            is_failure=_ingest_failed,
            timeout_s=float(timeout_seconds),
        )
        return {**job, "ontologyId": ontology_id}

    @tool
    def delete_ontology(
        ontology_id: str,
        apply: bool = False,
        confirmation_code: str | None = None,
        resend: bool = False,
        timeout_seconds: int = _DEFAULT_DELETE_TIMEOUT_S,
    ) -> dict[str, Any]:
        """Delete an induced or user ontology from the namespace: DRY RUN unless ``apply=True``.

        PERMANENT and wide: COA drops the ontology's graph triples and vector
        embeddings, its registry row, AND the proposals tied to it (the
        accepted proposals that built it and any proposal grounded against
        it), with their Ontology designer drafts. Deleting the namespace's
        INDUCED ontology also stops serving it: COA retires its ontology
        versions (they stay listed and can no longer be deployed) and scales
        the namespace's text-to-SQL service (VKG) to zero, nothing is served until a new
        proposal is accepted and deployed, and that accept starts a new
        version history. Always call it first with ``apply=False`` (the
        default) and show the caller the preview. The preview returns a ``confirmationCode``;
        the delete itself (``apply=True``) is refused unless it carries that
        code, which is a hash of what the preview shows (the ontology's id, uri,
        title, type, status and counts, and each proposal's id and status), so it
        is refused after any of them changed.

        Guards, checked before anything is deleted:
        - ``ontology_id`` must match, exactly, the ``ontologyId`` of an
          ontology ``list_ontologies`` currently returns (copy it from there;
          a guessed or near-miss IRI is refused).
        - Only INDUCED, USER_UPLOADED and USER_CREATED ontologies can be
          deleted (e.g. to undo a mistaken ``upload_ontology``). Foundational
          and untyped ontologies are refused: they are COA's grounding
          catalog.
        - A USER_UPLOADED or USER_CREATED ontology is refused while the
          namespace holds any INDUCED ontology, whether or not it was
          grounded against this one (COA answers 409). The refusal names the
          induced ontologies; delete those first. Once none is
          left, deleting an uploaded ontology also deletes any proposals
          grounded against it (listed in the preview). One already
          ``deleting`` is not refused here: COA finishes a delete that has
          dropped the ontology's graph, and answers 409 to one that had not.

        With ``apply=True`` this calls ``DeleteOntology`` and polls until the
        ontology is no longer listed (COA keeps it listed as ``deleting``
        until its background teardown finishes). An ontology already
        ``deleting`` rejoins that delete; a stuck delete (``deleteError``
        set) is re-sent. COA sets ``deleteError`` on a delete whose teardown
        died once it has made no progress for 30 minutes, and answers a
        DELETE sent again while this ontology's teardown still runs without
        starting a second one. If a previous ``apply=True`` timed out with the
        ontology still ``deleting`` and no ``deleteError``, run a fresh dry
        run and pass ``resend=True`` to send the delete again. Use ``resend``
        ONLY then. The tool refuses ``resend`` while the row was updated less than 30 minutes
        ago, whatever ``timeout_seconds`` says; a row whose ``updatedAt``
        cannot be read counts as old. COA refuses the DELETE (409) while a
        deployment, another ontology's delete or a version publish runs in
        the namespace; nothing is deleted then.

        Args:
            ontology_id: The exact ``ontologyId`` to delete.
            apply: ``False`` (default) = preview only; ``True`` = delete.
            confirmation_code: The ``confirmationCode`` from the preview
                (required with ``apply=True``).
            resend: Re-send the delete even though the ontology is already
                ``deleting`` (only after a timed-out ``apply=True``).
            timeout_seconds: Give up waiting for the teardown after this long (clamped to 1-3600).

        Returns:
            Dry run: ``{dryRun: True, ontology: {...}, proposalsToDelete: [...],
            datasourceIds: [...], confirmationCode, note}``. Applied:
            ``{dryRun: False, deleted: True, ontologyId, proposalsToDelete}``
            (the proposals COA was asked to remove with it; one of them it
            could not delete ends the delete with a ``deleteError`` once the
            graph and embeddings are gone, and applying again finishes it,
            see Raises). Refused: ``{error: "not_found" (plus
            ``knownOntologyIds``) | "refused" (plus ``inducedOntologyIds``
            when induced ontologies block it) | "confirmation", errors: [...]}``
            with nothing deleted.

        Raises:
            ValueError: ``ontology_id`` is blank or too long.
            RuntimeError: the teardown reported ``deleteError`` (retryable:
                preview and apply again) or the poll timed out.
            CoaApiError: COA refused the delete, e.g. 409 while a deployment,
                another delete or a version publish runs in the namespace
                (nothing was deleted; retry once it has ended).
        """
        _require_ontology_id(ontology_id)
        timeout_seconds = clamp(timeout_seconds, 1, _MAX_WAIT_S)
        listed = all_ontologies()
        record = _find_ontology(listed, ontology_id)
        if record is None:
            known = sorted(str(_ontology_id_of(o)) for o in listed)
            return {
                "error": "not_found",
                "errors": [f"no ontology with ontologyId exactly {ontology_id!r}; copy it from list_ontologies"],
                "knownOntologyIds": known[:50],
            }
        if record.get("ontologyType") not in _DELETABLE_TYPES:
            return {
                "error": "refused",
                "errors": [
                    f"{ontology_id!r} is a {record.get('ontologyType') or 'untyped'} ontology; this tool deletes "
                    "only induced, user_uploaded and user_created ontologies (foundational ones are COA's "
                    "grounding catalog)"
                ],
            }
        # A delete already under way passed COA's check when it began: COA finishes it once its graph is gone.
        if record.get("ontologyType") != _INDUCED and record.get("status") != _ROW_DELETING:
            induced = sorted(
                str(_ontology_id_of(o))
                for o in listed
                if o.get("ontologyType") == _INDUCED and _ontology_id_of(o) != ontology_id
            )
            if induced:
                return {
                    "error": "refused",
                    "errors": [
                        f"cannot delete {ontology_id!r}: COA refuses to delete a non-induced ontology while the "
                        "namespace holds any induced ontology; delete these first"
                    ],
                    "inducedOntologyIds": induced[:50],
                }
        proposals = _proposals_deleted_with(
            collect_pages(
                lambda tok: client.list_proposals(namespace_id, next_token=tok, max_results=LIST_PROPOSALS_MAX_RESULTS),
                "proposals",
            ),
            ontology_id,
        )
        proposal_refs = sorted(
            (
                {"proposalId": first_present(p, "proposalId", "proposal_id", "id"), "status": p.get("status")}
                for p in proposals
            ),
            key=lambda r: str(r["proposalId"]),
        )
        shown = {
            k: record.get(k)
            for k in ("ontologyId", "uri", "title", "ontologyType", "status", "classCount", "propertyCount")
        }
        code = _confirmation_code(namespace_id, shown, proposal_refs)
        if not apply:
            note = (
                "Nothing was deleted. COA may also delete proposals recorded only on the ontology's internal "
                "registry row, which the API does not list. To delete, call again with apply=True and this "
                "confirmationCode."
            )
            if record.get("ontologyType") == _INDUCED:
                note = f"{note} {_INDUCED_DELETE_NOTE}"
            return {
                "dryRun": True,
                "ontology": shown,
                "proposalsToDelete": proposal_refs,
                "datasourceIds": sorted({ds for p in proposals for ds in datasource_ids(p)}),
                "confirmationCode": code,
                "note": note,
            }
        if confirmation_code != code:
            return {
                "error": "confirmation",
                "errors": [
                    "apply=True needs the confirmationCode from a fresh dry run of this ontology "
                    "(the code changes if the ontology or its proposals changed)"
                ],
            }

        had_error = bool(record.get("deleteError"))
        if resend and not had_error and record.get("status") == _ROW_DELETING:
            age_s = _seconds_since(record.get("updatedAt"))
            if age_s is not None and age_s < _RESEND_AFTER_S:
                return {
                    "error": "refused",
                    "errors": [
                        f"the ontology's row was last updated {int(age_s)}s ago and its delete may still be "
                        f"running; resend only once it has gone unchanged for {_RESEND_AFTER_S}s; resending now "
                        "would start a second teardown"
                    ],
                }
        if record.get("status") != _ROW_DELETING or had_error or resend:
            client.delete_ontology(namespace_id, ontology_id)

        record_uri = record.get("uri")

        def fetch() -> dict[str, Any]:
            rows = all_ontologies(uri=record_uri) if record_uri else []
            row = _find_ontology(rows, ontology_id)
            if row is None:
                # The uri filter matches the STORED attribute, and COA fills in
                # a missing one with the id when listing; confirm with one
                # unfiltered scan before reporting the ontology gone.
                row = _find_ontology(all_ontologies(), ontology_id)
            return {"status": _GONE_SENTINEL} if row is None else row

        poll_to_terminal(
            f"ontology {ontology_id} delete",
            fetch,
            operation="ontology_delete",
            is_terminal=lambda r: r.get("status") == _GONE_SENTINEL,
            # COA clears deleteError when the re-issued delete starts, but the
            # first reads can still show the old one.
            is_failure=ignore_stale_failure(lambda r: bool(r.get("deleteError")), started_in_failure=had_error),
            timeout_s=float(timeout_seconds),
        )
        return {"dryRun": False, "deleted": True, "ontologyId": ontology_id, "proposalsToDelete": proposal_refs}

    return [
        list_ontologies,
        get_ontology,
        download_ontology,
        list_foundational_ontologies,
        get_ingest_status,
        graph_search,
        get_graph_class,
        get_graph_object_property,
        get_graph_datatype_property,
        get_ontology_overview,
        describe_schema,
        upload_ontology,
        fetch_ontology,
        load_foundational_ontology,
        delete_ontology,
    ]


# Mutating / costly tools: require confirmation. delete_ontology is listed even
# though its default is a dry run: the gate authorizes the tool, and its
# confirmationCode makes the delete itself require a prior preview.
MUTATING_TOOL_NAMES = frozenset({"upload_ontology", "fetch_ontology", "load_foundational_ontology", "delete_ontology"})
