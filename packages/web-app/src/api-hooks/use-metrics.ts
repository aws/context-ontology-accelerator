// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

import React from "react";
import {
  useQuery,
  useInfiniteQuery,
  useMutation,
  useQueryClient,
} from "@tanstack/react-query";
import { uploadMetricFile } from "./metric-upload";
import { useApiClient } from "@components/ApiClientProvider";
import type {
  MetricDefinition as _MetricDefinition,
  MetricDialect as _MetricDialect,
  MetricAiContext as _MetricAiContext,
  FragmentSpec as _FragmentSpec,
  Metric as _Metric,
  MetricSqlBody as _MetricSqlBody,
  MetricSparqlBody as _MetricSparqlBody,
  MetricFragmentBody as _MetricFragmentBody,
  MetricAggregateBody as _MetricAggregateBody,
  MetricAggregateMeasure as _MetricAggregateMeasure,
  AggregateFilter as _AggregateFilter,
  CreateMetricInput as _CreateMetricInput,
} from "@coa/control-plane-client";

// The generator marks @required output fields as T | undefined, so they are
// narrowed here.

export type MetricDialect = Required<_MetricDialect>;
export type MetricAiContext = _MetricAiContext;
export type FragmentSpec = _FragmentSpec;

export interface MetricDefinition extends Required<
  Pick<
    _MetricDefinition,
    "name" | "description" | "expression" | "dataSourceId" | "sourceTable"
  >
> {
  /** Display-only label; absent when the metric has none. */
  label?: string;
  defaultTimeGrain?: string;
  unit?: string;
  returnType?: string;
  aiContext?: MetricAiContext;
  ontologyConcepts?: string[];
  definedBy?: string;
  effectiveFrom?: string;
}

/** `T` with the members `K` present: the generator types every member as possibly `undefined`. */
type Present<T, K extends keyof T> = Omit<T, K> & {
  [P in K]-?: NonNullable<T[P]>;
};

interface MetricSqlBody extends Omit<
  Present<_MetricSqlBody, "dataSourceId">,
  "expression"
> {
  expression?: { dialects: MetricDialect[] };
}
interface MetricAggregateBody extends Omit<
  _MetricAggregateBody,
  "measure" | "filters"
> {
  measure: Present<_MetricAggregateMeasure, "agg">;
  filters?: Present<_AggregateFilter, "segment">[];
}

/** A metric of any kind as `?view=models` reads it: the Smithy `Metric`. Exactly one body member is set; schema the
 *  caller may not see is withheld inside it. */
export interface Metric extends Omit<
  Present<_Metric, "metricId" | "name" | "kind" | "revision">,
  "sql" | "sparql" | "fragment" | "aggregate"
> {
  sql?: MetricSqlBody;
  sparql?: Present<_MetricSparqlBody, "dataSourceId">;
  fragment?: Present<_MetricFragmentBody, "dataSourceId">;
  aggregate?: MetricAggregateBody;
}

/** A metric as the metric pages show it: main's members, plus the body of a fragment metric. */
export interface MetricRecord extends MetricDefinition {
  /** Present on fragment (parameterized) metrics, which carry no SQL of their own. */
  fragment?: FragmentSpec;
}

/** The metric pages' record of a raw SQL or fragment metric; null for the governed kinds, listed with the governed
 *  model. A withheld body reads as main's withheld shape: no dialects and an empty source table. */
export function metricRecord(model: Metric): MetricRecord | null {
  const body = model.sql ?? model.fragment;
  if (!body) return null;
  return {
    name: model.name,
    label: model.label,
    description: model.description ?? "",
    expression: model.sql?.expression ?? { dialects: [] },
    dataSourceId: body.dataSourceId,
    sourceTable: body.sourceTable ?? "",
    defaultTimeGrain: model.defaultTimeGrain,
    unit: model.unit,
    returnType: model.returnType,
    aiContext: model.aiContext,
    ontologyConcepts: model.ontologyConcepts,
    definedBy: model.definedBy,
    effectiveFrom: model.effectiveFrom,
    fragment: model.fragment?.spec,
  };
}

