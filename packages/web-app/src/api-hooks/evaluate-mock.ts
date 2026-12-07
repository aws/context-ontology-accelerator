// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

// Mock-API mode for the Evaluate panel: an ApiClient that answers the evaluate catalog and
// EvaluateMetrics from a small synthetic dataset (no real customer data), with the Smithy
// response shape and the seam's typed refusals. Used by tests and for demo rehearsal.

import type { ApiClient } from "@components/ApiClientProvider";
import { exactJsonStringify } from "../utils/exact-json";
import type {
  EvaluateCatalog,
  EvaluateGroup,
  EvaluateMetricsInput,
  EvaluateMetricsOutput,
  EvaluateParameter,
  EvaluateSegmentInfo,
  EvaluateValue,
} from "./use-evaluate-metrics";
import {
  MAX_CONDITIONS,
  MAX_MEMBERS,
  MEMBER_COUNT,
} from "./use-evaluate-metrics";

export const DEMO_NAMESPACE = "demo-namespace";

export const DEMO_CATALOG: EvaluateCatalog = {
  entities: [
    {
      entityId: "household",
      name: "household",
      dimensions: ["households.region"],
    },
  ],
  segments: [
    {
      segmentId: "interested_in",
      name: "interested_in",
      scope: { entityId: "household" },
      parameters: [
        {
          name: "topic",
          type: "enum",
          allowedValues: ["sports", "cooking", "travel"],
          default: "sports",
        },
        {
          name: "threshold",
          type: "number",
          minimum: "0",
          maximum: "1",
          default: "0.5",
        },
        {
          name: "evidence",
          type: "enum",
          allowedValues: ["observed", "modeled"],
          default: "observed",
        },
      ],
      presets: { fans: { threshold: "0.8" }, casual: { threshold: "0.3" } },
    },
    {
      segmentId: "watched_since",
      name: "watched_since",
      scope: { entityId: "household" },
      parameters: [{ name: "since", type: "date", default: "2026-01-01" }],
    },
  ],
  metrics: [
    {
      metricId: "watch_minutes",
      name: "watch_minutes",
      entities: ["household"],
      description: "Total minutes watched",
      allowedDimensions: ["households.region", "viewing.watched_on"],
      timeDimension: "viewing.watched_on",
      defaultTimeGrain: "MONTH",
    },
    {
      metricId: "avg_watch_minutes",
      name: "avg_watch_minutes",
      entities: ["household"],
      description: "Average minutes watched per viewing",
      allowedDimensions: ["households.region"],
    },
  ],
};

const SERVED_GRAINS = ["DAY", "MONTH"];

interface Household {
  id: string;
  region: string;
  interests: Record<string, { score: number; evidence: string }>;
  viewings: Array<{ on: string; minutes: number }>;
}

const HOUSEHOLDS: Household[] = [
  {
    id: "H1",
    region: "East",
    interests: { sports: { score: 0.9, evidence: "observed" } },
    viewings: [
      { on: "2026-02-03", minutes: 120 },
      { on: "2026-03-10", minutes: 30 },
    ],
  },
  {
    id: "H2",
    region: "East",
    interests: {
      sports: { score: 0.6, evidence: "observed" },
      cooking: { score: 0.7, evidence: "modeled" },
    },
    viewings: [{ on: "2026-02-14", minutes: 45 }],
  },
  {
    id: "H3",
    region: "West",
    interests: {
      sports: { score: 0.4, evidence: "observed" },
      travel: { score: 0.95, evidence: "observed" },
    },
    viewings: [
      { on: "2026-01-20", minutes: 60 },
      { on: "2026-03-02", minutes: 90 },
    ],
  },
  {
    id: "H4",
    region: "West",
    interests: { sports: { score: 0.85, evidence: "modeled" } },
    viewings: [{ on: "2026-03-15", minutes: 15 }],
  },
  {
    id: "H5",
    region: "South",
    interests: { cooking: { score: 0.55, evidence: "observed" } },
    viewings: [{ on: "2025-12-30", minutes: 200 }],
  },
];

