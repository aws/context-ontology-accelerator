// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

import { useMutation, useQuery } from "@tanstack/react-query";
import { useApiClient } from "@components/ApiClientProvider";
import type { ExactNumber } from "../utils/exact-json";

// Request and response of the EvaluateMetrics operation (models/.../metric-service.smithy,
// POST /namespaces/{namespaceId}/evaluate-metrics). Hand-written until the generated client
// carries the operation; the shapes follow the Smithy model field for field.

/** A parameter value; an ExactNumber travels as a JSON number with the digits typed. */
export type EvaluateParamValue = string | number | ExactNumber;

/** `exclude` removes the segment's members; allowed only in an AND group with an included segment. */
export type EvaluateSegmentPolarity = "include" | "exclude";

export interface EvaluateSegment {
  segment: string;
  preset?: string;
  params?: Record<string, EvaluateParamValue>;
  polarity?: EvaluateSegmentPolarity;
}

export interface EvaluateGroupBy {
  field: string;
  grain?: string;
}

export interface EvaluateTimeRange {
  start?: string;
  end?: string;
}

/** How the segments combine (Smithy EvaluateSegmentLogic, case-sensitive): every one, or any one. */
export type EvaluateSegmentLogic = "AND" | "OR";

export interface EvaluateMetricsInput {
  entity: string;
  segments?: EvaluateSegment[];
  segmentLogic?: EvaluateSegmentLogic;
  metrics?: string[];
  /** `members` lists the selected members; not in the Smithy EvaluateRead yet (count only). */
  read?: "count" | "members";
  maxMembers?: number;
  groupBy?: EvaluateGroupBy[];
  timeRange?: EvaluateTimeRange;
}

/** An average arrives with its components, all exact decimal strings. */
export interface EvaluateAverage {
  avg: string;
  sum: string;
  count: number;
}

export type EvaluateValue = string | number | EvaluateAverage | null;

export interface EvaluateGroup {
  key: string | number | null;
  value: EvaluateValue;
}

/** A selected member: an identity as the API types it (an IRI or a key value), or a bare id. */
export type EvaluateMember = string | { kind: string; value: string };

/** An advisory note; unknown codes remain readable as the API adds notes. */
export interface EvaluateWarning {
  code: string;
  metric: string;
  message: string;
}

/** Why the console replaced a members listing with a count; added by the client, not the API. */
export type MemberListOmission = "row_limit" | "out_of_bounds";

export interface EvaluateMetricsOutput {
  status: "ok" | "refused";
  warnings?: EvaluateWarning[];
  code?: string;
  /** The API's explanation of a refusal, when it sends one. */
  message?: string;
  value?: EvaluateValue;
  groups?: EvaluateGroup[];
  /** The selected members of a members read. */
  members?: EvaluateMember[];
  memberListOmission?: MemberListOmission;
  overlap?: boolean;
  grain?: string;
  resolvedRange?: { start: string; end: string };
  answerExecutions: number;
  /** The compiled query; not in the Smithy output yet, returned by the local API as `query`. */
  query?: string;
}

// The catalog the panel offers, as the API's discovery route returns it: the namespace's governed
// documents (entities, segments with typed parameters and presets, metrics with the dimensions
// they allow). `member_count` is the built-in metric every entity has.

export type EvaluateParameterType =
  | "number"
  | "enum"
  | "entity"
  | "date"
  | "string";

export interface EvaluateParameter {
  name: string;
  type: EvaluateParameterType;
  minimum?: string;
  maximum?: string;
  allowedValues?: string[];
  default?: string;
  entityClass?: string;
  /** How the segment compares the value, when the segment declares it (">", ">=", ...). */
  operator?: string;
}

export interface EvaluateSegmentInfo {
  segmentId: string;
  name: string;
  scope: { entityId?: string; dataset?: string };
  /** The canonical name of the readable member entity resolved from the stored scope. */
  entity?: string;
  parameters?: EvaluateParameter[];
  presets?: Record<string, Record<string, string>>;
  /** The segment's governed body; its key names the query language (`sparql` or `sql`). */
  body?: { sparql?: unknown; sql?: unknown };
  /** Set instead of `body` when the server withheld it for the caller's role: the language it was in. */
  bodyKind?: "sparql" | "sql";
  /** What the segment selects, in the author's words. User-authored text: shown as text. */
  description?: string;
  /** What a missing row or edge means for membership, when declared. */
  absence?: string;
}