/** Input for create/update — excludes namespaceId (passed via URL). */
export type CreateMetricInput = Omit<_CreateMetricInput, "namespaceId">;

export interface CreateMetricOutput {
  metric: MetricRecord;
  warnings?: Array<{ field: string; message: string; severity: string }>;
}

/** What CreateMetric and UpdateMetric answer: a raw SQL metric in main's shape (`metric`), another kind (a fragment
 *  metric) as `view=models` reads it (`model`). */
interface WriteMetricAnswer {
  metric?: MetricRecord;
  model?: Metric;
  warnings?: CreateMetricOutput["warnings"];
}

/** A write's answer as the metric pages read it: a `model` answer becomes the metric's record. */
function written(answer: WriteMetricAnswer): CreateMetricOutput {
  if (!answer.model) {
    const metric = answer.metric;
    if (!metric) throw new Error("Metric write answer carried no metric");
    return answer.warnings ? { metric, warnings: answer.warnings } : { metric };
  }
  const metric = metricRecord(answer.model);
  if (!metric)
    throw new Error(`Metric ${answer.model.name} is a governed metric`);
  return answer.warnings ? { metric, warnings: answer.warnings } : { metric };
}

export interface ListMetricsOutput {
  metrics: MetricRecord[];
  nextToken?: string;
}

export interface ImportOsiOutput {
  datasetsResolved: number;
  metricsCreated: number;
  metricsUpdated: number;
  warnings?: string[];
  jobId?: string;
  status?: "COMPLETED" | "IN_PROGRESS" | "FAILED";
}

export interface ImportJobOutput {
  jobId: string;
  status: "IN_PROGRESS" | "COMPLETED" | "FAILED";
  metricsTotal: number;
  metricsProcessed: number;
  metricsCreated: number;
  metricsUpdated: number;
  errors?: string[];
  warnings?: string[];
}

export interface ExportOsiOutput {
  content: string;
}

/** A 400 for a nextToken: one the other metric API version issued, across an upgrade or a rollback. */
function isRefusedToken(error: unknown): boolean {
  return (error as { status?: unknown } | null)?.status === 400;
}

export function useListMetrics(namespaceId: string, maxResults = 50) {
  const client = useApiClient();
  const queryClient = useQueryClient();

  return useInfiniteQuery<ListMetricsOutput, Error>({
    queryKey: ["metrics", namespaceId],
    queryFn: async ({ pageParam }) => {
      const params = new URLSearchParams();
      params.set("maxResults", String(maxResults));
      params.set("view", "models");
      if (pageParam) params.set("nextToken", pageParam as string);
      let page: {
        models?: Metric[];
        metrics?: MetricRecord[];
        nextToken?: string;
      };
      try {
        page = await client.get(
          `/namespaces/${namespaceId}/metrics?${params.toString()}`,
        );
      } catch (error) {
        if (!pageParam || !isRefusedToken(error)) throw error;
        // The API changed version between two pages, so its token is refused: list again from the first page.
        void queryClient.resetQueries({ queryKey: ["metrics", namespaceId] });
        return { metrics: [] };
      }
      // A v0.3.11 metric API (mid-upgrade or after a rollback) ignores `view` and answers `metrics` alone.
      const metrics = page.models
        ? page.models.flatMap((m) => metricRecord(m) ?? [])
        : (page.metrics ?? []);
      return page.nextToken
        ? { metrics, nextToken: page.nextToken }
        : { metrics };
    },
    getNextPageParam: (lastPage) => lastPage.nextToken,
    initialPageParam: undefined as string | undefined,
    enabled: !!namespaceId,
  });
}

export function useGetMetric(namespaceId: string, name: string) {
  const client = useApiClient();

  return useQuery<{ metric: MetricRecord }, Error>({
    queryKey: ["metrics", namespaceId, name],
    queryFn: async () => {
      const answer = await client.get<{
        model?: Metric;
        metric?: MetricRecord;
      }>(`/namespaces/${namespaceId}/metrics/${name}?view=models`);
      // A v0.3.11 metric API ignores `view` and answers `metric` alone.
      const metric = answer.model ? metricRecord(answer.model) : answer.metric;
      if (!metric) throw new Error(`Metric ${name} is a governed metric`);
      return { metric };
    },
    enabled: !!namespaceId && !!name,
  });
}