const refused = (code: string): EvaluateMetricsOutput => ({
  status: "refused",
  code,
  answerExecutions: 0,
});

/** The parameter's value after preset and default, or a refusal code. */
function bind(
  param: EvaluateParameter,
  value: unknown,
): string | { code: string } {
  if (value === undefined || value === null || value === "") {
    if (param.default === undefined) return { code: "unbound_parameter" };
    return param.default;
  }
  // Like the graph API: a number parameter takes a JSON number, never a numeric string.
  if (param.type === "number" && typeof value !== "number")
    return { code: "invalid_type" };
  const text = String(value);
  if (param.type === "enum" && !param.allowedValues?.includes(text))
    return { code: "not_in_enum" };
  if (param.type === "number") {
    const n = Number(text);
    if (
      (param.minimum !== undefined && n < Number(param.minimum)) ||
      (param.maximum !== undefined && n > Number(param.maximum))
    ) {
      return { code: "out_of_bounds" };
    }
  }
  if (param.type === "date" && !/^\d{4}-\d{2}-\d{2}$/.test(text))
    return { code: "invalid_type" };
  return text;
}

type Bound = {
  segment: string;
  values: Record<string, string>;
  exclude: boolean;
};

/** A stored preset value arrives as a string; a number parameter's preset binds as a number. */
function typed(
  info: EvaluateSegmentInfo,
  name: string,
  value: string,
): unknown {
  return info.parameters?.find((p) => p.name === name)?.type === "number"
    ? Number(value)
    : value;
}

function bindSegments(input: EvaluateMetricsInput): Bound[] | { code: string } {
  const bound: Bound[] = [];
  for (const s of input.segments ?? []) {
    const info = DEMO_CATALOG.segments.find((d) => d.segmentId === s.segment);
    if (!info) return { code: "undeclared_segment" };
    if (s.preset !== undefined && !info.presets?.[s.preset])
      return { code: "unknown_preset" };
    const preset = Object.fromEntries(
      Object.entries(s.preset ? (info.presets?.[s.preset] ?? {}) : {}).map(
        ([k, v]) => [k, typed(info, k, v)],
      ),
    );
    const supplied: Record<string, unknown> = {
      ...preset,
      ...(s.params ?? {}),
    };
    const values: Record<string, string> = {};
    for (const p of info.parameters ?? []) {
      const v = bind(p, supplied[p.name]);
      if (typeof v !== "string") return v;
      values[p.name] = v;
    }
    bound.push({
      segment: s.segment,
      values,
      exclude: s.polarity === "exclude",
    });
  }
  return bound;
}

function selects(h: Household, b: Bound): boolean {
  if (b.segment === "watched_since")
    return h.viewings.some((v) => v.on >= b.values.since);
  const interest = h.interests[b.values.topic];
  return (
    !!interest &&
    interest.evidence === b.values.evidence &&
    interest.score >= Number(b.values.threshold)
  );
}

function inRange(on: string, input: EvaluateMetricsInput): boolean {
  const { start, end } = input.timeRange ?? {};
  return (!start || on >= start) && (!end || on < end);
}

const decimal = (n: number) => n.toFixed(2);

function valueOf(
  metric: string | undefined,
  members: Household[],
  input: EvaluateMetricsInput,
  bucket: (on: string) => boolean = () => true,
): EvaluateValue {
  if (metric === undefined) return members.length;
  const counted = (on: string) => inRange(on, input) && bucket(on);
  const minutes = members.flatMap((h) =>
    h.viewings.filter((v) => counted(v.on)).map((v) => v.minutes),
  );
  if (minutes.length === 0) return null;
  const sum = minutes.reduce((a, b) => a + b, 0);
  if (metric === "avg_watch_minutes")
    return {
      avg: (sum / minutes.length).toFixed(8),
      sum: decimal(sum),
      count: minutes.length,
    };
  return decimal(sum);
}

