// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

/**
 * Types for the Playground chat UI, matching the Context Manager
 * SSE streaming request/response schema.
 */

import type {
  Clarification,
  ClarificationAnswer,
  ClarificationOption,
  DroppedResult,
} from "@coa/data-layer-client";

/** Every member of a generated shape present: what a validated response carries. */
type Present<T> = { readonly [K in keyof T]-?: NonNullable<T[K]> };

/** One meaning of an ambiguous question, after the response was validated. */
export type ClarificationOptionView = Present<ClarificationOption>;

/**
 * A follow-up returned instead of an answer (Smithy `Clarification`), after the
 * response was validated, so every member is present.
 */
export interface ClarificationView extends Omit<
  Present<Clarification>,
  "options"
> {
  readonly options: readonly ClarificationOptionView[];
}

/**
 * A reply to a clarification: the `query` to send, the `answersClarification`
 * option, and the text the chat shows as the user's turn. For a chosen option
 * the query is the option's reworded question; for the user's own answer it is
 * the original question, and the typed text goes in `answersClarification.text`.
 */
export interface ClarificationReply {
  readonly query: string;
  readonly answersClarification: Present<Pick<ClarificationAnswer, "id">> &
    Pick<ClarificationAnswer, "text">;
  readonly display: string;
}

/** What a clarification reply sent, kept on the user message so retry resends it. */
export type SentClarificationRequest = Pick<
  ClarificationReply,
  "query" | "answersClarification"
>;

/**
 * The longest typed answer the contract accepts, in Unicode code points
 * (Smithy `NaturalLanguageQuery`, `@length(max: 4000)`).
 */
export const MAX_CLARIFICATION_ANSWER_CHARS = 4000;

/** A single message in a conversation history (user or assistant turn). */
export interface HistoryMessage {
  role: string;
  content: string;
  metadata?: {
    requestId?: string;
    query?: string;
    tier?: number;
    confidence?: { score: number; rationale: string };
    trace?: TraceStep[];
    queryUsed?: string;
    resultRows?: Record<string, unknown>[];
    sparqlGenerated?: string;
    guardrailBlocked?: boolean;
    graphContext?: GraphContextItem | GraphContextEntity[];
    /** Validated on restore like a live response's, so it is `unknown` here. */
    clarification?: unknown;
    /** Validated on restore like a live response's. */
    subAnswers?: unknown;
    sqlSources?: unknown;
    metadata?: {
      modelId?: string;
      namespace?: string;
      principal?: string;
      suppressedRows?: number;
      [key: string]: unknown;
    };
  };
}

/**
 * Execution mode, sent as ``options.mode``. Orthogonal to the tier cascade:
 * ``deep-reasoning`` runs the multi-step reasoning loop; ``standard`` runs the
 * single-shot retriever. Absent lets serve use its deployment default, which
 * ships as standard (TIER3_STRATEGY=lexical-baseline) — so deep reasoning is
 * opt-in.
 */
export type ExecutionMode = "deep-reasoning" | "standard";

/**
 * Which Tier-2 engine answers a structured query, sent as `options.strategy`.
 *
 * A different axis from {@link ExecutionMode}: `mode` decides whether the whole
 * T1→T2→T3 cascade is replaced by the Tier-3 reasoning loop, this decides which
 * engine answers *within* Tier 2.
 *
 * Mirrors the Smithy `QueryStrategy` enum and `StrategyOption` in
 * `tier2/strategy.py`. Omitting it uses the serve default, `nl_to_sql_first`.
 */
export type QueryStrategy =
  | "best"
  | "ontop"
  | "nl_to_sql"
  | "ontop_first"
  | "nl_to_sql_first"
  | "deep-reasoning"
  | "nl_to_sparql";

/** Session summary for history sidebar listing. */
export interface SessionSummary {
  sessionId: string;
  title: string;
  lastActiveAt: string;
  messageCount: number;
  namespaceId?: string;
}

export interface PlaygroundRequest {
  query: string;
  namespace: string;
  requestId?: string;
  sessionId?: string;
  profile?: Record<string, unknown>;
  options?: Record<string, unknown>;
  /** An EvaluateMetrics call sent by a structured sample prompt; serve answers it through the engine route. */
  structuredRequest?: Record<string, unknown>;
}

