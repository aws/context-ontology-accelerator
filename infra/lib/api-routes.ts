// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

/** The POST integrations covered by query_integration_timeout_s. */
export const QUERY_INTEGRATION_PATHS = [
  "/namespaces/{namespaceId}/evaluate-metrics",
  "/namespaces/{namespaceId}/evaluate-metrics/compile",
] as const;

/** The data-layer (Serve) routes; they answer only when the Playground stacks are deployed. */
export const DATA_LAYER_PATHS: readonly string[] = [
  "/namespaces/{namespaceId}/query",
  "/namespaces/{namespaceId}/translate",
  "/namespaces/{namespaceId}/kb/search",
  "/namespaces/{namespaceId}/graph/traverse",
  "/namespaces/{namespaceId}/schema",
  // RunSparqlQuery: the Ontology designer query console over the VKG.
  "/namespaces/{namespaceId}/sparql",
];

export interface ApiRouteOptions {
  /** False when the serve and data-layer stacks are not deployed. */
  readonly playground?: boolean;
}

/**
 * API path -> SSM parameter holding the ARN of the Lambda that serves it, for
 * `ApiStack`'s `ssmPathHandlers`. A module rather than inline in `bin/app.ts`,
 * which reads SSM at module scope and so cannot be imported by a unit test.
 */
