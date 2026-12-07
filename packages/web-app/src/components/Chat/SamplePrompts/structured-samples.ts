// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

/**
 * DEMO STUB (disclosed): the Playground's structured sample prompts.
 *
 * Free-text questions are not translated here. Each sample carries, as front-end data, the EvaluateMetrics call
 * our engine takes (entity, metrics, segments, groupBy) for one coa-dev demo namespace, so a click sends that call
 * instead of free text. The answer, its rows and its compiled query are the engine's; nothing in this file is an
 * answer. The question text is what the call asks, shown in the chat.
 */

import type { AppMessage } from "../../../i18n/appMessages";

export const STUB_DISCLOSURE =
  "Demo stub: each sample prompt sends a structured request (metric, segments, grouping) to the COA metric engine.";

export interface EvaluateSegment {
  segment: string;
  params: Record<string, string | number>;
  polarity?: "exclude";
}

export interface EvaluateCall {
  entity: string;
  metrics: string[];
  segments: EvaluateSegment[];
  segmentLogic?: "OR";
  groupBy?: { field: string }[];
}

export interface StructuredSample {
  label: AppMessage;
  question: string;
  request: EvaluateCall;
}

const ID = "https://example.test/affinity/id/";

function condition(
  kind: "app" | "brand" | "genre" | "network",
  target: string,
  minScore: number,
  exclude = false,
): EvaluateSegment {
  return {
    segment: `${kind}Affinity`,
    params: { [kind]: `${ID}${kind}/${target}`, minScore },
    ...(exclude && { polarity: "exclude" as const }),
  };
}

function call(
  segments: EvaluateSegment[],
  extra: Partial<EvaluateCall> = {},
): EvaluateCall {
  return { entity: "household", metrics: ["member_count"], segments, ...extra };
}

/** The seven flow questions of the affinity demo, as the Evaluate panel sends them. */
const AFFINITY_FLOW: readonly StructuredSample[] = [
  {
    label: "Single condition",
    question: "How many households have a YouTube app affinity above 0.8?",
    request: call([condition("app", "youtube", 0.8)]),
  },
  {
    label: "AND",
    question:
      "How many households have YouTube above 0.8, a ChatGPT ad affinity above 0, and YouTube TV above 0.8?",
    request: call([
      condition("app", "youtube", 0.8),
      condition("brand", "chatgpt_ad", 0.0),
      condition("app", "youtube_tv", 0.8),
    ]),
  },
  {
    label: "OR",
    question:
      "How many households have a SportsNet network affinity above 0.7 or a sports genre affinity above 0.9?",
    request: call(
      [
        condition("network", "sportsnet", 0.7),
        condition("genre", "sports", 0.9),
      ],
      { segmentLogic: "OR" },
    ),
  },
  {
    label: "NOT (exclusion)",
    question:
      "How many households have YouTube above 0.8 but not YouTube TV above 0.8?",
    request: call([
      condition("app", "youtube", 0.8),
      condition("app", "youtube_tv", 0.8, true),
    ]),
  },
  {
    label: "Threshold change",
    question: "How many households have a YouTube app affinity above 0.5?",
    request: call([condition("app", "youtube", 0.5)]),
  },
  {
    label: "Group by DMA",
    question:
      "By DMA, how many households have YouTube above 0.5 and a sports genre affinity above 0.5?",
    request: call(
      [condition("app", "youtube", 0.5), condition("genre", "sports", 0.5)],
      { groupBy: [{ field: "households.dma" }] },
    ),
  },
  {
    label: "Typed refusal",
    question:
      "How many households match nine YouTube conditions at once? (beyond the engine's composition limit)",
    request: call(
      Array.from({ length: 9 }, () => condition("app", "youtube", 0.8)),
    ),
  },
];

/** coa-dev demo namespaces: affinity-demo (SQL on the Glue source) and affinity-graph-demo (SPARQL on Neptune). */
export const STRUCTURED_SAMPLES_STUB: Readonly<
  Record<string, readonly StructuredSample[]>
> = {
  "55b0d5f3-72aa-4c02-850f-901ccb2140b0": AFFINITY_FLOW,
  "224f8966-246c-4d6f-beba-d601478660ee": AFFINITY_FLOW,
};

export function structuredSamplesFor(
  namespaceId: string,
): readonly StructuredSample[] {
  return STRUCTURED_SAMPLES_STUB[namespaceId] ?? [];
}