function compiledQuery(input: EvaluateMetricsInput, bound: Bound[]): string {
  const filters = bound.map(
    (b) =>
      `FILTER ${b.exclude ? "NOT EXISTS" : "EXISTS"} ` +
      (b.segment === "watched_since"
        ? `{ ?member ex:viewing ?v . ?v ex:watchedOn ?d . FILTER(?d >= "${b.values.since}"^^xsd:date) }`
        : `{ ?member ex:interest ?i . ?i ex:topic ex:${b.values.topic} ; ex:evidence "${b.values.evidence}" ; ex:score ?s . FILTER(?s >= ${b.values.threshold}) }`),
  );
  const target =
    input.read === "members" ? "members" : (input.metrics?.[0] ?? MEMBER_COUNT);
  return [
    `# mock API: ${target} over households`,
    "SELECT ... WHERE {",
    "  ?member a ex:Household .",
    ...(input.segmentLogic === "OR" && filters.length > 1
      ? [
          "  # any one of the conditions (segmentLogic OR)",
          `  { ${filters.join(" } UNION { ")} }`,
        ]
      : filters.map((f) => `  ${f}`)),
    "}",
  ].join("\n");
}

function groupKey(
  h: Household,
  field: string,
  grain: string | undefined,
  input: EvaluateMetricsInput,
): Array<string> {
  if (field === "households.region") return [h.region];
  const width = grain === "DAY" ? 10 : 7;
  return [
    ...new Set(
      h.viewings
        .filter((v) => inRange(v.on, input))
        .map((v) => v.on.slice(0, width)),
    ),
  ];
}

function grouped(
  input: EvaluateMetricsInput,
  members: Household[],
): EvaluateGroup[] | { code: string } {
  const by = input.groupBy![0];
  const metric = DEMO_CATALOG.metrics.find(
    (m) => m.metricId === input.metrics?.[0],
  );
  // A member count groups by the entity's own dimensions; a metric by those it allows.
  const allowed = metric
    ? metric.allowedDimensions
    : DEMO_CATALOG.entities.find((e) => e.entityId === input.entity)
        ?.dimensions;
  if (!allowed?.includes(by.field)) return { code: "undeclared_dimension" };
  const isTime = by.field === metric?.timeDimension;
  if (by.grain && (!isTime || !SERVED_GRAINS.includes(by.grain)))
    return { code: "grain_mismatch" };
  const keys = [
    ...new Set(members.flatMap((h) => groupKey(h, by.field, by.grain, input))),
  ].sort();
  return keys.map((key) => {
    const inGroup = members.filter((h) =>
      groupKey(h, by.field, by.grain, input).includes(key),
    );
    const bucket = by.grain ? (on: string) => on.startsWith(key) : undefined;
    return { key, value: valueOf(metricOf(input), inGroup, input, bucket) };
  });
}

/** The API's wire enum checks: Smithy's spellings only, case-sensitive. */
function wireEnumRefusal(input: EvaluateMetricsInput): string | undefined {
  const values: Array<[unknown, readonly string[]]> = [
    [input.segmentLogic, ["AND", "OR"]],
    // A segment that is not an object is left to the schema check, as the API does.
    ...(input.segments ?? []).map((s): [unknown, readonly string[]] => [
      s && typeof s === "object" ? s.polarity : undefined,
      ["include", "exclude"],
    ]),
  ];
  for (const [value, allowed] of values) {
    if (value === undefined || value === null) continue;
    if (typeof value !== "string") return "invalid_type";
    if (!allowed.includes(value)) return "not_in_enum";
  }
  return undefined;
}