export interface ConfidenceScore {
  /** 0-1, when serve reports one; missing stays missing, never 0. */
  score?: number;
  rationale: string;
}

/**
 * A single per-row SHACL conformance warning (runtime validation).
 * Informational only — the row is still returned. `row` is the 0-based index
 * into resultRows; `shape` is the violated property/shape URI; `message` is the
 * human-readable pyshacl reason.
 */
export interface ConformanceWarning {
  row: number;
  shape: string;
  message: string;
  /** Local name of the violated SHACL constraint component
   * (e.g. "MaxInclusiveConstraintComponent"). Used to group violations by
   * constraint kind in the trace UI; optional (older traces omit it). */
  component?: string;
  /** True when the violated value was DERIVED by a SHACL-AF `sh:rule` at query
   * time rather than asserted by a source row. Distinguishes "the source data is
   * bad" from "a rule inferred a value that then failed a check". Derived
   * triples are validated then discarded — never returned as query data. */
  derived?: boolean;
  /** Entity IRI of the violating node for the Tier-3 graph source (there is no
   * result row — the warning identifies the namespace instance that failed).
   * Absent for the row (Tier-1/Tier-2) source. */
  focusNode?: string;
  /** Name of the rule, as shown on the Rules page, that the violated shape belongs to.
   * Free text written by a steward; never contains a row value. Absent for rules
   * published before shapes carried their rule's name. */
  rule?: string;
}

export interface TraceStep {
  step: string;
  status: string;
  durationMs: number;
  detail?: string | Record<string, unknown>;
  /**
   * Plain-language summary of the step, for example why a Tier-2 result was
   * not used. Serve never puts a table, column, query or ontology name in it,
   * so it is returned even when `detail` is withheld from the caller.
   */
  message?: string;
  toolUsed?: string;
  parallelGroup?: string;
  wallMs?: number;
  /** SHACL runtime validation warnings — present only on the shacl_validate step. */
  conformanceWarnings?: ConformanceWarning[];
  /** Positions (0-based) of every result row a rule flagged, apart from the
   * capped `conformanceWarnings`; positions only. Capped: see `flaggedRowCount`. */
  flaggedRows?: number[];
  /** How many distinct result rows were flagged; above `flaggedRows.length`
   * when that list is capped. */
  flaggedRowCount?: number;
}

export interface QueryResult {
  tier: number;
  confidence: ConfidenceScore;
  resultRows?: Record<string, unknown>[];
  synthesizedAnswer?: string;
  queryUsed?: string;
  sparqlGenerated?: string;
  supportingContent?: SupportingContentItem[];
  graphContext?: GraphContextItem;
  trace: TraceStep[];
  ontologyVersion?: string;
  dataSources?: string[];
  guardrailBlocked?: boolean;
  partial: boolean;
  /** Execution mode that produced this result; when absent the panel falls
   *  back to the tier label. */
  executionMode?: ExecutionMode;
  /**
   * Set when the question has more than one meaning: the follow-up and its
   * options. `synthesizedAnswer` carries the same text as prose.
   */
  clarification?: ClarificationView;
  /** Each part's or step's answer, for a compound or task answer. */
  subAnswers?: SubAnswerView[];
  /** The queries the answer's `[^sql:n]` tags name. */
  sqlSources?: SqlSourceView[];
  /**
   * True when a Tier-2 result was found but not used (its confidence was below
   * the threshold) and a later tier or mode produced this answer.
   */
  fallback?: boolean;
  /**
   * Why the Tier-2 result was not used (Smithy `FallbackReason`). Kept as a
   * string: the contract tells clients to tolerate values added later.
   */
  fallbackReason?: string;
  /** The Tier-2 result that was not used; present only when `fallback` is true. */
  droppedResult?: DroppedResultView;
  metadata?: {
    suppressedRows?: number;
    modelId?: string;
    namespace?: string;
    principal?: string;
    [key: string]: unknown;
  };
}

/**
 * The Tier-2 result that was not used (Smithy `DroppedResult`), after the
 * response was validated: each member is present only when it was well formed.
 */