export function apiSsmPathHandlers(
  prefix: string,
  opts: ApiRouteOptions = {},
): Record<string, string> {
  const handlers: Record<string, string> = {
    // Namespace CRUD + status lifecycle (GET/PUT/DELETE + PATCH status)
    "/namespaces": `/${prefix}/namespace/api-fn-arn`,
    "/namespaces/{namespaceId}": `/${prefix}/namespace/api-fn-arn`,
    "/namespaces/{namespaceId}/status": `/${prefix}/namespace/api-fn-arn`,
    "/namespaces/{namespaceId}/sources": `/${prefix}/sources/api-fn-arn`,
    "/namespaces/{namespaceId}/sources/{sourceId}": `/${prefix}/sources/api-fn-arn`,
    "/namespaces/{namespaceId}/sources/{sourceId}/rescan": `/${prefix}/sources/api-fn-arn`,
    "/namespaces/{namespaceId}/sources/{sourceId}/stop": `/${prefix}/sources/api-fn-arn`,
    "/namespaces/{namespaceId}/sources/{sourceId}/tables": `/${prefix}/sources/api-fn-arn`,
    "/namespaces/{namespaceId}/sources/{sourceId}/tables/{tableId}": `/${prefix}/sources/api-fn-arn`,
    // Resource-oriented review endpoints (replaces the bulk POST /review god endpoint)
    "/namespaces/{namespaceId}/sources/{sourceId}/approve": `/${prefix}/sources/api-fn-arn`,
    "/namespaces/{namespaceId}/sources/{sourceId}/reject": `/${prefix}/sources/api-fn-arn`,
    "/namespaces/{namespaceId}/sources/{sourceId}/tables/{tableId}/review": `/${prefix}/sources/api-fn-arn`,
    "/namespaces/{namespaceId}/sources/{sourceId}/tables/{tableId}/metadata": `/${prefix}/sources/api-fn-arn`,
    "/namespaces/{namespaceId}/sources/{sourceId}/tables/{tableId}/keys": `/${prefix}/sources/api-fn-arn`,
    // Re-scan: keep (decline) a table/column the re-scan flagged as removed
    "/namespaces/{namespaceId}/sources/{sourceId}/tables/{tableId}/keep": `/${prefix}/sources/api-fn-arn`,
    "/namespaces/{namespaceId}/sources/{sourceId}/tables/{tableId}/columns/{columnName}/review": `/${prefix}/sources/api-fn-arn`,
    "/namespaces/{namespaceId}/sources/{sourceId}/tables/{tableId}/columns/{columnName}/metadata": `/${prefix}/sources/api-fn-arn`,
    // Scan history: list a source's scan + steward-review events. Without an
    // entry here the route falls back to the not-implemented stub (501).
    "/namespaces/{namespaceId}/sources/{sourceId}/scan": `/${prefix}/sources/api-fn-arn`,
    "/namespaces/{namespaceId}/sources/{sourceId}/scan/{jobId}": `/${prefix}/sources/api-fn-arn`,
    "/namespaces/{namespaceId}/sources/{sourceId}/rescan-schedule": `/${prefix}/sources/api-fn-arn`,
    "/namespaces/{namespaceId}/sources/{sourceId}/event-rescan": `/${prefix}/sources/api-fn-arn`,
    "/namespaces/{namespaceId}/sources/{sourceId}/metadata": `/${prefix}/sources/api-fn-arn`,
    "/namespaces/{namespaceId}/sources/upload-urls": `/${prefix}/sources/api-fn-arn`,
    "/roles": `/${prefix}/namespace/platform-roles-api-fn-arn`,
    "/namespaces/{namespaceId}/roles": `/${prefix}/namespace/roles-api-fn-arn`,
    "/namespaces/{namespaceId}/roles/{roleId}": `/${prefix}/namespace/roles-api-fn-arn`,
    "/namespaces/{namespaceId}/grants": `/${prefix}/namespace/grants-api-fn-arn`,
    "/namespaces/{namespaceId}/grants/{grantId}": `/${prefix}/namespace/grants-api-fn-arn`,
    "/principals/{principalId}/grants": `/${prefix}/namespace/grants-api-fn-arn`,
    // Platform-scoped grants (cross-namespace roles: platform-admin/viewer)
    "/grants": `/${prefix}/namespace/grants-api-fn-arn`,
    "/grants/{grantId}": `/${prefix}/namespace/grants-api-fn-arn`,
    // ── Metric service ──────────────────────────────────────────
    "/namespaces/{namespaceId}/metrics": `/${prefix}/metric/api-fn-arn`,
    "/namespaces/{namespaceId}/metrics/{name}": `/${prefix}/metric/api-fn-arn`,
    "/namespaces/{namespaceId}/metrics/validate": `/${prefix}/metric/api-fn-arn`,
    "/namespaces/{namespaceId}/bulk-delete-metrics": `/${prefix}/metric/api-fn-arn`,
    "/namespaces/{namespaceId}/import-osi": `/${prefix}/metric/api-fn-arn`,
    "/namespaces/{namespaceId}/import-osi/upload-url": `/${prefix}/metric/api-fn-arn`,
    "/namespaces/{namespaceId}/import-jobs/{jobId}": `/${prefix}/metric/api-fn-arn`,
    "/namespaces/{namespaceId}/export-osi": `/${prefix}/metric/api-fn-arn`,
    "/namespaces/{namespaceId}/export-metrics": `/${prefix}/metric/api-fn-arn`,
    "/namespaces/{namespaceId}/import-metrics": `/${prefix}/metric/api-fn-arn`,
    "/namespaces/{namespaceId}/evaluate-metrics": `/${prefix}/metric/api-fn-arn`,
    "/namespaces/{namespaceId}/evaluate-metrics/catalog": `/${prefix}/metric/api-fn-arn`,
    "/namespaces/{namespaceId}/evaluate-metrics/compile": `/${prefix}/metric/api-fn-arn`,
    "/namespaces/{namespaceId}/segments": `/${prefix}/metric/api-fn-arn`,
    "/namespaces/{namespaceId}/segments/{segmentId}": `/${prefix}/metric/api-fn-arn`,
    // ── Ontology induction ────────────────────────────────────────
    "/namespaces/{namespaceId}/induce": `/${prefix}/ontology-engine/api-fn-arn`,
    "/namespaces/{namespaceId}/induce/jobs": `/${prefix}/ontology-engine/api-fn-arn`,
    "/namespaces/{namespaceId}/induce/jobs/{jobId}": `/${prefix}/ontology-engine/api-fn-arn`,
    "/namespaces/{namespaceId}/induce/datasources/induced": `/${prefix}/ontology-engine/api-fn-arn`,
    "/namespaces/{namespaceId}/proposals": `/${prefix}/ontology-engine/api-fn-arn`,
    "/namespaces/{namespaceId}/proposals/{proposalId}": `/${prefix}/ontology-engine/api-fn-arn`,
    "/namespaces/{namespaceId}/proposals/{proposalId}/accept": `/${prefix}/ontology-engine/api-fn-arn`,
    "/namespaces/{namespaceId}/proposals/{proposalId}/cancel": `/${prefix}/ontology-engine/api-fn-arn`,
    "/namespaces/{namespaceId}/proposals/{proposalId}/infer-constraints": `/${prefix}/ontology-engine/api-fn-arn`,
    "/namespaces/{namespaceId}/proposals/{proposalId}/infer-constraints/jobs/{jobId}": `/${prefix}/ontology-engine/api-fn-arn`,
    "/namespaces/{namespaceId}/proposals/{proposalId}/compile-constraints": `/${prefix}/ontology-engine/api-fn-arn`,
    "/namespaces/{namespaceId}/proposals/{proposalId}/validate": `/${prefix}/ontology-engine/api-fn-arn`,
    "/namespaces/{namespaceId}/proposals/{proposalId}/validate/jobs/{jobId}": `/${prefix}/ontology-engine/api-fn-arn`,
    "/namespaces/{namespaceId}/proposals/{proposalId}/repair-datatypes": `/${prefix}/ontology-engine/api-fn-arn`,
    "/namespaces/{namespaceId}/proposals/{proposalId}/upload-url": `/${prefix}/ontology-engine/api-fn-arn`,
    "/namespaces/{namespaceId}/proposals/update": `/${prefix}/ontology-engine/api-fn-arn`,
    "/namespaces/{namespaceId}/proposals/reject": `/${prefix}/ontology-engine/api-fn-arn`,
    // ── Governance → Rules (standalone SHACL value + cross-field rules) ──
    // Static/literal segments listed before the greedy {ruleId} so API GW
    // resolves /rules/import|infer|publish ahead of /rules/{ruleId}.
    "/namespaces/{namespaceId}/rules": `/${prefix}/ontology-engine/api-fn-arn`,
    "/namespaces/{namespaceId}/rules/import": `/${prefix}/ontology-engine/api-fn-arn`,
    "/namespaces/{namespaceId}/rules/import/upload-url": `/${prefix}/ontology-engine/api-fn-arn`,
    "/namespaces/{namespaceId}/rules/import/jobs/{jobId}": `/${prefix}/ontology-engine/api-fn-arn`,
    "/namespaces/{namespaceId}/rules/infer": `/${prefix}/ontology-engine/api-fn-arn`,
    "/namespaces/{namespaceId}/rules/infer/jobs/{jobId}": `/${prefix}/ontology-engine/api-fn-arn`,
    "/namespaces/{namespaceId}/rules/dry-run": `/${prefix}/ontology-engine/api-fn-arn`,
    "/namespaces/{namespaceId}/rules/dry-run/jobs/{jobId}": `/${prefix}/ontology-engine/api-fn-arn`,
    "/namespaces/{namespaceId}/rules/publish": `/${prefix}/ontology-engine/api-fn-arn`,
    "/namespaces/{namespaceId}/rules/draft": `/${prefix}/ontology-engine/api-fn-arn`,
    "/namespaces/{namespaceId}/rules/{ruleId}": `/${prefix}/ontology-engine/api-fn-arn`,
    "/namespaces/{namespaceId}/rules/{ruleId}/turtle": `/${prefix}/ontology-engine/api-fn-arn`,
    // ── Ontology engine — graph, ontologies, embeddings, validation ─
    "/namespaces/{namespaceId}/ontology/foundational": `/${prefix}/ontology-engine/api-fn-arn`,
    "/namespaces/{namespaceId}/ontology/foundational/{key}/load": `/${prefix}/ontology-engine/api-fn-arn`,
    "/namespaces/{namespaceId}/graph/search": `/${prefix}/ontology-engine/api-fn-arn`,
    "/namespaces/{namespaceId}/graph/ontology-overview": `/${prefix}/ontology-engine/api-fn-arn`,
    "/namespaces/{namespaceId}/graph/class": `/${prefix}/ontology-engine/api-fn-arn`,
    "/namespaces/{namespaceId}/graph/object-property": `/${prefix}/ontology-engine/api-fn-arn`,
    "/namespaces/{namespaceId}/graph/datatype-property": `/${prefix}/ontology-engine/api-fn-arn`,
    "/namespaces/{namespaceId}/ontologies": `/${prefix}/ontology-engine/api-fn-arn`,
    "/namespaces/{namespaceId}/ontologies/{ontologyId}": `/${prefix}/ontology-engine/api-fn-arn`,
    "/namespaces/{namespaceId}/ontologies/{ontologyId}/download": `/${prefix}/ontology-engine/api-fn-arn`,
    "/namespaces/{namespaceId}/ontologies/upload-url": `/${prefix}/ontology-engine/api-fn-arn`,
    "/namespaces/{namespaceId}/ontologies/{ontologyId}/fetch": `/${prefix}/ontology-engine/api-fn-arn`,
    "/namespaces/{namespaceId}/ontologies/{ontologyId}/ingest-from-s3": `/${prefix}/ontology-engine/api-fn-arn`,
    "/namespaces/{namespaceId}/ontologies/{ontologyId}/ingest-status/{jobId}": `/${prefix}/ontology-engine/api-fn-arn`,
    // ── Ontology designer and ontology versions ─────────────────────
    "/namespaces/{namespaceId}/proposals/{proposalId}/studio": `/${prefix}/ontology-engine/api-fn-arn`,
    "/namespaces/{namespaceId}/proposals/{proposalId}/studio/graph": `/${prefix}/ontology-engine/api-fn-arn`,
    "/namespaces/{namespaceId}/proposals/{proposalId}/studio/term": `/${prefix}/ontology-engine/api-fn-arn`,
    "/namespaces/{namespaceId}/proposals/{proposalId}/studio/terms": `/${prefix}/ontology-engine/api-fn-arn`,
    "/namespaces/{namespaceId}/proposals/{proposalId}/studio/changes": `/${prefix}/ontology-engine/api-fn-arn`,
    "/namespaces/{namespaceId}/proposals/{proposalId}/studio/undo": `/${prefix}/ontology-engine/api-fn-arn`,
    "/namespaces/{namespaceId}/proposals/{proposalId}/studio/redo": `/${prefix}/ontology-engine/api-fn-arn`,
    "/namespaces/{namespaceId}/proposals/{proposalId}/studio/history": `/${prefix}/ontology-engine/api-fn-arn`,
    "/namespaces/{namespaceId}/proposals/{proposalId}/studio/rebase": `/${prefix}/ontology-engine/api-fn-arn`,
    "/namespaces/{namespaceId}/proposals/{proposalId}/studio/accept-preview": `/${prefix}/ontology-engine/api-fn-arn`,
    // Ontology designer: the assistant chat and its change sets
    "/namespaces/{namespaceId}/proposals/{proposalId}/studio/messages": `/${prefix}/ontology-engine/api-fn-arn`,
    "/namespaces/{namespaceId}/proposals/{proposalId}/studio/events": `/${prefix}/ontology-engine/api-fn-arn`,
    "/namespaces/{namespaceId}/proposals/{proposalId}/studio/changesets": `/${prefix}/ontology-engine/api-fn-arn`,
    "/namespaces/{namespaceId}/proposals/{proposalId}/studio/changesets/{changeSetId}/preview": `/${prefix}/ontology-engine/api-fn-arn`,
    "/namespaces/{namespaceId}/proposals/{proposalId}/studio/changesets/{changeSetId}/apply": `/${prefix}/ontology-engine/api-fn-arn`,
    "/namespaces/{namespaceId}/proposals/{proposalId}/studio/changesets/{changeSetId}/discard": `/${prefix}/ontology-engine/api-fn-arn`,
    // Ontology designer checks, the query console and competency questions
    "/namespaces/{namespaceId}/proposals/{proposalId}/studio/checks": `/${prefix}/ontology-engine/api-fn-arn`,
    "/namespaces/{namespaceId}/proposals/{proposalId}/studio/queries": `/${prefix}/ontology-engine/api-fn-arn`,
    "/namespaces/{namespaceId}/proposals/{proposalId}/studio/questions/{questionId}/check": `/${prefix}/ontology-engine/api-fn-arn`,
    "/namespaces/{namespaceId}/proposals/{proposalId}/studio/question-suggestions": `/${prefix}/ontology-engine/api-fn-arn`,
    "/namespaces/{namespaceId}/studio/questions": `/${prefix}/ontology-engine/api-fn-arn`,
    "/namespaces/{namespaceId}/studio/questions/{questionId}": `/${prefix}/ontology-engine/api-fn-arn`,
    // Ontology versions and their deployments
    "/namespaces/{namespaceId}/ontology/versions": `/${prefix}/ontology-engine/api-fn-arn`,
    "/namespaces/{namespaceId}/ontology/versions/{version}": `/${prefix}/ontology-engine/api-fn-arn`,
    "/namespaces/{namespaceId}/ontology/versions/{version}/deploy": `/${prefix}/ontology-engine/api-fn-arn`,
    "/namespaces/{namespaceId}/ontology/deployments/{deploymentId}": `/${prefix}/ontology-engine/api-fn-arn`,
    // ── System health ──────────────────────────────────────────────
    "/system-health": `/${prefix}/ontology-engine/api-fn-arn`,
    // ── Data Layer (Serve) — runtime query/retrieval ───────────────
    "/namespaces/{namespaceId}/query": `/${prefix}/data-layer/api-fn-arn`,
    "/namespaces/{namespaceId}/translate": `/${prefix}/data-layer/api-fn-arn`,
    "/namespaces/{namespaceId}/kb/search": `/${prefix}/data-layer/api-fn-arn`,
    "/namespaces/{namespaceId}/graph/traverse": `/${prefix}/data-layer/api-fn-arn`,
    // DescribeSchema — data-layer proxies to the ontology-engine api-fn.
    "/namespaces/{namespaceId}/schema": `/${prefix}/data-layer/api-fn-arn`,
    // RunSparqlQuery: the Ontology designer query console over the VKG.
    "/namespaces/{namespaceId}/sparql": `/${prefix}/data-layer/api-fn-arn`,
  };
  if (opts.playground === false) {
    for (const p of DATA_LAYER_PATHS) delete handlers[p];
  }
  return handlers;
}
