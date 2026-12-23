# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Ontology catalog CRUD router.

Routes go through the factory-built :class:`GraphStore` so the backend
selected by ``WORKBENCH_BACKEND`` (default ``opensearch_neptune``) is
honoured. Per-request ``namespace`` is threaded through by fetching a
namespace-bound store from :func:`build_stores` (cached).

Two listings exist:

  - ``list_ontologies`` (``GET /ontologies``) — authoritative: reads the
    per-namespace DynamoDB registry written by the ingest pipeline.
  - ``get_ontology`` (``GET /ontologies/{id}``) — prefers the registry
    row (which carries catalog metadata, graph_uri, and embedding
    bookkeeping) and falls back to the graph store for rows created
    before the registry existed.

``POST /ontologies/{ontology_id:path}/upload`` is the single file-ingest
entry point. It creates the ontology registry entry when it doesn't
exist and merges the uploaded content into it when it does (graph
triples accumulate via SPARQL set semantics; the registry row is
refreshed with the latest counts). The upload paths delegate to
:func:`coa_ontology.catalog.ingest.ingest_ontology_and_wait`
(ingest + embedding-readiness wait). ``POST /ontology/proposals/{id}/accept``
does not use it: accept publishes an ontology version, which a deployment
(:mod:`coa_ontology.versions.deploy`) then materializes.
"""

import contextlib
import errno
import hashlib
import ipaddress
import logging
import math
import os
import re
import socket
import stat
import urllib.parse
import uuid
import zlib
from datetime import UTC, datetime
from threading import Thread
from typing import Annotated, Any, Literal

# Request/response bodies come from the Smithy-generated control-plane models
# (single source of truth for the wire contract) rather than hand-rolled
# duplicates — they already carry camelCase aliases + populate_by_name.
from coa_control_plane_server.models.get_ingest_status_response_content import (
    GetIngestStatusResponseContent,
)
from coa_control_plane_server.models.get_ontology_upload_url_request_content import (
    GetOntologyUploadUrlRequestContent,
)
from coa_control_plane_server.models.get_ontology_upload_url_response_content import (
    GetOntologyUploadUrlResponseContent,
)
from coa_control_plane_server.models.ingest_job import IngestJob
from coa_control_plane_server.models.ingest_job_state import IngestJobState
from coa_control_plane_server.models.ingest_ontology_from_s3_request_content import (
    IngestOntologyFromS3RequestContent,
)
from coa_control_plane_server.models.ingest_ontology_from_s3_response_content import (
    IngestOntologyFromS3ResponseContent,
)
from coa_control_plane_server.models.list_ontologies_response_content import (
    ListOntologiesResponseContent,
)
from coa_control_plane_server.models.ontology_record import (
    OntologyRecord as _OntologyRecord,
)
from coa_control_plane_server.models.ontology_type import OntologyType
from fastapi import APIRouter, File, Form, Header, HTTPException, Query, UploadFile
from fastapi.responses import Response

from coa_ontology import dynamo_store, rules_store
from coa_ontology.catalog.ingest import (
    ONTOLOGY_STATUS_INGESTING,
    IngestConflictError,
    IngestMetadata,
    IngestParseError,
    IngestStoreError,
    IngestValidationError,
    RemoteJsonLdContextError,
    ingest_ontology_and_wait,
    refuse_remote_jsonld_contexts,
)
from coa_ontology.catalog.reserved import refuse_reserved
from coa_ontology.catalog.schemas import (
    OntologyCreate,
    OntologyFetchRequest,
    OntologyFetchResponse,
    OntologyResponse,
    OntologyUpdate,
    PropertyExtract,
    UnresolvedReference,
)
from coa_ontology.catalog.turtle_export import format_grouped_turtle, turtle_has_triples
from coa_ontology.pagination import InvalidNextToken, decode_next_token, page_body
from coa_ontology.query_params import require_enum_value
from coa_ontology.stores import drop_deadline
from coa_ontology.stores.base import GraphStore, VectorStore
from coa_ontology.studio import queries as studio_queries
from coa_ontology.versions import deploy as version_deploy
from coa_ontology.versions import registry as version_registry
from coa_ontology.versions import storage as version_storage

router = APIRouter()
log = logging.getLogger(__name__)


ONTOLOGY_STORAGE_PATH = os.getenv("ONTOLOGY_STORAGE_PATH", "./data/ontologies")


def _is_within_storage_root(candidate: str) -> bool:
    """True when *candidate* resolves to a path inside ``ONTOLOGY_STORAGE_PATH``."""
    return _is_within_dir(ONTOLOGY_STORAGE_PATH, candidate)


def _is_within_dir(directory: str, candidate: str) -> bool:
    """True when *candidate* resolves to a path inside *directory*.

    Compares path components via ``os.path.commonpath`` rather than a string
    prefix: ``startswith`` would accept a sibling directory whose name merely
    begins with the root (``/data/ontologies-evil`` for a root of
    ``/data/ontologies``), which a symlink inside the root can resolve to.
    """
    root = os.path.realpath(directory)
    real = os.path.realpath(candidate)
    if real == root:
        return True
    try:
        return os.path.commonpath([root, real]) == root
    except ValueError:
        # Mixed absolute/relative or different drives — cannot be inside.
        return False


# What os.open reports for a link it may not follow: ELOOP (Linux, macOS), EMLINK
# (FreeBSD), or ENOTDIR when a namespace's name is not a directory at all.
_LINK_ERRNOS = frozenset({errno.ELOOP, errno.EMLINK, errno.ENOTDIR})

# A namespace name as a storage directory takes it: no separator, no dot segment.
_NAMESPACE_NAME = re.compile(r"[a-zA-Z0-9_\-]+")


def _check_namespace(namespace: str) -> None:
    """``ValueError`` unless ``namespace`` is a valid storage directory name.

    ``fullmatch`` (not ``match`` with ``$``) because ``$`` also matches just before a
    trailing newline, which would let a name that ends in a line break through.
    """
    if not _NAMESPACE_NAME.fullmatch(namespace):
        raise ValueError(f"Invalid namespace: {namespace!r}")


def _open_namespace_dir(namespace: str, *, create: bool = False) -> int:
    """Open ``ONTOLOGY_STORAGE_PATH/<namespace>`` and return its directory descriptor.

    The directory is opened by name from the storage root without following a
    link. realpath on both sides of a containment check would let a namespace
    directory linked to another namespace's pass (both resolve inside the root);
    this raises ``ValueError`` for it instead. The root itself is configuration
    and may be a link. ``create`` makes a missing root and namespace directory.
    """
    _check_namespace(namespace)
    root = os.path.realpath(ONTOLOGY_STORAGE_PATH)
    if create:
        os.makedirs(root, exist_ok=True)
    root_fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY)
    try:
        if create:
            with contextlib.suppress(FileExistsError):
                os.mkdir(namespace, dir_fd=root_fd)
        try:
            return os.open(namespace, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=root_fd)
        except OSError as e:
            if e.errno in _LINK_ERRNOS:
                raise ValueError(f"Path traversal detected in namespace: {namespace!r} is not a directory") from e
            raise
    finally:
        os.close(root_fd)


# What os.open reports for a name that is not a regular file it may open: a link (above), a
# directory (EISDIR), a FIFO with no reader (ENXIO) or a socket (EOPNOTSUPP, ENXIO on Linux).
_NOT_A_FILE_ERRNOS = _LINK_ERRNOS | {
    errno.EISDIR,
    errno.ENXIO,
    errno.EOPNOTSUPP,
    getattr(errno, "ENOTSUP", errno.EOPNOTSUPP),
}


def _open_namespace_file(ns_fd: int, name: str, flags: int) -> int:
    """Open ``name`` in the namespace directory ``ns_fd`` without following a link.

    ``ValueError`` for a symbolic link, for a hard link (a second name of a file,
    perhaps another namespace's) and for anything but a regular file. O_TRUNC is
    applied only once the file has passed, so a refused one is left as it was.
    O_NONBLOCK keeps a FIFO planted at the name from blocking the open; a regular
    file ignores it.
    """
    try:
        fd = os.open(name, (flags & ~os.O_TRUNC) | os.O_NOFOLLOW | os.O_NONBLOCK, 0o666, dir_fd=ns_fd)
    except OSError as e:
        if e.errno in _NOT_A_FILE_ERRNOS:
            raise ValueError(f"{name!r} is a link or not a regular file of this namespace") from e
        raise
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise ValueError(f"{name!r} is not a regular file of this namespace alone")
        if flags & os.O_TRUNC:
            os.ftruncate(fd, 0)
    except BaseException:
        os.close(fd)
        raise
    return fd


def _read_namespace_file(namespace: str, path: str) -> bytes:
    """The bytes of ``path``, a file directly in ``ONTOLOGY_STORAGE_PATH/<namespace>/``.

    Neither the namespace directory nor the file is opened through a link (see
    ``_open_namespace_dir`` and ``_open_namespace_file``). ``ValueError`` when the
    namespace is invalid, when ``path`` is not directly in that directory, and when
    the directory or the file is a symbolic link, a hard link or not a regular
    file. An ``OSError`` of the open, such as ``FileNotFoundError``, passes through.
    The caller decodes.
    """
    _check_namespace(namespace)  # before the name goes into a path
    parent, name = os.path.split(os.path.abspath(path))
    roots = {os.path.abspath(ONTOLOGY_STORAGE_PATH), os.path.realpath(ONTOLOGY_STORAGE_PATH)}
    if parent not in {os.path.join(root, namespace) for root in roots}:
        raise ValueError(f"{path!r} is not directly in the storage directory of namespace {namespace!r}")
    ns_fd = _open_namespace_dir(namespace)
    try:
        fd = _open_namespace_file(ns_fd, name, os.O_RDONLY)
    finally:
        os.close(ns_fd)
    with os.fdopen(fd, "rb") as fh:
        return fh.read()


def _stores(namespace: str | None) -> tuple[GraphStore, VectorStore]:
    # Lazy import so unit tests that patch
    # ``coa_ontology.stores.build_stores`` after this module
    # is already loaded still see the patched function.
    from coa_ontology.stores import build_stores

    return build_stores(namespace)


def _graph(namespace: str | None) -> GraphStore:
    """Return the namespace-bound graph store for the active backend."""
    return _stores(namespace)[0]


# Defaults for response fields not populated by every source.
_RESPONSE_DEFAULTS: dict = {
    "ontology_type": None,
    "title": "",
    "description": None,
    "version": None,
    "version_iri": None,
    "license": None,
    "license_tier": None,
    "source_registry": None,
    "source_url": None,
    "format": None,
    "class_count": None,
    "property_count": None,
    "axiom_count": None,
    "last_fetched": None,
    "last_modified_upstream": None,
    "parse_status": None,
    "domain_tags": [],
    "imports": [],
    "status": None,
    "delete_error": None,
    "created_at": None,
    "updated_at": None,
    "graph_uri": None,
    "embedding_index": None,
    "embedding_model_id": None,
    "embedding_count": None,
    "source": None,
}


def _to_response(ont: dict) -> OntologyResponse:
    merged = {**_RESPONSE_DEFAULTS, **{k: v for k, v in ont.items() if k not in ("PK", "SK")}}
    merged.setdefault("ontology_id", ont.get("ontology_id") or ont.get("id") or ont.get("uri", ""))
    if not merged.get("uri"):
        merged["uri"] = merged["ontology_id"]
    return OntologyResponse(**merged)


def _to_record(ont: dict) -> _OntologyRecord:
    """Adapt a registry row to the Smithy-declared ``OntologyRecord``.

    ``list_ontologies`` serialises the generated model (``by_alias``) so the wire
    matches the contract in ``models/src/main/smithy/ontology-graph.smithy``, and
    the generated TS client can actually deserialise it. Reuses ``_to_response``
    for the merge/defaulting, then drops down to the contract's field subset —
    the generated model ignores extras, so registry-only bookkeeping fields
    (``imports``, ``source``, ``embedding_index``, …) fall away here rather than
    leaking into a declared response shape that has no place for them.
    """
    return _OntologyRecord.model_validate(_to_response(ont).model_dump())


def _merge_registry_and_graph(registry_row: dict | None, graph_row: dict | None) -> dict | None:
    """Merge a Dynamo registry row with a graph-store row.

    Registry wins for bookkeeping fields (graph_uri, embedding_*, counts,
    timestamps); graph store wins for schema-derived edges (imports list)
    which the registry stores verbatim but the graph store keeps live.
    """
    if not registry_row and not graph_row:
        return None
    merged: dict = {}
    if graph_row:
        merged.update(graph_row)
    if registry_row:
        merged.update({k: v for k, v in registry_row.items() if v is not None and k not in ("PK", "SK")})
    return merged


# ListOntologies page-size bound — the Smithy ``maxResults`` (and legacy
# ``limit``) @range max — and default. ``skip`` is the legacy offset.
LIST_ONTOLOGIES_DEFAULT_MAX_RESULTS = 50
LIST_ONTOLOGIES_MAX_RESULTS = 1000
LIST_ONTOLOGIES_MAX_SKIP = 10000


# ``exclude_unset`` keeps ``nextToken`` off the last page (absent, not null)
# without dropping the records' own null fields, which are always set.
@router.get(
    "/", response_model=ListOntologiesResponseContent, response_model_by_alias=True, response_model_exclude_unset=True
)
def list_ontologies(
    ontology_type: str | None = None,
    uri: str | None = None,
    source_registry: str | None = None,
    license_tier: str | None = None,
    domain_tag: str | None = None,
    skip: int = Query(0, ge=0, le=LIST_ONTOLOGIES_MAX_SKIP),
    limit: int | None = Query(None, ge=1, le=LIST_ONTOLOGIES_MAX_RESULTS),
    max_results: int | None = Query(None, alias="maxResults", ge=1, le=LIST_ONTOLOGIES_MAX_RESULTS),
    next_token: str | None = Query(None, alias="nextToken"),
    namespace: str = "default",
):
    """List one page of ontologies from the DynamoDB namespace registry.

    Returns the Smithy ``ListOntologies`` output, ``{"ontologies": [...],
    "nextToken": "..."}``. ``nextToken`` is present only when more results may
    follow; a malformed token, or one minted for another namespace, is a 400. A
    page can be short — even empty — while ``nextToken`` is present (each request
    reads a bounded slice of the registry); keep paging until it is absent.

    ``uri``, ``source_registry`` and ``license_tier`` are exact-match filters on
    the registry row. The pre-contract ``limit`` (page size; ``maxResults`` wins
    when both are sent) and ``skip`` (an offset applied before the page) still
    bind for existing callers; ``skip`` is applied relative to ``nextToken``.

    ``ontology_type`` must be an ``OntologyType`` value; anything else is a 400.
    Every value the service stores is one (the write routes check the same enum),
    so no stored row is left unfilterable.
    """
    require_enum_value("ontology_type", ontology_type, OntologyType)
    scope = f"ontologies:{namespace}"
    try:
        start_key = decode_next_token(next_token, scope=scope, pk=dynamo_store.ontology_registry_pk(namespace))
    except InvalidNextToken as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    page_size = max_results or limit or LIST_ONTOLOGIES_DEFAULT_MAX_RESULTS
    extra = {"uri": uri, "source_registry": source_registry, "license_tier": license_tier}
    rows, next_key = dynamo_store.list_ontologies_registry_page(
        namespace=namespace,
        ontology_type=ontology_type,
        domain_tag=domain_tag,
        attribute_equals={k: v for k, v in extra.items() if v},
        limit=skip + page_size,
        exclusive_start_key=start_key,
    )
    page = _sweep_dead_deletes(namespace, rows[skip:])
    body = page_body("ontologies", [_to_record(r) for r in page], next_key, scope=scope)
    return ListOntologiesResponseContent(**body)


_DOWNLOAD_URL_TTL_S = 3600


@router.get("/{ontology_id:path}/download")
def download_ontology_file(ontology_id: str, namespace: str = "default"):
    """Download the ontology serialized as Turtle (served via a presigned S3 URL).

    The graph store is the source of truth: we ask the backend for the
    contents of the ontology's named graph (``GET /sparql/gsp?graph=…``
    on Neptune DB) and return whatever it serializes — which reflects
    every triple currently in the graph, regardless of where it came
    from (induction, upload, manual SPARQL UPDATE).

    A local-file fallback covers two cases that the graph backend does
    not handle: ``Neptune Analytics`` (no native Turtle export) and
    legacy ontologies whose ingest predated the named-graph layout. It
    reads only a file inside this namespace's own storage directory; a
    file loose in the shared root (from fetches before they were
    namespace-scoped) or in another namespace's directory is refused.
    """
    refuse_reserved(ontology_id)
    namespace_ok = True
    graph_turtle: str | None = None
    try:
        graph_turtle = _graph(namespace).get_graph_turtle(ontology_id)
    except Exception as e:  # graph backend unconfigured / unreachable
        namespace_ok = False
        log.warning(
            "graph fetch for %s in namespace %s failed: %s — falling back to local file",
            ontology_id,
            namespace,
            e,
        )

    # An unknown graph can come back as a header with no triples (``@prefix``
    # lines only). Treat that like an empty graph — fall through to the cache
    # lookup, which 404s — instead of writing and presigning an empty file.
    if graph_turtle is not None and turtle_has_triples(graph_turtle):
        try:
            body = format_grouped_turtle(graph_turtle)
        except Exception as e:
            log.warning(
                "turtle reformat for %s in %s failed: %s — serving raw",
                ontology_id,
                namespace,
                e,
            )
            body = graph_turtle
        log.info(
            "download: offloading graph-backed turtle (%d bytes raw → %d bytes grouped) for %s in %s",
            len(graph_turtle),
            len(body),
            ontology_id,
            namespace,
        )
        download_url = dynamo_store.write_and_presign_ontology_download(namespace, ontology_id, body)
        return {"downloadUrl": download_url, "expiresInSeconds": _DOWNLOAD_URL_TTL_S}

    # Fallback: the local file under ONTOLOGY_STORAGE_PATH/<namespace>/. Used when
    # the graph backend does not support raw Turtle export, when the named graph
    # is empty, or when the graph backend is unreachable.
    reg = dynamo_store.get_ontology_registry(namespace, ontology_id)
    fp = (reg or {}).get("file_path")
    if not fp:
        ont = _graph(namespace).get_ontology(ontology_id) if namespace_ok else None
        if not ont:
            raise HTTPException(
                404,
                f"Ontology '{ontology_id}' has no content in namespace '{namespace}'. "
                "The graph contains no triples and no cached file is available.",
            )
        fp = ont.get("file_path")
    if not fp or not os.path.exists(fp):
        raise HTTPException(
            404,
            f"No content available for ontology {ontology_id}. "
            "The graph is empty for this ontology and no cached file exists; "
            "upload an ontology file or re-run induction.",
        )
    # SECURITY: the file must be inside this namespace's own directory, where
    # _persist_upload writes it. Inside the storage root is not enough: every other
    # namespace's directory is inside it too. Neither that directory nor the file
    # may be a link (a namespace directory linked to another namespace's resolves
    # inside the root), so it is read without following one.
    real_fp = os.path.realpath(fp)
    if not _is_within_storage_root(real_fp):
        raise HTTPException(403, "Access denied: file path outside storage boundary")
    try:
        raw = _read_namespace_file(namespace, fp)
    except ValueError as e:
        log.warning("download: refused the local file %s for %s in %s: %s", fp, ontology_id, namespace, e)
        raise HTTPException(403, "Access denied: the file is not in this namespace's storage directory") from e
    # Decoded outside the refusal above: a stored file that is not UTF-8 is an error, not a refusal.
    body = raw.decode("utf-8")
    log.info("download: offloading local-file fallback %s for %s in %s", fp, ontology_id, namespace)
    download_url = dynamo_store.write_and_presign_ontology_download(namespace, ontology_id, body)
    return {"downloadUrl": download_url, "expiresInSeconds": _DOWNLOAD_URL_TTL_S}


@router.get("/{ontology_id:path}/ingest-status/{job_id}")
def get_ingest_status(ontology_id: str, job_id: str, namespace: str = "default"):
    """Poll ingest job status.

    Declared BEFORE the greedy ``GET /{ontology_id:path}`` catch-all below:
    Starlette matches routes in declaration order and the ``:path`` converter
    spans slashes, so if the catch-all came first it would swallow
    ``/{id}/ingest-status/{job}`` and 404 on the registry lookup.
    """
    refuse_reserved(ontology_id)
    job = dynamo_store.get_ingest_job(job_id, namespace=namespace)
    if not job or job.get("ontology_id") != ontology_id:
        raise HTTPException(404, "Ingest job not found")
    job = dynamo_store.sweep_stale_ingest_job(job, namespace)
    # Build the typed IngestJob from the snake_case DDB item (populate_by_name)
    # and let FastAPI serialize it camelCase to match the Smithy wire contract.
    return GetIngestStatusResponseContent(result=IngestJob.model_validate(job))


@router.get("/{ontology_id:path}", response_model=OntologyResponse)
def get_ontology(ontology_id: str, namespace: str = "default"):
    """Fetch one ontology, merging its registry metadata and graph-store row.

    Args:
        ontology_id: Identifier (or URI) of the ontology to fetch.
        namespace: The namespace the ontology lives in.

    Returns:
        The merged ontology representation.

    Raises:
        HTTPException: 404 when the ontology exists in neither the registry nor the graph.
    """
    refuse_reserved(ontology_id)
    reg = dynamo_store.get_ontology_registry(namespace, ontology_id)
    if reg:
        _sweep_dead_deletes(namespace, [reg])
    graph_row = _graph(namespace).get_ontology(ontology_id)
    merged = _merge_registry_and_graph(reg, graph_row)
    if not merged:
        raise HTTPException(404, "Ontology not found")
    return _to_response(merged)


@router.post("/", response_model=OntologyResponse, status_code=201)
def create_ontology(body: OntologyCreate, namespace: str = "default"):
    """Register metadata only (no content). For full ingests use ``/upload``.

    ``ontology_type`` must be an ``OntologyType`` value (400 otherwise), the same
    check ``list_ontologies`` applies, so every stored row can be filtered on.
    """
    require_enum_value("ontology_type", body.ontology_type, OntologyType)
    refuse_reserved(body.uri)
    graph = _graph(namespace)
    if graph.get_ontology_by_uri(body.uri) or dynamo_store.get_ontology_registry(namespace, body.uri):
        raise HTTPException(409, f"Ontology with URI '{body.uri}' already exists")
    ont = graph.create_ontology(body.model_dump())
    # Seed a minimal registry row so ``list_ontologies`` sees it.
    reg = dynamo_store.put_ontology_registry(
        namespace,
        body.uri,
        {
            "uri": body.uri,
            "title": body.title,
            "description": body.description,
            "ontology_type": body.ontology_type,
            "version": body.version,
            "version_iri": body.version_iri,
            "license": body.license,
            "license_tier": body.license_tier,
            "source_registry": body.source_registry,
            "source_url": body.source_url,
            "format": body.format,
            "domain_tags": body.domain_tags or [],
            "imports": body.imports or [],
            "source": "metadata-only",
            "parse_status": "pending",
        },
    )
    return _to_response(_merge_registry_and_graph(reg, ont) or ont)


@router.patch("/{ontology_id:path}", response_model=OntologyResponse)
def update_ontology(ontology_id: str, body: OntologyUpdate, namespace: str = "default"):
    """Apply a partial update to an ontology's registry and graph-store rows.

    Args:
        ontology_id: Identifier (or URI) of the ontology to update.
        body: The fields to update (only set fields are applied).
        namespace: The namespace the ontology lives in.

    Returns:
        The merged, updated ontology representation.

    Raises:
        HTTPException: 404 when the ontology exists in neither store.
    """
    refuse_reserved(ontology_id)
    graph = _graph(namespace)
    existed_in_graph = bool(graph.get_ontology(ontology_id))
    registry_before = dynamo_store.get_ontology_registry(namespace, ontology_id)
    existed_in_registry = bool(registry_before)
    if not existed_in_graph and not existed_in_registry:
        raise HTTPException(404, "Ontology not found")
    updates = body.model_dump(exclude_unset=True)
    # The registry row first: one gone since it was read (an upload took its stub back) leaves the graph as it was.
    reg_row = (
        dynamo_store.update_ontology_registry(namespace, ontology_id, must_exist=True, **updates)
        if existed_in_registry
        else None
    )
    if existed_in_registry and reg_row is None:
        raise HTTPException(409, "The ontology changed while it was being edited; retry.")
    try:
        graph_row = graph.update_ontology(ontology_id, updates) if existed_in_graph else None
    except Exception:
        if existed_in_registry:  # the edit is all or nothing: the registry fields it changed go back
            _restore_registry_fields(namespace, ontology_id, registry_before or {}, updates, reg_row or {})
        raise
    merged = _merge_registry_and_graph(reg_row, graph_row)
    if not merged:
        raise HTTPException(404, "Ontology not found after update")
    return _to_response(merged)


def _restore_registry_fields(namespace: str, ontology_id: str, before: dict, updates: dict, written: dict) -> None:
    """Put back the registry fields an edit wrote before its graph update failed; log when they cannot go back.

    Called while that failure is handled, which the caller then raises: a restore that fails, or finds the row
    changed by another write since, is logged rather than raised, so the graph's error is the one returned.
    """
    try:
        restored = dynamo_store.restore_ontology_registry(
            namespace, ontology_id, before, list(updates), written_at=written.get("updated_at") or ""
        )
    except Exception:
        log.error(
            "Could not restore the registry fields %s of ontology %s in %s after its graph update failed; "
            "the registry and the graph now differ",
            sorted(updates),
            ontology_id,
            namespace,
            exc_info=True,
        )
        return
    if not restored:
        log.warning(
            "Left the registry fields %s of ontology %s in %s as they are after its graph update failed: "
            "the row was deleted or changed by another write since the edit",
            sorted(updates),
            ontology_id,
            namespace,
        )


def _refuse_without_row(namespace: str, ontology_id: str, registry_row: dict | None, error: Exception) -> None:
    """Refuse the delete of a graph-only ontology whose proposals could not be listed.

    It has no ``source_proposals`` to fall back on, and once a delete has dropped its graph and finished no DELETE
    finds it again, so its proposals would be left behind for good.
    """
    if not registry_row:
        log.error("Proposal scan failed for graph-only ontology %s in %s — delete refused", ontology_id, namespace)
        raise HTTPException(500, "Could not list the ontology's proposals; please retry") from error


def _proposal_ids_to_delete_with_ontology(namespace: str, ontology_id: str, registry_row: dict | None) -> list[str]:
    """Collect proposals to delete when an ontology is deleted.

    Unions three sources so nothing is left dangling:
      1. The registry row's ``source_proposals`` list — the authoritative
         record of every proposal merged into this ontology's named graph.
      2. A ``list_proposals`` scan filtered by ``ontology_id`` + accepted
         status — catches proposals that fed the ontology but predate (or were
         missed by) the ``source_proposals`` bookkeeping.
      3. Proposals grounded AGAINST this ontology — any proposal whose
         ``metadata.grounding_ontologies_used`` lists ``ontology_id``. Once the
         ontology is gone their grounding references a target that no longer
         exists, so they're removed too.
    """
    ids: set[str] = set()
    for pid in (registry_row or {}).get("source_proposals", []) or []:
        if pid:
            ids.add(pid)
    try:
        for prop in dynamo_store.list_proposals(
            namespace=namespace, ontology_id=ontology_id, status="accepted", limit=500
        ):
            pid = prop.get("proposal_id")
            if pid:
                ids.add(pid)
    except Exception as e:
        _refuse_without_row(namespace, ontology_id, registry_row, e)
        # Scan failure means we fall back to the registry's source_proposals
        # list only — log so a partial collection (and any resulting orphaned
        # proposal rows) is visible to ops rather than silently swallowed.
        log.warning(
            "Proposal scan failed for ontology %s in %s — using registry source_proposals only",
            ontology_id,
            namespace,
            exc_info=True,
        )
    # (3) Proposals grounded against this ontology. list_proposals can't filter
    # on nested metadata, so scan ALL the namespace's proposals (limit=None so
    # a namespace with many proposals can't silently leave grounded ones behind)
    # and match on ``metadata.grounding_ontologies_used`` (a top-level metadata
    # list of the ontology ids a proposal grounded its matches against).
    try:
        for prop in dynamo_store.list_proposals(namespace=namespace, limit=None):
            grounded = ((prop.get("metadata") or {}).get("grounding_ontologies_used")) or []
            if ontology_id in grounded:
                pid = prop.get("proposal_id")
                if pid:
                    ids.add(pid)
    except Exception as e:
        _refuse_without_row(namespace, ontology_id, registry_row, e)
        log.warning(
            "Grounded-proposal scan failed for ontology %s in %s — grounded proposals may be left behind",
            ontology_id,
            namespace,
            exc_info=True,
        )
    return sorted(ids)


# Registry status set synchronously the moment a single-ontology delete starts.
# The row stays visible (GET /ontologies lists it with this status) until the
# async teardown finishes, at which point the row itself is removed.
ONTOLOGY_STATUS_DELETING = "deleting"

# ontology_type value for ontologies produced by induction (vs. user-loaded
# ``user_created`` / ``user_uploaded`` or curated ``foundational``).
_INDUCED_ONTOLOGY_TYPE = "induced"


def _induced_ontologies_present(namespace: str, exclude_ontology_id: str | None = None) -> list[dict]:
    """Induced ontology rows in the namespace (optionally excluding one id).

    Deleting a non-induced ontology while induced ontologies exist is refused:
    induced ontologies are derived from — and grounded against — the user-loaded
    and foundational ontologies in the namespace, so removing one of those out
    from under a live induced ontology would leave it dangling. ``exclude_ontology_id``
    lets the caller ignore the row being deleted (an induced ontology deleting
    itself is always allowed).
    """
    rows = dynamo_store.list_ontologies_registry(namespace, ontology_type=_INDUCED_ONTOLOGY_TYPE)
    if exclude_ontology_id:
        rows = [r for r in rows if r.get("ontology_id") != exclude_ontology_id]
    return rows


def _mark_delete_error(namespace: str, ontology_id: str, error: str, lock_id: str | None = None) -> None:
    """Record why an async delete's teardown failed, on the registry row.

    Mirrors the accept flow's ``accept_error``: a row left in ``deleting`` is
    ambiguous (in-progress vs wedged), so on a hard-gate failure we stamp
    ``delete_error`` so the UI/ops can tell a stuck delete apart from one still
    running and offer a "retry delete". Best-effort + truncated: a large error
    (e.g. one embedding vectors in it) must not itself blow the 400 KB DDB item
    limit and fail this write. A cleared ``delete_error`` (see the route) means
    a fresh delete attempt is underway. Never recreates a row that is already
    gone (a graph-only ontology, or a teardown that finished meanwhile), and with
    ``lock_id`` (the worker's) only stamps the row while that delete still owns it.
    """
    with contextlib.suppress(Exception):
        if not dynamo_store.set_ontology_delete_error(
            namespace, ontology_id, str(error)[:1000], delete_lock_id=lock_id
        ):
            log.info(
                "Registry row of ontology %s in %s is gone or re-issued; delete_error not recorded",
                ontology_id,
                namespace,
            )


# ``delete_error`` stamped on read for a delete whose worker is gone (see _sweep_dead_deletes).
_DEAD_DELETE_ERROR = "Delete worker did not complete; retry the delete."


def _sweep_dead_deletes(namespace: str, rows: list[dict]) -> list[dict]:
    """Stamp ``delete_error`` on ``deleting`` rows whose worker is gone, so the UI offers a retry.

    Mirrors the stale-version sweep. A worker that died with its task (ECS restart)
    leaves its row ``deleting`` with no ``delete_error``; it is recognised by its
    ``delete_lock_id`` not being the live deploy-lock holder (the lock is free,
    stale, or held by another id; a legacy row without the id never matches). The
    stamp only lands while the row is still that unstamped delete, so a worker that
    finished, failed or was re-issued meanwhile wins and the lost race logs at INFO.
    Best-effort, like the other read sweeps: a DDB error is logged, not raised.
    Rows are updated in place; returns ``rows``.

    Known and accepted: a single teardown step longer than ``STALE_SECONDS`` gets a
    live worker stamped dead. A retry before that worker heartbeats again takes the
    stale lock over and runs a second worker beside it; after the heartbeat, a retry
    gets 409 until the first worker ends. Once a row is stamped the UI stops polling
    it, so the worker's eventual outcome shows on the next refresh.
    """
    pending = [r for r in rows if r.get("status") == ONTOLOGY_STATUS_DELETING and not r.get("delete_error")]
    if not pending:
        return rows
    try:
        holder = version_registry.deploy_lock_holder(namespace)
    except Exception:  # noqa: BLE001 (must not fail the read the user polls)
        log.warning("Could not read the deploy lock of %s; dead-delete sweep skipped", namespace, exc_info=True)
        return rows
    for row in pending:
        lock_id = row.get("delete_lock_id") or None
        if lock_id is not None and lock_id == holder:
            continue  # its worker still holds the lock
        oid = row.get("ontology_id", "")
        try:
            stamped = dynamo_store.set_ontology_delete_error(
                namespace, oid, _DEAD_DELETE_ERROR, only_unstamped_delete=True, delete_lock_id=lock_id
            )
        except Exception:  # noqa: BLE001
            log.warning("Could not mark the dead delete of %s in %s", oid, namespace, exc_info=True)
            continue
        if stamped:
            log.warning("Delete of ontology %s in %s did not complete (worker gone); marked for retry", oid, namespace)
            row["delete_error"] = _DEAD_DELETE_ERROR
        else:
            log.info("Delete of ontology %s in %s changed since it was read; not marked", oid, namespace)
    return rows


# How a delete stops serving its ontology (see _version_reset_for_delete).
VersionReset = Literal["reset", "resume"]


def _version_reset_for_delete(
    namespace: str, ontology_id: str, ontology_type: str | None, versions: list[dict]
) -> VersionReset | None:
    """How deleting ``ontology_id`` stops serving it: ``"reset"``, ``"resume"`` or None (it is not served).

    Decided from ACTIVE and ``versions`` (newest first) alone. No version at or below
    the reset floor can be deployed, so a non-null ACTIVE version is in the current
    lineage, and the PUBLISHED versions above the floor all snapshot one ontology
    (accept refuses another id while that lineage has a head). A failed or running
    publish on top may name another ontology (concurrent accepts), so it never
    decides.

    - ACTIVE serves a version: ``"reset"`` iff that version snapshots ``ontology_id``.
    - The newest PUBLISHED version above the floor (the lineage head; published,
      never deployed) snapshots ``ontology_id``: ``"reset"``, so the floor moves past
      it and the next publish does not build on the deleted ontology.
    - ACTIVE records that an earlier attempt of this delete already reset it
      (``reset_by_ontology_id``): ``"resume"``, which only clears ``latest/`` and
      notifies; ACTIVE and its floor stay as they are.
    - Without versions (a namespace from before versions), the namespace's only
      induced ontology is the served one; with several, none is. Foundational and
      uploaded graphs are never served through ``latest/``.
    """
    active = version_registry.get_active(namespace) or {}
    if active.get("version") is not None:
        served = next((v for v in versions if v["version"] == active["version"]), None)
        return "reset" if served and served.get("ontology_id") == ontology_id else None
    floor = int(active.get("reset_after_version") or 0)
    head = version_registry.published_head(versions, floor)
    if head is not None and head.get("ontology_id") == ontology_id:
        return "reset"
    if active.get("reset_by_ontology_id") == ontology_id:
        return "resume"
    if versions:
        return None
    only_induced = ontology_type == _INDUCED_ONTOLOGY_TYPE and not _induced_ontologies_present(
        namespace, exclude_ontology_id=ontology_id
    )
    return "reset" if only_induced else None


def _require_delete_lock(namespace: str, lock_id: str | None) -> None:
    """Raise :class:`DeployLockLostError` unless the delete still holds the deploy lock (refreshing it)."""
    if lock_id is not None and version_registry.deploy_lock_holder(namespace) != lock_id:
        raise version_registry.DeployLockLostError(lock_id)


def _reset_versions_after_delete(
    namespace: str, ontology_id: str, lock_id: str | None, *, resume: bool = False
) -> None:
    """Stop serving a deleted domain ontology: reset ACTIVE, empty ``latest/`` and tell VKG.

    Before versions existed VKG kept serving a deleted ontology from ``latest/``.
    Version history is kept; the next publish starts without a parent. With
    ``resume`` an earlier attempt already reset ACTIVE, so it is left alone (its
    floor too) and only the lock is checked. Every step is idempotent and retried;
    one that keeps failing raises, and so does a lost deploy lock (the ACTIVE reset,
    or the resume check, is fenced on ``lock_id``).
    """
    label = f"delete[{namespace}]"
    if resume:
        version_deploy._retry(f"{label} check the deploy lock", lambda: _require_delete_lock(namespace, lock_id))
    else:
        # reset_active lists the versions afresh instead of reusing the route's list, so
        # the floor also covers a version reserved after the route's publish gate (an
        # accept that read the row just before the "deleting" flip); that version is
        # retired with the deleted ontology and its accept can be repeated.
        version_deploy._retry(
            f"{label} reset ACTIVE",
            lambda: version_registry.reset_active(namespace, ontology_id=ontology_id, fence_deployment_id=lock_id),
        )
    version_deploy._retry(f"{label} clear latest/", lambda: version_storage.clear_latest(namespace))
    version_deploy._retry(f"{label} notify", lambda: version_deploy.emit_ontology_deployed(namespace, None, None))


def _heartbeat_delete_lock(namespace: str, lock_id: str | None) -> None:
    """Refresh the deploy lock a delete holds, so a long teardown is not taken over as stale.

    Never raises: the graph may already be dropped, so the teardown must run on.
    """
    if lock_id is None:
        return
    try:
        held = version_registry.heartbeat_deploy_lock(namespace, lock_id)
    except Exception:  # noqa: BLE001
        log.warning("Could not heartbeat deploy lock %s in %s", lock_id, namespace, exc_info=True)
        return
    if not held:
        log.warning("Delete lost deploy lock %s in %s to another holder; finishing the teardown", lock_id, namespace)


def _delete_proposals(namespace: str, ontology_id: str, proposal_ids: list[str] | None) -> list[str]:
    """Delete each proposal tied to an ontology (DDB rows + S3 artifacts); return the exception type of each failure.

    Both the proposals that produced the ontology AND the ones grounded against it, so they don't linger in the
    proposals catalog pointing at a graph that no longer exists. Each is tried, whatever failed before it.
    """
    failed: list[str] = []
    for pid in proposal_ids or []:
        try:
            # A proposal open in the Ontology designer has draft graphs in Neptune, named only in its STUDIOGRAPH
            # row. That row stays while it still names one (a DROP failed), for the namespace purge.
            dropped = studio_queries.drop_draft_graph(namespace, pid)
            dynamo_store.delete_proposal(namespace, pid, keep=() if dropped else (studio_queries.GRAPH_SK,))
        except Exception as e:
            log.error("Proposal delete failed for %s (ontology %s in %s)", pid, ontology_id, namespace, exc_info=True)
            failed.append(type(e).__name__)
    return failed


# A graph drop is sent (each attempt of it) only this long after the lock refresh before it (stores.drop_deadline),
# and the lock can be taken over only ``version_registry.STALE_SECONDS`` (30 minutes by default) after a refresh: a
# delete that stopped and lost its lock can no longer drop a graph made after the delete that took it over. A sixth of
# the stale threshold, capped at 5 minutes, so the drop's own sends and the graph's query timeout (Neptune's default
# is 2 minutes) fit in the rest; a stale threshold too short to hold both leaves no time, and the drop is not sent.
_GRAPH_QUERY_TIMEOUT_SECONDS = 120
_DROP_DEADLINE_SECONDS = max(
    0, min(300, version_registry.STALE_SECONDS // 6, version_registry.STALE_SECONDS - 2 * _GRAPH_QUERY_TIMEOUT_SECONDS)
)
# Refreshes of the lock, each with a new deadline, for a drop whose sends outlast one (a large ontology's).
_DROP_ATTEMPTS = 3


def _refresh_delete_lock(namespace: str, lock_id: str | None) -> None:
    """Refresh the deploy lock the delete holds; :class:`DeployLockLostError` when it no longer holds it."""
    if lock_id is not None and not version_registry.heartbeat_deploy_lock(namespace, lock_id):
        raise version_registry.DeployLockLostError(lock_id)


def _still_deleting(namespace: str, ontology_id: str, lock_id: str | None) -> float | None:
    """Refresh the delete's deploy lock (:func:`_refresh_delete_lock`); the deadline of a graph drop it sends.

    A refresh, not only a check of the holder: the lock can be taken over only ``STALE_SECONDS`` after it, which is
    what the deadline counts on. None, logged, when the lock is lost or the refresh failed.
    """
    refreshed = drop_deadline.drop_clock()
    try:
        version_deploy._retry(
            f"delete[{namespace}] refresh the deploy lock", lambda: _refresh_delete_lock(namespace, lock_id)
        )
    except version_registry.DeployLockLostError:
        log.error("Delete of ontology %s in %s no longer holds the deploy lock; it stops here", ontology_id, namespace)
        return None
    except Exception:
        log.error(
            "Delete of ontology %s in %s could not confirm it holds the deploy lock; it stops here",
            ontology_id,
            namespace,
            exc_info=True,
        )
        return None
    return refreshed + _DROP_DEADLINE_SECONDS if lock_id is not None else math.inf


def _drop_graph(namespace: str, ontology_id: str, graph_store: GraphStore, lock_id: str | None) -> bool:
    """Hard gate: the Neptune named-graph DROP; False when it failed (``delete_error`` stamped) or did not run.

    If this fails, the teardown stops so the registry row is NOT removed —
    otherwise the ontology disappears from the UI while its triples linger
    (silent data corruption / orphaned quads). It runs only once the delete has
    refreshed its lock, and each of its sends goes only before the deadline that
    sets: a delete whose lock went stale and was taken over, the URI perhaps
    made again since, drops nothing. A drop that outlasts its deadline (a large
    ontology's) refreshes the lock and runs again, a few times.
    """
    error: Exception | None = None
    for attempt in range(1, _DROP_ATTEMPTS + 1):
        deadline = _still_deleting(namespace, ontology_id, lock_id)
        if deadline is None:
            return False
        try:
            with drop_deadline.drop_deadline(deadline):
                graph_store.delete_ontology(ontology_id)
        except drop_deadline.DropDeadlinePassed as e:
            error = e
            if attempt < _DROP_ATTEMPTS:
                log.warning(
                    "Graph drop of ontology %s in %s outlasted its deadline; refreshing the lock",
                    ontology_id,
                    namespace,
                )
                continue
        except Exception as e:
            error = e
        else:
            _heartbeat_delete_lock(namespace, lock_id)
            return True
        break
    log.error(
        "Neptune graph delete failed for ontology %s in %s — leaving row in 'deleting' "
        "for retry (registry row NOT removed to avoid orphaned triples)",
        ontology_id,
        namespace,
        exc_info=error,
    )
    # deleteError is returned by ListOntologies: the exception type only, the
    # message (graph endpoint, query detail) stays in the log line above.
    _mark_delete_error(namespace, ontology_id, f"Graph delete failed: {type(error).__name__}", lock_id)
    return False


def _delete_ontology_backend(
    namespace: str,
    ontology_id: str,
    proposal_ids: list[str] | None = None,
    *,
    version_reset: VersionReset | None = None,
    lock_id: str | None = None,
    has_row: bool = True,
) -> None:
    """Run :func:`_tear_down_ontology`, then release the namespace deploy lock ``lock_id``.

    The route takes the deploy lock before it starts this worker, so no deployment
    starts mid-delete. It is released whatever the teardown's outcome, including
    the hard-gate early returns.
    """
    try:
        _tear_down_ontology(namespace, ontology_id, proposal_ids, version_reset, lock_id, has_row=has_row)
    finally:
        if lock_id:
            version_deploy.release_lock(namespace, lock_id)


def _tear_down_ontology(
    namespace: str,
    ontology_id: str,
    proposal_ids: list[str] | None,
    version_reset: VersionReset | None,
    lock_id: str | None,
    *,
    has_row: bool = True,
) -> None:
    """Tear down an ontology asynchronously, then remove its registry row.

    Runs in a daemon thread after the route has flipped the registry row to
    ``status="deleting"`` (the client-visible status — GET /ontologies keeps
    listing the ontology as "Delete in progress" while this runs). Order:
    Neptune named-graph DROP, then version reset (domain ontology only), then AOSS
    embedding teardown (wait until the deleted vectors are no longer
    searchable), then proposal cleanup, and **delete the registry row last**, so the
    ontology only disappears from the catalog once its graph + embeddings are
    actually gone. A graph-only ontology drops its graph after the proposal
    cleanup instead (see below). This also avoids the API Gateway 29s timeout
    (504) on large ontologies.

    Failure handling — the registry row is the recovery anchor. The graph DROP,
    the version reset, the embedding teardown and the proposal cleanup are **hard
    gates**: if one raises (Neptune/AOSS/S3/EventBridge throttling, IAM,
    connectivity), we log and RETURN WITHOUT deleting the registry row, so the
    ontology stays in ``status="deleting"`` rather than vanishing from the catalog
    while orphaned triples/vectors/proposals remain or VKG still serves it. The
    proposal cleanup tries every proposal first. A re-issued DELETE is idempotent
    and retries the teardown from the top.

    A graph-only ontology (``has_row`` False: a first deployment that failed
    between its swap and its registry step) has no row to anchor a retry; a
    re-issued DELETE finds it by its graph. So its graph is dropped last, after
    the proposal cleanup, and a failure in any step before it leaves the graph
    for that DELETE. The graph goes only while this delete still holds the
    deploy lock and no registry row has appeared at the URI, and no registry row
    is deleted: the ontology began with none, so one there now is another
    ontology's.

    ECS restart caveat: this runs in a daemon thread, so a task restart (normal
    during a deploy) mid-teardown kills it before the registry row is removed —
    same recoverable outcome as a hard-gate failure: the row stays ``deleting``
    and a re-issued DELETE recovers it. (Per the accepted design; a durable
    job queue would remove even this window but isn't warranted here.)

    Versions: the deploy lock ``lock_id`` is heartbeated after the graph DROP,
    after the embedding teardown and after the proposal cleanup, since together
    they can outlast the lock's stale threshold. With ``version_reset`` (the route
    found it is served, see :func:`_version_reset_for_delete`) it stops being served
    right after the DROP, or for a graph-only ontology before it
    (:func:`_reset_versions_after_delete`).
    """
    graph_store, vector_store = _stores(namespace)

    if has_row and not _drop_graph(namespace, ontology_id, graph_store, lock_id):
        return

    # Hard gate (domain ontology only): stop serving it right after the DROP, so VKG
    # does not keep serving a dropped graph through the slow embedding teardown. On
    # failure the row stays; a re-issued DELETE re-runs the (idempotent) reset.
    if version_reset:
        try:
            _reset_versions_after_delete(namespace, ontology_id, lock_id, resume=version_reset == "resume")
        except Exception as e:
            log.error(
                "Version reset failed for ontology %s in %s; leaving row in 'deleting' "
                "for retry (VKG may still serve latest/)",
                ontology_id,
                namespace,
                exc_info=True,
            )
            _mark_delete_error(namespace, ontology_id, f"Version reset failed: {type(e).__name__}", lock_id)
            return

    # Hard gate 2: AOSS embedding teardown. Same rationale — leaving embeddings
    # behind causes stale search results + storage/quota bleed, so don't remove
    # the registry row until they're gone. Capture the exact searchable URIs
    # BEFORE deleting so we can wait until every one of them is no longer
    # returned by the (eventually-consistent) vector index — otherwise a query
    # issued right after the delete could still surface the deleted vectors.
    try:
        from coa_ontology.catalog.ingest import _is_index_not_found, wait_for_embeddings_deleted

        # Snapshot what's searchable before delete so we can wait for exactly
        # those URIs to disappear. If the index doesn't exist, there's nothing
        # to delete or wait on — the embeddings are already gone.
        try:
            deleted_uris = vector_store.list_searchable_entity_uris(ontology_id, namespace=namespace)
        except Exception as probe_err:  # noqa: BLE001
            if _is_index_not_found(probe_err):
                deleted_uris = []
            else:
                raise
        vector_store.delete_embeddings_for_ontology(ontology_id, namespace=namespace)
        wait_for_embeddings_deleted(
            vector_store=vector_store,
            ontology_id=ontology_id,
            namespace=namespace,
            deleted_uris=deleted_uris,
        )
    except Exception as e:
        log.error(
            "AOSS embedding delete failed for ontology %s in %s — leaving row in 'deleting' "
            "for retry (registry row NOT removed to avoid orphaned embeddings)",
            ontology_id,
            namespace,
            exc_info=True,
        )
        _mark_delete_error(namespace, ontology_id, f"Embedding delete failed: {type(e).__name__}", lock_id)
        return
    _heartbeat_delete_lock(namespace, lock_id)

    # Delete the proposals tied to this ontology. A hard gate like the graph and
    # embeddings: a proposal's rows hold its Ontology designer conversation, and
    # only this delete reaches them, so after a failure the registry row stays in
    # 'deleting' (a graph-only ontology keeps its graph) for a re-issued DELETE.
    failed = _delete_proposals(namespace, ontology_id, proposal_ids)
    _heartbeat_delete_lock(namespace, lock_id)
    if failed:
        _mark_delete_error(namespace, ontology_id, f"Proposal delete failed: {failed[0]}", lock_id)
        return

    if not has_row:
        # The graph there may no longer be this delete's to drop: one whose proposals outlasted the lock's stale
        # threshold may have been taken over and finished, and the URI made again since; and a writer other than an
        # upload may register the URI meanwhile (``put_ingest_stub`` refuses an upload while this delete's mark is
        # there).
        try:
            made_again = dynamo_store.get_ontology_registry(namespace, ontology_id, consistent=True) is not None
        except Exception:
            log.error(
                "Delete of graph-only ontology %s in %s could not confirm that its graph is still its own; it is kept",
                ontology_id,
                namespace,
                exc_info=True,
            )
            return
        if made_again:
            log.error(
                "Ontology %s in %s was created again while its graph-only delete ran; its graph is kept",
                ontology_id,
                namespace,
            )
            return
        if not _drop_graph(namespace, ontology_id, graph_store, lock_id):
            return
        if lock_id is not None:
            try:
                if not version_registry.finish_delete_mark(namespace, ontology_id, lock_id):
                    log.info(
                        "Delete %s of ontology %s in %s was taken over after its drop", lock_id, ontology_id, namespace
                    )
            except Exception:
                log.error(
                    "Could not record that the delete of ontology %s in %s finished; an upload of it runs the delete "
                    "again",
                    ontology_id,
                    namespace,
                    exc_info=True,
                )
        _clear_rules_if_no_ontology_left(namespace, lock_id)
        return

    # Graph, embeddings and proposals are gone — now drop the registry row so the
    # ontology disappears from the catalog, and the delete's mark, in one
    # transaction: a delete never leaves a mark no listed row leads to, nor a row
    # without its mark. On failure the row stays in 'deleting' (recoverable by
    # re-issuing DELETE); log so it's visible to ops.
    try:
        if lock_id is None:
            dynamo_store.delete_ontology_registry(namespace, ontology_id)
        elif not version_registry.finish_registered_delete(namespace, ontology_id, lock_id):
            log.error(
                "Delete of ontology %s in %s was taken over; the delete that took it over removes its row",
                ontology_id,
                namespace,
            )
    except Exception as e:
        log.error(
            "Registry row delete failed for ontology %s in %s — row stuck in 'deleting'; re-issue DELETE to recover",
            ontology_id,
            namespace,
            exc_info=True,
        )
        _mark_delete_error(namespace, ontology_id, f"Registry row delete failed: {type(e).__name__}", lock_id)
        return
    _clear_rules_if_no_ontology_left(namespace, lock_id)


def _clear_rules_if_no_ontology_left(namespace: str, lock_id: str | None = None) -> None:
    """Stop applying the namespace's published rules once its last ontology is gone.

    The rules were compiled against that ontology's classes. The rules store is
    kept, so the steward can publish again against a new ontology. Non-fatal: a
    failure is logged, and publishing with no Active rule still clears them.

    The registry is read while the delete still holds the namespace deploy lock
    ``lock_id``. A delete that lost it (its worker stalled and another delete or
    deployment took over) leaves the rules alone: the new holder may be
    registering an ontology, and clearing now would remove rules that apply to it.
    """
    try:
        if lock_id is not None and version_registry.deploy_lock_holder(namespace) != lock_id:
            log.warning("Delete lost deploy lock %s in %s; keeping the published rules", lock_id, namespace)
            return
        # A row whose delete failed (it carries deleteError) still exists in the catalogue.
        remaining = [
            o
            for o in dynamo_store.list_ontologies_registry(namespace)
            if o.get("status") != "deleting" or o.get("delete_error")
        ]
        if remaining:
            return
        rules_store.clear_published_rules(namespace)
    except Exception:  # noqa: BLE001 — the ontology delete itself has completed
        log.warning("Clearing published rules after ontology delete failed in %s", namespace, exc_info=True)


@router.delete("/", status_code=200)
def delete_ontologies(
    namespace: str = "default",
    ontology_id: str | None = None,
    x_coa_principal: Annotated[str | None, Header()] = None,
):
    """Delete ontology data for a namespace.

    Handles two modes on the same ``DELETE /ontologies`` route: a single-ontology
    delete when ``ontology_id`` is supplied, and a whole-namespace wipe when it
    is omitted (hence the plural name).

    When ``ontology_id`` is supplied (query param), delete only that one ontology
    and return **202**: the registry row is flipped to ``status="deleting"``
    synchronously (so GET /ontologies keeps listing it as "Delete in progress" —
    the client-visible status), then the slower Neptune graph DROP + AOSS
    embedding teardown + accepted-proposal cleanup run in a background thread,
    which **removes the registry row last**. The ontology therefore stays
    visible until its graph, embeddings and proposals are actually clean. This mirrors the
    async accept flow and avoids the API Gateway 29s timeout (504) on large
    ontologies. The id is a full IRI carrying ``#``, so it comes in as a query
    param — API Gateway can't route an encoded ``#`` in a path segment. Clients
    poll GET /ontologies until the id is gone.

    Deleting an ontology also deletes the proposals tied to it — both those
    that fed into it and those grounded against it
    (their DynamoDB rows + S3 artifacts), so the proposals catalog doesn't keep
    entries pointing at a graph that no longer exists.

    A single-ontology delete holds the namespace deploy lock (holder
    ``delete-…``, recorded on the row as ``delete_lock_id``) until its worker
    finishes. It is refused (409) while a deployment or another ontology's
    delete holds the lock, and while a version publishes that snapshots this
    ontology or would land while this delete stops serving it. Re-issued while
    this ontology's own delete still runs, it returns 202 without starting a
    second worker; if that delete already failed but its worker has not yet
    released the lock, 409 "still finishing". A graph-only ontology has no row
    to record the holder, so its re-issue gets the "another delete" 409. A
    worker that dies with its task (ECS restart) leaves the lock held until it
    goes stale (``registry.STALE_SECONDS``); after that reads mark the row with
    a retryable ``delete_error`` and a re-issued DELETE takes the lock over and
    retries the teardown.

    When ``ontology_id`` is omitted, delete ALL ontology data for the namespace
    (named graphs, the AOSS vector index, and all DynamoDB records, the version
    rows and the deploy lock included, whatever deployment holds it). Only the
    control plane's namespace teardown may do that. It calls the service directly
    without ``X-Coa-Principal``, which the API proxy sets on every public call
    (the authorizer denies an empty or blank principal), so a call that carries
    the header and no ``ontology_id`` gets 422: API Gateway does not enforce
    ``@required``.
    """
    refuse_reserved(ontology_id)
    if not ontology_id and x_coa_principal is not None:
        raise HTTPException(422, "ontology_id is required")
    graph_store, vector_store = _stores(namespace)

    # Single-ontology delete (query param present): mark the row "deleting" now
    # (keeps it visible as "Delete in progress"), then finish graph + embeddings
    # + proposals async and drop the row last. Collect the source proposals here
    # since the row carries the authoritative ``source_proposals`` list.
    if ontology_id:
        registry_row = dynamo_store.get_ontology_registry(namespace, ontology_id)
        graph_exists = graph_store.get_ontology_by_uri(ontology_id) is not None
        # A delete whose worker stopped after its drop may have no graph or row left, yet it is not done.
        if not registry_row and not graph_exists and version_registry.delete_mark(namespace, ontology_id) is None:
            raise HTTPException(404, "Ontology not found")
        # Hold the namespace deploy lock for the whole delete: a running deployment
        # refuses it (409) and no deployment starts until the worker releases the
        # lock. A refusal below, before the worker starts, releases it here. The
        # same write marks the ontology, so from then until the delete is done an
        # upload of it is refused, even once the lock has gone stale.
        delete_id = f"{version_registry.DELETE_LOCK_PREFIX}{uuid.uuid4().hex[:8]}"
        try:
            version_registry.acquire_delete_lock(namespace, delete_id, ontology_id)
        except version_registry.DeployLockHeldError as e:
            holder = e.deployment_id
            if not holder:  # released before its holder could be read
                raise HTTPException(
                    409, "Another deployment or delete is in progress in this namespace; retry shortly."
                ) from e
            if not holder.startswith(version_registry.DELETE_LOCK_PREFIX):
                raise HTTPException(
                    409, f"Deployment {holder} is in progress in this namespace; retry once it finishes."
                ) from e
            row = registry_row or {}
            own = row.get("status") == ONTOLOGY_STATUS_DELETING and row.get("delete_lock_id") == holder
            if own and not row.get("delete_error"):
                return Response(status_code=202)  # this ontology's own delete still runs
            if own:  # it failed, but its worker has not released the lock yet
                raise HTTPException(409, "This ontology's previous delete is still finishing; retry shortly.") from e
            raise HTTPException(409, "Another ontology delete is in progress in this namespace; retry shortly.") from e
        try:
            # Read again under the lock: a deployment that held it until now may have rewritten the row.
            registry_row = dynamo_store.get_ontology_registry(namespace, ontology_id, consistent=True)
            # The delete mark only stops an upload that has not written its stub. One whose stub is there may be
            # writing the graph, and its last registry write would bring the row back, so it is waited for: refused
            # while it runs or may still start, as another upload of the ontology is.
            if (registry_row or {}).get("status") == ONTOLOGY_STATUS_INGESTING and (
                _ingest_has_ended(namespace, registry_row or {}) is False
            ):
                raise HTTPException(
                    409, "An upload of this ontology is in progress; retry the delete once it finishes."
                )
            # Guard: while any induced ontology exists, refuse to delete a NON-induced
            # (user-loaded / foundational) ontology — an induced ontology is derived
            # from and grounded against those, so removing one out from under it would
            # leave the induced ontology dangling. Deleting an induced ontology itself
            # stays allowed (it excludes itself from the check), otherwise induced
            # ontologies could never be removed. Enforces the rule for direct API
            # callers regardless of the UI. A delete run again after one that passed
            # its checks (pass_delete_checks) and may have begun the teardown is not
            # checked, so it finishes that teardown: a graph-only ontology's, which
            # drops the graph last, and a listed ontology's once its graph is gone
            # (it drops the graph first; until then nothing was deleted).
            ontology_type = (registry_row or {}).get("ontology_type")
            mark = version_registry.delete_mark(namespace, ontology_id) or {}
            resuming = bool(mark.get("passed_by")) and (
                not registry_row or graph_store.get_ontology_by_uri(ontology_id) is None
            )
            if ontology_type != _INDUCED_ONTOLOGY_TYPE and not resuming:
                induced = _induced_ontologies_present(namespace, exclude_ontology_id=ontology_id)
                if induced:
                    induced_ids = sorted({r.get("ontology_id", "") for r in induced if r.get("ontology_id")})
                    log.info(
                        "Refusing delete of ontology %s in %s — %d induced ontology(ies) present: %s",
                        ontology_id,
                        namespace,
                        len(induced),
                        induced_ids,
                    )
                    raise HTTPException(
                        409,
                        "Cannot delete this ontology while induced ontologies exist in the namespace. "
                        "Delete the induced ontologies first, then retry.",
                    )
            versions = version_registry.list_versions(namespace)  # sweeps a dead publish to PUBLISH_FAILED
            version_reset = _version_reset_for_delete(namespace, ontology_id, ontology_type, versions)
            # No publish may snapshot this ontology while its graph is dropped, or land
            # while this delete stops serving. Not atomic with accept's "deleting" check:
            # an accept that read the row just before the flip below may still publish,
            # which then acts as an accept issued after this delete.
            head = versions[0] if versions else {}
            if head.get("status") == version_registry.PUBLISHING and (
                head.get("ontology_id") == ontology_id or version_reset
            ):
                raise HTTPException(409, "A version publish is in progress; retry after it finishes.")
            proposal_ids = _proposal_ids_to_delete_with_ontology(namespace, ontology_id, registry_row)
            # Flip to "deleting" synchronously so the very next GET /ontologies
            # reflects the in-progress state. No-op if there's no registry row
            # (graph-only ontology) — the async teardown still runs. If the status
            # flip fails we abort with 500 rather than starting teardown: otherwise
            # the row would stay status=None and the ontology would vanish abruptly
            # at the end instead of showing "Delete in progress".
            if registry_row:
                try:
                    # Clear any delete_error from a prior failed attempt so a
                    # re-issued DELETE reads as "in progress", not "stuck"; record
                    # the lock holder so a re-issue can recognise this delete.
                    # Only on the row read above: an upload whose job could not
                    # start takes its stub row back without the lock.
                    flipped = dynamo_store.update_ontology_registry(
                        namespace,
                        ontology_id,
                        must_exist=True,
                        status=ONTOLOGY_STATUS_DELETING,
                        delete_error="",
                        delete_lock_id=delete_id,
                    )
                except Exception as e:
                    log.error(
                        "Failed to mark ontology %s in %s as deleting — aborting delete",
                        ontology_id,
                        namespace,
                        exc_info=True,
                    )
                    raise HTTPException(500, "Failed to mark ontology for deletion; please retry") from e
                if flipped is None:
                    raise HTTPException(409, "The ontology changed while its delete was starting; retry the delete.")
            # Only while this delete still holds the lock: one whose lock went stale and was taken over starts nothing.
            if not version_registry.pass_delete_checks(namespace, ontology_id, delete_id):
                raise HTTPException(
                    409, "Another deployment or delete is in progress in this namespace; retry shortly."
                )
            Thread(
                target=_delete_ontology_backend,
                args=(namespace, ontology_id, proposal_ids),
                kwargs={"version_reset": version_reset, "lock_id": delete_id, "has_row": bool(registry_row)},
                daemon=True,
            ).start()
        except Exception:
            try:
                version_registry.withdraw_delete_mark(namespace, ontology_id, delete_id)
            except Exception:  # noqa: BLE001 (the refusal is what the caller must see)
                log.warning("Could not withdraw the delete mark of %s in %s", ontology_id, namespace, exc_info=True)
            version_deploy.release_lock(namespace, delete_id)
            raise
        return Response(status_code=202)

    # 1. List all ontologies and drop their named graphs. The version rows name the domain
    # ontology too: a deployment writes its registry row in its registry step, after the swap
    # and the embeddings, so a first one that failed between its swap and that step left a
    # served graph no registry row names, and the purge below deletes the version rows, the
    # last record of that graph.
    registry_ids = [row.get("ontology_id", "") for row in dynamo_store.list_ontologies_registry(namespace)]
    version_ids = [row.get("ontology_id", "") for row in version_registry.list_versions(namespace)]
    graphs_dropped = 0
    for ontology_id in dict.fromkeys(registry_ids + version_ids):
        if ontology_id:
            with contextlib.suppress(Exception):
                if graph_store.delete_ontology(ontology_id):
                    graphs_dropped += 1
    # Leftover deployment staging graphs (they can hold sample column values). They
    # are named after the DEPLOY rows, so this must run before the DDB purge below.
    # Best-effort like the graph drops above.
    try:
        version_deploy.drop_staging_graphs(namespace)
    except Exception:  # noqa: BLE001
        log.warning("Could not drop the deployment staging graphs of namespace %s", namespace, exc_info=True)
    # The designer draft graphs, named in STUDIOGRAPH rows the purge below deletes. Best-effort too.
    # A draft load still running drops what it wrote: the rows are closed first.
    try:
        studio_queries.drop_all_draft_graphs(namespace)
    except Exception:  # noqa: BLE001
        log.warning("Could not drop the designer draft graphs of namespace %s", namespace, exc_info=True)

    # 2. Delete the entire AOSS vector index for the namespace.
    #
    # HARD GATE — deliberately NOT best-effort, unlike the graph drop above.
    # AOSS caps a collection at 1000 indexes and this store uses one index per
    # namespace, so a swallowed failure here does not degrade gracefully: the
    # caller (namespace deletion pipeline) goes on to delete the namespace
    # record, after which NOTHING can ever reclaim this index — its namespace
    # no longer exists, so no future teardown will ever target it again. Those
    # shells accumulate until every embedding write in the deployment fails
    # with `index_limit_breached`.
    #
    # Letting this raise turns an unrecoverable silent leak into a retryable
    # DELETE_FAILED, which is the same trade `_delete_ontology_backend` makes
    # for its AOSS teardown ("hard gate 2") and what finalize's docstring means
    # by DELETE_FAILED being preferable because it supports retry. delete_index
    # is idempotent (returns False when the index is already absent), so the
    # retry is safe.
    index_deleted = vector_store.delete_index(namespace=namespace)

    # 3. Purge all DDB items (registry + jobs + proposals)
    ddb_deleted = dynamo_store.delete_all_namespace_items(namespace)

    return {
        "namespace": namespace,
        "graphsDropped": graphs_dropped,
        "indexDeleted": index_deleted,
        "dynamoItemsDeleted": ddb_deleted,
    }


@router.delete("/{ontology_id:path}", status_code=204)
def delete_ontology(ontology_id: str, namespace: str = "default"):
    """Delete an ontology's registry row, named graph, and embeddings.

    Args:
        ontology_id: Identifier (or URI) of the ontology to delete.
        namespace: The namespace the ontology lives in.

    Raises:
        HTTPException: 404 when the ontology existed in neither the registry nor the graph.
    """
    refuse_reserved(ontology_id)
    graph_store, vector_store = _stores(namespace)
    removed_registry = dynamo_store.delete_ontology_registry(namespace, ontology_id)
    removed_graph = graph_store.delete_ontology(ontology_id)
    # Best-effort: clear embeddings so the shared namespace index doesn't
    # keep ghost vectors from deleted ontologies in the top-k pool.
    with contextlib.suppress(Exception):
        vector_store.delete_embeddings_for_ontology(ontology_id, namespace=namespace)
    if not removed_registry and not removed_graph:
        raise HTTPException(404, "Ontology not found")


@router.post("/{ontology_id:path}/upload", response_model=OntologyResponse)
def upload_ontology_file(
    ontology_id: str,
    file: UploadFile = File(...),  # noqa: B008
    namespace: str = Form("default"),
    title: str | None = Form(None),
    description: str | None = Form(None),
    ontology_type: str = Form("user_created"),
    version: str | None = Form(None),
    license: str | None = Form(None),
    license_tier: str | None = Form(None),
    source_registry: str | None = Form(None),
    source_url: str | None = Form(None),
    format: str | None = Form(None),
    domain_tags: str | None = Form(None),  # comma-separated
    validate_tier1: bool = Form(False),
):
    """Upload an ontology file into a namespace.

    One-shot ingest: registers the ontology in the Dynamo namespace
    registry, projects classes and properties into the per-ontology
    named graph, POSTs the raw Turtle (or auto-serialised Turtle for
    RDF-XML / JSON-LD) into that same graph, and indexes lexical
    embeddings into the shared per-namespace vector index.

    Single-upload semantics: attempting to upload the same
    ``ontology_id`` a second time returns ``409 Conflict``. To replace
    an ontology, ``DELETE /ontologies/{ontology_id}`` first and then
    re-upload.

    SECURITY — read before exposing this route. ``namespace`` is a ``Form``
    field, so it is read from the multipart **body** and is NOT bound to the
    Cedar-authorized ``{namespaceId}`` path parameter. This route is currently
    unreachable (absent from ``infra/bin/app.ts`` route wiring, from the
    authorizer's ``_PATH_MAPPING``, and from ``api_proxy_handler._PATH_MAP``),
    which is the only thing preventing a caller authorized on namespace A from
    writing into namespace B's storage dir, graph, and registry. Before wiring
    it, switch ``namespace`` to ``Query(...)`` — ``api_proxy_handler`` already
    overwrites ``query["namespace"]`` with the authorized ``namespaceId`` — or
    reject a body value that disagrees with the authorized one. The sibling
    ``/upload-url`` route takes ``namespace`` as a query param for exactly this
    reason.

    ``ontology_type`` must be an ``OntologyType`` value (400 otherwise, before
    anything is written), the same check ``list_ontologies`` applies.
    """
    require_enum_value("ontology_type", ontology_type, OntologyType)
    refuse_reserved(ontology_id)
    # Fail fast on a duplicate upload before writing the file to disk,
    # so a repeat call doesn't leave an orphaned copy on the filesystem.
    if dynamo_store.get_ontology_registry(namespace, ontology_id):
        raise HTTPException(
            409,
            f"Ontology '{ontology_id}' already exists in namespace '{namespace}'. Delete it first to re-upload.",
        )

    content = file.file.read()
    file_dest = _persist_upload(
        namespace,
        ontology_id,
        content,
        format or "turtle",
    )

    md = IngestMetadata(
        ontology_id=ontology_id,
        title=title,
        description=description,
        ontology_type=ontology_type,
        version=version,
        license=license,
        license_tier=license_tier,
        source_registry=source_registry,
        source_url=source_url,
        format=format,
        domain_tags=[t.strip() for t in (domain_tags or "").split(",") if t.strip()] or None,
        file_path=file_dest,
        source="upload",
    )

    graph_store, vector_store = _stores(namespace)
    try:
        # Ingest + wait for the embeddings to be searchable in one call, so a
        # caller that immediately grounds/serves against this ontology doesn't
        # race the AOSS eventual-consistency window. This is a synchronous
        # handler bounded by API Gateway's 29s integration timeout; in practice
        # AOSS catches up in a few seconds for a small user-uploaded ontology,
        # and the wait is capped by INGEST_EMBEDDING_READY_TIMEOUT_S. Async /
        # large imports go through ingest-from-s3 instead.
        result = ingest_ontology_and_wait(
            graph_store=graph_store,
            vector_store=vector_store,
            content=content,
            namespace=namespace,
            metadata=md,
            validate=validate_tier1,
        )
    except IngestParseError as e:
        raise HTTPException(422, f"{e}") from e
    except IngestValidationError as e:
        raise HTTPException(422, {"message": str(e), "findings": [f.__dict__ for f in e.findings]}) from e
    except IngestConflictError as e:
        # Race between the pre-check above and the ingest call — the
        # registry row appeared in between. Same 409 response.
        # Message stays opaque: the raw exception can carry Neptune/OpenSearch
        # backend detail; log the full chain server-side instead.
        log.exception("ontology_ingest_conflict")
        raise HTTPException(
            409,
            "Registry conflict — an ingest for this ontology is already in progress or exists",
        ) from e
    except IngestStoreError as e:
        # IngestStoreError wraps Neptune / OpenSearch / httpx failures whose
        # str() embeds cluster URLs, VPC endpoint hostnames and TLS detail —
        # keep server-side, return an opaque 502 to the caller.
        log.exception("ontology_ingest_store_failed")
        raise HTTPException(502, "Ontology ingest failed") from e

    return _to_response(result["registry"])


_FETCH_ALLOWED_SCHEMES = {"https"}
_FETCH_MAX_RESPONSE_BYTES = 64 * 1024 * 1024  # 64 MB cap on remote ontology size
_FETCH_PARSE_ERROR_LOG_CHARS = 500  # cap on the parse error text /fetch logs
_FETCH_TIMEOUT_SECS = 60


def _resolve_and_validate_url(url: str) -> tuple[str, str, str]:
    """Resolve hostname once, validate all IPs are public, return pinned URL and Host header.

    Defense-in-depth against SSRF including DNS rebinding: resolve the hostname
    once, verify every A/AAAA record points at a public IP, then return a URL
    that connects directly to the first validated IP. This eliminates the
    TOCTOU race where an attacker-controlled DNS server could serve different
    IPs for validation vs. the actual HTTP request.

    Returns:
        (pinned_url, original_hostname, port) — pinned_url uses the validated IP,
        original_hostname goes in the Host header, port for proper URL construction.
    """
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme not in _FETCH_ALLOWED_SCHEMES:
        raise HTTPException(400, "source_url must use https://")
    if not parsed.hostname:
        raise HTTPException(400, "source_url is missing a hostname")
    try:
        infos = socket.getaddrinfo(parsed.hostname, None)
    except socket.gaierror as e:
        log.info("source_url host resolution failed: %s", e)
        raise HTTPException(400, "Cannot resolve source_url host") from e
    if not infos:
        raise HTTPException(400, "source_url hostname resolved to no addresses")

    # Validate ALL returned IPs are globally routable unicast before using any.
    # `not is_global` rejects private, loopback, link-local (incl. IMDS
    # 169.254.169.254), CGNAT (100.64.0.0/10), unspecified (0.0.0.0), reserved,
    # and IPv4-mapped IPv6 variants (e.g. ::ffff:169.254.169.254) that an
    # explicit-flag enumeration can miss. `is_multicast` is checked separately
    # because multicast is NOT classified as private, so is_global is True for
    # it — we still must reject it.
    validated_ips: list[str] = []
    for _family, _type, _proto, _canon, sockaddr in infos:
        ip = ipaddress.ip_address(sockaddr[0])
        if not ip.is_global or ip.is_multicast:
            # Don't echo the address: naming the private IP a hostname resolves
            # to would turn this check into an internal-DNS oracle.
            log.warning("source_url rejected: host resolves to non-routable address %s", ip)
            raise HTTPException(400, "source_url resolves to a non-routable address")
        validated_ips.append(str(ip))

    # Use the first validated IP and reconstruct the URL to connect directly to it
    pinned_ip = validated_ips[0]
    port = parsed.port or 443
    # IPv6 addresses need bracket notation in URLs
    netloc = f"[{pinned_ip}]:{port}" if ":" in pinned_ip else f"{pinned_ip}:{port}"
    pinned_url = parsed._replace(netloc=netloc).geturl()

    return pinned_url, parsed.hostname, str(port)


@router.post("/{ontology_id:path}/fetch", response_model=OntologyFetchResponse)
def fetch_ontology_from_source(
    ontology_id: str,
    body: OntologyFetchRequest | None = None,
    namespace: str = "default",
):
    """Download the ontology content from its source URL and parse it.

    Behavior:
      - If body.source_url is provided, use it; else use the stored source_url
        on the ontology record.
      - httpx.get(source_url) with content negotiation (body.accept_formats
        or a sensible default list).
      - Parse with rdflib (format inferred from the stored ``format`` field
        or the response's Content-Type header).
      - Store classes/properties via the configured graph store so later
        induction runs can match against them.
      - Update the ontology record with class_count / property_count /
        parse_status / last_fetched.
      - Return a small summary (id, uri, parse_status, counts).

    Parse errors are swallowed — the ontology record still gets a
    parse_status='parse_error' so clients can see what happened.
    """
    refuse_reserved(ontology_id)
    graph = _graph(namespace)
    ont = graph.get_ontology(ontology_id)
    if not ont:
        raise HTTPException(404, "Ontology not found")

    # Resolve source URL: explicit override > stored record
    source_url = (body.source_url if body else None) or ont.get("source_url")
    if not source_url:
        raise HTTPException(400, "No source_url to fetch from (none provided, none stored)")

    # Content negotiation — caller can override, else use a turtle-preferring default
    accept_formats = (body.accept_formats if body else None) or [
        "text/turtle",
        "application/rdf+xml",
        "application/ld+json",
    ]
    # Ask for an uncompressed body: httpx decompresses before the byte cap below sees a chunk.
    headers = {"Accept": ", ".join(accept_formats), "Accept-Encoding": "identity"}

    import certifi
    import httpx as _httpx  # local to keep module import surface small
    from rdflib import OWL, RDF, RDFS, Graph

    # Resolve DNS once and pin to the validated IP to prevent DNS rebinding attacks
    pinned_url, original_hostname, port = _resolve_and_validate_url(source_url)
    # Add Host header so the target server knows which virtual host we're requesting
    headers = {**headers, "Host": original_hostname}

    try:
        # Stream the response so we can enforce a hard byte cap, and disable
        # redirects so a 3xx pointing back at the VPC can't bypass the
        # SSRF allowlist after the first hop. SSL verification stays ON against
        # the certifi trust store — all curated foundational sources (schema.org,
        # Dublin Core, FOAF, PROV-O, FIBO) present valid, certifi-trusted chains
        # (verified in-container), so the previous verify=False is unnecessary.
        with (
            _httpx.Client(follow_redirects=False, timeout=_FETCH_TIMEOUT_SECS, verify=certifi.where()) as client,
            # We connect to the pinned IP (pinned_url) to defeat DNS rebinding, but
            # TLS still needs the real hostname: sni_hostname drives both the SNI
            # sent in the handshake and the certificate hostname verification.
            # Without it, connecting to the bare IP fails the TLS handshake /
            # cert check against SNI-based hosts (the Host header alone is
            # HTTP-layer only and does NOT affect TLS).
            client.stream(
                "GET",
                pinned_url,
                headers=headers,
                extensions={"sni_hostname": original_hostname},
            ) as resp,
        ):
            if resp.status_code in (301, 302, 303, 307, 308):
                raise HTTPException(400, "Redirects are not allowed for source_url")
            resp.raise_for_status()
            # Some servers compress despite the identity request, so gzip and deflate are inflated here
            # from the raw bytes, never past the cap. Other encodings are refused.
            encoding = resp.headers.get("content-encoding", "").strip().lower()
            if encoding not in ("", "identity", "gzip", "x-gzip", "deflate"):
                raise HTTPException(502, f"source_url returned an unsupported Content-Encoding: {encoding[:40]}")
            inflater = zlib.decompressobj(32 + zlib.MAX_WBITS) if encoding not in ("", "identity") else None
            buf = bytearray()
            try:
                for chunk in resp.iter_raw():
                    if inflater:
                        chunk = inflater.decompress(chunk, _FETCH_MAX_RESPONSE_BYTES + 1 - len(buf))
                    buf.extend(chunk)
                    if len(buf) > _FETCH_MAX_RESPONSE_BYTES:
                        raise HTTPException(413, f"source_url response exceeds {_FETCH_MAX_RESPONSE_BYTES} bytes")
            except zlib.error as e:
                raise HTTPException(502, "source_url returned a corrupt compressed response") from e
            content = bytes(buf)
    except _httpx.HTTPError as e:
        log.warning("source_url_fetch_failed: url=%s error_type=%s", source_url, type(e).__name__)
        raise HTTPException(502, "Failed to fetch source_url: upstream request failed") from e

    # Cache for /download through the same namespace-scoped writer the upload
    # route uses. Writing to the shared root here (as this path used to) gave two
    # namespaces holding the same ontology id ONE file, so /download served
    # whichever fetched last. Format hint is the record's declared format — the
    # Content-Type sniff below runs after the write, and the extension is
    # cosmetic (``file_path`` is what /download reads).
    try:
        file_dest = _persist_upload(namespace, ontology_id, content, ont.get("format") or "turtle")
    except ValueError as e:
        # Which of the two inputs failed containment stays out of the response
        # (it is a traversal probe's only feedback channel) but goes to the log.
        log.warning("ontology_fetch_persist_rejected: namespace=%s id=%s reason=%s", namespace, ontology_id, e)
        raise HTTPException(400, "Invalid namespace or ontology_id") from e
    except OSError as e:
        # Disk full / permissions / read-only mount. Without this the bare
        # OSError becomes a 500 with no record of which namespace+id it was.
        log.error("ontology_fetch_persist_failed: namespace=%s id=%s error=%r", namespace, ontology_id, e)
        raise HTTPException(500, "Failed to persist fetched ontology content") from e

    updates: dict = {
        "file_path": file_dest,
        "last_fetched": datetime.now(UTC).isoformat(),
        "source_url": source_url,
    }

    # Pick parse format.
    # Prefer what the server actually sent (Content-Type header) over what the
    # stored ontology record claims — some servers do content negotiation
    # against our Accept header and return a different format than the one the
    # record was created with (FOAF returns application/ld+json when we ask
    # for it, even though its record says format=rdf-xml).
    rdflib_fmt = None
    ct = resp.headers.get("content-type", "").lower()
    if "ld+json" in ct or "json-ld" in ct:
        rdflib_fmt = "json-ld"
    elif "turtle" in ct:
        rdflib_fmt = "turtle"
    elif "rdf+xml" in ct or "owl+xml" in ct or "xml" in ct:
        rdflib_fmt = "xml"
    elif "n-triples" in ct or "ntriples" in ct:
        rdflib_fmt = "nt"

    if not rdflib_fmt:
        # Fall back to the stored format hint, else turtle as a last resort.
        fmt = (ont.get("format") or "").lower()
        fmt_map = {"rdf-xml": "xml", "owl-xml": "xml", "json-ld": "json-ld", "turtle": "turtle", "nt": "nt"}
        rdflib_fmt = fmt_map.get(fmt, "turtle")

    class_count = None
    property_count = None
    parse_status = "parse_error"

    g = Graph()
    try:
        if rdflib_fmt == "json-ld":
            # A context by reference would make rdflib fetch it outside the checks above.
            refuse_remote_jsonld_contexts(content.decode("utf-8"))
        g.parse(data=content, format=rdflib_fmt)

        # Classes: owl:Class OR rdfs:Class (Schema.org, Dublin Core, and other
        # pre-OWL / RDFS-only ontologies declare types via rdfs:Class).
        owl_classes = set(g.subjects(RDF.type, OWL.Class))
        rdfs_classes = set(g.subjects(RDF.type, RDFS.Class))
        classes = owl_classes | rdfs_classes

        # Properties: owl:ObjectProperty, owl:DatatypeProperty, rdf:Property,
        # owl:AnnotationProperty, owl:FunctionalProperty.
        prop_types = [
            OWL.DatatypeProperty,
            OWL.ObjectProperty,
            RDF.Property,
            OWL.AnnotationProperty,
            OWL.FunctionalProperty,
        ]
        props: set = set()
        for pt in prop_types:
            props |= set(g.subjects(RDF.type, pt))

        class_count = len(classes)
        property_count = len(props)
        parse_status = "ok"
        updates["class_count"] = class_count
        updates["property_count"] = property_count
        updates["axiom_count"] = len(g)

        if body is not None and (body.extract_properties_for_classes or body.extract_all_properties):
            from rdflib import URIRef

            # extract_all_properties wins over extract_properties_for_classes
            # (documented as mutually exclusive — this flag just turns the
            # domain/range filter off so every declared property is returned).
            extract_all = bool(body.extract_all_properties)
            target_uris = set() if extract_all else {URIRef(u) for u in (body.extract_properties_for_classes or [])}
            # Schema.org's property-domain/range vocabulary (not rdfs-based)
            schema_domain_preds = [
                URIRef("https://schema.org/domainIncludes"),
                URIRef("http://schema.org/domainIncludes"),
            ]
            schema_range_preds = [
                URIRef("https://schema.org/rangeIncludes"),
                URIRef("http://schema.org/rangeIncludes"),
            ]

            extracted: list[PropertyExtract] = []
            seen_uris: set = set()

            for prop_uri in props:
                if prop_uri in seen_uris:
                    continue
                # Collect domains/ranges from rdfs AND schema.org variants
                domains = set(g.objects(prop_uri, RDFS.domain))
                ranges = set(g.objects(prop_uri, RDFS.range))
                for pred in schema_domain_preds:
                    domains |= set(g.objects(prop_uri, pred))
                for pred in schema_range_preds:
                    ranges |= set(g.objects(prop_uri, pred))

                if extract_all:
                    # Keep every property; surface its full domain/range.
                    matched_domains = domains
                    matched_ranges = ranges
                else:
                    # Keep only if domain OR range intersects target class set
                    matched_domains = domains & target_uris
                    matched_ranges = ranges & target_uris
                    if not matched_domains and not matched_ranges:
                        continue

                seen_uris.add(prop_uri)
                extracted.append(
                    PropertyExtract(
                        property_uri=str(prop_uri),
                        labels=[str(o) for o in g.objects(prop_uri, RDFS.label)],
                        comments=[str(o) for o in g.objects(prop_uri, RDFS.comment)],
                        # When filtering by targets, only the matched subset.
                        # When extract_all, the full set (URIRef-only).
                        domain=[str(u) for u in matched_domains if isinstance(u, URIRef)],
                        range=[str(u) for u in matched_ranges if isinstance(u, URIRef)],
                    )
                )

            updates["extracted_property_count"] = len(extracted)

        # NOTE: we intentionally do NOT store every class/property in the graph
        # store here. /fetch is a lightweight catalog-metadata refresh — its
        # job is to populate class_count/property_count/axiom_count on the
        # ontology record and cache the serialized bytes locally. The classes
        # actually used for matching come from sample_classes in config.yaml
        # and are stored via the embeddings pipeline (Step 3/4 of setup.py).
        #
        # Persisting the full graph here would mean 2000+ serial SPARQL INSERT
        # calls for a large ontology like Schema.org (~800 classes + 1300
        # properties × ~300ms per INSERT), pushing /fetch to 10+ minutes and
        # blocking setup.py. If a caller needs the full serialized ontology,
        # it's on disk at file_path for rdflib to parse locally.

    except RemoteJsonLdContextError:
        log.warning("ontology_fetch_jsonld_remote_context_refused: namespace=%s id=%s", namespace, ontology_id)
    except Exception as e:  # noqa: BLE001 — we want any parse failure recorded, not crashed
        # parse_status already 'parse_error'; leave counts as None
        # The error text can quote the fetched document (rdflib's BadSyntax repr holds all
        # of it), so log a bounded slice of str(e), with %r escaping its newlines.
        log.warning(
            "ontology_fetch_parse_failed: id=%r format=%s error_type=%s error=%r",
            ontology_id,
            rdflib_fmt,
            type(e).__name__,
            str(e)[:_FETCH_PARSE_ERROR_LOG_CHARS],
        )

    updates["parse_status"] = parse_status
    graph.update_ontology(ontology_id, updates)

    # 'extracted' is defined above only when the caller requested extraction
    # (either extract_properties_for_classes or extract_all_properties) and
    # the parse succeeded. Otherwise return None so the schema stays
    # backwards-compatible for callers that don't care.
    extracted_response: list[PropertyExtract] | None = (
        locals().get("extracted")
        if body and (body.extract_properties_for_classes or body.extract_all_properties)
        else None
    )

    # When the caller tells us which ontology URIs they've already loaded,
    # scan the parsed graph for rdfs:subClassOf / rdfs:domain / rdfs:range
    # targets whose namespace isn't covered by any of them. These are
    # "dangling" references — the fetched ontology points to external
    # classes that won't participate in grounding. Surface them so the
    # caller can warn the user.
    unresolved_response: list[UnresolvedReference] | None = None
    if parse_status == "ok" and body and body.known_ontology_uris:
        from collections import defaultdict

        from rdflib import URIRef

        # Normalize each known URI to a prefix we can match iri.startswith against.
        # Most ontology URIs end in '/' or '#'; tolerate both.
        known_prefixes = []
        for ku in body.known_ontology_uris:
            ku = ku.rstrip("/#")
            known_prefixes.append(ku)

        # Always treat the fetched ontology itself as "known"
        self_uri = ont.get("uri", ontology_id).rstrip("/#")
        known_prefixes.append(self_uri)

        # Also treat standard RDF/RDFS/OWL/XSD vocab as always-known — these
        # are baked into the semantics, not customer ontologies to load.
        known_prefixes.extend(
            [
                "http://www.w3.org/1999/02/22-rdf-syntax-ns",
                "http://www.w3.org/2000/01/rdf-schema",
                "http://www.w3.org/2002/07/owl",
                "http://www.w3.org/2001/XMLSchema",
                "http://www.w3.org/2004/02/skos/core",
            ]
        )

        def _is_known(iri: str) -> bool:
            return any(iri.startswith(p) for p in known_prefixes)

        def _namespace_of(iri: str) -> str:
            """'http://example.com/vocab#Claim' → 'http://example.com/vocab#'."""
            for sep in ("#", "/"):
                if sep in iri:
                    return iri.rsplit(sep, 1)[0] + sep
            return iri

        unresolved: dict[str, dict] = defaultdict(lambda: {"count": 0, "iris": set()})
        edge_preds = [RDFS.subClassOf, RDFS.domain, RDFS.range]
        for pred in edge_preds:
            for _s, _p, obj in g.triples((None, pred, None)):
                if not isinstance(obj, URIRef):
                    continue
                iri = str(obj)
                if _is_known(iri):
                    continue
                ns = _namespace_of(iri)
                unresolved[ns]["count"] += 1
                if len(unresolved[ns]["iris"]) < 5:
                    unresolved[ns]["iris"].add(iri)

        if unresolved:
            unresolved_response = [
                UnresolvedReference(
                    namespace=ns,
                    sample_iris=sorted(data["iris"]),
                    reference_count=data["count"],
                )
                for ns, data in sorted(unresolved.items())
            ]

    return OntologyFetchResponse(
        ontology_id=ontology_id,
        uri=ont.get("uri", ontology_id),
        parse_status=parse_status,
        class_count=class_count,
        property_count=property_count,
        axiom_count=updates.get("axiom_count"),
        last_fetched=updates.get("last_fetched"),
        file_path=file_dest,
        properties=extracted_response,
        unresolved_references=unresolved_response,
    )


def _persist_upload(namespace: str, identifier: str, content: bytes, fmt: str) -> str:
    """Write the raw bytes to ``ONTOLOGY_STORAGE_PATH/{namespace}/...``.

    Returns the destination path. File name is a slugified version of the
    ontology id so the path stays filesystem-safe.
    """
    # SECURITY: reject path traversal characters in namespace, before the slug.
    _check_namespace(namespace)

    # Reduce the caller-supplied ontology id to a filesystem-safe slug. The
    # substitution maps every path separator to ``_``, and opening the file by
    # that one name in the namespace directory is the actual containment
    # guarantee — so the FULL id is kept rather than just its basename. Ontology
    # ids are IRIs, and many differ only before the last ``/``
    # (``https://schema.org/`` vs ``http://purl.org/dc/terms/``); slugifying only
    # the basename would collapse them onto one filename and each upload would
    # overwrite the last.
    full_slug = re.sub(r"[^A-Za-z0-9._-]+", "_", identifier)
    if len(full_slug) > 200:
        # Truncation alone would merge any two ids sharing a 200-char prefix, so
        # the truncated form carries a digest of the full id. Only applied when
        # truncation actually happens, to keep the (overwhelmingly common) short
        # ids at their natural filenames.
        digest = hashlib.sha256(identifier.encode()).hexdigest()[:12]
        slug = f"{full_slug[:187]}-{digest}"
    else:
        slug = full_slug
    # A slug of only dots would combine with the extension into a name like
    # ``...ttl``; harmless, but meaningless as a filename.
    if slug.strip(".") == "":
        slug = "ontology"
    ext_map = {"turtle": "ttl", "rdf-xml": "xml", "owl-xml": "xml", "json-ld": "jsonld"}
    ext = ext_map.get((fmt or "turtle").lower(), "ttl")

    name = f"{slug}.{ext}"
    # SECURITY: the namespace directory and the file are opened by name from the
    # storage root, neither through a link (see _open_namespace_dir), so the bytes
    # land in this namespace's own directory: not through a namespace directory
    # linked to another namespace's, and not through a link planted at the name.
    ns_fd = _open_namespace_dir(namespace, create=True)
    try:
        fd = _open_namespace_file(ns_fd, name, os.O_WRONLY | os.O_CREAT | os.O_TRUNC)
    except ValueError as e:
        # A link, a second name of a file, a directory or a FIFO at the name: not always a traversal.
        raise ValueError(f"Refused to write ontology id {identifier!r}: {e}") from e
    finally:
        os.close(ns_fd)
    with os.fdopen(fd, "wb") as f:
        f.write(content)
    return os.path.join(os.path.realpath(ONTOLOGY_STORAGE_PATH), namespace, name)


# ── Presigned URL upload ──────────────────────────────────────────────

_UPLOAD_EXPIRY_SECONDS = 900  # 15 min
_ONTOLOGY_BUCKET = dynamo_store.resolve_ontology_bucket()

_SUPPORTED_ONTOLOGY_TYPES = {
    "text/turtle",
    "application/rdf+xml",
    "application/ld+json",
    "application/owl+xml",
    "application/octet-stream",
}


@router.post("/upload-url")
def get_ontology_upload_url(body: GetOntologyUploadUrlRequestContent, namespace: str = "default"):
    """Generate a presigned S3 PUT URL for ontology file upload.

    After the client uploads the file to S3 via the presigned URL, the
    backend automatically ingests it (parses RDF, stores in graph+vector,
    updates registry). The client can poll GET /ontologies/{id} to check
    when ingestion is complete (embedding_count > 0).
    """
    import uuid as _uuid

    # The Smithy model leaves content_type optional; default to text/turtle.
    content_type = body.content_type or "text/turtle"
    if content_type not in _SUPPORTED_ONTOLOGY_TYPES:
        raise HTTPException(
            400,
            f"Unsupported content_type '{content_type}'. Supported: {', '.join(sorted(_SUPPORTED_ONTOLOGY_TYPES))}",
        )

    refuse_reserved(body.ontology_id)
    # Generate ontology ID if not provided
    ont_id = body.ontology_id or f"urn:ontology:upload-{_uuid.uuid4().hex[:8]}"
    upload_id = _uuid.uuid4().hex[:12]

    # S3 key: ontology-uploads/{namespace}/{upload_id}/{filename}
    safe_filename = re.sub(r"[^A-Za-z0-9._-]", "_", body.filename)[:200]
    if not safe_filename or safe_filename.strip(".") == "":
        raise HTTPException(400, "Invalid filename after sanitization.")
    s3_key = f"ontology-uploads/{namespace}/{upload_id}/{safe_filename}"

    try:
        # Reuse the s3v4-pinned client from dynamo_store — a no-Config client
        # falls back to the deprecated SigV2 presigner (still the default in
        # pre-2014 regions like us-east-1), and SigV2-only regions won't sign at
        # all. Only ``ContentType`` is signed: a signed ``ContentLength`` would
        # force the browser to PUT exactly that many bytes under SigV4 (403 for
        # anything else) — it never capped upload size for a presigned PUT.
        url = dynamo_store._get_s3().generate_presigned_url(
            "put_object",
            Params={
                "Bucket": _ONTOLOGY_BUCKET,
                "Key": s3_key,
                "ContentType": content_type,
            },
            ExpiresIn=_UPLOAD_EXPIRY_SECONDS,
        )
    except Exception as e:
        log.error("Failed to generate presigned URL: %s", e)
        raise HTTPException(500, "Failed to generate upload URL") from e

    # The client then PUTs the file to S3 and calls
    # POST /ontologies/{id}/ingest-from-s3 with this s3_key to trigger ingest.
    return GetOntologyUploadUrlResponseContent(
        upload_url=url,
        s3_key=s3_key,
        ontology_id=ont_id,
    )


def _infer_rdf_format(filename: str) -> str:
    """Infer RDF format from file extension."""
    lower = filename.lower()
    if lower.endswith(".rdf") or lower.endswith(".owl"):
        return "xml"
    if lower.endswith(".jsonld") or lower.endswith(".json"):
        return "json-ld"
    if lower.endswith(".nt") or lower.endswith(".ntriples"):
        return "nt"
    if lower.endswith(".n3"):
        return "n3"
    return "turtle"


def _fail_ingest_stub(namespace: str, ontology_id: str, error: str, stub_owner: str | None) -> None:
    """Flip an "ingesting" stub row to failed when its background ingest errors.

    Only touches the row while it's still the stub job ``stub_owner``'s request
    wrote (status == ``ingesting``, ``ingest_job_id`` that job, none for ""),
    in one conditional write — a real, previously-ingested row, a row a delete
    removed or one another upload wrote since is never clobbered. With
    ``stub_owner`` None there is no stub to flip. Best-effort: a DDB hiccup
    here must not mask the original error. Without this, a failed async
    upload would leave the row spinning on "Ingesting" forever.
    """
    if stub_owner is None:
        return
    with contextlib.suppress(Exception):
        dynamo_store.fail_ingest_stub(namespace, ontology_id, stub_owner, error)


# Writes of a job's failure when its worker could not start, before the request gives up on it.
_START_FAILURE_ATTEMPTS = 3


def _ingest_has_ended(namespace: str, row: dict[str, Any]) -> bool | None:
    """Whether the upload an ingesting stub row belongs to has ended: True, False while it runs or may still start.

    None when it has not started and never will: its job is pending, or not recorded, ``INGEST_START_SECONDS`` after
    the stub was written, so taking the stub over records it failed (``version_registry.take_over_ingest_stub``).
    A job whose worker stopped with its task is recorded failed first (``dynamo_store.sweep_stale_ingest_job``).
    """
    owner = str(row.get("ingest_job_id") or "")
    job = dynamo_store.get_ingest_job(owner, namespace, consistent=True) if owner else None
    if job is not None:
        job = dynamo_store.sweep_stale_ingest_job(job, namespace)
    status = (job or {}).get("status")
    if status in (IngestJobState.COMPLETED, IngestJobState.FAILED):
        return True
    if status not in (None, IngestJobState.PENDING):
        return False
    try:
        written = datetime.fromisoformat(str(row.get("created_at")))
        age = (datetime.now(UTC) - written).total_seconds()
    except (ValueError, TypeError):
        age = math.inf  # a stub from before stubs were dated
    return None if age >= dynamo_store.INGEST_START_SECONDS else False


def _claim_ingest_stub(namespace: str, ontology_id: str, job_id: str, fields: dict[str, Any]) -> str | None:
    """Write this upload's stub row, or take over one an earlier upload left; the job the stub belongs to then.

    None when a real row is there: the ingest reports the conflict. An earlier upload's stub is taken over only once
    that upload ended, or has not started for ``INGEST_START_SECONDS`` and is recorded failed with the takeover;
    while it runs, or may still start, this upload is refused with a 409. Raises what
    ``version_registry.put_ingest_stub`` raises, and a 409 when the row keeps changing.
    """
    for _ in range(dynamo_store.CONFLICT_ATTEMPTS):
        if version_registry.put_ingest_stub(namespace, ontology_id, fields):
            return job_id
        row = dynamo_store.get_ontology_registry(namespace, ontology_id, consistent=True)
        if row is None:
            continue  # taken back meanwhile: write one of its own
        if row.get("status") != ONTOLOGY_STATUS_INGESTING:
            return None
        ended = _ingest_has_ended(namespace, row)
        if ended is False:
            raise HTTPException(409, "Another upload of this ontology is in progress; retry once it finishes.")
        previous = str(row.get("ingest_job_id") or "")
        if version_registry.take_over_ingest_stub(namespace, ontology_id, fields, previous, unstarted=ended is None):
            return job_id
    raise HTTPException(409, "Another upload of this ontology is starting; retry shortly.")


_DELETE_UNFINISHED = "A delete of this ontology did not finish; delete it again, then upload."


def _run_unlisted_delete_again(namespace: str, ontology_id: str) -> str:
    """Run again the unfinished delete an upload of ``ontology_id`` met, if nothing lists it; the upload's refusal.

    A delete that stopped with no registry row left (a graph-only ontology has none) leaves the ontology unlisted, so
    neither the ontology list nor the assistant's delete tool offers to delete it again. The upload then runs it again,
    as ``DeleteOntology`` sent again does, with the same permission, and the caller uploads once it has finished. A
    listed ontology says its delete failed and offers it again, so the upload only says so.
    """
    try:
        if dynamo_store.get_ontology_registry(namespace, ontology_id, consistent=True) is not None:
            return _DELETE_UNFINISHED
        delete_ontologies(namespace=namespace, ontology_id=ontology_id)
    except HTTPException as e:
        log.info("Unfinished delete of %s in %s not run again for an upload: %s", ontology_id, namespace, e.detail)
        return f"A delete of this ontology did not finish and cannot run again now ({e.detail}); retry the upload."
    except Exception:  # noqa: BLE001 (the refusal is what the caller must see)
        log.warning("Could not run the unfinished delete of %s in %s again", ontology_id, namespace, exc_info=True)
        return _DELETE_UNFINISHED
    return "A delete of this ontology did not finish; it runs again now. Upload the ontology once it has finished."


def _give_back_ingest_stub(namespace: str, ontology_id: str, job_id: str, owner: str | None) -> None:
    """Take back the stub row of an upload whose job never started, while it is still that upload's.

    Best-effort, like :func:`_fail_ingest_stub`: the error that stopped the upload is what the caller sees.
    """
    if owner != job_id:
        return
    try:
        if not dynamo_store.take_back_ingest_stub(namespace, ontology_id, job_id):
            log.info("Stub row of ontology %s in %s is no longer this upload's; left as it is", ontology_id, namespace)
    except Exception:
        log.exception(
            "Could not take back the stub row of ontology %s in %s after its upload failed", ontology_id, namespace
        )


def _run_ingest_from_s3(
    job_id: str,
    ontology_id: str,
    s3_key: str,
    fmt: str,
    title: str,
    ontology_type: str,
    namespace: str,
    stub_owner: str | None,
):
    """Background worker for ontology ingestion.

    Status is persisted to DynamoDB (not an in-process dict) so the poll
    endpoint can read it even after an ECS task restart or across task
    instances. A failure flips the stub row ``stub_owner``'s request wrote
    (:func:`_fail_ingest_stub`). A worker that starts after its job was
    recorded failed for not starting in time writes nothing.
    """
    import boto3 as _boto3

    if not dynamo_store.start_ingest_job(job_id, namespace=namespace):
        log.warning(
            "Ingest job %s in %s was recorded failed before its worker started; nothing is ingested", job_id, namespace
        )
        return
    try:
        s3 = _boto3.client("s3", region_name=os.getenv("AWS_REGION", "us-east-1"))
        resp = s3.get_object(Bucket=_ONTOLOGY_BUCKET, Key=s3_key)
        content_length = resp.get("ContentLength", 0)
        _max_ingest_bytes = 100 * 1024 * 1024  # 100 MB
        if content_length > _max_ingest_bytes:
            raise ValueError(f"File too large ({content_length} bytes, max {_max_ingest_bytes})")
        content = resp["Body"].read()

        graph_store, vector_store = _stores(namespace)
        # Ingest + wait for the embeddings to be searchable before marking the
        # job COMPLETED — a poller that sees COMPLETED and then grounds/serves
        # against this ontology must not race AOSS's eventual-consistency
        # window. The on_embeddings_sync hook moves the job from RUNNING to
        # EMBEDDINGS_SYNC for the duration of the wait, so a client shows
        # "Syncing embeddings…" instead of a stalled-looking RUNNING.
        result = ingest_ontology_and_wait(
            graph_store=graph_store,
            vector_store=vector_store,
            content=content.decode("utf-8", errors="replace"),
            namespace=namespace,
            metadata=IngestMetadata(
                ontology_id=ontology_id,
                title=title or ontology_id,
                ontology_type=ontology_type,
                format=fmt,
            ),
            validate=False,
            on_embeddings_sync=lambda: dynamo_store.update_ingest_job(
                job_id, IngestJobState.EMBEDDINGS_SYNC, namespace=namespace
            ),
            # Replace the "ingesting" stub row written at trigger time (rather
            # than 409-ing against it). The fresh-write path overwrites it with
            # the fully-ingested row — real counts, parse_status="ok", and the
            # transient "ingesting" status cleared (see put_ontology_registry).
            overwrite_stub=True,
        )

        ont = dynamo_store.get_ontology_registry(namespace, ontology_id) or result
        dynamo_store.update_ingest_job(
            job_id,
            IngestJobState.COMPLETED,
            namespace=namespace,
            result={
                "ontology_id": ontology_id,
                "class_count": ont.get("class_count"),
                "embedding_count": ont.get("embedding_count"),
            },
        )
    except IngestParseError as e:
        _fail_ingest_stub(namespace, ontology_id, f"Parse error: {e}", stub_owner)
        dynamo_store.update_ingest_job(job_id, IngestJobState.FAILED, namespace=namespace, error=f"Parse error: {e}")
    except IngestValidationError as e:
        # The author's payload was rejected (Tier-1 findings, or graph source bindings
        # that do not resolve). The message is built from the payload and the
        # namespace's own source names, so it is safe and — unlike the generic arm
        # below — tells the author which class to fix.
        _fail_ingest_stub(namespace, ontology_id, f"Validation failed: {e}", stub_owner)
        dynamo_store.update_ingest_job(
            job_id, IngestJobState.FAILED, namespace=namespace, error=f"Validation failed: {e}"
        )
    except IngestConflictError as e:
        # A genuine conflict (real row already existed) — do NOT touch that row;
        # only the job reflects the failure. The stub-overwrite path above means
        # this only fires for a real pre-existing ontology, which we must not clobber.
        dynamo_store.update_ingest_job(job_id, IngestJobState.FAILED, namespace=namespace, error=f"Conflict: {e}")
    except Exception as e:
        # Log the full error server-side but return only the exception class to
        # the client — str(e) on S3/boto failures can leak bucket names, key
        # paths, and account IDs (in ARNs). Mirrors proposals.py's validation path.
        log.exception("ingest-from-s3 job %s failed", job_id)
        _fail_ingest_stub(namespace, ontology_id, f"Ingest failed: {type(e).__name__}", stub_owner)
        dynamo_store.update_ingest_job(
            job_id, IngestJobState.FAILED, namespace=namespace, error=f"Ingest failed: {type(e).__name__}"
        )


def _enum_value(value: object) -> str | None:
    """The plain string behind a generated-model enum member (``None`` passes through)."""
    if value is None:
        return None
    return str(getattr(value, "value", value))


@router.post("/{ontology_id:path}/ingest-from-s3", status_code=202)
def ingest_ontology_from_s3(
    ontology_id: str,
    body: IngestOntologyFromS3RequestContent,
    namespace: str = "default",
):
    """Ingest an ontology file from S3 (async).

    Returns 202 immediately with a job_id. Poll GET /ontologies/{id}/ingest-status/{job_id}
    for completion. Format is auto-detected from filename if not provided.
    """
    refuse_reserved(ontology_id)
    import uuid as _uuid

    # SECURITY: the caller-supplied s3_key must point inside THIS namespace's
    # upload prefix. The artifacts bucket is multi-tenant — without this check a
    # user in namespace A could pass another tenant's key (e.g.
    # ``proposals/B/.../ontology.ttl``) and have its content read + ingested
    # into namespace A. The presigned-URL handler only ever issues keys under
    # ``ontology-uploads/{namespace}/{upload_id}/{file}``; enforce that shape
    # and reject path traversal.
    expected_prefix = f"ontology-uploads/{namespace}/"
    s3_key = body.s3_key
    if "\\" in s3_key or ".." in s3_key.split("/") or not s3_key.startswith(expected_prefix):
        raise HTTPException(403, "s3_key must be within this namespace's upload prefix")

    filename = s3_key.rsplit("/", 1)[-1] if "/" in s3_key else s3_key
    # ``format`` / ``ontology_type`` are contract enums (str-valued Enum members
    # on the generated model); persist and pass on their plain string values.
    fmt = _enum_value(body.format) or _infer_rdf_format(filename)
    ontology_type = _enum_value(body.ontology_type) or "user_created"

    job_id = str(_uuid.uuid4())

    # Write an "ingesting" STUB registry row up-front so the ontology shows in
    # the ontologies list immediately — with a name + in-progress indicator —
    # instead of only a banner until the background parse+embed finishes (which
    # is how foundational Load and induction already behave). ``_run_ingest_from_s3``
    # passes ``overwrite_stub=True`` so the real ingest replaces this row. Only
    # write the stub when nothing is registered yet: a real existing row means a
    # genuine 409 the background ingest will surface, and we must not clobber it.
    # The stub is refused while an ontology delete holds the namespace's deploy
    # lock, or a delete of this ontology has not finished (``put_ingest_stub``),
    # and then no job is recorded or started; an unfinished delete that left
    # nothing listed runs again (_run_unlisted_delete_again). It names this request's job
    # (``ingest_job_id``), so only this request's failures take it back; a stub
    # an earlier upload left is taken over only once that upload ended or never
    # started (_claim_ingest_stub).
    stub = {
        "ingest_job_id": job_id,
        "uri": ontology_id,
        "title": body.title or ontology_id,
        "ontology_type": ontology_type,
        "format": fmt,
        "status": ONTOLOGY_STATUS_INGESTING,
        "parse_status": "pending",
        "class_count": 0,
        "property_count": 0,
        "axiom_count": 0,
        "embedding_count": 0,
    }
    try:
        owner = _claim_ingest_stub(namespace, ontology_id, job_id, stub)
    except version_registry.OntologyDeleteUnfinished as e:
        raise HTTPException(409, _run_unlisted_delete_again(namespace, ontology_id)) from e
    except version_registry.OntologyDeleteInProgress as e:
        raise HTTPException(409, "An ontology delete is in progress in this namespace; retry shortly.") from e
    # An upload that starts no worker gives its stub back as it found it, so the same upload can be sent again.
    try:
        dynamo_store.put_ingest_job(job_id, ontology_id, IngestJobState.PENDING, namespace=namespace)
    except Exception:
        _give_back_ingest_stub(namespace, ontology_id, job_id, owner)
        raise
    try:
        Thread(
            target=_run_ingest_from_s3,
            args=(job_id, ontology_id, s3_key, fmt, body.title or "", ontology_type, namespace, owner),
            daemon=True,
        ).start()
    except Exception:
        # Tried a few times, without waiting on the request; a job still pending reads as failed once its
        # worker would have started (dynamo_store.sweep_stale_ingest_job).
        for _ in range(_START_FAILURE_ATTEMPTS):
            try:
                dynamo_store.update_ingest_job(
                    job_id, IngestJobState.FAILED, namespace=namespace, error="Ingest failed to start"
                )
                break
            except Exception:  # noqa: BLE001 (the start failure is what the caller sees)
                log.warning("Could not record ingest job %s in %s failed", job_id, namespace, exc_info=True)
        _give_back_ingest_stub(namespace, ontology_id, job_id, owner)
        raise

    # Return the typed IngestJob handle (camelCase on the wire via aliases).
    return IngestOntologyFromS3ResponseContent(
        result=IngestJob(job_id=job_id, ontology_id=ontology_id, status=IngestJobState.PENDING)
    )