export type DroppedResultView = {
  readonly [K in keyof DroppedResult]?: NonNullable<DroppedResult[K]>;
};

/** One part's or step's answer (Smithy `SubAnswer`); `sub:n` cites step `sqn`. */
export interface SubAnswerView {
  readonly id: string;
  readonly question: string;
  readonly answer?: string;
}

/** A query behind the answer's figures (Smithy `SqlSource`), cited as `sql:n`. */
export interface SqlSourceView {
  readonly id: string;
  readonly query?: string;
}

export interface SupportingContentItem {
  chunkId?: string;
  text?: string;
  sourceDocumentId?: string;
  sourceDocumentName?: string;
  // Legacy Tier-3 fields retained for rendering older responses.
  sourceDoc?: string;
  label?: string;
  relevanceScore?: number;
  [key: string]: unknown;
}

export interface GraphContextEntity {
  uri: string;
  label: string;
  type?: string;
  properties?: Record<string, unknown>;
  /** Legacy restored-session shape; new responses use top-level relationships. */
  relationships?: LegacyGraphContextRelationship[];
}

export interface GraphContextRelationship {
  sourceUri: string;
  predicateUri: string;
  targetUri: string;
  predicateLabel?: string;
}

export interface LegacyGraphContextRelationship {
  sourceUri?: string;
  source_uri?: string;
  predicateUri?: string;
  predicate_uri?: string;
  predicateLabel?: string;
  predicate_label?: string;
  predicate?: string;
  targetUri?: string;
  target_uri?: string;
  target?: string;
  targetLabel?: string;
  target_label?: string;
}

export interface GraphContextItem {
  entities?: GraphContextEntity[];
  relationships?: GraphContextRelationship[];
  [key: string]: unknown;
}

export interface PlaygroundResponse {
  result: QueryResult;
  requestId?: string;
  sessionId?: string;
}

export interface PlaygroundError {
  error: string;
  message: string;
  statusCode: number;
  requestId?: string;
  details?: { field: string; type: string }[];
}

export interface StreamingEventBase {
  requestId: string;
  timestamp: string;
  sessionId?: string;
}

export interface StepEvent extends StreamingEventBase {
  type: "step";
  payload: {
    stepName: string;
    status: "success" | "error" | "skipped" | "miss" | "degraded" | "deferred";
    durationMs: number;
    detail?: string;
    /** Plain-language summary of the step; see {@link TraceStep.message}. */
    message?: string;
    toolUsed?: string;
    conformanceWarnings?: ConformanceWarning[];
    flaggedRows?: number[];
    flaggedRowCount?: number;
  };
}

export interface TokenEvent extends StreamingEventBase {
  type: "token";
  payload: { text: string };
}

export interface DoneEvent extends StreamingEventBase {
  type: "done";
  payload: { result: QueryResult };
}

export interface StreamingErrorEvent extends StreamingEventBase {
  type: "error";
  payload: { error: string; message: string; statusCode: number };
}

export interface RowsEvent extends StreamingEventBase {
  type: "rows";
  payload: {
    rows: Record<string, unknown>[];
    chunkIndex: number;
    totalChunks: number;
  };
}

export type StreamingEvent =
  | StepEvent
  | TokenEvent
  | DoneEvent
  | StreamingErrorEvent
  | RowsEvent;

export interface ChatMessage {
  id: string;
  role: "user" | "assistant";
  content: string;
  timestamp: Date;
  response?: PlaygroundResponse;
  error?: PlaygroundError;
  isLoading?: boolean;
  /** Correlates assistant messages with their request for correct response matching. */
  requestId?: string;
  /** Links an assistant message to the user message it responds to. */
  replyToId?: string;
  /**
   * On a user message that replied to a clarification: what was sent, which
   * differs from `content` when the user typed their own answer. Retry resends it.
   */
  request?: SentClarificationRequest;

  // Streaming state (populated progressively by events)
  stage?: string;
  streamingTokens?: string;
  liveTraceSteps?: TraceStep[];
  /** True for messages restored from a previous session on page load. */
  isRestored?: boolean;
}