export interface EvaluateMetricInfo {
  metricId: string;
  name: string;
  description?: string;
  /** The dataset the metric aggregates over, when it names one. */
  dataset?: string;
  /** Readable member entities compatible with the metric's declared dataset binding. */
  entities?: string[];
  /** How the metric aggregates (`agg`: AVG, MAX, MIN, SUM, COUNT, …) and which field. */
  measure?: { agg?: string; field?: string };
  allowedDimensions?: string[];
  timeDimension?: string;
  defaultTimeGrain?: string;
}

/** One graph metric's filter field for one entity, and the class of the field's values (graph aggregate, Smithy
 *  EvaluateCatalogFilterField). Graph Tier 1 binds a value such as an app through it. */
export interface EvaluateCatalogFilterField {
  metricId: string;
  entityId: string;
  field: string;
  entityClass: string;
}

export interface EvaluateCatalog {
  /** Advisory notes about stored copies; the governed documents stay as served. */
  warnings?: EvaluateWarning[];
  /** Each entity's own dimensions, for grouping a member count (no metric declares them). */
  entities: Array<{ entityId: string; name: string; dimensions?: string[] }>;
  segments: EvaluateSegmentInfo[];
  metrics: EvaluateMetricInfo[];
  /** Absent when no graph metric has a filter field that declares its values' class. */
  metricFilterFields?: EvaluateCatalogFilterField[];
}

export const MEMBER_COUNT = "member_count";
/** The panel's choice for a members read: not a metric, it sends read: members. */
export const MEMBERS_READ = "members";
export const MAX_MEMBERS = 40;
/** The API's default segment limit per call; more conditions are sent and refused. */
export const MAX_CONDITIONS = 8;
export const TIME_GRAINS = ["DAY", "WEEK", "MONTH", "QUARTER", "YEAR"];

export const evaluateCatalogPath = (namespaceId: string) =>
  `/namespaces/${namespaceId}/evaluate-metrics/catalog`;

export const evaluateMetricsPath = (namespaceId: string) =>
  `/namespaces/${namespaceId}/evaluate-metrics`;

/** The namespace's Evaluate catalog. A page that only lists it may keep it fresh for a while (`staleTime`): every save
 *  that changes it invalidates it. */
export function useEvaluateCatalog(
  namespaceId: string,
  options: { staleTime?: number } = {},
) {
  const client = useApiClient();
  return useQuery<EvaluateCatalog, Error>({
    queryKey: ["evaluate-catalog", namespaceId],
    queryFn: () =>
      client.get<EvaluateCatalog>(evaluateCatalogPath(namespaceId)),
    enabled: !!namespaceId,
    ...options,
  });
}

export function useEvaluateMetrics(namespaceId: string) {
  const client = useApiClient();
  return useMutation<EvaluateMetricsOutput, Error, EvaluateMetricsInput>({
    mutationFn: async (input) => {
      const listed = await client.post<EvaluateMetricsOutput>(
        evaluateMetricsPath(namespaceId),
        input,
      );
      if (
        input.read !== "members" ||
        listed.status !== "refused" ||
        (listed.code !== "row_limit" && listed.code !== "out_of_bounds")
      )
        return listed;

      const reason: MemberListOmission = listed.code;
      const countInput = { ...input, metrics: [MEMBER_COUNT] };
      delete countInput.read;
      delete countInput.maxMembers;
      const counted = await client.post<EvaluateMetricsOutput>(
        evaluateMetricsPath(namespaceId),
        countInput,
      );
      return {
        ...counted,
        answerExecutions: listed.answerExecutions + counted.answerExecutions,
        ...(counted.status === "ok" &&
        (typeof counted.value === "string" || typeof counted.value === "number")
          ? { memberListOmission: reason }
          : {}),
      };
    },
  });
}