/** Answer one EvaluateMetrics request against the synthetic households. */
export function evaluateMock(
  input: EvaluateMetricsInput,
): EvaluateMetricsOutput {
  // The API's shape check order: the segment cap first, then the wire enums.
  if ((input.segments?.length ?? 0) > MAX_CONDITIONS)
    return refused("unsupported_composition");
  const wire = wireEnumRefusal(input);
  if (wire) return refused(wire);
  if (!DEMO_CATALOG.entities.some((e) => e.entityId === input.entity))
    return refused("incompatible_member");
  const metric = metricOf(input);
  if (
    metric !== undefined &&
    !DEMO_CATALOG.metrics.some((m) => m.metricId === metric)
  )
    return refused("unknown_metric");
  // Exclusion only in an AND group beside an included segment.
  const excluded = (input.segments ?? []).map((s) => s.polarity === "exclude");
  if (
    excluded.includes(true) &&
    (input.segmentLogic === "OR" || !excluded.includes(false))
  )
    return refused("unsupported_feature");
  if (
    metric === undefined &&
    input.read !== "count" &&
    input.read !== "members" &&
    input.metrics?.[0] !== MEMBER_COUNT
  )
    return refused("invalid_shape");
  const timeMetric = DEMO_CATALOG.metrics.find(
    (m) => m.metricId === metric,
  )?.timeDimension;
  if (input.timeRange && !timeMetric) return refused("time_not_queryable");
  const bound = bindSegments(input);
  if (!Array.isArray(bound)) return refused(bound.code);
  const anyOf = input.segmentLogic === "OR" && bound.length > 0;
  const members = HOUSEHOLDS.filter((h) =>
    anyOf
      ? bound.some((b) => selects(h, b))
      : bound.every((b) => selects(h, b) !== b.exclude),
  );
  const base = {
    status: "ok" as const,
    answerExecutions: 1,
    query: compiledQuery(input, bound),
  };
  const range =
    input.timeRange?.start && input.timeRange.end
      ? {
          resolvedRange: {
            start: `${input.timeRange.start}T00:00:00+00:00`,
            end: `${input.timeRange.end}T00:00:00+00:00`,
          },
        }
      : {};
  if (input.read === "members")
    return {
      ...base,
      members: members
        .map((h) => h.id)
        .sort()
        .slice(0, input.maxMembers ?? MAX_MEMBERS),
    };
  if (input.groupBy?.length) {
    const groups = grouped(input, members);
    if (!Array.isArray(groups)) return refused(groups.code);
    const grain = input.groupBy[0].grain
      ? { grain: input.groupBy[0].grain }
      : {};
    return { ...base, ...range, ...grain, groups };
  }
  return { ...base, ...range, value: valueOf(metric, members, input) };
}

/** The evaluated metric, or undefined for a member count (`read: count` or `member_count`). */
function metricOf(input: EvaluateMetricsInput): string | undefined {
  const metric = input.metrics?.[0];
  return metric === MEMBER_COUNT ? undefined : metric;
}

/** An ApiClient serving the evaluate catalog and EvaluateMetrics from the synthetic dataset. */
export function createEvaluateMockClient(): ApiClient {
  const fail = (method: string, path: string) =>
    Promise.reject(new Error(`mock API: no ${method} ${path}`));
  return {
    get: <T>(path: string) =>
      path.endsWith("/evaluate-metrics/catalog")
        ? Promise.resolve(DEMO_CATALOG as T)
        : fail("GET", path),
    post: <T>(path: string, body: unknown) =>
      path.endsWith("/evaluate-metrics")
        ? // Through the wire form, as a server would read it (exact numbers become numbers).
          Promise.resolve(
            evaluateMock(
              JSON.parse(
                exactJsonStringify(body) ?? "{}",
              ) as EvaluateMetricsInput,
            ) as T,
          )
        : fail("POST", path),
    put: (path: string) => fail("PUT", path),
    del: (path: string) => fail("DELETE", path),
  };
}
