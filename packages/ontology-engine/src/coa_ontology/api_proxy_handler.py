# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Lambda proxy handler — forwards API Gateway requests to the ontology-engine ECS service.

Translates API Gateway Lambda proxy events into HTTP requests to the
ontology-engine running on ECS (reachable via Service Connect at
ONTOLOGY_ENGINE_ENDPOINT). Returns the ECS response as a Lambda proxy response.

Environment:
    ONTOLOGY_ENGINE_ENDPOINT: Internal endpoint (e.g. http://ontology-engine:8001)
"""

from __future__ import annotations

import base64
import json
import logging
import os
from urllib import request as urllib_request
from urllib.error import HTTPError, URLError
from urllib.parse import quote, unquote, urlencode

from coa_common import metric_grant_read, resolve_region
from coa_common.constants import validate_namespace_id
from coa_common.idempotency import idempotent_create
from coa_common.logging import setup_logging
from coa_common.response import security_headers

from coa_ontology import governed_visibility

# JSON logs for this module and for coa_common.idempotency's structlog events.
setup_logging(os.environ.get("LOG_LEVEL", "INFO"))
_log = logging.getLogger(__name__)

ENDPOINT = os.environ["ONTOLOGY_ENGINE_ENDPOINT"].rstrip("/")

# Backend read timeout for ordinary routes: just under API Gateway's 29 s
# integration timeout and the 30 s budget of direct Lambda callers (the MCP
# server and the data layer invoke describe_schema directly), so a slow backend
# surfaces as this handler's 504 rather than the caller's own timeout.
_BACKEND_TIMEOUT_SECONDS = 28
# Tighter read timeout for the ``clientToken`` POSTs in ``_IDEMPOTENT_POSTS``:
# the handler must return its 504 — which lets the idempotency wrapper release
# its claim — with margin before this Lambda's own timeout, rather than being
# killed mid-request with the claim left IN_PROGRESS, locking the caller's
# clientToken out of retries.
_IDEMPOTENT_BACKEND_TIMEOUT_SECONDS = 25

# Fixed client-facing messages for transport failures; the detail is logged.
_MSG_BACKEND_UNREACHABLE = "The ontology service is unavailable. Retry the request."
_MSG_BACKEND_TIMEOUT = "The ontology service did not respond in time. Retry the request."
_MSG_BACKEND_ERROR = "The ontology service request failed."
_MSG_GRANT_UNAVAILABLE = "The caller's metric grant could not be read. Retry the request."

_ALLOWED_ORIGIN = os.environ.get("ALLOWED_ORIGIN", "")

_CORS_HEADERS = {
    "Content-Type": "application/json",
    "Access-Control-Allow-Origin": _ALLOWED_ORIGIN,
    # Lets a browser client read the modelled error type on a cross-origin error response.
    "Access-Control-Expose-Headers": "x-amzn-ErrorType",
    # API Gateway sends a proxy response as this handler wrote it, so the security headers are written here.
    **security_headers(),
}

# The header a restJson1 client reads first to pick an error's modelled type. The engine sets it on an error whose
# body carries a `code` (a ConflictError reason), and it passes through.
_ERROR_TYPE_HEADER = "X-Amzn-ErrorType"


def _error_headers(error: HTTPError) -> dict[str, str]:
    """The CORS headers, plus the engine's ``X-Amzn-ErrorType`` and ``Retry-After`` when it set them.

    A 429 from a job-launching route carries the backend's retry hint. Every other backend header is dropped.
    """
    if error.headers is None:
        return _CORS_HEADERS
    headers = dict(_CORS_HEADERS)
    error_type = error.headers.get(_ERROR_TYPE_HEADER)
    if error_type:
        headers[_ERROR_TYPE_HEADER] = error_type
    retry_after = error.headers.get("Retry-After")
    if retry_after:
        headers["Retry-After"] = retry_after
        # A browser reads a cross-origin response header only when it is exposed.
        headers["Access-Control-Expose-Headers"] = f"{headers['Access-Control-Expose-Headers']}, Retry-After"
    return headers


# POST operations made retry-safe by an optional ``clientToken`` (Smithy
# @idempotencyToken), keyed resource -> operation name. Enforced here, not in the
# ECS service: only this Lambda sees the API Gateway authorizer context the
# idempotency key needs. Each starts a new job per call, so an unguarded retry
# would start a duplicate. The other mutating POSTs routed here are naturally
# idempotent; their Smithy docs say why.
_IDEMPOTENT_POSTS = {
    "/namespaces/{namespaceId}/induce": "StartInduction",
    "/namespaces/{namespaceId}/ontologies/{ontologyId}/ingest-from-s3": "IngestOntologyFromS3",
    "/namespaces/{namespaceId}/ontology/foundational/{key}/load": "LoadFoundationalOntology",
    "/namespaces/{namespaceId}/proposals/{proposalId}/validate": "ValidateProposal",
    "/namespaces/{namespaceId}/proposals/{proposalId}/infer-constraints": "InferConstraints",
    "/namespaces/{namespaceId}/proposals/{proposalId}/studio/messages": "SendStudioMessage",
    "/namespaces/{namespaceId}/rules": "CreateRule",
    "/namespaces/{namespaceId}/rules/infer": "InferRules",
    "/namespaces/{namespaceId}/rules/import": "ImportRules",
    "/namespaces/{namespaceId}/rules/dry-run": "DryRunRules",
    "/namespaces/{namespaceId}/rules/publish": "PublishRules",
}

# Map API Gateway paths to ontology-engine paths
_PATH_MAP = {
    "/namespaces/{namespaceId}/induce": "/induce/",
    "/namespaces/{namespaceId}/induce/jobs": "/induce/jobs",
    "/namespaces/{namespaceId}/induce/jobs/{jobId}": "/induce/jobs/{jobId}",
    "/namespaces/{namespaceId}/induce/datasources": "/induce/datasources",
    "/namespaces/{namespaceId}/induce/datasources/induced": "/induce/datasources/induced",
    "/namespaces/{namespaceId}/proposals": "/ontology/proposals/",
    "/namespaces/{namespaceId}/proposals/{proposalId}": "/ontology/proposals/{proposalId}",
    "/namespaces/{namespaceId}/proposals/{proposalId}/accept": "/ontology/proposals/{proposalId}/accept",
    "/namespaces/{namespaceId}/proposals/{proposalId}/cancel": "/ontology/proposals/{proposalId}/cancel",
    "/namespaces/{namespaceId}/proposals/{proposalId}/upload-url": "/ontology/proposals/{proposalId}/upload-url",
    "/namespaces/{namespaceId}/proposals/{proposalId}/validate": "/ontology/proposals/{proposalId}/validate",
    "/namespaces/{namespaceId}/proposals/{proposalId}/repair-datatypes": (
        "/ontology/proposals/{proposalId}/repair-datatypes"
    ),
    "/namespaces/{namespaceId}/proposals/{proposalId}/validate/jobs/{jobId}": (
        "/ontology/proposals/{proposalId}/validate/jobs/{jobId}"
    ),
    "/namespaces/{namespaceId}/proposals/{proposalId}/infer-constraints": (
        "/ontology/proposals/{proposalId}/infer-constraints"
    ),
    "/namespaces/{namespaceId}/proposals/{proposalId}/infer-constraints/jobs/{jobId}": (
        "/ontology/proposals/{proposalId}/infer-constraints/jobs/{jobId}"
    ),
    "/namespaces/{namespaceId}/proposals/{proposalId}/compile-constraints": (
        "/ontology/proposals/{proposalId}/compile-constraints"
    ),
    "/namespaces/{namespaceId}/proposals/update": "/ontology/proposals/update",
    "/namespaces/{namespaceId}/proposals/reject": "/ontology/proposals/reject",
    # Ontology designer: the draft of a proposal.
    "/namespaces/{namespaceId}/proposals/{proposalId}/studio": "/ontology/proposals/{proposalId}/studio",
    "/namespaces/{namespaceId}/proposals/{proposalId}/studio/graph": "/ontology/proposals/{proposalId}/studio/graph",
    "/namespaces/{namespaceId}/proposals/{proposalId}/studio/term": "/ontology/proposals/{proposalId}/studio/term",
    "/namespaces/{namespaceId}/proposals/{proposalId}/studio/terms": "/ontology/proposals/{proposalId}/studio/terms",
    "/namespaces/{namespaceId}/proposals/{proposalId}/studio/changes": (
        "/ontology/proposals/{proposalId}/studio/changes"
    ),
    "/namespaces/{namespaceId}/proposals/{proposalId}/studio/undo": "/ontology/proposals/{proposalId}/studio/undo",
    "/namespaces/{namespaceId}/proposals/{proposalId}/studio/redo": "/ontology/proposals/{proposalId}/studio/redo",
    "/namespaces/{namespaceId}/proposals/{proposalId}/studio/history": (
        "/ontology/proposals/{proposalId}/studio/history"
    ),
    "/namespaces/{namespaceId}/proposals/{proposalId}/studio/rebase": (
        "/ontology/proposals/{proposalId}/studio/rebase"
    ),
    "/namespaces/{namespaceId}/proposals/{proposalId}/studio/accept-preview": (
        "/ontology/proposals/{proposalId}/studio/accept-preview"
    ),
    # Ontology designer: the chat and the assistant's change sets.
    "/namespaces/{namespaceId}/proposals/{proposalId}/studio/messages": (
        "/ontology/proposals/{proposalId}/studio/messages"
    ),
    "/namespaces/{namespaceId}/proposals/{proposalId}/studio/events": "/ontology/proposals/{proposalId}/studio/events",
    "/namespaces/{namespaceId}/proposals/{proposalId}/studio/changesets": (
        "/ontology/proposals/{proposalId}/studio/changesets"
    ),
    "/namespaces/{namespaceId}/proposals/{proposalId}/studio/changesets/{changeSetId}/preview": (
        "/ontology/proposals/{proposalId}/studio/changesets/{changeSetId}/preview"
    ),
    "/namespaces/{namespaceId}/proposals/{proposalId}/studio/changesets/{changeSetId}/apply": (
        "/ontology/proposals/{proposalId}/studio/changesets/{changeSetId}/apply"
    ),
    "/namespaces/{namespaceId}/proposals/{proposalId}/studio/changesets/{changeSetId}/discard": (
        "/ontology/proposals/{proposalId}/studio/changesets/{changeSetId}/discard"
    ),
    # Ontology designer checks, the query console and competency questions.
    "/namespaces/{namespaceId}/proposals/{proposalId}/studio/checks": "/ontology/proposals/{proposalId}/studio/checks",
    "/namespaces/{namespaceId}/proposals/{proposalId}/studio/queries": (
        "/ontology/proposals/{proposalId}/studio/queries"
    ),
    "/namespaces/{namespaceId}/proposals/{proposalId}/studio/questions/{questionId}/check": (
        "/ontology/proposals/{proposalId}/studio/questions/{questionId}/check"
    ),
    "/namespaces/{namespaceId}/proposals/{proposalId}/studio/question-suggestions": (
        "/ontology/proposals/{proposalId}/studio/question-suggestions"
    ),
    "/namespaces/{namespaceId}/studio/questions": "/ontology/studio/questions",
    "/namespaces/{namespaceId}/studio/questions/{questionId}": "/ontology/studio/questions/{questionId}",
    "/namespaces/{namespaceId}/graph/search": "/graph/search",
    "/namespaces/{namespaceId}/graph/ontology-overview": "/graph/ontology-overview",
    # ``/namespaces/{namespaceId}/schema`` is the canonical Smithy DescribeSchema
    # URI; ``/graph/schema`` is the legacy alias kept for the ontology-engine
    # UI/tests. Both route to the same backend so MCP and data-layer converge
    # on one endpoint.
    "/namespaces/{namespaceId}/schema": "/graph/schema",
    "/namespaces/{namespaceId}/graph/schema": "/graph/schema",
    # Vertex lookups use ``?uri=`` query param (not path) so OWL IRIs with
    # slashes and ``#`` fragments don't need double URL-encoding.
    "/namespaces/{namespaceId}/graph/class": "/graph/class/",
    "/namespaces/{namespaceId}/graph/object-property": "/graph/object-property/",
    "/namespaces/{namespaceId}/graph/datatype-property": "/graph/datatype-property/",
    "/namespaces/{namespaceId}/ontologies": "/ontologies/",
    "/namespaces/{namespaceId}/ontologies/{ontologyId}": "/ontologies/{ontologyId}",
    "/namespaces/{namespaceId}/ontologies/{ontologyId}/download": "/ontologies/{ontologyId}/download",
    "/namespaces/{namespaceId}/ontologies/upload-url": "/ontologies/upload-url",
    "/namespaces/{namespaceId}/ontologies/{ontologyId}/fetch": "/ontologies/{ontologyId}/fetch",
    "/namespaces/{namespaceId}/ontologies/{ontologyId}/ingest-from-s3": ("/ontologies/{ontologyId}/ingest-from-s3"),
    "/namespaces/{namespaceId}/ontologies/{ontologyId}/ingest-status/{jobId}": (
        "/ontologies/{ontologyId}/ingest-status/{jobId}"
    ),
    "/namespaces/{namespaceId}/embeddings": "/embeddings/",
    "/namespaces/{namespaceId}/embeddings/batch": "/embeddings/batch",
    "/namespaces/{namespaceId}/embeddings/search": "/embeddings/search",
    "/namespaces/{namespaceId}/embeddings/by-entity/{entityUri}": "/embeddings/by-entity/{entityUri}",
    "/namespaces/{namespaceId}/embeddings/by-ontology/{ontologyId}": "/embeddings/by-ontology/{ontologyId}",
    "/namespaces/{namespaceId}/validate": "/validate/",
    "/namespaces/{namespaceId}/validate/jobs": "/validate/jobs",
    "/namespaces/{namespaceId}/validate/jobs/{jobId}": "/validate/jobs/{jobId}",
    "/namespaces/{namespaceId}/ontology/foundational": "/ontology/foundational",
    "/namespaces/{namespaceId}/ontology/foundational/{key}/load": "/ontology/foundational/{key}/load",
    "/namespaces/{namespaceId}/ontology/versions": "/ontology/versions",
    "/namespaces/{namespaceId}/ontology/versions/{version}": "/ontology/versions/{version}",
    "/namespaces/{namespaceId}/ontology/versions/{version}/deploy": "/ontology/versions/{version}/deploy",
    "/namespaces/{namespaceId}/ontology/deployments/{deploymentId}": "/ontology/deployments/{deploymentId}",
    # ── Governance → Rules (standalone SHACL CRUD) ──────────────────────
    "/namespaces/{namespaceId}/rules": "/ontology/rules",
    "/namespaces/{namespaceId}/rules/draft": "/ontology/rules/draft",
    "/namespaces/{namespaceId}/rules/publish": "/ontology/rules/publish",
    "/namespaces/{namespaceId}/rules/infer": "/ontology/rules/infer",
    "/namespaces/{namespaceId}/rules/infer/jobs/{jobId}": "/ontology/rules/infer/jobs/{jobId}",
    # Authoring-time dry-run: validate a Rule against sampled data before publish.
    # MUST precede the /rules/{ruleId} catch-all so "dry-run" isn't bound as a ruleId.
    "/namespaces/{namespaceId}/rules/dry-run": "/ontology/rules/dry-run",
    "/namespaces/{namespaceId}/rules/dry-run/jobs/{jobId}": "/ontology/rules/dry-run/jobs/{jobId}",
    "/namespaces/{namespaceId}/rules/import/upload-url": "/ontology/rules/import/upload-url",
    "/namespaces/{namespaceId}/rules/import": "/ontology/rules/import",
    "/namespaces/{namespaceId}/rules/import/jobs/{jobId}": "/ontology/rules/import/jobs/{jobId}",
    "/namespaces/{namespaceId}/rules/{ruleId}": "/ontology/rules/{ruleId}",
    "/namespaces/{namespaceId}/rules/{ruleId}/turtle": "/ontology/rules/{ruleId}/turtle",
}

# Path params encoded with no safe characters at all, so a decoded value holding
# ``/`` cannot reach another backend path either. The other params keep ``/`` and
# ``:`` literal so an IRI id round-trips (see ``_forward``).
_QUOTED_PATH_PARAMS = frozenset({"version", "deploymentId"})

# Query params a caller spells in camelCase, per backend path, and the snake_case
# name the ontology engine's FastAPI route actually binds.
#
# Without the rename the param survives the whole trip and is then dropped on the
# floor: this handler forwards any query string, and FastAPI ignores names it does
# not declare and falls back to its default. That is why MCP's
# ``describe_schema(max_results=500, include_properties=False)`` has been getting
# 100 classes with properties — the values were sent, never bound.
#
# Scoped per backend path rather than applied globally so a route that genuinely
# takes a camelCase param keeps getting it verbatim.
_QUERY_ALIASES: dict[str, dict[str, str]] = {
    "/graph/schema": {
        "maxResults": "max_results",
        "includeProperties": "include_properties",
        "classFilter": "class_filter",
    },
}


def _handle_system_health() -> dict:
    """Aggregate backend health: direct checks + ontology-engine /readiness."""
    import boto3

    region = resolve_region()
    results: dict = {}

    # DynamoDB
    sources_table = os.environ.get("SOURCES_TABLE", "")
    if sources_table:
        try:
            ddb = boto3.client("dynamodb", region_name=region)
            resp = ddb.describe_table(TableName=sources_table)
            status = resp["Table"]["TableStatus"]
            results["dynamodb"] = "ok" if status == "ACTIVE" else f"table_status: {status}"
        except Exception:
            _log.error("health_check_dynamodb_failed", exc_info=True)
            results["dynamodb"] = "error"
    else:
        results["dynamodb"] = "not_configured"

    # Neptune KG (GraphRAG)
    neptune_endpoint = os.environ.get("NEPTUNE_ENDPOINT", "")
    if neptune_endpoint:
        try:
            client = boto3.client(
                "neptunedata",
                region_name=region,
                endpoint_url=f"https://{neptune_endpoint}:8182",
            )
            client.execute_open_cypher_query(openCypherQuery="RETURN 1 AS health")
            results["neptuneKg"] = "ok"
        except Exception:
            _log.error("health_check_neptune_failed", exc_info=True)
            results["neptuneKg"] = "error"
    else:
        results["neptuneKg"] = "not_configured"

    # OpenSearch Serverless (AOSS)
    opensearch_endpoint = os.environ.get("OPENSEARCH_ENDPOINT", "")
    if opensearch_endpoint:
        try:
            client = boto3.client("opensearchserverless", region_name=region)
            host = opensearch_endpoint.replace("https://", "").split(".")[0]
            resp = client.batch_get_collection(ids=[host])
            details = resp.get("collectionDetails", [])
            if details and details[0].get("status") == "ACTIVE":
                results["opensearch"] = "ok"
            else:
                results["opensearch"] = f"collection_status: {details[0].get('status') if details else 'not_found'}"
        except Exception:
            _log.error("health_check_opensearch_failed", exc_info=True)
            results["opensearch"] = "error"
    else:
        results["opensearch"] = "not_configured"

    # Ontology Induction (via ontology-engine /readiness)
    try:
        url = f"{ENDPOINT}/readiness"
        req = urllib_request.Request(url, method="GET")
        with urllib_request.urlopen(req, timeout=15) as resp:
            data = json.loads(resp.read())
        results["ontologyInduction"] = {
            "graphStore": data.get("graph_store", "unknown"),
            "vectorStore": data.get("vector_store", "unknown"),
            "bedrockEmbeddings": data.get("bedrock_embeddings", "unknown"),
            "descriptionLlm": data.get("description_llm", "unknown"),
        }
    except Exception:
        _log.error("health_check_ontology_induction_failed", exc_info=True)
        results["ontologyInduction"] = {
            "graphStore": "error",
            "vectorStore": "error",
            "bedrockEmbeddings": "error",
            "descriptionLlm": "error",
        }

    all_statuses = [
        results.get("dynamodb", ""),
        results.get("neptuneKg", ""),
        results.get("opensearch", ""),
        results.get("ontologyInduction", {}).get("graphStore", ""),
        results.get("ontologyInduction", {}).get("vectorStore", ""),
        results.get("ontologyInduction", {}).get("bedrockEmbeddings", ""),
        results.get("ontologyInduction", {}).get("descriptionLlm", ""),
    ]
    overall = "ok" if all(s == "ok" for s in all_statuses) else "degraded"
    results["status"] = overall

    return {
        "statusCode": 200,
        "headers": _CORS_HEADERS,
        "body": json.dumps(results),
    }


# The namespace-wide reads that can reach a governed metric without naming an ontology. For a caller whose grant
# declares allowedMetrics they leave the governed-metrics graph out (containment): see ``_governed_visibility``.
# Every other read names an ontology, and the governed-metrics id is refused on each (``catalog.reserved``).
# The version, deploy, proposal and designer routes below list the governed metrics a change would break; for such
# a caller they say only that some would break, with no name and no count (``governed_visibility.visible_metrics``).
# So do the checks of a designer assistant turn such a caller begins, a message, a question check or a question
# suggestion, which read the same list: the engine carries the mark into the turn. A turn that showed the metrics may
# have named them in what its steward and model wrote, so such a caller reads none of it: of the chat's events (the
# suggested questions included), the change sets' reasons (also in the apply and discard answers and the history) and
# the questions' checks (also in a save's answer). The proposal list carries each proposal's held auto-deploy metrics,
# as the proposal does, so it hides them the same way.
_CONTAINED_READS = frozenset(
    {
        ("GET", "/namespaces/{namespaceId}/ontology/versions/{version}"),
        ("POST", "/namespaces/{namespaceId}/ontology/versions/{version}/deploy"),
        ("GET", "/namespaces/{namespaceId}/proposals/{proposalId}"),
        ("GET", "/namespaces/{namespaceId}/proposals/{proposalId}/studio/accept-preview"),
        ("GET", "/namespaces/{namespaceId}/proposals/{proposalId}/studio/checks"),
        ("POST", "/namespaces/{namespaceId}/proposals/{proposalId}/studio/messages"),
        ("POST", "/namespaces/{namespaceId}/proposals/{proposalId}/studio/questions/{questionId}/check"),
        ("POST", "/namespaces/{namespaceId}/proposals/{proposalId}/studio/question-suggestions"),
        ("GET", "/namespaces/{namespaceId}/proposals/{proposalId}/studio/events"),
        ("GET", "/namespaces/{namespaceId}/proposals/{proposalId}/studio/changesets"),
        ("POST", "/namespaces/{namespaceId}/proposals/{proposalId}/studio/changesets/{changeSetId}/apply"),
        ("POST", "/namespaces/{namespaceId}/proposals/{proposalId}/studio/changesets/{changeSetId}/discard"),
        ("GET", "/namespaces/{namespaceId}/proposals/{proposalId}/studio/history"),
        ("GET", "/namespaces/{namespaceId}/studio/questions"),
        ("PUT", "/namespaces/{namespaceId}/studio/questions/{questionId}"),
        ("GET", "/namespaces/{namespaceId}/proposals"),
        ("GET", "/namespaces/{namespaceId}/graph/search"),
        ("GET", "/namespaces/{namespaceId}/graph/class"),
        ("GET", "/namespaces/{namespaceId}/graph/object-property"),
        ("GET", "/namespaces/{namespaceId}/graph/datatype-property"),
        ("GET", "/namespaces/{namespaceId}/schema"),
        ("GET", "/namespaces/{namespaceId}/graph/schema"),
        ("POST", "/namespaces/{namespaceId}/embeddings/search"),
        ("GET", "/namespaces/{namespaceId}/embeddings/by-entity/{entityUri}"),
    }
)


def _governed_visibility(event: dict) -> tuple[bool, dict | None]:
    """Whether a contained read hides the governed metrics, or the answer that refuses it.

    A grant that declares allowedMetrics hides them. A missing caller is 403 and a failed or malformed read is 503,
    on both API Gateway requests and direct invokes. Trusted internal forwarders must propagate caller identity.
    """
    context = event.get("requestContext") or {}
    namespace = (event.get("pathParameters") or {}).get("namespaceId") or ""
    try:
        return metric_grant_read.allowed_metrics(context.get("authorizer") or {}, namespace) is not None, None
    except metric_grant_read.NoCallerIdentityError:
        return False, _error(403, "Access denied")
    except metric_grant_read.GrantReadError:
        return False, _error(503, _MSG_GRANT_UNAVAILABLE)


_ONTOLOGIES = "/namespaces/{namespaceId}/ontologies"


def _unnamed_ontology_delete(event: dict) -> dict | None:
    """Refuse a public ontology DELETE that names no ontology (400), before anything is forwarded.

    The engine's ``DELETE /ontologies/`` deletes the one ontology ``ontology_id`` names and, without it, wipes the
    whole namespace: every named graph, the AOSS index and every DynamoDB record. That wipe belongs to the namespace
    deletion pipeline, which calls the engine directly. The forward drops an empty value, so a missing or empty
    ``ontology_id`` would reach it, as would the camelCase spelling (refused rather than mapped). A blank one is
    refused too: the API model requires a non-empty ``ontology_id``.
    """
    if event.get("resource") != _ONTOLOGIES or event.get("httpMethod") != "DELETE":
        return None
    query = event.get("queryStringParameters") or {}
    if "ontologyId" in query or not str(query.get("ontology_id") or "").strip():
        return _error(400, "ontology_id is required: name the ontology to delete")
    return None


def handler(event: dict, context) -> dict:
    """Forward an API Gateway proxy event to the ontology-engine ECS service.

    Maps the resource path to a backend path, substitutes path parameters,
    threads the namespace through as a query param, and forwards the request
    (preserving multipart content types and base64 bodies). ``/system-health``
    is answered directly rather than proxied.

    Args:
        event: API Gateway Lambda proxy event (method, resource, path/query
            params, headers, body).
        context: Lambda context object (unused).

    Returns:
        A Lambda proxy response dict with ``statusCode``, ``headers``, and
        ``body``; a 502 when the ECS service is unreachable, a 504 when it does
        not answer within ``_BACKEND_TIMEOUT_SECONDS``
        (``_IDEMPOTENT_BACKEND_TIMEOUT_SECONDS`` for ``_IDEMPOTENT_POSTS``).
    """
    resource = event.get("resource", "")

    # System health is handled directly (not proxied to ECS)
    if resource == "/system-health":
        return _handle_system_health()

    # namespaceId is a UUID v4 in the contract. Reject anything else here,
    # before it is forwarded (or an idempotency record is claimed for it): the
    # ontology engine's graph routes surfaced a malformed id as a 500.
    if "{namespaceId}" in resource:
        try:
            validate_namespace_id((event.get("pathParameters") or {}).get("namespaceId") or "")
        except ValueError as exc:
            return _error(400, str(exc))

    refusal = _unnamed_ontology_delete(event)
    if refusal is not None:
        return refusal

    hide_governed = False
    if (event.get("httpMethod"), resource) in _CONTAINED_READS:
        hidden, refusal = _governed_visibility(event)
        if refusal is not None:
            return refusal
        # Only a grant read as not hiding the governed metrics shows them; any other answer hides them.
        hide_governed = hidden is not False

    operation = _IDEMPOTENT_POSTS.get(resource)
    if operation and event.get("httpMethod") == "POST":
        return idempotent_create(
            event,
            lambda e: _forward(e, timeout=_IDEMPOTENT_BACKEND_TIMEOUT_SECONDS, hide_governed=hide_governed),
            operation=operation,
            headers=lambda: dict(_CORS_HEADERS),
            # A message's turn reads the governed metrics as its caller may: a retry after that changed is a 409. The
            # message turns of earlier releases always showed them, so a visible caller matches their records.
            replay_context={"governedMetrics": "hidden"} if hide_governed else None,
        )
    return _forward(event, timeout=_BACKEND_TIMEOUT_SECONDS, hide_governed=hide_governed)


def _forward(event: dict, *, timeout: float, hide_governed: bool = False) -> dict:
    """Proxy one API Gateway event to the ontology-engine and return its response.

    ``timeout`` is the backend read timeout in seconds; a timeout is a 504.
    """
    method = event["httpMethod"]
    resource = event.get("resource", "")
    path_params = event.get("pathParameters") or {}
    query: dict[str, str] = dict(event.get("queryStringParameters") or {})
    body = event.get("body", "")

    # Resolve backend path. API Gateway delivers path params still percent-
    # encoded, so normalize each to exactly ONE layer (unquote then re-quote):
    # re-encoding without the unquote double-encodes an IRI id, and the backend
    # then writes and reads the ontology under different named-graph URIs,
    # silently returning an empty graph. Keep '/' and ':' literal so the IRI
    # round-trips; encoding '?' '#' '&' stops a value from opening the query
    # early and overriding the authorizer-validated '?namespace=' set below.
    backend_path = _PATH_MAP.get(resource, resource)
    for key, val in path_params.items():
        safe = "" if key in _QUOTED_PATH_PARAMS else "/:"
        backend_path = backend_path.replace(f"{{{key}}}", quote(unquote(val), safe=safe))

    # Add namespace as query param (ontology-engine uses ?namespace=)
    namespace_id = path_params.get("namespaceId")
    if namespace_id:
        query["namespace"] = namespace_id

    # Build query string. ``urlencode`` escapes special chars (``#``, ``/``,
    # ``:``) so OWL IRI values like ``http://example.org/o#Cls`` don't break
    # the URL parser (the ``#`` would otherwise truncate the URL at the
    # fragment marker, dropping subsequent params like ``&namespace=``).
    aliases = _QUERY_ALIASES.get(backend_path, {})
    filtered = {aliases.get(k, k): v for k, v in query.items() if v is not None and v != ""}
    qs = urlencode(filtered) if filtered else ""
    url = f"{ENDPOINT}{backend_path}" + (f"?{qs}" if qs else "")

    headers = _backend_headers(event, hide_governed=hide_governed)
    data: bytes | None = None
    if event.get("isBase64Encoded") and body:
        data = base64.b64decode(body)
    elif body:
        data = body.encode("utf-8")
    req = urllib_request.Request(url, data=data, headers=headers, method=method)

    try:
        with urllib_request.urlopen(req, timeout=timeout) as resp:
            resp_body = resp.read().decode("utf-8")
            return {
                "statusCode": resp.status,
                "headers": _CORS_HEADERS,
                "body": resp_body,
            }
    except HTTPError as e:
        # The ontology engine's own error body (its FastAPI ``detail``) is this
        # service's response and passes through. Without one, answer a fixed
        # message — never one built from the exception text.
        resp_body = e.read().decode("utf-8") if e.fp else ""
        if not resp_body:
            _log.warning("ontology_engine_http_error status=%s resource=%s", e.code, resource)
            resp_body = json.dumps({"message": _MSG_BACKEND_ERROR})
        return {
            "statusCode": e.code,
            "headers": _error_headers(e),
            "body": resp_body,
        }
    except URLError as e:
        if isinstance(e.reason, TimeoutError):
            _log.warning("ontology_engine_timeout resource=%s", resource)
            return _error(504, _MSG_BACKEND_TIMEOUT)
        _log.error("ontology_engine_unreachable resource=%s reason=%s", resource, e.reason)
        return _error(502, _MSG_BACKEND_UNREACHABLE)
    except TimeoutError:
        # A read timeout after the connection succeeded is raised bare.
        _log.warning("ontology_engine_timeout resource=%s", resource)
        return _error(504, _MSG_BACKEND_TIMEOUT)


def _backend_headers(event: dict, *, hide_governed: bool) -> dict[str, str]:
    """The client's content type, the authorizer's principal and, if hidden, the governed-metrics mark.

    No other client header is forwarded.
    """
    event_headers = event.get("headers") or {}
    content_type = event_headers.get("content-type") or event_headers.get("Content-Type") or "application/json"
    headers = {"Content-Type": content_type}
    # Who is acting, for audit fields (version createdBy, deployment requestedBy).
    # Set from the authorizer's verdict, never copied from a client header; the ECS
    # service is reachable only by first-party Lambdas in the Lambda security group.
    # Percent-encoded because a principal may hold non-latin-1 characters or CR/LF,
    # which urllib refuses to send; the engine decodes it.
    principal = str(((event.get("requestContext") or {}).get("authorizer") or {}).get("principalId") or "")
    if principal.strip():
        headers["X-Coa-Principal"] = quote(principal, safe="@._+-")
    if hide_governed:
        headers[governed_visibility.HEADER] = governed_visibility.HIDDEN
    return headers


def _error(status: int, message: str) -> dict:
    return {"statusCode": status, "headers": _CORS_HEADERS, "body": json.dumps({"message": message})}