export function useCreateMetric(namespaceId: string) {
  const client = useApiClient();
  const queryClient = useQueryClient();

  return useMutation<CreateMetricOutput, Error, CreateMetricInput>({
    mutationFn: async (input) =>
      written(
        await client.post<WriteMetricAnswer>(
          `/namespaces/${namespaceId}/metrics`,
          input,
        ),
      ),
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: ["metrics", namespaceId] });
    },
  });
}

export function useUpdateMetric(namespaceId: string, name: string) {
  const client = useApiClient();
  const queryClient = useQueryClient();

  return useMutation<CreateMetricOutput, Error, CreateMetricInput>({
    mutationFn: async (input) =>
      written(
        await client.put<WriteMetricAnswer>(
          `/namespaces/${namespaceId}/metrics/${name}`,
          input,
        ),
      ),
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: ["metrics", namespaceId] });
      queryClient.invalidateQueries({
        queryKey: ["metrics", namespaceId, name],
      });
      // The metric page's Definition (JSON/YAML) text is the export route's, read again after a save.
      queryClient.invalidateQueries({ queryKey: ["definition-text"] });
    },
  });
}

export function useDeleteMetric(namespaceId: string) {
  const client = useApiClient();
  const queryClient = useQueryClient();

  return useMutation<void, Error, string>({
    // view=models: the metric pages read every kind through it (no view deletes every kind too; view=metrics only raw SQL).
    mutationFn: (metricName: string) =>
      client.del<void>(
        `/namespaces/${namespaceId}/metrics/${metricName}?view=models`,
      ),
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: ["metrics", namespaceId] });
    },
  });
}

export interface BulkDeleteOutput {
  deleted: number;
  notFound?: string[];
}

/**
 * Most names one BulkDeleteMetrics request may carry: the `@length(max: 2000)`
 * on `BulkDeleteMetrics.names` in metric-service.smithy (enforced server-side as
 * `BULK_DELETE_NAMES_MAX_ITEMS` in the metric-service contract). Larger name
 * lists are sent as consecutive requests of at most this many names.
 */
export const BULK_DELETE_NAMES_MAX_ITEMS = 2000;

export interface BulkDeleteInput {
  names?: string[];
  filter?: {
    dataSourceId?: string;
    sourceTable?: string;
    namePrefix?: string;
  };
}

/**
 * Deletes `input.names` in requests of at most {@link BULK_DELETE_NAMES_MAX_ITEMS}
 * names, sent one after another, and sums the results. A failing request stops
 * the run; its error says how many metrics earlier requests already deleted.
 */
export async function bulkDeleteInBatches(
  input: BulkDeleteInput,
  post: (body: BulkDeleteInput) => Promise<BulkDeleteOutput>,
): Promise<BulkDeleteOutput> {
  const names = input.names;
  if (!names || names.length <= BULK_DELETE_NAMES_MAX_ITEMS) {
    return post(input);
  }
  let deleted = 0;
  const notFound: string[] = [];
  for (let i = 0; i < names.length; i += BULK_DELETE_NAMES_MAX_ITEMS) {
    const batch = names.slice(i, i + BULK_DELETE_NAMES_MAX_ITEMS);
    let result: BulkDeleteOutput;
    try {
      result = await post({ ...input, names: batch });
    } catch (err) {
      if (deleted === 0) throw err;
      const reason = err instanceof Error ? err.message : String(err);
      throw new Error(
        `${reason} (${deleted} metrics were already deleted; the remaining ${names.length - i} were not confirmed deleted)`,
        { cause: err },
      );
    }
    deleted += result.deleted;
    notFound.push(...(result.notFound ?? []));
  }
  return notFound.length ? { deleted, notFound } : { deleted };
}

