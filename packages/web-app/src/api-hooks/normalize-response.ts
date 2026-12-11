// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

import type {
  ConfidenceScore,
  ClarificationOptionView,
  ClarificationView,
  DroppedResultView,
  PlaygroundResponse,
  SqlSourceView,
  SubAnswerView,
  TraceStep,
  ExecutionMode,
} from "@app-types/playground";
import { normalizeGraphContext } from "@utils/graph-context";
import { isRecord } from "@utils/type-guards";

function isTraceStep(value: unknown): value is TraceStep {
  return (
    isRecord(value) &&
    typeof value.step === "string" &&
    typeof value.status === "string" &&
    typeof value.durationMs === "number"
  );
}

/** The step, keeping `message` only when it is text. */
function normalizeTraceStep(value: unknown): TraceStep[] {
  if (!isTraceStep(value)) return [];
  const { message, ...step } = value;
  return [typeof message === "string" ? { ...step, message } : step];
}

function finiteNumber(value: unknown): number | undefined {
  return typeof value === "number" && Number.isFinite(value)
    ? value
    : undefined;
}

/**
 * The Tier-2 result that was not used, keeping only its well-formed members,
 * or undefined when the value is not an object.
 */
export function normalizeDroppedResult(
  value: unknown,
): DroppedResultView | undefined {
  if (!isRecord(value)) return undefined;
  const tier = finiteNumber(value.tier);
  const confidence = finiteNumber(value.confidence);
  const threshold = finiteNumber(value.threshold);
  const rowCount = finiteNumber(value.rowCount);
  return {
    ...(tier !== undefined && { tier }),
    ...(typeof value.strategy === "string" && { strategy: value.strategy }),
    ...(confidence !== undefined && { confidence }),
    ...(threshold !== undefined && { threshold }),
    ...(rowCount !== undefined && { rowCount }),
    ...(typeof value.truncated === "boolean" && {
      truncated: value.truncated,
    }),
    ...(typeof value.queryUsed === "string" && {
      queryUsed: value.queryUsed,
    }),
    ...(typeof value.sparqlGenerated === "string" && {
      sparqlGenerated: value.sparqlGenerated,
    }),
  };
}

function isNonEmptyString(value: unknown): value is string {
  return typeof value === "string" && value.length > 0;
}

function isClarificationOption(
  value: unknown,
): value is ClarificationOptionView {
  return (
    isRecord(value) &&
    isNonEmptyString(value.id) &&
    isNonEmptyString(value.label) &&
    isNonEmptyString(value.query)
  );
}

/**
 * The clarification, when the response carries a usable one: an id, a question
 * and two to five well-formed options (the contract's bounds). Anything else is
 * dropped, and the prose in `synthesizedAnswer` is shown as a normal answer.
 */
export function normalizeClarification(
  value: unknown,
): ClarificationView | undefined {
  if (
    !isRecord(value) ||
    !isNonEmptyString(value.clarificationId) ||
    !isNonEmptyString(value.question) ||
    !Array.isArray(value.options)
  ) {
    return undefined;
  }
  const options = value.options;
  if (
    options.length < 2 ||
    options.length > 5 ||
    !options.every(isClarificationOption)
  ) {
    return undefined;
  }
  return {
    clarificationId: value.clarificationId,
    question: value.question,
    options: options.map(({ id, label, query }) => ({ id, label, query })),
  };
}

/** The well-formed sub-answers: an id and a question, with the answer when it is text. */
export function normalizeSubAnswers(value: unknown): SubAnswerView[] {
  if (!Array.isArray(value)) return [];
  return value.flatMap((v): SubAnswerView[] =>
    isRecord(v) && isNonEmptyString(v.id) && typeof v.question === "string"
      ? [
          {
            id: v.id,
            question: v.question,
            ...(typeof v.answer === "string" && { answer: v.answer }),
          },
        ]
      : [],
  );
}

/** The well-formed SQL sources: an id, with the query when it is shown. */
export function normalizeSqlSources(value: unknown): SqlSourceView[] {
  if (!Array.isArray(value)) return [];
  return value.flatMap((v): SqlSourceView[] =>
    isRecord(v) && isNonEmptyString(v.id)
      ? [{ id: v.id, ...(typeof v.query === "string" && { query: v.query }) }]
      : [],
  );
}

