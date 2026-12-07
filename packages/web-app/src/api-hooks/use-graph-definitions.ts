// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

import { useQueries, useQuery, useQueryClient } from "@tanstack/react-query";
import {
  GetOntologyOverviewCommand,
  type ExportMetricsOutput,
} from "@coa/control-plane-client";
import { ApiError, useApiClient } from "@components/ApiClientProvider";
import { useControlPlaneClient } from "@components/ControlPlaneClientProvider";
import { useListOntologies } from "./use-list-ontologies";
import { OVERVIEW_PAGE_LIMIT } from "./use-ontology-overview";
import type { GovernedDocument } from "../pages/graph-metric-documents";

/** The namespace's native ExportMetrics file, parsed into the stored graph documents. */
export interface CoaNativeExport {
  documents: GovernedDocument[];
}

export const coaNativeExportKey = (namespaceId: string) => [
  "coa-native-export",
  namespaceId,
];

/** Inline callers must receive file content; a delivery URL alone is not a file. */
export function inlineExportContent(reply: ExportMetricsOutput): string {
  if (typeof reply.content !== "string")
    throw new Error("the metric service refused this metric");
  return reply.content;
}

function useExportQuery(namespaceId: string) {
  const client = useApiClient();
  return {
    queryKey: coaNativeExportKey(namespaceId),
    queryFn: async (): Promise<CoaNativeExport> => {
      const reply = await client.get<ExportMetricsOutput>(
        `/namespaces/${namespaceId}/export-metrics?documentFormat=coa-native`,
      );
      const content = inlineExportContent(reply);
      const doc = JSON.parse(content) as { documents?: GovernedDocument[] };
      return { documents: doc.documents ?? [] };
    },
  };
}

/** A refusal (4xx) is the answer, not a failure to retry: a role without read rights sees its page at once. */
const MAX_RETRIES = 3;
const retryUnlessRefused = (failures: number, error: Error) =>
  !(error instanceof ApiError && error.status < 500) && failures < MAX_RETRIES;

export function useCoaNativeExport(namespaceId: string) {
  return useQuery<CoaNativeExport, Error>({
    ...useExportQuery(namespaceId),
    enabled: !!namespaceId,
    retry: retryUnlessRefused,
  });
}

/** Read the namespace's COA-native export afresh, whatever is cached: what a save checks names against and builds
 *  its requests from. */
export function useReadCoaNativeExport(
  namespaceId: string,
): () => Promise<CoaNativeExport> {
  const queryClient = useQueryClient();
  const query = useExportQuery(namespaceId);
  return () => queryClient.fetchQuery({ ...query, staleTime: 0 });
}

export interface VocabularyProperty {
  uri: string;
  label: string;
  domain?: string;
  range?: string;
  /** An object property relates two classes; a datatype property holds a literal. */
  kind: "object" | "datatype";
}

export interface Vocabulary {
  classes: Array<{ uri: string; label: string }>;
  properties: VocabularyProperty[];
  isLoading: boolean;
  error: Error | null;
  retry: () => Promise<void>;
}

/** The classes and properties of every ontology in the namespace, for the SPARQL builder's pickers. */
export function useOntologyVocabulary(namespaceId: string): Vocabulary {
  const client = useControlPlaneClient();
  const ontologyList = useListOntologies(namespaceId);
  const { data: ontologies, isLoading } = ontologyList;
  const overviews = useQueries({
    queries: (ontologies ?? []).map((o) => ({
      queryKey: ["ontology-overview", namespaceId, o.ontologyId],
      queryFn: () =>
        client.send(
          new GetOntologyOverviewCommand({
            namespaceId,
            ontologyId: o.ontologyId,
            limit: OVERVIEW_PAGE_LIMIT,
          }),
        ),
    })),
  });
  const classes = new Map<string, string>();
  const properties = new Map<string, VocabularyProperty>();
  for (const { data } of overviews) {
    for (const c of data?.classes ?? [])
      if (c.uri) classes.set(c.uri, c.label || c.uri);
    for (const [kind, list] of [
      ["object", data?.objectProperties],
      ["datatype", data?.datatypeProperties],
    ] as const)
      for (const p of list ?? [])
        if (p.uri)
          properties.set(p.uri, {
            uri: p.uri,
            label: p.label || p.uri,
            domain: p.domain,
            range: p.range,
            kind,
          });
  }
  return {
    classes: [...classes].map(([uri, label]) => ({ uri, label })),
    properties: [...properties.values()],
    isLoading:
      isLoading ||
      ontologyList.isFetching ||
      overviews.some((q) => q.isFetching),
    error: ontologyList.error ?? overviews.find((q) => q.error)?.error ?? null,
    retry: async () => {
      await Promise.all([
        ontologyList.refetch(),
        ...overviews
          .filter((q) => q.isError || !q.data)
          .map((q) => q.refetch()),
      ]);
    },
  };
}

/** A stored graph metric: its segment document and its entity's, as the COA-native export holds them, and the
 *  source its entity's dataset reads from. */
export interface StoredGraphMetric {
  segment: GovernedDocument;
  entity?: GovernedDocument;
  dataSourceId?: string;
}

/** The stored graph metric with this segment id (the export's key), from the export's documents. */
export function storedGraphMetric(
  documents: GovernedDocument[],
  segmentId: string,
): StoredGraphMetric | undefined {
  const segment = documents.find(
    (d) => d.kind === "segment" && d.key === segmentId,
  );
  const sparql = (segment?.document.body as { sparql?: unknown } | undefined)
    ?.sparql;
  if (!segment || !sparql) return undefined;
  const entityId = (segment.document.scope as { entityId?: string } | undefined)
    ?.entityId;
  const entity = documents.find(
    (d) => d.kind === "entity" && d.key === entityId,
  );
  const classIri = (entity?.document.identity as { class?: string } | undefined)
    ?.class;
  const dataset = documents.find(
    (d) =>
      d.kind === "dataset" &&
      (d.document.source as { graphClass?: string } | undefined)?.graphClass ===
        classIri,
  );
  const dataSourceId = (
    dataset?.document.source as { dataSourceId?: string } | undefined
  )?.dataSourceId;
  return { segment, entity, dataSourceId };
}

export function useStoredGraphMetric(namespaceId: string, segmentId: string) {
  const query = useCoaNativeExport(segmentId ? namespaceId : "");
  return {
    stored: query.data
      ? storedGraphMetric(query.data.documents, segmentId)
      : undefined,
    isLoading: query.isLoading,
    error: query.error,
    loaded: !!query.data,
  };
}

export type DefinitionFormat = "json" | "yaml";

/** One metric's definition text as its export route writes it (one serializer: the server's). A SPARQL metric is
 *  its native segment; a SQL metric is its metric-records definition. */
export function definitionTextPath(
  namespaceId: string,
  metric:
    | { kind: "segment"; segmentId: string }
    | { kind: "record"; name: string },
  format: DefinitionFormat,
): string {
  const ns = `/namespaces/${namespaceId}`;
  return metric.kind === "segment"
    ? `${ns}/export-metrics?documentFormat=coa-native&kind=segment&key=${encodeURIComponent(metric.segmentId)}&as=${format}`
    : `${ns}/export-metrics?documentFormat=metric-records&name=${encodeURIComponent(metric.name)}&as=${format}`;
}

export function useDefinitionText(path: string, enabled = true) {
  const client = useApiClient();
  return useQuery<string, Error>({
    queryKey: ["definition-text", path],
    queryFn: async () =>
      inlineExportContent(await client.get<ExportMetricsOutput>(path)),
    enabled: enabled && !!path,
  });
}
