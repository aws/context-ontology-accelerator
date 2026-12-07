// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

/** Ossie 0.2 and COA-native interchange, one file per type (S3).
 *
 *  A namespace's SQL definitions travel as an Apache Ossie 0.2 document and its
 *  graph (SPARQL) definitions as a COA-native document; a mixed namespace needs
 *  both. The server's codecs validate both formats; the console only routes a
 *  file to the right import by its format marker. */

import { useMutation, useQueryClient } from "@tanstack/react-query";
import type {
  ExportMetricsOutput,
  ImportMetricsInput,
  ImportMetricsOutput,
  ListMetricsOutput,
  MetricDocumentFormat,
} from "@coa/control-plane-client";
import {
  ApiError,
  type ApiLoss,
  lossesOf,
  useApiClient,
} from "@components/ApiClientProvider";
import {
  METRIC_UPLOAD_MAX_BYTES,
  METRIC_UPLOAD_SIZE_ERROR,
  uploadMetricFile,
} from "./metric-upload";
import { isRecord } from "@utils/type-guards";
import { inlineExportContent } from "./use-graph-definitions";

export type InterchangeFormat =
  | Extract<MetricDocumentFormat, "ossie" | "coa-native" | "osi">
  | "unknown";

export interface InterchangeFile {
  name: string;
  content: string;
}

export interface InterchangeImportInput extends Pick<
  ImportMetricsInput,
  "dataSourceId" | "acceptLosses"
> {
  file: File;
}

export interface InterchangeImportResult {
  format: "ossie" | "coa-native";
  imported: number;
  /** How many of the file's items were not stored (the report's losses). */
  lost: number;
  /** The report's losses, well-formed ones only: the console names each (never silent). */
  losses: ApiLoss[];
  /** Advisory findings returned by the import; absent when nothing. */
  warnings?: ApiLoss[];
}

/** A record the export could not put in either file; also each loss an export reply reports. */
export interface NotExported {
  object: string;
  reason: string;
}

export interface InterchangeExport {
  files: InterchangeFile[];
  notExported: NotExported[];
  /** How many objects the caller's grant hides from the export; null when the server could not say. */
  withheld?: number | null;
}

/** Loss reasons for an object the Ossie file still carries, in its COA extension or as written for it. */
const HELD_IN_THE_OSSIE_FILE = new Set([
  "dialect_not_exact",
  "extension_only",
  "filtered_metric",
  "synthesized_dataset",
]);

/** Named metrics the delivered Ossie document carries directly or in its supported COA model extension. */
function ossieMetricNames(content: string): Set<string> {
  const names = new Set<string>();
  const doc = parsedObject(content);
  if (!doc) return names;
  const collect = (metrics: unknown) => {
    if (!Array.isArray(metrics)) return;
    for (const metric of metrics) {
      if (
        isRecord(metric) &&
        typeof metric.name === "string" &&
        metric.name.trim()
      )
        names.add(metric.name);
    }
  };
  collect(doc.metrics);
  if (Array.isArray(doc.custom_extensions)) {
    for (const extension of doc.custom_extensions) {
      if (
        !isRecord(extension) ||
        extension.vendor_name !== "COA" ||
        typeof extension.data !== "string"
      )
        continue;
      const model = parsedObject(extension.data);
      if (model?.formatVersion === 1) collect(model.metrics);
    }
  }
  return names;
}

/** Whether a delivered file holds what ``loss`` names: every other loss, of either report, is not exported. */
function heldInAFile(
  loss: NotExported,
  ossie: boolean,
  native: boolean,
  carriedMetrics: Set<string>,
): boolean {
  if (loss.reason === "graph_source") return native;
  if (loss.reason === "sql_object") return ossie;
  if (loss.reason === "legacy_metric" && loss.object.startsWith("metric:"))
    return carriedMetrics.has(loss.object.slice("metric:".length));
  return ossie && HELD_IN_THE_OSSIE_FILE.has(loss.reason);
}

/** The objects neither delivered file holds, each named once (its first loss), in the order the reports give them. */
function notExportedOf(
  replies: ExportMetricsOutput[],
  ossieContent: string | null,
  native: boolean,
  listed: NotExported[] = [],
): NotExported[] {
  const ossie = ossieContent !== null;
  const carriedMetrics =
    ossieContent === null ? new Set<string>() : ossieMetricNames(ossieContent);
  const seen = new Set<string>();
  const out: NotExported[] = [];
  for (const loss of [
    ...replies.flatMap((reply) => reply.losses ?? []),
    ...listed,
  ]) {
    if (typeof loss.object !== "string" || typeof loss.reason !== "string")
      continue;
    const item = { object: loss.object, reason: loss.reason };
    if (
      heldInAFile(item, ossie, native, carriedMetrics) ||
      seen.has(item.object)
    )
      continue;
    seen.add(item.object);
    out.push(item);
  }
  return out;
}