/**
 * Normalize a raw response from the backend, filling in safe defaults
 * for any missing or malformed fields. Returns null if the response
 * is fundamentally unusable.
 */
export function normalizeResponse(raw: unknown): PlaygroundResponse | null {
  if (!raw || !isRecord(raw)) {
    return null;
  }

  const rawResult = raw.result;
  if (!rawResult || !isRecord(rawResult)) {
    return null;
  }

  const tier = typeof rawResult.tier === "number" ? rawResult.tier : 0;

  // A missing or non-numeric score stays missing: 0 would read as a real "Confidence 0%".
  const rawConf = isRecord(rawResult.confidence) ? rawResult.confidence : {};
  const confidence: ConfidenceScore = {
    ...(typeof rawConf.score === "number" &&
      Number.isFinite(rawConf.score) && { score: rawConf.score }),
    rationale: typeof rawConf.rationale === "string" ? rawConf.rationale : "",
  };

  const trace = Array.isArray(rawResult.trace)
    ? rawResult.trace.flatMap(normalizeTraceStep)
    : [];

  const partial =
    typeof rawResult.partial === "boolean" ? rawResult.partial : false;
  const graphContext = normalizeGraphContext(rawResult.graphContext);
  const requestId =
    typeof raw.requestId === "string" ? raw.requestId : undefined;
  const clarification = normalizeClarification(rawResult.clarification);
  if (rawResult.clarification != null && !clarification) {
    // Shown as a plain answer; logged so a contract change in serve is noticed.
    // No clarification text is logged.
    console.warn("clarification dropped: it does not match the contract", {
      requestId,
    });
  }

  const subAnswers = normalizeSubAnswers(rawResult.subAnswers);
  const sqlSources = normalizeSqlSources(rawResult.sqlSources);
  const droppedResult = normalizeDroppedResult(rawResult.droppedResult);

  const result = {
    tier,
    confidence,
    trace,
    partial,
    ...(typeof rawResult.synthesizedAnswer === "string" && {
      synthesizedAnswer: rawResult.synthesizedAnswer,
    }),
    ...(Array.isArray(rawResult.resultRows) && {
      resultRows: rawResult.resultRows as Record<string, unknown>[],
    }),
    ...(typeof rawResult.queryUsed === "string" && {
      queryUsed: rawResult.queryUsed,
    }),
    ...(typeof rawResult.sparqlGenerated === "string" && {
      sparqlGenerated: rawResult.sparqlGenerated,
    }),
    ...((rawResult.executionMode === "deep-reasoning" ||
      rawResult.executionMode === "standard") && {
      executionMode: rawResult.executionMode as ExecutionMode,
    }),
    ...(Array.isArray(rawResult.supportingContent) && {
      supportingContent:
        rawResult.supportingContent as PlaygroundResponse["result"]["supportingContent"],
    }),
    ...(graphContext && { graphContext }),
    ...(clarification && { clarification }),
    ...(subAnswers.length > 0 && { subAnswers }),
    ...(sqlSources.length > 0 && { sqlSources }),
    ...(typeof rawResult.fallback === "boolean" && {
      fallback: rawResult.fallback,
    }),
    ...(typeof rawResult.fallbackReason === "string" && {
      fallbackReason: rawResult.fallbackReason,
    }),
    ...(droppedResult && { droppedResult }),
    ...(Array.isArray(rawResult.dataSources) && {
      dataSources: rawResult.dataSources as string[],
    }),
    ...(typeof rawResult.guardrailBlocked === "boolean" && {
      guardrailBlocked: rawResult.guardrailBlocked,
    }),
    ...(typeof rawResult.ontologyVersion === "string" && {
      ontologyVersion: rawResult.ontologyVersion,
    }),
    ...(isRecord(rawResult.metadata) && {
      metadata: rawResult.metadata as PlaygroundResponse["result"]["metadata"],
    }),
  };

  return {
    result,
    ...(requestId && { requestId }),
    ...(typeof raw.sessionId === "string" && { sessionId: raw.sessionId }),
  };
}