export function useBulkDeleteMetrics(namespaceId: string) {
  const client = useApiClient();
  const queryClient = useQueryClient();

  return useMutation<BulkDeleteOutput, Error, BulkDeleteInput>({
    mutationFn: (input) =>
      bulkDeleteInBatches(input, (body) =>
        client.post<BulkDeleteOutput>(
          `/namespaces/${namespaceId}/bulk-delete-metrics?view=models`,
          body,
        ),
      ),
    // Settled, not success: a batched delete that fails part-way has still
    // removed the metrics in its earlier batches.
    onSettled: () => {
      queryClient.invalidateQueries({ queryKey: ["metrics", namespaceId] });
    },
  });
}

export function useImportOsi(namespaceId: string) {
  const client = useApiClient();
  const queryClient = useQueryClient();

  return useMutation<ImportOsiOutput, Error, string>({
    mutationFn: async (content: string) => {
      if (new Blob([content]).size > 5 * 1024 * 1024)
        throw new Error("Inline OSI content exceeds the 5 MiB limit.");
      return client.post<ImportOsiOutput>(
        `/namespaces/${namespaceId}/import-osi`,
        { content },
      );
    },
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: ["metrics", namespaceId] });
    },
  });
}

/** Import an OSI file through the pre-signed S3 upload flow.
 *
 *  Never an inline `{content}` POST: the API Gateway WAF rule
 *  `SizeRestrictions_BODY` rejects bodies over 8 KB. The browser PUT to S3
 *  needs the OSI bucket's CORS and the SPA's CSP `connect-src` to allow it
 *  (see `public-ui-construct.ts`). */
export function useImportOsiFile(namespaceId: string) {
  const client = useApiClient();
  const queryClient = useQueryClient();

  return useMutation<ImportOsiOutput, Error, File>({
    mutationFn: async (file: File) => {
      const s3Key = await uploadMetricFile(client, namespaceId, file);
      return client.post<ImportOsiOutput>(
        `/namespaces/${namespaceId}/import-osi`,
        { s3Key },
      );
    },
    onSuccess: (result) => {
      if (result.status === "COMPLETED") {
        queryClient.invalidateQueries({ queryKey: ["metrics", namespaceId] });
      }
    },
  });
}

export { useImportOsiFile as useImportOsiViaS3 };

/** Poll an import job until it completes. */
export function useGetImportJob(namespaceId: string, jobId: string | null) {
  const client = useApiClient();
  const queryClient = useQueryClient();
  const hasInvalidated = React.useRef(false);

  React.useEffect(() => {
    hasInvalidated.current = false;
  }, [jobId]);

  return useQuery<ImportJobOutput, Error>({
    queryKey: ["importJob", namespaceId, jobId],
    queryFn: () =>
      client.get<ImportJobOutput>(
        `/namespaces/${namespaceId}/import-jobs/${jobId}`,
      ),
    enabled: !!namespaceId && !!jobId,
    refetchInterval: (query) => {
      const status = query.state.data?.status;
      if (status === "IN_PROGRESS") return 5000;
      // Job finished — invalidate metrics list once
      if (
        (status === "COMPLETED" || status === "FAILED") &&
        !hasInvalidated.current
      ) {
        hasInvalidated.current = true;
        queryClient.invalidateQueries({ queryKey: ["metrics", namespaceId] });
      }
      return false;
    },
  });
}

export interface ExportOsiInput {
  /** Optional subset of metric names to export. Omit to export every metric
   *  in the namespace (default, unchanged behavior). */
  names?: string[];
}

export function useExportOsi(namespaceId: string) {
  const client = useApiClient();

  return useMutation<ExportOsiOutput, Error, ExportOsiInput | void>({
    mutationFn: (input) => {
      const params = new URLSearchParams();
      for (const name of input?.names ?? []) {
        params.append("names", name);
      }
      const query = params.toString();
      return client.get<ExportOsiOutput>(
        `/namespaces/${namespaceId}/export-osi${query ? `?${query}` : ""}`,
      );
    },
  });
}