/** The replies' withheld count: null when any could not say, absent when none reports one. */
function withheldOf(replies: ExportMetricsOutput[]): number | null | undefined {
  if (
    replies.some((reply) =>
      reply.losses?.some((loss) => loss.reason === "unavailable"),
    )
  )
    return null;
  const counts = replies.map((reply) => reply.withheld);
  const known = counts.filter(
    (count): count is number => typeof count === "number",
  );
  return known.length ? Math.max(...known) : undefined;
}

/** A COA-native file's own loss row (a record its export could not read, by kind and key) as a loss the console
 *  names (``kind:key``); undefined for a row of another shape. */
function nativeLoss(row: unknown): ApiLoss | undefined {
  if (
    !isRecord(row) ||
    typeof row.kind !== "string" ||
    typeof row.key !== "string"
  )
    return undefined;
  const code = typeof row.code === "string" ? row.code : "unreadable_record";
  return {
    object: `${row.kind}:${row.key}`,
    path: row.kind,
    reason: code,
    message: `the file's own export could not read this record (${code})`,
  };
}

/** A loss row of neither known shape: still listed, so the list names as many items as the count. */
const UNRECOGNISED_LOSS: ApiLoss = {
  object: "unrecognised_loss",
  path: "",
  reason: "unrecognised_loss",
  message:
    "the import reported an item it did not store, in a form the console cannot read",
};

/** Each loss row of an import report as a loss the console names, one per row. */
function reportedLosses(rows: unknown[]): ApiLoss[] {
  return rows.map(
    (row) =>
      lossesOf({ losses: [row] })[0] ?? nativeLoss(row) ?? UNRECOGNISED_LOSS,
  );
}

/** The marker of a COA-native file (its ``format``) and of an Ossie 0.2 file (its ``version``). */
export const COA_NATIVE_FORMAT = "coa-native-governed-model";
/** Any version the server imports: ``0.2.<n>`` with an optional pre-release, dev or post suffix, PEP 440
 *  (`0.2.0.dev0`, `0.2.3rc1`) or semver (`0.2.0-rc.1`), as `coa_metrics.ossie` reads it. */
const OSSIE_0_2 = String.raw`0\.2\.(?:0|[1-9][0-9]*)(?:-[0-9A-Za-z][0-9A-Za-z.-]*|\.?[A-Za-z][0-9A-Za-z.]*)?`;
const OSSIE_0_2_VERSION = new RegExp(`^${OSSIE_0_2}$`);

export const isOssieVersion = (version: unknown): boolean =>
  typeof version === "string" && OSSIE_0_2_VERSION.test(version);

const escaped = (text: string) => text.replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
/** A YAML top-level ``key: value`` line, the value (a pattern) bare or quoted. */
const yamlLine = (key: string, pattern: string) =>
  new RegExp(`^${key}:\\s*["']?${pattern}["']?\\s*$`, "m");

