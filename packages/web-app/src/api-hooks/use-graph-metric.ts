// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

import { useMutation, useQueryClient } from "@tanstack/react-query";
import type {
  ImportMetricsInput,
  ImportMetricsOutput,
  MetricImportValidationReport,
} from "@coa/control-plane-client";
import { useApiClient } from "@components/ApiClientProvider";
import type { GovernedModelBody } from "../pages/graph-metric-documents";
import {
  GraphMetricRefusal,
  MeasuredSaveIncomplete,
} from "../pages/graph-metric-errors";
import { coaNativeExportKey } from "./use-graph-definitions";

function importControls(
  dryRun = false,
): Pick<ImportMetricsInput, "documentFormat" | "dryRun"> {
  return {
    documentFormat: "governed-documents",
    ...(dryRun ? { dryRun: true } : {}),
  };
}

/** ImportMetrics dryRun of one governed body: the verdict, without writing anything. */
function useValidateGoverned(namespaceId: string) {
  const client = useApiClient();
  return async (body: GovernedModelBody) => {
    const response = await client.post<ImportMetricsOutput>(
      `/namespaces/${namespaceId}/import-metrics`,
      { ...body, ...importControls(true) },
    );
    const check = response.result?.validation;
    if (!check || typeof check.valid !== "boolean")
      throw refusal({ valid: false });
    return check;
  };
}

const refusal = (check: MetricImportValidationReport) =>
  new GraphMetricRefusal(
    check.code ?? "refused",
    check.message ?? "the metric service refused this metric",
  );

/** Validate, then commit the same governed body through ImportMetrics. */
function useImportGoverned(namespaceId: string) {
  const client = useApiClient();
  const validate = useValidateGoverned(namespaceId);
  return async (body: GovernedModelBody): Promise<number> => {
    const check = await validate(body);
    if (!check.valid) throw refusal(check);
    const response = await client.post<ImportMetricsOutput>(
      `/namespaces/${namespaceId}/import-metrics`,
      { ...body, ...importControls() },
    );
    const report = response.result?.governedDocuments;
    if (!report || report.imported === undefined)
      throw refusal({ valid: false });
    return report.imported;
  };
}

/** Read the graph definitions again: the Evaluate catalog, the COA-native export and the definition texts. */
function useRefreshGraphDefinitions(namespaceId: string) {
  const queryClient = useQueryClient();
  return () => {
    queryClient.invalidateQueries({
      queryKey: ["evaluate-catalog", namespaceId],
    });
    queryClient.invalidateQueries({
      queryKey: coaNativeExportKey(namespaceId),
    });
    queryClient.invalidateQueries({ queryKey: ["definition-text"] });
  };
}

export function useCreateGraphMetric(namespaceId: string) {
  const importGoverned = useImportGoverned(namespaceId);
  const refresh = useRefreshGraphDefinitions(namespaceId);
  return useMutation<{ imported: number }, Error, GovernedModelBody>({
    mutationFn: async (body) => ({ imported: await importGoverned(body) }),
    onSuccess: refresh,
  });
}

/** Save a measured graph metric: each request validated and imported in turn (measuredMetricRequests). When a
 *  member dataset gains its field first, the creating request is checked before anything is written: a taken name,
 *  one hidden from the caller too, refuses the save then, and only the field that first request adds
 *  (unknown_reference) may be missing. A refusal after a request was imported is a MeasuredSaveIncomplete, so the
 *  form can say what was saved. The definitions are read again whatever the outcome, so a retry starts from what
 *  is stored. */
export function useSaveMeasuredMetric(namespaceId: string) {
  const validate = useValidateGoverned(namespaceId);
  const importGoverned = useImportGoverned(namespaceId);
  const refresh = useRefreshGraphDefinitions(namespaceId);
  return useMutation<void, Error, GovernedModelBody[]>({
    mutationFn: async (requests) => {
      if (requests.length > 1) {
        const check = await validate(requests[requests.length - 1]);
        if (!check.valid && check.code !== "unknown_reference")
          throw refusal(check);
      }
      for (const [saved, request] of requests.entries()) {
        try {
          await importGoverned(request);
        } catch (err) {
          throw saved > 0 && err instanceof Error
            ? new MeasuredSaveIncomplete(saved, err)
            : err;
        }
      }
    },
    onSettled: refresh,
  });
}

/** The two governed objects the console deletes: a segment (a graph metric) by id, and a governed metric. */
export type GovernedObjectKind = "segment" | "metric";

/** Each kind's collection and query: a metric is deleted under `view=models`, which deletes a metric of any kind
 *  (`view=metrics` deletes raw SQL metrics only). */
const DELETE_PATHS: Record<GovernedObjectKind, [string, string]> = {
  segment: ["segments", ""],
  metric: ["metrics", "?view=models"],
};

/** Delete one governed segment by id (DeleteSegment) or one metric by name (DeleteMetric, the one delete for every
 *  metric). The catalog is read again whatever the answer, so a 404 (deleted elsewhere) also drops the row. */
export function useDeleteGovernedObject(
  namespaceId: string,
  kind: GovernedObjectKind,
) {
  const client = useApiClient();
  const queryClient = useQueryClient();
  return useMutation<void, Error, string>({
    mutationFn: (key) => {
      const [collection, query] = DELETE_PATHS[kind];
      return client.del<void>(
        `/namespaces/${namespaceId}/${collection}/${encodeURIComponent(key)}${query}`,
      );
    },
    onSettled: () => {
      queryClient.invalidateQueries({
        queryKey: ["evaluate-catalog", namespaceId],
      });
      queryClient.invalidateQueries({
        queryKey: coaNativeExportKey(namespaceId),
      });
      queryClient.invalidateQueries({ queryKey: ["definition-text"] });
    },
  });
}