const YAML_OSSIE_VERSION = yamlLine("version", OSSIE_0_2);
const YAML_OSI_VERSION = /^osi_spec_version:/m;
/** A semver version, as Ossie's own are (`0.2.0.dev0`, `0.2.0`), never a dbt or Cube file's `version: 2`. */
const SEMVER = /^\d+\.\d+\.\d+/;
const YAML_SEMVER_VERSION = /^version:[ \t]*["']?\d+\.\d+\.\d+/m;
const YAML_DATASETS = /^datasets:/m;
const YAML_COA_NATIVE = yamlLine("format", escaped(COA_NATIVE_FORMAT));

function parsedObject(text: string): Record<string, unknown> | null {
  if (!text.trimStart().startsWith("{")) return null;
  try {
    const value: unknown = JSON.parse(text);
    return isRecord(value) ? value : null;
  } catch {
    return null;
  }
}

/** Which format a file declares, from its marker only. A file of another Ossie version (a semver `version` and
 *  Ossie's `datasets`) is still read as Ossie, so the import sends it and the server's unsupported_version refusal
 *  names the version it reads. */
export function interchangeFormat(text: string): InterchangeFormat {
  const doc = parsedObject(text);
  if (doc) {
    if (doc.format === COA_NATIVE_FORMAT) return "coa-native";
    if (isOssieVersion(doc.version)) return "ossie";
    if ("osi_spec_version" in doc) return "osi";
    if (
      typeof doc.version === "string" &&
      SEMVER.test(doc.version) &&
      "datasets" in doc
    )
      return "ossie";
    return "unknown";
  }
  if (YAML_COA_NATIVE.test(text)) return "coa-native";
  if (YAML_OSSIE_VERSION.test(text)) return "ossie";
  if (YAML_OSI_VERSION.test(text)) return "osi";
  if (YAML_SEMVER_VERSION.test(text) && YAML_DATASETS.test(text))
    return "ossie";
  return "unknown";
}

function hasGraphDefinitions(content: string): boolean {
  const documents = parsedObject(content)?.documents;
  return Array.isArray(documents) && documents.length > 0;
}

/** Every raw SQL metric the legacy metric store lists, all pages (`view=metrics`: the `metrics` member alone). */
async function listedMetricNames(
  client: ReturnType<typeof useApiClient>,
  namespaceId: string,
): Promise<string[]> {
  const names: string[] = [];
  let nextToken: string | undefined;
  do {
    const params = new URLSearchParams({ maxResults: "100", view: "metrics" });
    if (nextToken) params.set("nextToken", nextToken);
    const page = await client.get<ListMetricsOutput>(
      `/namespaces/${namespaceId}/metrics?${params.toString()}`,
    );
    for (const metric of page.metrics ?? [])
      if (metric.name !== undefined) names.push(metric.name);
    nextToken = page.nextToken;
  } while (nextToken);
  return names;
}

/** The namespace's Ossie export, or null for a graph-only namespace, which has no SQL definitions to export. */
async function ossieExport(
  client: ReturnType<typeof useApiClient>,
  namespaceId: string,
): Promise<ExportMetricsOutput | null> {
  try {
    return await client.get<ExportMetricsOutput>(
      `/namespaces/${namespaceId}/export-metrics?documentFormat=ossie`,
    );
  } catch (err) {
    if (err instanceof ApiError && err.code === "graph_only_namespace")
      return null;
    throw err;
  }
}

/** Export the namespace as one file per type; a side with nothing to hold is left out, and what neither file
 *  holds is named. A graph-only namespace has no governed SQL metric, so every metric ListMetrics lists there
 *  is a legacy-store metric the refused Ossie export would have reported. */
export function useExportOssie(namespaceId: string) {
  const client = useApiClient();

  return useMutation<InterchangeExport, Error, void>({
    mutationFn: async () => {
      const [sql, graph] = await Promise.all([
        ossieExport(client, namespaceId),
        client.get<ExportMetricsOutput>(
          `/namespaces/${namespaceId}/export-metrics?documentFormat=coa-native`,
        ),
      ]);
      const files: InterchangeFile[] = [];
      if (sql)
        files.push({
          name: `${namespaceId}.ossie.json`,
          content: inlineExportContent(sql),
        });
      const nativeContent = inlineExportContent(graph);
      const nativeDelivered = hasGraphDefinitions(nativeContent);
      if (nativeDelivered)
        files.push({
          name: `${namespaceId}.coa-native.json`,
          content: nativeContent,
        });
      const replies = sql ? [sql, graph] : [graph];
      const listed: NotExported[] = sql
        ? []
        : (await listedMetricNames(client, namespaceId)).map((name) => ({
            object: `metric:${name}`,
            reason: "legacy_metric",
          }));
      const notExported = notExportedOf(
        replies,
        sql ? inlineExportContent(sql) : null,
        nativeDelivered,
        listed,
      );
      const withheld = withheldOf(replies);
      return {
        files,
        notExported,
        ...(withheld === undefined ? {} : { withheld }),
      };
    },
  });
}

/** Import an Ossie 0.2 or COA-native file: upload it, then import it by its s3Key. */
export function useImportInterchangeFile(namespaceId: string) {
  const client = useApiClient();
  const queryClient = useQueryClient();

  return useMutation<InterchangeImportResult, Error, InterchangeImportInput>({
    mutationFn: async ({ file, dataSourceId, acceptLosses }) => {
      if (file.size > METRIC_UPLOAD_MAX_BYTES)
        throw new Error(METRIC_UPLOAD_SIZE_ERROR);
      const format = interchangeFormat(await file.text());
      if (format === "osi")
        throw new Error(
          "This is an OSI 1.0 file: the OSI 1.0 import reads it.",
        );
      if (format === "unknown")
        throw new Error(
          "The file is neither an Ossie 0.2 nor a COA-native document.",
        );
      const s3Key = await uploadMetricFile(client, namespaceId, file);
      const controls: Pick<
        ImportMetricsInput,
        "documentFormat" | "s3Key" | "dataSourceId" | "acceptLosses"
      > = {
        documentFormat: format,
        s3Key,
        ...(format === "ossie" && dataSourceId ? { dataSourceId } : {}),
        ...(format === "ossie" && acceptLosses ? { acceptLosses: true } : {}),
      };
      const response = await client.post<ImportMetricsOutput>(
        `/namespaces/${namespaceId}/import-metrics`,
        controls,
      );
      const report =
        format === "ossie"
          ? response.result?.ossie
          : response.result?.coaNative;
      if (!report || report.imported === undefined)
        throw new Error("the metric service refused this metric");
      const listed =
        response.result?.ossie?.losses ??
        response.result?.coaNative?.loss ??
        [];
      const warnings = lossesOf({
        losses: response.result?.coaNative?.warnings ?? [],
      });
      return {
        format,
        imported: report.imported,
        lost: listed.length,
        losses: reportedLosses(listed),
        ...(warnings.length ? { warnings } : {}),
      };
    },
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: ["metrics", namespaceId] });
      queryClient.invalidateQueries({
        queryKey: ["evaluate-catalog", namespaceId],
      });
    },
  });
}
